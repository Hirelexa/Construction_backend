"""Data access only: no business rules, no commits.

Every method filters on the organization (and the project where it applies); row level security is
the second wall. Tables owned by other modules (leads, site visits, bookings, AI calls, users) are
read through thin ``table()`` constructs, never their models. Which leads match a trigger is worked
out in SQL (``events`` and ``states``), a batch at a time, never by loading leads into memory.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Select,
    String,
    Uuid,
    and_,
    case,
    cast,
    column,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    table,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.modules.automations.models import Automation, AutomationRun
from app.modules.leads.interface import (
    logged_calls_query,
    matching_lead_ids,
    segment_rules,
    status_changes_query,
    uncontacted_query,
)

LEADS = table(
    "leads",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_number", BigInteger),
    column("first_name", String),
    column("last_name", String),
    column("status", String),
    column("owner_id", Uuid),
    column("created_by", Uuid),
    column("created_at", DateTime(timezone=True)),
    column("archived_at", DateTime(timezone=True)),
    column("merged_into_id", Uuid),
    column("anonymized_at", DateTime(timezone=True)),
)
SITE_VISITS = table(
    "site_visits",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
    column("scheduled_at", DateTime(timezone=True)),
    column("completed_at", DateTime(timezone=True)),
    column("created_at", DateTime(timezone=True)),
    column("updated_at", DateTime(timezone=True)),
)
BOOKINGS = table(
    "bookings",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
    column("created_at", DateTime(timezone=True)),
)
VOICE_CALLS = table(
    "voice_calls",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
    column("outcome", String),
    column("disposition", String),
    column("qualification", JSONB),
    column("webhook_processed_at", DateTime(timezone=True)),
)
USERS = table("users", column("id", Uuid), column("organization_id", Uuid), column("name", String))

# An event older than this is never picked up (the runner runs every minute; this only bounds how
# far back each run looks, so its cost does not grow with the automation's age).
EVENT_WINDOW = timedelta(days=7)
# AI calls that did not reach the lead.
MISSED_CALL_OUTCOMES = ("no_answer", "busy", "failed")


def lead_number(number: int) -> str:
    return f"LD-{number:06d}"


@dataclass(frozen=True)
class Spec:
    """What an automation catches: its trigger and conditions, in one project. ``automation_id``
    is None for a draft (nothing handled yet)."""

    org: uuid.UUID
    project: uuid.UUID
    automation_id: uuid.UUID | None
    trigger_type: str
    config: dict[str, Any]
    conditions: dict[str, Any] | None
    include_existing: bool


def _usable() -> list[ColumnElement[bool]]:
    return [
        LEADS.c.archived_at.is_(None),
        LEADS.c.merged_into_id.is_(None),
        LEADS.c.anonymized_at.is_(None),
    ]


def _key(prefix: str, ident: Any) -> ColumnElement[str]:
    return (literal(f"{prefix}:", String) + cast(ident, String)).label("key")


def _of_lead(source: Any, spec: Spec) -> list[ColumnElement[bool]]:
    """``source`` (a site visit or booking) belongs to a current lead of the project."""
    return [
        source.c.organization_id == spec.org,
        source.c.project_id == spec.project,
        exists().where(
            LEADS.c.id == source.c.lead_id,
            LEADS.c.organization_id == spec.org,
            *_usable(),
        ),
    ]


class AutomationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- automations ---------------------------------------------------------------------------

    async def get(
        self, org: uuid.UUID, project: uuid.UUID, automation_id: uuid.UUID, *, lock: bool = False
    ) -> Automation | None:
        statement = select(Automation).where(
            Automation.id == automation_id,
            Automation.organization_id == org,
            Automation.project_id == project,
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return await self.session.scalar(statement)

    async def page(
        self, org: uuid.UUID, project: uuid.UUID, *, q: str | None, limit: int, offset: int
    ) -> tuple[list[Automation], int]:
        where: list[Any] = [Automation.organization_id == org, Automation.project_id == project]
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append(Automation.name.ilike(f"%{escaped}%"))
        total = await self.session.scalar(
            select(func.count()).select_from(Automation).where(*where)
        )
        rows = await self.session.scalars(
            select(Automation)
            .where(*where)
            .order_by(Automation.name, Automation.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows), int(total or 0)

    async def recent_run_counts(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
        """Leads each automation acted on in the last 7 days (done, partial or failed runs)."""
        if not ids:
            return {}
        rows = await self.session.execute(
            select(AutomationRun.automation_id, func.count().label("n"))
            .where(
                AutomationRun.automation_id.in_(set(ids)),
                AutomationRun.status.in_(("done", "partial", "failed")),
                AutomationRun.ran_at > func.now() - timedelta(days=7),
            )
            .group_by(AutomationRun.automation_id)
        )
        return {r.automation_id: int(r.n) for r in rows}

    async def user_names(
        self, org: uuid.UUID, ids: Sequence[uuid.UUID | None]
    ) -> dict[uuid.UUID, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        rows = await self.session.execute(
            select(USERS.c.id, USERS.c.name).where(
                USERS.c.organization_id == org, USERS.c.id.in_(wanted)
            )
        )
        return {r.id: r.name for r in rows}

    async def database_now(self) -> datetime:
        """The database's time: the moments compared with events must come from one clock."""
        moment = await self.session.scalar(select(func.now()))
        return moment if moment is not None else datetime.now(UTC)

    # --- the runner ----------------------------------------------------------------------------

    async def active_ids(self, *, after: uuid.UUID | None, limit: int) -> list[uuid.UUID]:
        """Active automations of every organization (the runner's role sees them all), by id."""
        statement = select(Automation.id).where(Automation.active.is_(True))
        if after is not None:
            statement = statement.where(Automation.id > after)
        return list(await self.session.scalars(statement.order_by(Automation.id).limit(limit)))

    async def project_active_ids(
        self, org: uuid.UUID, project_id: uuid.UUID, trigger_type: str
    ) -> list[uuid.UUID]:
        """Active automations for one trigger in one project."""
        return list(
            await self.session.scalars(
                select(Automation.id)
                .where(
                    Automation.organization_id == org,
                    Automation.project_id == project_id,
                    Automation.trigger_type == trigger_type,
                    Automation.active.is_(True),
                )
                .order_by(Automation.id)
            )
        )

    async def lock_active(self, automation_id: uuid.UUID) -> Automation | None:
        """The automation, locked for this batch, when it is switched on and no other run holds it
        (``SKIP LOCKED``: a second runner moves on instead of waiting)."""
        return await self.session.scalar(
            select(Automation)
            .where(Automation.id == automation_id, Automation.active.is_(True))
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )

    async def take_round_robin(self, automation_id: uuid.UUID, count: int) -> int:
        """Reserve ``count`` turns of the round robin; returns where they start."""
        end = await self.session.scalar(
            update(Automation)
            .where(Automation.id == automation_id)
            .values(
                round_robin_next=(Automation.round_robin_next + count) % 1_000_000,
                updated_at=Automation.updated_at,
            )
            .returning(Automation.round_robin_next)
        )
        return (int(end or 0) - count) % 1_000_000

    async def touch_last_run(self, automation_id: uuid.UUID) -> None:
        await self.session.execute(
            update(Automation)
            .where(Automation.id == automation_id)
            .values(last_run_at=func.now(), updated_at=Automation.updated_at)
        )

    async def insert_runs(self, rows: list[dict[str, Any]]) -> list[Any]:
        """The runs that are new: a lead already handled for this event (by an earlier run, or by
        another runner at the same moment) is left out (``ON CONFLICT DO NOTHING``)."""
        if not rows:
            return []
        statement = (
            pg_insert(AutomationRun)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["automation_id", "lead_id", "trigger_key"])
            .returning(
                AutomationRun.id,
                AutomationRun.lead_id,
                AutomationRun.trigger_key,
                AutomationRun.status,
            )
        )
        return list((await self.session.execute(statement)).all())

    async def finish_runs(self, rows: list[dict[str, Any]]) -> None:
        """Store each run's outcome (``id``, ``status``, ``outcome``, ``error``)."""
        for row in rows:
            await self.session.execute(
                update(AutomationRun)
                .where(AutomationRun.id == row["id"])
                .values(status=row["status"], outcome=row["outcome"], error=row["error"])
            )

    async def insert_baseline(self, automation: Automation, pending: Select[Any]) -> int:
        """Record every lead in ``pending`` as handled (``baseline``), so it never fires."""
        p = pending.subquery()
        chosen = select(
            literal(automation.organization_id, Uuid),
            literal(automation.project_id, Uuid),
            literal(automation.id, Uuid),
            p.c.lead_id,
            p.c.key,
            literal("baseline", String),
        )
        statement = (
            pg_insert(AutomationRun)
            .from_select(
                [
                    "organization_id",
                    "project_id",
                    "automation_id",
                    "lead_id",
                    "trigger_key",
                    "status",
                ],
                chosen,
                include_defaults=False,
            )
            .on_conflict_do_nothing(index_elements=["automation_id", "lead_id", "trigger_key"])
            .returning(AutomationRun.id)
        )
        return len((await self.session.execute(statement)).all())

    # --- which leads a trigger catches -------------------------------------------------------

    def events(self, spec: Spec, since: datetime) -> Select[Any] | None:
        """``(lead_id, key, at)`` for every event of an event trigger from ``since`` on (and within
        the last 7 days), on current leads of the project. None for a state trigger."""
        recent = func.now() - EVENT_WINDOW
        kind, config = spec.trigger_type, spec.config
        if kind == "lead_created":
            return select(
                LEADS.c.id.label("lead_id"),
                literal("created", String).label("key"),
                LEADS.c.created_at.label("at"),
            ).where(
                LEADS.c.organization_id == spec.org,
                LEADS.c.project_id == spec.project,
                LEADS.c.created_at >= since,
                LEADS.c.created_at > recent,
                *_usable(),
            )
        if kind == "status_changed":
            changes = status_changes_query(
                spec.org, spec.project, list(config["statuses"]), since
            ).subquery()
            return select(
                changes.c.lead_id, _key("status", changes.c.event_id), changes.c.at.label("at")
            ).where(changes.c.at > recent)
        visit = SITE_VISITS.c
        if kind == "site_visit_scheduled":
            return select(
                visit.lead_id, _key("visit_scheduled", visit.id), visit.created_at.label("at")
            ).where(
                *_of_lead(SITE_VISITS, spec), visit.created_at >= since, visit.created_at > recent
            )
        if kind == "site_visit_upcoming":
            soon = func.now() + timedelta(hours=int(config["hours_before"]))
            return select(
                visit.lead_id, _key("visit_upcoming", visit.id), visit.scheduled_at.label("at")
            ).where(
                *_of_lead(SITE_VISITS, spec),
                visit.status == "scheduled",
                visit.scheduled_at > func.now(),
                visit.scheduled_at >= since,
                visit.scheduled_at <= soon,
            )
        if kind == "site_visit_completed":
            return select(
                visit.lead_id, _key("visit_completed", visit.id), visit.completed_at.label("at")
            ).where(
                *_of_lead(SITE_VISITS, spec),
                visit.status == "completed",
                visit.completed_at >= since,
                visit.completed_at > recent,
            )
        if kind == "site_visit_missed":
            return select(
                visit.lead_id, _key("visit_missed", visit.id), visit.updated_at.label("at")
            ).where(
                *_of_lead(SITE_VISITS, spec),
                visit.status == "no_show",
                visit.updated_at >= since,
                visit.updated_at > recent,
            )
        if kind == "ai_call_completed":
            call = VOICE_CALLS.c
            where = [
                *_of_lead(VOICE_CALLS, spec),
                call.webhook_processed_at >= since,
                call.webhook_processed_at > recent,
            ]
            if config.get("outcomes"):
                where.append(call.outcome.in_(list(config["outcomes"])))
            if config.get("dispositions"):
                where.append(call.disposition.in_(list(config["dispositions"])))
            return select(
                call.lead_id, _key("call", call.id), call.webhook_processed_at.label("at")
            ).where(*where)
        if kind == "booking_confirmed":
            booking = BOOKINGS.c
            return select(
                booking.lead_id, _key("booking", booking.id), booking.created_at.label("at")
            ).where(
                *_of_lead(BOOKINGS, spec),
                booking.status != "cancelled",
                booking.created_at >= since,
                booking.created_at > recent,
            )
        return None

    async def states(self, spec: Spec) -> Select[Any] | None:
        """``(lead_id, key, at)`` for every current lead of the project that matches a state
        trigger and the conditions now. None when the trigger cannot match anyone (its segment is
        gone)."""
        kind, config = spec.trigger_type, spec.config
        statement: Select[Any]
        if kind == "no_response":
            cutoff = datetime.now(UTC) - timedelta(hours=int(config["hours"]))
            quiet = uncontacted_query(spec.org, spec.project, cutoff).subquery()
            statement = select(
                quiet.c.lead_id, literal("no_response", String).label("key"), quiet.c.at
            )
            lead_id: Any = quiet.c.lead_id
        elif kind == "call_attempts":
            count = int(config["count"])
            logged = logged_calls_query(spec.org, spec.project).subquery()
            ai = (
                select(VOICE_CALLS.c.lead_id, func.count().label("calls"))
                .where(
                    VOICE_CALLS.c.organization_id == spec.org,
                    VOICE_CALLS.c.project_id == spec.project,
                    VOICE_CALLS.c.outcome.in_(MISSED_CALL_OUTCOMES),
                )
                .group_by(VOICE_CALLS.c.lead_id)
                .subquery()
            )
            reached = exists().where(
                VOICE_CALLS.c.organization_id == spec.org,
                VOICE_CALLS.c.lead_id == LEADS.c.id,
                VOICE_CALLS.c.outcome == "connected",
            )
            attempts = func.coalesce(logged.c.calls, 0) + func.coalesce(ai.c.calls, 0)
            statement = (
                select(
                    LEADS.c.id.label("lead_id"),
                    literal(f"calls:{count}", String).label("key"),
                    LEADS.c.created_at.label("at"),
                )
                .select_from(
                    LEADS.outerjoin(logged, logged.c.lead_id == LEADS.c.id).outerjoin(
                        ai, ai.c.lead_id == LEADS.c.id
                    )
                )
                .where(
                    LEADS.c.organization_id == spec.org,
                    LEADS.c.project_id == spec.project,
                    LEADS.c.status == "Not Contacted",
                    ~reached,
                    attempts >= count,
                    *_usable(),
                )
            )
            lead_id = LEADS.c.id
        elif kind in ("score_reached", "joined_segment"):
            if kind == "score_reached":
                score = int(config["min_score"])
                rules: dict[str, Any] | None = {"score_min": score}
                key = f"score:{score}"
            else:
                segment = uuid.UUID(str(config["segment_id"]))
                rules = await segment_rules(self.session, spec.org, spec.project, segment)
                key = f"segment:{segment}"
                if rules is None:
                    return None
            matching = await matching_lead_ids(self.session, spec.org, spec.project, rules)
            statement = select(
                LEADS.c.id.label("lead_id"),
                literal(key, String).label("key"),
                LEADS.c.created_at.label("at"),
            ).where(
                LEADS.c.organization_id == spec.org,
                LEADS.c.project_id == spec.project,
                LEADS.c.id.in_(matching),
            )
            lead_id = LEADS.c.id
        else:
            return None
        if spec.conditions:
            # A state trigger and its conditions are one state: a lead fires the first time it
            # matches both, so a lead that does not match the conditions yet is not used up.
            also = await matching_lead_ids(self.session, spec.org, spec.project, spec.conditions)
            statement = statement.where(lead_id.in_(also))
        return statement

    @staticmethod
    def pending(source: Select[Any], automation_id: uuid.UUID | None) -> Select[Any]:
        """``source`` without the leads this automation already handled for that key."""
        s = source.subquery()
        statement = select(s.c.lead_id, s.c.key, s.c.at)
        if automation_id is not None:
            statement = statement.where(
                ~exists().where(
                    AutomationRun.automation_id == automation_id,
                    AutomationRun.lead_id == s.c.lead_id,
                    AutomationRun.trigger_key == s.c.key,
                )
            )
        return statement

    async def batch(self, pending: Select[Any], limit: int) -> list[tuple[uuid.UUID, str]]:
        """The next ``limit`` leads to handle, oldest event first, one event per lead (a lead's
        next event waits for the next batch)."""
        p = pending.subquery()
        first = (
            select(p.c.lead_id, p.c.key, p.c.at)
            .ext(distinct_on(p.c.lead_id))
            .order_by(p.c.lead_id, p.c.at, p.c.key)
            .subquery()
        )
        rows = await self.session.execute(
            select(first.c.lead_id, first.c.key)
            .order_by(first.c.at.nulls_first(), first.c.lead_id)
            .limit(limit)
        )
        return [(r.lead_id, r.key) for r in rows]

    async def count(self, source: Select[Any], *, matching: Select[Any] | None = None) -> int:
        """How many rows (leads, or events) ``source`` holds; only those of leads in ``matching``
        when given."""
        s = source.subquery()
        statement = select(func.count()).select_from(s)
        if matching is not None:
            statement = statement.where(s.c.lead_id.in_(matching))
        return int(await self.session.scalar(statement) or 0)

    # --- leads as the viewer may see them ----------------------------------------------------

    @staticmethod
    def _visible(viewer_id: uuid.UUID, see_all: bool, see_own: bool) -> ColumnElement[bool]:
        if see_all:
            return true()
        if see_own:
            return or_(LEADS.c.owner_id == viewer_id, LEADS.c.created_by == viewer_id)
        return false()

    async def lead_labels(
        self,
        org: uuid.UUID,
        lead_ids: Sequence[uuid.UUID],
        *,
        viewer_id: uuid.UUID,
        see_all: bool,
        see_own: bool,
    ) -> dict[uuid.UUID, tuple[str, str | None]]:
        """Lead number and name (None when the viewer may not open the lead) of each lead."""
        if not lead_ids:
            return {}
        rows = await self.session.execute(
            select(
                LEADS.c.id,
                LEADS.c.lead_number,
                LEADS.c.first_name,
                LEADS.c.last_name,
                self._visible(viewer_id, see_all, see_own).label("visible"),
            ).where(LEADS.c.organization_id == org, LEADS.c.id.in_(set(lead_ids)))
        )
        return {
            r.id: (
                lead_number(r.lead_number),
                (f"{r.first_name} {r.last_name}".strip() or None) if r.visible else None,
            )
            for r in rows
        }

    async def runs(
        self,
        org: uuid.UUID,
        automation_id: uuid.UUID,
        *,
        statuses: Sequence[str],
        limit: int,
        offset: int,
        viewer_id: uuid.UUID,
        see_all: bool,
        see_own: bool,
    ) -> tuple[list[Any], int]:
        """The automation's runs, newest first, without the baseline ones."""
        r = AutomationRun
        where: list[Any] = [
            r.organization_id == org,
            r.automation_id == automation_id,
            r.status != "baseline",
        ]
        if statuses:
            where.append(r.status.in_(statuses))
        total = await self.session.scalar(select(func.count()).select_from(r).where(*where))
        visible = self._visible(viewer_id, see_all, see_own)
        statement = (
            select(
                r.id,
                r.lead_id,
                LEADS.c.lead_number,
                case((visible, LEADS.c.first_name), else_=None).label("first_name"),
                case((visible, LEADS.c.last_name), else_=None).label("last_name"),
                r.trigger_key,
                r.status,
                r.outcome,
                r.error,
                r.ran_at,
            )
            .join(
                LEADS, and_(LEADS.c.id == r.lead_id, LEADS.c.organization_id == r.organization_id)
            )
            .where(*where)
            .order_by(r.ran_at.desc(), r.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list((await self.session.execute(statement)).all()), int(total or 0)

    async def latest_call_answers(
        self, org: uuid.UUID, lead_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """Per lead, the answers (``qualification``) of its latest AI call that has any."""
        if not lead_ids:
            return {}
        call = VOICE_CALLS.c
        rows = await self.session.execute(
            select(call.lead_id, call.qualification)
            .where(
                call.organization_id == org,
                call.lead_id.in_(set(lead_ids)),
                call.qualification.is_not(None),
                call.qualification != cast(literal("{}"), JSONB),
            )
            .order_by(call.lead_id, call.webhook_processed_at.desc().nulls_last())
            .ext(distinct_on(call.lead_id))
        )
        return {r.lead_id: dict(r.qualification or {}) for r in rows}
