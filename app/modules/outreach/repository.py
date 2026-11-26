"""Data access only: no business rules, no commits.

Every method takes the organization (and the project where it applies) and filters on it; row level
security is the second wall. Tables owned by other modules (leads, campaigns and their members,
projects, users) are read through thin ``table()`` constructs, never their models.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Integer,
    Select,
    String,
    Uuid,
    and_,
    case,
    cast,
    column,
    delete,
    exists,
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
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.modules.outreach.models import (
    CampaignAsset,
    LeadConsent,
    MessageTemplate,
    OutreachClick,
    OutreachMessage,
    OutreachSettings,
    ScheduledSend,
)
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
    column("rating", String),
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
    column("channels", ARRAY(String)),
    column("skip_booked", Boolean),
    column("skip_contacted_days", Integer),
)
BOOKINGS = table(
    "bookings",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
)
SITE_VISITS = table(
    "site_visits",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("host_id", Uuid),
    column("scheduled_at", DateTime(timezone=True)),
    column("status", String),
)
VOICE_CALLS = table(
    "voice_calls",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("outcome", String),
    column("disposition", String),
)
AUTOMATIONS = table(
    "automations", column("id", Uuid), column("organization_id", Uuid), column("name", String)
)
MEMBERS = table(
    "lead_campaign_members",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("campaign_id", Uuid),
    column("lead_id", Uuid),
)
PROJECTS = table(
    "projects",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("name", String),
    column("city", String),
    column("address", String),
    column("timezone", String),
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


def _family(lead: Any) -> Any:
    """The lead and the leads merged into it (two levels): one person's consent rows."""
    child = LEADS.alias("merged_child")
    grandchild = LEADS.alias("merged_grandchild")
    children = select(child.c.id).where(child.c.merged_into_id == lead)
    grandchildren = select(grandchild.c.id).where(grandchild.c.merged_into_id.in_(children))
    return or_(
        LeadConsent.lead_id == lead,
        LeadConsent.lead_id.in_(children),
        LeadConsent.lead_id.in_(grandchildren),
    )


def consent_of(lead: Any, channel: str) -> Any:
    """The consent that holds for a lead on a channel: the latest statement of the person, on
    this lead or on a lead merged into it (a merge never loses an opt-out, and a later opt-in on
    the kept lead still counts)."""
    return (
        select(LeadConsent.status)
        .where(LeadConsent.channel == channel, _family(lead))
        .order_by(LeadConsent.changed_at.desc())
        .limit(1)
        .scalar_subquery()
    )


@dataclass(frozen=True)
class CampaignRules:
    """What a campaign adds to the consent rule (``None`` for an automation's messages)."""

    campaign_id: uuid.UUID
    skip_booked: bool
    skip_contacted_days: int | None


def _customer() -> ColumnElement[bool]:
    return or_(
        LEADS.c.rating == "Booked",
        exists().where(
            BOOKINGS.c.organization_id == LEADS.c.organization_id,
            BOOKINGS.c.lead_id == LEADS.c.id,
            BOOKINGS.c.status != "cancelled",
        ),
    )


def _recently_contacted(campaign_id: uuid.UUID, days: int) -> ColumnElement[bool]:
    """Another campaign or an automation reached the lead within ``days`` days."""
    other = aliased(OutreachMessage)
    return exists().where(
        other.organization_id == LEADS.c.organization_id,
        other.lead_id == LEADS.c.id,
        other.status.in_(("sent", "delivered")),
        other.sent_at > func.now() - timedelta(days=days),
        other.campaign_id.is_distinct_from(campaign_id),
    )


def _reason(channel: str, consent: Any, rules: CampaignRules | None = None) -> Any:
    """SQL twin of ``rendering.skip_reason``: why a lead cannot get a message on ``channel``. A
    campaign also skips customers (booked) and leads contacted recently, when it says so."""
    whens: list[tuple[Any, str]] = [
        (~_usable(), "lead_unavailable"),
        (consent == "opted_out", "opted_out"),
    ]
    if rules is not None and rules.skip_booked:
        whens.append((_customer(), "customer"))
    if channel in NEEDS_OPT_IN:
        whens.append((consent.is_distinct_from("opted_in"), "no_consent"))
    if channel == "email":
        whens.append((LEADS.c.email.is_(None), "no_email"))
    else:
        whens.append((LEADS.c.phone_e164.is_(None), "no_phone"))
    if rules is not None and rules.skip_contacted_days:
        whens.append(
            (
                _recently_contacted(rules.campaign_id, rules.skip_contacted_days),
                "recently_contacted",
            )
        )
    return case(*whens, else_=null())


