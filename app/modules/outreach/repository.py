"""Data access only: no business rules, no commits.

Every method takes the organization (and the project where it applies) and filters on it; row level
security is the second wall. Tables owned by other modules (leads, campaigns and their members,
projects, users) are read through thin ``table()`` constructs, never their models.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Select,
    String,
    Uuid,
    and_,
    case,
    column,
    delete,
    false,
    func,
    literal,
    null,
    or_,
    select,
    table,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.modules.outreach.models import LeadConsent, MessageTemplate, OutreachMessage
from app.modules.outreach.rendering import NEEDS_OPT_IN

LEADS = table(
    "leads",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_number", BigInteger),
    column("first_name", String),
    column("last_name", String),
    column("email", String),
    column("phone_e164", String),
    column("owner_id", Uuid),
    column("created_by", Uuid),
    column("archived_at", DateTime(timezone=True)),
    column("merged_into_id", Uuid),
    column("anonymized_at", DateTime(timezone=True)),
)
CAMPAIGNS = table(
    "lead_campaigns",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("name", String),
    column("kind", String),
    column("status", String),
)
MEMBERS = table(
    "lead_campaign_members",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("campaign_id", Uuid),
    column("lead_id", Uuid),
)
PROJECTS = table(
    "projects", column("id", Uuid), column("organization_id", Uuid), column("name", String)
)
USERS = table("users", column("id", Uuid), column("organization_id", Uuid), column("name", String))


def lead_number(number: int) -> str:
    return f"LD-{number:06d}"


def _usable() -> ColumnElement[bool]:
    return and_(
        LEADS.c.archived_at.is_(None),
        LEADS.c.merged_into_id.is_(None),
        LEADS.c.anonymized_at.is_(None),
    )


def _reason(channel: str, consent: Any) -> Any:
    """SQL twin of ``rendering.skip_reason``: why a lead cannot get a message on ``channel``."""
    whens: list[tuple[Any, str]] = [
        (~_usable(), "lead_unavailable"),
        (consent == "opted_out", "opted_out"),
    ]
    if channel in NEEDS_OPT_IN:
        whens.append((consent.is_distinct_from("opted_in"), "no_consent"))
    if channel == "email":
        whens.append((LEADS.c.email.is_(None), "no_email"))
    else:
        whens.append((LEADS.c.phone_e164.is_(None), "no_phone"))
    return case(*whens, else_=null())


@dataclass(frozen=True)
class LeadFacts:
    id: uuid.UUID
    project_id: uuid.UUID
    number: str
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    owner_id: uuid.UUID | None
    usable: bool


class OutreachRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- other modules' rows (thin reads) ------------------------------------------------------

    async def project_name(self, org: uuid.UUID, project: uuid.UUID) -> str | None:
        return await self.session.scalar(
            select(PROJECTS.c.name).where(
                PROJECTS.c.id == project, PROJECTS.c.organization_id == org
            )
        )

    async def project_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(PROJECTS.c.id, PROJECTS.c.name).where(PROJECTS.c.id.in_(set(ids)))
        )
        return {r.id: r.name for r in rows}

    async def user_names(
        self, org: uuid.UUID | None, ids: Sequence[uuid.UUID | None]
    ) -> dict[uuid.UUID, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        statement = select(USERS.c.id, USERS.c.name).where(USERS.c.id.in_(wanted))
        if org is not None:
            statement = statement.where(USERS.c.organization_id == org)
        return {r.id: r.name for r in await self.session.execute(statement)}

    async def campaign(self, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID) -> Any:
        result = await self.session.execute(
            select(CAMPAIGNS.c.id, CAMPAIGNS.c.name, CAMPAIGNS.c.kind, CAMPAIGNS.c.status).where(
                CAMPAIGNS.c.id == campaign_id,
                CAMPAIGNS.c.organization_id == org,
                CAMPAIGNS.c.project_id == project,
            )
        )
        return result.first()

    async def lead_link(self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID) -> Any:
        """The lead an unsubscribe link names: whether it exists here and where it was merged."""
        result = await self.session.execute(
            select(LEADS.c.id, LEADS.c.merged_into_id).where(
                LEADS.c.id == lead_id,
                LEADS.c.organization_id == org,
                LEADS.c.project_id == project,
            )
        )
        return result.first()

    async def leads(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, LeadFacts]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(
                LEADS.c.id,
                LEADS.c.project_id,
                LEADS.c.lead_number,
                LEADS.c.first_name,
                LEADS.c.last_name,
                LEADS.c.email,
                LEADS.c.phone_e164,
                LEADS.c.owner_id,
                _usable().label("usable"),
            ).where(LEADS.c.id.in_(set(ids)))
        )
        return {
            r.id: LeadFacts(
                id=r.id,
                project_id=r.project_id,
                number=lead_number(r.lead_number),
                first_name=r.first_name or "",
                last_name=r.last_name or "",
                email=r.email,
                phone=r.phone_e164,
                owner_id=r.owner_id,
                usable=bool(r.usable),
            )
            for r in rows
        }

    # --- consents ------------------------------------------------------------------------------

    async def consents(self, org: uuid.UUID, lead_id: uuid.UUID) -> list[LeadConsent]:
        rows = await self.session.scalars(
            select(LeadConsent).where(
                LeadConsent.organization_id == org, LeadConsent.lead_id == lead_id
            )
        )
        return list(rows)

    async def consent(
        self, org: uuid.UUID, lead_id: uuid.UUID, channel: str, *, lock: bool = False
    ) -> LeadConsent | None:
        statement = select(LeadConsent).where(
            LeadConsent.organization_id == org,
            LeadConsent.lead_id == lead_id,
            LeadConsent.channel == channel,
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def save_consent(
        self,
        *,
        org: uuid.UUID,
        project: uuid.UUID,
        lead_id: uuid.UUID,
        channel: str,
        status: str,
        source: str,
        note: str,
        changed_by: uuid.UUID | None,
    ) -> None:
        values = {
            "status": status,
            "source": source,
            "note": note,
            "changed_by": changed_by,
            "changed_at": func.now(),
        }
        await self.session.execute(
            pg_insert(LeadConsent)
            .values(
                organization_id=org, project_id=project, lead_id=lead_id, channel=channel, **values
            )
            .on_conflict_do_update(index_elements=["lead_id", "channel"], set_=values)
        )

    async def clear_consent(self, org: uuid.UUID, lead_id: uuid.UUID, channel: str) -> None:
        await self.session.execute(
            delete(LeadConsent).where(
                LeadConsent.organization_id == org,
                LeadConsent.lead_id == lead_id,
                LeadConsent.channel == channel,
            )
        )

    async def consent_map(self, lead_ids: Sequence[uuid.UUID]) -> dict[tuple[uuid.UUID, str], str]:
        if not lead_ids:
            return {}
        rows = await self.session.execute(
            select(LeadConsent.lead_id, LeadConsent.channel, LeadConsent.status).where(
                LeadConsent.lead_id.in_(set(lead_ids))
            )
        )
        return {(r.lead_id, r.channel): r.status for r in rows}

    # --- templates -----------------------------------------------------------------------------

    async def templates(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        *,
        channel: str | None,
        archived: bool,
        q: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[MessageTemplate], int]:
        where = [
            MessageTemplate.organization_id == org,
            MessageTemplate.project_id == project,
            MessageTemplate.archived.is_(archived),
        ]
        if channel:
            where.append(MessageTemplate.channel == channel)
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append(MessageTemplate.name.ilike(f"%{escaped}%"))
        total = await self.session.scalar(
            select(func.count()).select_from(MessageTemplate).where(*where)
        )
        rows = await self.session.scalars(
            select(MessageTemplate)
            .where(*where)
            .order_by(MessageTemplate.name, MessageTemplate.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows), int(total or 0)

    async def template(
        self, org: uuid.UUID, project: uuid.UUID, template_id: uuid.UUID, *, lock: bool = False
    ) -> MessageTemplate | None:
        statement = select(MessageTemplate).where(
            MessageTemplate.id == template_id,
            MessageTemplate.organization_id == org,
            MessageTemplate.project_id == project,
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def templates_by_id(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, MessageTemplate]:
        if not ids:
            return {}
        rows = await self.session.scalars(
            select(MessageTemplate).where(MessageTemplate.id.in_(set(ids)))
        )
        return {t.id: t for t in rows}

    # --- a campaign's audience on one channel --------------------------------------------------

    def _audience(
        self, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID, channel: str
    ) -> Select[Any]:
        """The campaign's fixed members with why each cannot get a message on ``channel``."""
        consent = aliased(LeadConsent)
        reason = _reason(channel, consent.status)
        statement = (
            select(MEMBERS.c.lead_id, reason.label("reason"))
            .select_from(MEMBERS)
            .join(
                LEADS,
                and_(
                    LEADS.c.id == MEMBERS.c.lead_id,
                    LEADS.c.organization_id == MEMBERS.c.organization_id,
                ),
            )
            .outerjoin(
                consent,
                and_(consent.lead_id == MEMBERS.c.lead_id, consent.channel == channel),
            )
            .where(
                MEMBERS.c.campaign_id == campaign_id,
                MEMBERS.c.organization_id == org,
                MEMBERS.c.project_id == project,
            )
        )
        return statement

    async def dry_run(
        self, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID, channel: str
    ) -> list[Any]:
        """(already, reason, people): ``already`` when this campaign already reached the member on
        this channel (anything but a skip)."""
        audience = self._audience(org, project, campaign_id, channel).subquery()
        existing = aliased(OutreachMessage)
        # Worked out in a subquery and grouped there by column: the expressions hold bound values,
        # which Postgres cannot match between the select list and GROUP BY.
        each = (
            select(
                and_(existing.status.is_not(None), existing.status != "skipped").label("already"),
                audience.c.reason,
            )
            .select_from(audience)
            .outerjoin(
                existing,
                and_(
                    existing.campaign_id == campaign_id,
                    existing.lead_id == audience.c.lead_id,
                    existing.channel == channel,
                ),
            )
            .subquery()
        )
        statement = select(each.c.already, each.c.reason, func.count().label("people")).group_by(
            each.c.already, each.c.reason
        )
        return list((await self.session.execute(statement)).all())

    async def member_count(self, org: uuid.UUID, campaign_id: uuid.UUID) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(MEMBERS)
                .where(MEMBERS.c.campaign_id == campaign_id, MEMBERS.c.organization_id == org)
            )
            or 0
        )

    async def queue(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        campaign_id: uuid.UUID,
        channel: str,
        template_id: uuid.UUID | None,
        queued_by: uuid.UUID,
    ) -> list[Any]:
        """One row per member: queued, or skipped with the reason. A member the campaign already
        reached on this channel is left alone; a member skipped before is looked at again (they may
        have agreed since). Returns (status, skip_reason) of the rows written."""
        audience = self._audience(org, project, campaign_id, channel).subquery()
        chosen = select(
            literal(org, Uuid),
            literal(project, Uuid),
            literal(campaign_id, Uuid),
            audience.c.lead_id,
            literal(channel, String),
            literal(template_id, Uuid),
            case((audience.c.reason.is_(None), "queued"), else_="skipped"),
            audience.c.reason,
            literal(queued_by, Uuid),
        )
        insert = pg_insert(OutreachMessage).from_select(
            [
                "organization_id",
                "project_id",
                "campaign_id",
                "lead_id",
                "channel",
                "template_id",
                "status",
                "skip_reason",
                "queued_by",
            ],
            chosen,
            include_defaults=False,  # the id comes from the database, one per row
        )
        statement = insert.on_conflict_do_update(
            index_elements=["campaign_id", "lead_id", "channel"],
            index_where=OutreachMessage.campaign_id.is_not(None),
            set_={
                "status": insert.excluded.status,
                "skip_reason": insert.excluded.skip_reason,
                "template_id": insert.excluded.template_id,
                "queued_by": insert.excluded.queued_by,
                "queued_at": func.now(),
                "next_attempt_at": func.now(),
            },
            # A message an automation stopped (``cancelled``) stays stopped.
            where=and_(
                OutreachMessage.status == "skipped",
                OutreachMessage.skip_reason != "cancelled",
            ),
        ).returning(OutreachMessage.status, OutreachMessage.skip_reason)
        return list((await self.session.execute(statement)).all())

    # --- a campaign's messages -----------------------------------------------------------------

    async def summary(self, org: uuid.UUID, campaign_id: uuid.UUID) -> list[Any]:
        statement = (
            select(OutreachMessage.channel, OutreachMessage.status, func.count().label("n"))
            .where(
                OutreachMessage.organization_id == org,
                OutreachMessage.campaign_id == campaign_id,
            )
            .group_by(OutreachMessage.channel, OutreachMessage.status)
        )
        return list((await self.session.execute(statement)).all())

    async def messages(
        self,
        org: uuid.UUID,
        campaign_id: uuid.UUID,
        *,
        status: str | None,
        channel: str | None,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
        viewer_id: uuid.UUID,
        see_all: bool,
        see_own: bool,
    ) -> list[Any]:
        o = OutreachMessage
        if see_all:
            visible: Any = true()
        elif see_own:
            visible = or_(LEADS.c.owner_id == viewer_id, LEADS.c.created_by == viewer_id)
        else:
            visible = false()
        statement = (
            select(
                o.id,
                o.lead_id,
                LEADS.c.lead_number,
                LEADS.c.first_name,
                LEADS.c.last_name,
                visible.label("visible"),
                o.channel,
                o.status,
                o.skip_reason,
                o.error,
                MessageTemplate.name.label("template_name"),
                o.attempts,
                o.queued_at,
                o.sent_at,
                o.delivered_at,
            )
            .join(
                LEADS, and_(LEADS.c.id == o.lead_id, LEADS.c.organization_id == o.organization_id)
            )
            .outerjoin(MessageTemplate, MessageTemplate.id == o.template_id)
            .where(o.organization_id == org, o.campaign_id == campaign_id)
        )
        if status:
            statement = statement.where(o.status == status)
        if channel:
            statement = statement.where(o.channel == channel)
        if after is not None:
            moment, last = after
            statement = statement.where(
                tuple_(o.queued_at, o.id)
                < tuple_(literal(moment, DateTime(timezone=True)), literal(last, Uuid))
            )
        statement = statement.order_by(o.queued_at.desc(), o.id.desc()).limit(limit)
        return list((await self.session.execute(statement)).all())

    # --- the dispatcher ------------------------------------------------------------------------

    async def due(
        self,
        *,
        calls: bool,
        limit: int,
        campaign_id: uuid.UUID | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> list[OutreachMessage]:
        """Queued messages whose time has come, oldest first, locked; rows another dispatcher holds
        are skipped (``SKIP LOCKED``), so two runs never send the same message."""
        statement = select(OutreachMessage).where(
            OutreachMessage.status == "queued",
            OutreachMessage.next_attempt_at <= func.now(),
            (OutreachMessage.channel == "call") if calls else (OutreachMessage.channel != "call"),
        )
        if campaign_id is not None:
            statement = statement.where(OutreachMessage.campaign_id == campaign_id)
        if organization_id is not None:
            statement = statement.where(OutreachMessage.organization_id == organization_id)
        statement = (
            statement.order_by(OutreachMessage.next_attempt_at, OutreachMessage.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(await self.session.scalars(statement))

    async def count_queued(self, org: uuid.UUID, campaign_id: uuid.UUID, channel: str) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(OutreachMessage)
                .where(
                    OutreachMessage.organization_id == org,
                    OutreachMessage.campaign_id == campaign_id,
                    OutreachMessage.channel == channel,
                    OutreachMessage.status == "queued",
                )
            )
            or 0
        )

    # --- an automation's messages (one lead at a time, per run) ------------------------------

    def _leads_with_reason(
        self, org: uuid.UUID, project: uuid.UUID, channel: str, lead_ids: Sequence[uuid.UUID]
    ) -> Select[Any]:
        """The leads of the project among ``lead_ids`` with why each cannot get a message on
        ``channel`` (null when it can)."""
        consent = aliased(LeadConsent)
        reason = _reason(channel, consent.status)
        return (
            select(LEADS.c.id.label("lead_id"), reason.label("reason"))
            .select_from(LEADS)
            .outerjoin(consent, and_(consent.lead_id == LEADS.c.id, consent.channel == channel))
            .where(
                LEADS.c.organization_id == org,
                LEADS.c.project_id == project,
                LEADS.c.id.in_(set(lead_ids)),
            )
        )

    async def reasons_for_leads(
        self, org: uuid.UUID, project: uuid.UUID, channel: str, lead_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str | None]:
        rows = await self.session.execute(self._leads_with_reason(org, project, channel, lead_ids))
        return {r.lead_id: r.reason for r in rows}

    async def queue_for_leads(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        automation_id: uuid.UUID,
        channel: str,
        template_id: uuid.UUID | None,
        lead_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, str | None]:
        """One row per lead, with the automation: queued, or skipped with the reason (checked
        again by the dispatcher before it goes out). Returns lead -> skip reason (None: queued)."""
        audience = self._leads_with_reason(org, project, channel, lead_ids).subquery()
        chosen = select(
            literal(org, Uuid),
            literal(project, Uuid),
            literal(automation_id, Uuid),
            audience.c.lead_id,
            literal(channel, String),
            literal(template_id, Uuid),
            case((audience.c.reason.is_(None), "queued"), else_="skipped"),
            audience.c.reason,
        )
        statement = (
            pg_insert(OutreachMessage)
            .from_select(
                [
                    "organization_id",
                    "project_id",
                    "automation_id",
                    "lead_id",
                    "channel",
                    "template_id",
                    "status",
                    "skip_reason",
                ],
                chosen,
                include_defaults=False,  # the id comes from the database, one per row
            )
            .returning(OutreachMessage.lead_id, OutreachMessage.skip_reason)
        )
        return {r.lead_id: r.skip_reason for r in await self.session.execute(statement)}

    async def cancel_queued(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        *,
        lead_ids: Sequence[uuid.UUID] | None = None,
        automation_id: uuid.UUID | None = None,
    ) -> list[uuid.UUID]:
        """Take queued messages out of the queue (skipped, ``cancelled``): the leads' messages, or
        the automation's. A message the dispatcher is sending right now is locked; this waits for
        it, and leaves it alone once it went out. Returns the lead of each message stopped."""
        statement = update(OutreachMessage).where(
            OutreachMessage.organization_id == org,
            OutreachMessage.project_id == project,
            OutreachMessage.status == "queued",
        )
        if lead_ids is not None:
            statement = statement.where(OutreachMessage.lead_id.in_(set(lead_ids)))
        if automation_id is not None:
            statement = statement.where(OutreachMessage.automation_id == automation_id)
        result = await self.session.execute(
            statement.values(status="skipped", skip_reason="cancelled", error=None).returning(
                OutreachMessage.lead_id
            )
        )
        return [r.lead_id for r in result]