def _reached_through_merge(campaign_id: uuid.UUID, channel: str, lead: Any) -> Any:
    """The campaign already reached, on this channel, a lead that was merged into this one."""
    earlier = aliased(OutreachMessage)
    merged = LEADS.alias("merged_away")
    return exists().where(
        earlier.campaign_id == campaign_id,
        earlier.channel == channel,
        earlier.status != "skipped",
        earlier.lead_id == merged.c.id,
        merged.c.merged_into_id == lead,
    )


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
            select(
                CAMPAIGNS.c.id,
                CAMPAIGNS.c.name,
                CAMPAIGNS.c.kind,
                CAMPAIGNS.c.status,
                CAMPAIGNS.c.channels,
                CAMPAIGNS.c.skip_booked,
                CAMPAIGNS.c.skip_contacted_days,
            ).where(
                CAMPAIGNS.c.id == campaign_id,
                CAMPAIGNS.c.organization_id == org,
                CAMPAIGNS.c.project_id == project,
            )
        )
        return result.first()

    async def project_facts(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Any]:
        """Name, city, address and timezone of each project."""
        if not ids:
            return {}
        rows = await self.session.execute(
            select(
                PROJECTS.c.id,
                PROJECTS.c.name,
                PROJECTS.c.city,
                PROJECTS.c.address,
                PROJECTS.c.timezone,
            ).where(PROJECTS.c.id.in_(set(ids)))
        )
        return {r.id: r for r in rows}

    async def visits(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Any]:
        """The site visits messages are about: when, its status and the host's name."""
        if not ids:
            return {}
        rows = await self.session.execute(
            select(
                SITE_VISITS.c.id,
                SITE_VISITS.c.scheduled_at,
                SITE_VISITS.c.status,
                USERS.c.name.label("host_name"),
            )
            .outerjoin(USERS, USERS.c.id == SITE_VISITS.c.host_id)
            .where(SITE_VISITS.c.id.in_(set(ids)))
        )
        return {r.id: r for r in rows}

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
        """The consent that holds per channel: the latest row of the lead or of a lead merged
        into it (``consent_of``)."""
        rows = await self.session.scalars(
            select(LeadConsent)
            .where(LeadConsent.organization_id == org, _family(literal(lead_id, Uuid)))
            .order_by(LeadConsent.changed_at.desc())
        )
        latest: dict[str, LeadConsent] = {}
        for row in rows:
            latest.setdefault(row.channel, row)
        return list(latest.values())

    async def save_consents(
        self,
        *,
        org: uuid.UUID,
        project: uuid.UUID,
        lead_ids: Sequence[uuid.UUID] | Select[Any],
        channel: str,
        status: str,
        source: str,
        note: str,
        changed_by: uuid.UUID | None,
        keep_opt_outs: bool,
    ) -> list[uuid.UUID]:
        """Record one consent for many leads in one statement: only current leads of the project,
        a lead already holding the same status, source and note is left alone, and (with
        ``keep_opt_outs``) an opt-out is never turned into an opt-in. Returns the leads changed."""
        ids: Any = lead_ids if isinstance(lead_ids, Select) else set(lead_ids)
        if not isinstance(lead_ids, Select) and not lead_ids:
            return []
        chosen = select(
            literal(org, Uuid),
            literal(project, Uuid),
            LEADS.c.id,
            literal(channel, String),
            literal(status, String),
            literal(source, String),
            literal(note, String),
            literal(changed_by, Uuid),
        ).where(
            LEADS.c.organization_id == org,
            LEADS.c.project_id == project,
            LEADS.c.id.in_(ids),
            _usable(),
        )
        insert = pg_insert(LeadConsent).from_select(
            [
                "organization_id",
                "project_id",
                "lead_id",
                "channel",
                "status",
                "source",
                "note",
                "changed_by",
            ],
            chosen,
        )
        differs = or_(
            LeadConsent.status != insert.excluded.status,
            LeadConsent.source != insert.excluded.source,
            LeadConsent.note != insert.excluded.note,
        )
        where: Any = differs
        if keep_opt_outs:
            where = and_(
                differs,
                or_(LeadConsent.status != "opted_out", insert.excluded.status == "opted_out"),
            )
        statement = insert.on_conflict_do_update(
            index_elements=["lead_id", "channel"],
            set_={
                "status": insert.excluded.status,
                "source": insert.excluded.source,
                "note": insert.excluded.note,
                "changed_by": insert.excluded.changed_by,
                "changed_at": func.now(),
            },
            where=where,
        ).returning(LeadConsent.lead_id)
        return [r.lead_id for r in await self.session.execute(statement)]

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

    async def usable_count(
        self, org: uuid.UUID, project: uuid.UUID, lead_ids: Sequence[uuid.UUID] | Select[Any]
    ) -> int:
        ids: Any = lead_ids if isinstance(lead_ids, Select) else set(lead_ids)
        return int(
            await self.session.scalar(
                select(func.count()).where(
                    LEADS.c.organization_id == org,
                    LEADS.c.project_id == project,
                    LEADS.c.id.in_(ids),
                    _usable(),
                )
            )
            or 0
        )

    async def consent_map(self, lead_ids: Sequence[uuid.UUID]) -> dict[tuple[uuid.UUID, str], str]:
        """The consent that holds per lead and channel (``consent_of``)."""
        if not lead_ids:
            return {}
        result: dict[tuple[uuid.UUID, str], str] = {}
        for channel in ("whatsapp", "sms", "email", "call"):
            rows = await self.session.execute(
                select(LEADS.c.id, consent_of(LEADS.c.id, channel).label("status")).where(
                    LEADS.c.id.in_(set(lead_ids))
                )
            )
            for r in rows:
                if r.status is not None:
                    result[(r.id, channel)] = r.status
        return result

    # --- sending settings ----------------------------------------------------------------------

    async def settings(
        self, org: uuid.UUID, project: uuid.UUID, *, lock: bool = False
    ) -> OutreachSettings | None:
        statement = select(OutreachSettings).where(
            OutreachSettings.organization_id == org, OutreachSettings.project_id == project
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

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
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        rules: CampaignRules,
        channel: str,
        people: Any = None,
    ) -> Select[Any]:
        """The campaign's fixed members (or ``people``, a query of lead ids: the live audience
        before it starts) with why each cannot get a message on ``channel``, and whether the
        campaign already reached them through a lead merged into them."""
        reason = _reason(channel, consent_of(LEADS.c.id, channel), rules)
        merged = _reached_through_merge(rules.campaign_id, channel, LEADS.c.id)
        if people is None:
            return (
                select(LEADS.c.id.label("lead_id"), reason.label("reason"), merged.label("merged"))
                .select_from(MEMBERS)
                .join(
                    LEADS,
                    and_(
                        LEADS.c.id == MEMBERS.c.lead_id,
                        LEADS.c.organization_id == MEMBERS.c.organization_id,
                    ),
                )
                .where(
                    MEMBERS.c.campaign_id == rules.campaign_id,
                    MEMBERS.c.organization_id == org,
                    MEMBERS.c.project_id == project,
                )
            )
        return select(
            LEADS.c.id.label("lead_id"), reason.label("reason"), merged.label("merged")
        ).where(
            LEADS.c.organization_id == org,
            LEADS.c.project_id == project,
            LEADS.c.id.in_(people),
        )

    async def dry_run(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        rules: CampaignRules,
        channel: str,
        people: Any = None,
    ) -> list[Any]:
        """(already, reason, people): ``already`` when this campaign already reached the member on
        this channel (anything but a skip), itself or through a lead merged into it."""
        campaign_id = rules.campaign_id
        audience = self._audience(org, project, rules, channel, people).subquery()
        existing = aliased(OutreachMessage)
        # Worked out in a subquery and grouped there by column: the expressions hold bound values,
        # which Postgres cannot match between the select list and GROUP BY.
        each = (
            select(
                or_(
                    and_(existing.status.is_not(None), existing.status != "skipped"),
                    audience.c.merged,
                ).label("already"),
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

    async def count_ids(self, ids: Any) -> int:
        sub = ids.subquery()
        return int(await self.session.scalar(select(func.count()).select_from(sub)) or 0)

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
        rules: CampaignRules,
        channel: str,
        template_id: uuid.UUID | None,
        queued_by: uuid.UUID | None,
    ) -> list[Any]:
        """One row per member: queued, or skipped with the reason. A member the campaign already
        reached on this channel (itself, or a lead merged into it) is left alone; a member skipped
        before is looked at again (they may have agreed since). Returns (status, skip_reason) of
        the rows written."""
        campaign_id = rules.campaign_id
        audience = self._audience(org, project, rules, channel).subquery()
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
        ).where(audience.c.merged.is_(False))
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

    async def call_results(self, org: uuid.UUID, campaign_id: uuid.UUID) -> list[Any]:
        """The campaign's placed AI calls by outcome and disposition (null: no result yet)."""
        statement = (
            select(VOICE_CALLS.c.outcome, VOICE_CALLS.c.disposition, func.count().label("n"))
            .select_from(OutreachMessage)
            .join(
                VOICE_CALLS,
                and_(
                    cast(VOICE_CALLS.c.id, String) == OutreachMessage.provider_message_id,
                    VOICE_CALLS.c.organization_id == OutreachMessage.organization_id,
                ),
            )
            .where(
                OutreachMessage.organization_id == org,
                OutreachMessage.campaign_id == campaign_id,
                OutreachMessage.channel == "call",
                OutreachMessage.status == "sent",
            )
            .group_by(VOICE_CALLS.c.outcome, VOICE_CALLS.c.disposition)
        )
        return list((await self.session.execute(statement)).all())

    async def lead_messages(self, org: uuid.UUID, lead_id: uuid.UUID, limit: int) -> list[Any]:
        """What campaigns and automations sent (or tried to send) one lead, newest first. Never
        the text or the address."""
        o = OutreachMessage
        statement = (
            select(
                o.id,
                o.channel,
                o.status,
                o.skip_reason,
                o.error,
                o.campaign_id,
                cast(CAMPAIGNS.c.name, String).label("campaign_name"),
                o.automation_id,
                cast(AUTOMATIONS.c.name, String).label("automation_name"),
                cast(MessageTemplate.name, String).label("template_name"),
                o.queued_at,
                o.sent_at,
                o.delivered_at,
            )
            .outerjoin(CAMPAIGNS, CAMPAIGNS.c.id == o.campaign_id)
            .outerjoin(AUTOMATIONS, AUTOMATIONS.c.id == o.automation_id)
            .outerjoin(MessageTemplate, MessageTemplate.id == o.template_id)
            .where(o.organization_id == org, o.lead_id == lead_id)
            .order_by(o.queued_at.desc(), o.id.desc())
            .limit(limit)
        )
        return list((await self.session.execute(statement)).all())

    # --- planned sends -------------------------------------------------------------------------

    async def scheduled_sends(self, org: uuid.UUID, campaign_id: uuid.UUID) -> list[Any]:
        statement = (
            select(ScheduledSend, cast(MessageTemplate.name, String).label("template_name"))
            .outerjoin(MessageTemplate, MessageTemplate.id == ScheduledSend.template_id)
            .where(ScheduledSend.organization_id == org, ScheduledSend.campaign_id == campaign_id)
            .order_by(ScheduledSend.send_at, ScheduledSend.id)
            .limit(100)
        )
        return list((await self.session.execute(statement)).all())

    async def scheduled_send(
        self, org: uuid.UUID, campaign_id: uuid.UUID, send_id: uuid.UUID, *, lock: bool = False
    ) -> ScheduledSend | None:
        statement = select(ScheduledSend).where(
            ScheduledSend.id == send_id,
            ScheduledSend.organization_id == org,
            ScheduledSend.campaign_id == campaign_id,
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def count_planned(self, campaign_id: uuid.UUID) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(ScheduledSend)
                .where(ScheduledSend.campaign_id == campaign_id, ScheduledSend.status == "planned")
            )
            or 0
        )

    async def due_sends(self, limit: int) -> list[Any]:
        """Planned sends whose time has come on a campaign that is running or over (a send on a
        campaign that has not started waits for it), oldest first, locked (``SKIP LOCKED``)."""
        statement = (
            select(ScheduledSend, CAMPAIGNS.c.status.label("campaign_status"))
            .join(CAMPAIGNS, CAMPAIGNS.c.id == ScheduledSend.campaign_id)
            .where(
                ScheduledSend.status == "planned",
                ScheduledSend.send_at <= func.now(),
                CAMPAIGNS.c.status.in_(("running", "completed", "cancelled")),
            )
            .order_by(ScheduledSend.send_at, ScheduledSend.id)
            .limit(limit)
            .with_for_update(of=ScheduledSend, skip_locked=True)
        )
        return list((await self.session.execute(statement)).all())

    async def copy_planned(self, source: uuid.UUID, target: uuid.UUID, days: int) -> int:
        """A recurring campaign's next occurrence gets the planned sends of the one before, moved
        by ``days`` days."""
        s = ScheduledSend
        chosen = select(
            s.organization_id,
            s.project_id,
            literal(target, Uuid),
            s.channel,
            s.template_id,
            s.send_at + timedelta(days=days),
            s.created_by,
        ).where(s.campaign_id == source, s.status.in_(("planned", "done")))
        result = await self.session.execute(
            pg_insert(s)
            .from_select(
                [
                    "organization_id",
                    "project_id",
                    "campaign_id",
                    "channel",
                    "template_id",
                    "send_at",
                    "created_by",
                ],
                chosen,
                include_defaults=False,
            )
            .returning(s.id)
        )
        return len(result.all())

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
        reason = _reason(channel, consent_of(LEADS.c.id, channel))
        return select(LEADS.c.id.label("lead_id"), reason.label("reason")).where(
            LEADS.c.organization_id == org,
            LEADS.c.project_id == project,
            LEADS.c.id.in_(set(lead_ids)),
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
        site_visits: Mapping[uuid.UUID, uuid.UUID] | None = None,
    ) -> dict[uuid.UUID, str | None]:
        """One row per lead, with the automation: queued, or skipped with the reason (checked
        again by the dispatcher before it goes out), and the site visit it is about, if any.
        Returns lead -> skip reason (None: queued)."""
        audience = self._leads_with_reason(org, project, channel, lead_ids).subquery()
        visit: Any = literal(None, Uuid)
        if site_visits:
            visit = case(
                *[
                    (audience.c.lead_id == lead, literal(v, Uuid))
                    for lead, v in site_visits.items()
                ],
                else_=null(),
            )
        chosen = select(
            literal(org, Uuid),
            literal(project, Uuid),
            literal(automation_id, Uuid),
            audience.c.lead_id,
            literal(channel, String),
            literal(template_id, Uuid),
            case((audience.c.reason.is_(None), "queued"), else_="skipped"),
            audience.c.reason,
            visit,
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
                    "site_visit_id",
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

    # --- the content library and link clicks (0033) ----------------------------------------------

    async def assets(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        *,
        archived: bool | None,
        limit: int,
        offset: int,
    ) -> tuple[list[CampaignAsset], int]:
        where = [CampaignAsset.organization_id == org, CampaignAsset.project_id == project]
        if archived is not None:
            where.append(CampaignAsset.archived.is_(archived))
        total = await self.session.scalar(select(func.count()).where(*where))
        rows = await self.session.scalars(
            select(CampaignAsset)
            .where(*where)
            .order_by(CampaignAsset.name, CampaignAsset.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows), int(total or 0)

    async def asset(
        self, org: uuid.UUID, project: uuid.UUID, asset_id: uuid.UUID, *, lock: bool = False
    ) -> CampaignAsset | None:
        statement = select(CampaignAsset).where(
            CampaignAsset.id == asset_id,
            CampaignAsset.organization_id == org,
            CampaignAsset.project_id == project,
        )
        if lock:
            statement = statement.with_for_update()
        found: CampaignAsset | None = await self.session.scalar(statement)
        return found

    async def assets_by_id(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, CampaignAsset]:
        """For the dispatcher (every organization the role sees): by id."""
        if not ids:
            return {}
        rows = await self.session.scalars(
            select(CampaignAsset).where(CampaignAsset.id.in_(set(ids)))
        )
        return {r.id: r for r in rows}

    async def pending_assets(self, limit: int) -> list[CampaignAsset]:
        rows = await self.session.scalars(
            select(CampaignAsset)
            .where(CampaignAsset.scan_status == "pending")
            .order_by(CampaignAsset.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(rows)

    async def message_link(self, org: uuid.UUID, message_id: uuid.UUID) -> Any:
        row = await self.session.execute(
            select(
                OutreachMessage.project_id,
                OutreachMessage.lead_id,
                OutreachMessage.campaign_id,
                OutreachMessage.automation_id,
            ).where(OutreachMessage.organization_id == org, OutreachMessage.id == message_id)
        )
        return row.first()

    async def record_click(self, values: dict[str, Any]) -> None:
        await self.session.execute(
            pg_insert(OutreachClick)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["message_id", "asset_id"])
        )

    async def campaign_clicks(self, org: uuid.UUID, campaign_id: uuid.UUID) -> list[Any]:
        statement = (
            select(
                OutreachClick.asset_id,
                cast(CampaignAsset.name, String).label("name"),
                func.count(func.distinct(OutreachClick.lead_id)).label("people"),
            )
            .join(CampaignAsset, CampaignAsset.id == OutreachClick.asset_id)
            .where(OutreachClick.organization_id == org, OutreachClick.campaign_id == campaign_id)
            .group_by(OutreachClick.asset_id, CampaignAsset.name)
            .order_by(func.count(func.distinct(OutreachClick.lead_id)).desc())
        )
        return list((await self.session.execute(statement)).all())

    async def message_clicks(self, message_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
        if not message_ids:
            return {}
        rows = await self.session.execute(
            select(OutreachClick.message_id, func.count().label("n"))
            .where(OutreachClick.message_id.in_(set(message_ids)))
            .group_by(OutreachClick.message_id)
        )
        return {r.message_id: int(r.n) for r in rows}
