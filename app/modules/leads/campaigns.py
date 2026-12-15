"""Campaigns: marketing activities planned and tracked here. Sending lives in the outreach module.

An engagement campaign reaches leads already in the project through lists and segments. Its
audience is worked out live while it is planned and fixed when it starts: the matching leads become
its members, each person once, with where each lead stood at that moment, so its report stays true
after the lists and segments change. An acquisition campaign brings in new leads; it is followed
through the campaign name those leads (and Marketing's spend entries) carry.

Results come from the leads themselves (contacted, qualified, site visits, converted, booked) and
from numbers the team records by hand (sent, delivered, responded, actual spend).
"""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import (
    AuthContext,
    ClientInfo,
    record_audit,
    record_system_audit,
)
from app.modules.leads.audiences import segment_filters
from app.modules.leads.models import LeadCampaign, LeadCampaignAudience
from app.modules.leads.repository import CampaignRepository, LeadFilters, LeadRepository
from app.modules.leads.schemas import (
    Audience,
    AudienceOut,
    AudiencePreview,
    AudienceSource,
    CampaignAction,
    CampaignChoice,
    CampaignCreate,
    CampaignDetail,
    CampaignOut,
    CampaignUpdate,
    Performance,
    Recorded,
    RecordedOut,
    SegmentRules,
    SourceCount,
    TrackingPreview,
)

MAX_CHOICES = 200  # campaigns offered when a lead is added, newest first
STALE = "Someone else changed this campaign meanwhile. Reload it and try again."
ALL_FIELDS = frozenset(
    {
        "name",
        "kind",
        "objective",
        "channels",
        "owner_id",
        "budget",
        "start_date",
        "end_date",
        "message",
        "tracking_name",
        "audience",
        "recorded",
        "repeat_every_days",
        "repeat_until",
    }
)
# What may change in each status. Once a campaign runs its audience is fixed; once it is over only
# its notes and recorded numbers change.
EDITABLE: dict[str, frozenset[str]] = {
    "draft": ALL_FIELDS,
    "scheduled": ALL_FIELDS,
    "running": ALL_FIELDS - {"kind", "audience"},
    "completed": frozenset({"message", "recorded"}),
    "cancelled": frozenset({"message", "recorded"}),
}
MOVES: dict[str, tuple[frozenset[str], str]] = {
    "schedule": (frozenset({"draft"}), "scheduled"),
    "start": (frozenset({"draft", "scheduled"}), "running"),
    "complete": (frozenset({"running"}), "completed"),
    "cancel": (frozenset({"draft", "scheduled", "running"}), "cancelled"),
}
STATUS_WORDS = {
    "draft": "a draft",
    "scheduled": "scheduled",
    "running": "running",
    "completed": "completed",
    "cancelled": "cancelled",
}


def _sources(audience: Audience) -> list[tuple[str, uuid.UUID, bool]]:
    return (
        [("list", i, True) for i in audience.include_lists]
        + [("segment", i, True) for i in audience.include_segments]
        + [("list", i, False) for i in audience.exclude_lists]
        + [("segment", i, False) for i in audience.exclude_segments]
    )


def _audience_of(row: LeadCampaign, sources: list[LeadCampaignAudience]) -> Audience:
    def pick(include: bool, attr: str) -> list[uuid.UUID]:
        return [getattr(s, attr) for s in sources if s.include is include and getattr(s, attr)]

    return Audience.model_construct(
        include_lists=pick(True, "list_id"),
        include_segments=pick(True, "segment_id"),
        exclude_lists=pick(False, "list_id"),
        exclude_segments=pick(False, "segment_id"),
        skip_converted=row.skip_converted,
        skip_lost=row.skip_lost,
        skip_booked=row.skip_booked,
        skip_contacted_within_days=row.skip_contacted_days,
    )


def _check_recorded(sent: int | None, delivered: int | None, responded: int | None) -> None:
    if sent is not None and delivered is not None and delivered > sent:
        raise UnprocessableError("More were delivered than sent.")
    if delivered is not None and responded is not None and responded > delivered:
        raise UnprocessableError("More responded than were delivered.")


class CampaignService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = CampaignRepository(session)
        self.leads = LeadRepository(session)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.leads.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    async def _audit(self, ctx: AuthContext, client: ClientInfo, action: str, detail: str) -> None:
        # Names and counts only: no lead's personal data goes into the audit log.
        await record_audit(
            self.session, ctx, client, category="Leads", action=action, detail=detail[:500]
        )

    async def _campaign(
        self, ctx: AuthContext, project_id: uuid.UUID, campaign_id: uuid.UUID, *, lock: bool = False
    ) -> LeadCampaign:
        org = await self._project(ctx, project_id)
        row = await self.repo.campaign(org, project_id, campaign_id, lock=lock)
        if row is None:
            raise NotFoundError("Campaign not found.")
        return row

    # --- audiences -------------------------------------------------------------------------------

    async def _filters(
        self, org: uuid.UUID, project: uuid.UUID, lists: list[uuid.UUID], segments: list[uuid.UUID]
    ) -> list[LeadFilters]:
        rows = {s.id: s for s in await self.repo.segments_of(org, project, segments)}
        return [LeadFilters(list_id=i) for i in lists] + [
            LeadFilters(
                segment=await segment_filters(
                    self.session, org, project, SegmentRules.model_validate(rows[i].rules)
                )
            )
            for i in segments
            if i in rows
        ]

    async def _check_audience(self, org: uuid.UUID, project: uuid.UUID, audience: Audience) -> None:
        lists = audience.include_lists + audience.exclude_lists
        segments = audience.include_segments + audience.exclude_segments
        found_lists = await self.repo.lists_named(org, project, lists)
        found_segments = {s.id for s in await self.repo.segments_of(org, project, segments)}
        if set(lists) - set(found_lists) or set(segments) - found_segments:
            raise UnprocessableError("A list or segment in this audience is not in this project.")

    async def _audience_query(self, org: uuid.UUID, project: uuid.UUID, audience: Audience) -> Any:
        include = await self._filters(
            org, project, audience.include_lists, audience.include_segments
        )
        if not include:
            return None
        exclude = await self._filters(
            org, project, audience.exclude_lists, audience.exclude_segments
        )
        return self.repo.audience(
            org,
            project,
            include,
            exclude,
            skip_converted=audience.skip_converted,
            skip_lost=audience.skip_lost,
            skip_booked=audience.skip_booked,
        )

    async def preview(
        self, ctx: AuthContext, project_id: uuid.UUID, audience: Audience
    ) -> AudiencePreview:
        org = await self._project(ctx, project_id)
        await self._check_audience(org, project_id, audience)
        names = await self.repo.lists_named(org, project_id, audience.include_lists)
        segments = {
            s.id: s for s in await self.repo.segments_of(org, project_id, audience.include_segments)
        }
        sources: list[SourceCount] = []
        include: list[LeadFilters] = []
        for list_id in audience.include_lists:
            f = LeadFilters(list_id=list_id)
            include.append(f)
            count = await self.repo.count_source(org, project_id, f)
            sources.append(SourceCount(kind="list", id=list_id, name=names[list_id], count=count))
        for segment_id in audience.include_segments:
            seg = segments[segment_id]
            rules = SegmentRules.model_validate(seg.rules)
            f = LeadFilters(segment=await segment_filters(self.session, org, project_id, rules))
            include.append(f)
            count = await self.repo.count_source(org, project_id, f)
            sources.append(SourceCount(kind="segment", id=segment_id, name=seg.name, count=count))
        if not include:
            return AudiencePreview(total=0, picked=0, duplicates_removed=0, excluded=0, sources=[])
        unique = await self.repo.count_ids(self.repo.unique_included(org, project_id, include))
        total = await self.repo.count_ids(await self._audience_query(org, project_id, audience))
        picked = sum(s.count for s in sources)
        return AudiencePreview(
            total=total,
            picked=picked,
            duplicates_removed=picked - unique,
            excluded=unique - total,
            sources=sources,
        )

    async def tracking_preview(
        self, ctx: AuthContext, project_id: uuid.UUID, name: str
    ) -> TrackingPreview:
        org = await self._project(ctx, project_id)
        key = " ".join(name.split()).lower()
        return TrackingPreview(
            leads=await self.repo.count_ids(self.repo.tracked(org, project_id, key)),
            spend=await self.repo.tracked_spend(org, project_id, key),
        )

    async def people(self, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID) -> Any:
        """The lead ids behind ``GET /leads?campaign_id=``: fixed members once an engagement
        campaign has started, its live audience before; an acquisition campaign's tracked leads."""
        row = await self.repo.campaign(org, project, campaign_id)
        if row is None:
            raise NotFoundError("Campaign not found.")
        if row.kind == "acquisition":
            if not row.tracking_key:
                return self.repo.members(campaign_id)  # nobody yet
            return self.repo.tracked(org, project, row.tracking_key)
        if row.started_at is not None:
            return self.repo.members(campaign_id)
        sources = await self.repo.audience_rows([row.id])
        query = await self._audience_query(org, project, _audience_of(row, sources))
        return query if query is not None else self.repo.members(campaign_id)

    # --- reading -----------------------------------------------------------------------------

    async def _sizes(self, rows: list[LeadCampaign]) -> dict[uuid.UUID, int]:
        frozen = await self.repo.member_counts([r.id for r in rows if r.started_at is not None])
        audiences = await self.repo.audience_rows([r.id for r in rows if r.started_at is None])
        sizes: dict[uuid.UUID, int] = {}
        for row in rows:
            if row.kind == "acquisition":
                sizes[row.id] = (
                    await self.repo.count_ids(
                        self.repo.tracked(row.organization_id, row.project_id, row.tracking_key)
                    )
                    if row.tracking_key
                    else 0
                )
            elif row.started_at is not None:
                sizes[row.id] = frozen.get(row.id, 0)
            else:
                mine = [a for a in audiences if a.campaign_id == row.id]
                query = await self._audience_query(
                    row.organization_id, row.project_id, _audience_of(row, mine)
                )
                sizes[row.id] = await self.repo.count_ids(query) if query is not None else 0
        return sizes

    def _out(
        self,
        row: LeadCampaign,
        sources: list[LeadCampaignAudience],
        names: dict[uuid.UUID, str],
        size: int,
    ) -> CampaignOut:
        audience = _audience_of(row, sources)
        return CampaignOut(
            id=row.id,
            name=row.name,
            kind=row.kind,
            status=row.status,
            objective=row.objective,
            channels=list(row.channels),
            owner_id=row.owner_id,
            owner_name=names.get(row.owner_id) if row.owner_id else None,
            budget=row.budget,
            start_date=row.start_date,
            end_date=row.end_date,
            message=row.message,
            tracking_name=row.tracking_name,
            audience=AudienceOut(**audience.model_dump()),
            recorded=RecordedOut(
                sent=row.sent,
                delivered=row.delivered,
                responded=row.responded,
                actual_spend=row.actual_spend,
            ),
            audience_size=size,
            repeat_every_days=row.repeat_every_days,
            repeat_until=row.repeat_until,
            series_id=row.series_id,
            started_at=row.started_at,
            completed_at=row.completed_at,
            created_by_name=names.get(row.created_by) if row.created_by else None,
            created_at=row.created_at,
            updated_at=row.updated_at,
            version=row.version,
        )

    async def campaigns(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        q: str | None,
        statuses: list[str],
        kind: str | None,
        page: PageParams,
    ) -> Page[CampaignOut]:
        org = await self._project(ctx, project_id)
        rows, total = await self.repo.campaigns(
            org, project_id, q=q, statuses=statuses, kind=kind, limit=page.limit, offset=page.offset
        )
        sources = await self.repo.audience_rows([r.id for r in rows])
        names = await self.repo.user_names([u for r in rows for u in (r.owner_id, r.created_by)])
        sizes = await self._sizes(rows)
        return Page[CampaignOut](
            items=[
                self._out(r, [s for s in sources if s.campaign_id == r.id], names, sizes[r.id])
                for r in rows
            ],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    async def choices(self, ctx: AuthContext, project_id: uuid.UUID) -> list[CampaignChoice]:
        """The acquisition campaigns a new lead can come from. One that is over stays on offer,
        because people still call about last month's hoarding; a draft or cancelled one does not."""
        org = await self._project(ctx, project_id)
        rows, _ = await self.repo.campaigns(
            org,
            project_id,
            q=None,
            statuses=["scheduled", "running", "completed"],
            kind="acquisition",
            limit=MAX_CHOICES,
            offset=0,
        )
        return [
            CampaignChoice(name=r.name, tracking_name=r.tracking_name, channels=list(r.channels))
            for r in rows
            if r.tracking_name
        ]

    async def _detail(self, row: LeadCampaign) -> CampaignDetail:
        org, project = row.organization_id, row.project_id
        sources = await self.repo.audience_rows([row.id])
        names = await self.repo.user_names([row.owner_id, row.created_by])
        size = (await self._sizes([row]))[row.id]
        tracked_spend: Decimal | None = None
        if row.kind == "acquisition":
            ids = (
                self.repo.tracked(org, project, row.tracking_key)
                if row.tracking_key
                else self.repo.members(row.id)  # no campaign name yet: nobody
            )
            result = await self.repo.outcomes(org, ids)
            tracked_spend = (
                await self.repo.tracked_spend(org, project, row.tracking_key)
                if row.tracking_key
                else None
            )
        elif row.started_at is not None:
            result = await self.repo.member_outcomes(row.id)
        else:
            query = await self._audience_query(org, project, _audience_of(row, sources))
            result = await self.repo.outcomes(
                org, query if query is not None else self.repo.members(row.id)
            )
        started = row.kind == "engagement" and row.started_at is not None
        performance = Performance(
            people=int(result.people),
            contacted=int(result.contacted),
            qualified=int(result.qualified),
            site_visits=int(result.site_visits),
            converted=int(result.converted),
            booked=int(result.booked),
            new_qualified=int(result.new_qualified) if started else None,
            new_site_visits=int(result.new_site_visits) if started else None,
            new_converted=int(result.new_converted) if started else None,
            tracked_spend=tracked_spend,
        )
        list_names = await self.repo.lists_named(
            org, project, [s.list_id for s in sources if s.list_id]
        )
        segment_names = {
            s.id: s.name
            for s in await self.repo.segments_of(
                org, project, [s.segment_id for s in sources if s.segment_id]
            )
        }
        named: list[AudienceSource] = []
        for s in sources:
            if s.list_id and s.list_id in list_names:
                named.append(
                    AudienceSource(
                        kind="list", id=s.list_id, name=list_names[s.list_id], include=s.include
                    )
                )
            elif s.segment_id and s.segment_id in segment_names:
                named.append(
                    AudienceSource(
                        kind="segment",
                        id=s.segment_id,
                        name=segment_names[s.segment_id],
                        include=s.include,
                    )
                )
        base = self._out(row, sources, names, size)
        return CampaignDetail(**base.model_dump(), performance=performance, sources=named)

    async def get(
        self, ctx: AuthContext, project_id: uuid.UUID, campaign_id: uuid.UUID
    ) -> CampaignDetail:
        return await self._detail(await self._campaign(ctx, project_id, campaign_id))

    # --- writing -----------------------------------------------------------------------------

    async def _check_owner(self, org: uuid.UUID, owner_id: uuid.UUID | None) -> None:
        if owner_id is not None and owner_id not in await self.leads.active_user_ids(
            org, [owner_id]
        ):
            raise UnprocessableError("The owner is not an active user.")

    async def _save(self, new: LeadCampaign | None = None) -> None:
        try:
            async with self.session.begin_nested():
                if new is not None:
                    self.session.add(new)
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_lead_campaigns_project_id_name" in str(exc.orig):
                raise ConflictError("A campaign with this name already exists.") from exc
            raise

    async def create(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: CampaignCreate
    ) -> CampaignDetail:
        org = await self._project(ctx, project_id)
        await self._check_owner(org, data.owner_id)
        engagement = data.kind == "engagement"
        if engagement:
            await self._check_audience(org, project_id, data.audience)
        row = LeadCampaign(
            organization_id=org,
            project_id=project_id,
            name=data.name,
            kind=data.kind,
            objective=data.objective,
            channels=list(data.channels),
            owner_id=data.owner_id,
            budget=data.budget,
            start_date=data.start_date,
            end_date=data.end_date,
            message=data.message,
            tracking_name=None if engagement else data.tracking_name,
            skip_converted=data.audience.skip_converted,
            skip_lost=data.audience.skip_lost,
            skip_booked=data.audience.skip_booked,
            skip_contacted_days=data.audience.skip_contacted_within_days,
            repeat_every_days=data.repeat_every_days,
            repeat_until=data.repeat_until,
            created_by=ctx.user.id,
        )
        await self._save(row)
        if engagement:
            await self.repo.replace_audience(org, project_id, row.id, _sources(data.audience))
        await self._audit(ctx, client, "Created campaign", data.name)
        await self.session.commit()
        await self.session.refresh(row)
        return await self._detail(row)

    async def update(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        campaign_id: uuid.UUID,
        data: CampaignUpdate,
    ) -> CampaignDetail:
        row = await self._campaign(ctx, project_id, campaign_id, lock=True)
        org = row.organization_id
        if row.version != data.version:
            raise ConflictError(STALE)
        sent = data.model_fields_set - {"version"}
        locked = sorted(sent - EDITABLE[row.status])
        if locked:
            raise ConflictError(
                f"{', '.join(locked).replace('_', ' ').capitalize()} cannot change while the "
                f"campaign is {STATUS_WORDS[row.status]}."
            )
        for name in ("name", "kind", "channels"):
            if name in sent and getattr(data, name) is None:
                raise UnprocessableError(f"{name.capitalize()} cannot be empty.")
        if "owner_id" in sent:
            await self._check_owner(org, data.owner_id)
        start = data.start_date if "start_date" in sent else row.start_date
        end = data.end_date if "end_date" in sent else row.end_date
        if start and end and end < start:
            raise UnprocessableError("The end date is before the start date.")
        every = data.repeat_every_days if "repeat_every_days" in sent else row.repeat_every_days
        until = data.repeat_until if "repeat_until" in sent else row.repeat_until
        if until is not None and every is None:
            raise UnprocessableError("Choose how often it repeats.")
        if every is not None and start is None:
            raise UnprocessableError("A recurring campaign needs a start date.")
        for name in (
            "name", "objective", "owner_id", "budget", "start_date", "end_date", "tracking_name",
            "repeat_every_days", "repeat_until",
        ):  # fmt: skip
            if name in sent:
                setattr(row, name, getattr(data, name))
        if "objective" in sent and row.objective is None:
            row.objective = ""
        if "message" in sent:
            row.message = data.message or ""
        if "channels" in sent and data.channels is not None:
            row.channels = list(dict.fromkeys(data.channels))
        if data.kind is not None and data.kind != row.kind:
            row.kind = data.kind
            if data.kind == "acquisition":  # the other kind's settings no longer apply
                await self.repo.replace_audience(org, project_id, row.id, [])
            else:
                row.tracking_name = None
        if row.kind == "engagement" and "tracking_name" in sent:
            row.tracking_name = None
        if data.audience is not None and row.kind == "engagement":
            await self._check_audience(org, project_id, data.audience)
            await self.repo.replace_audience(org, project_id, row.id, _sources(data.audience))
            row.skip_converted = data.audience.skip_converted
            row.skip_lost = data.audience.skip_lost
            row.skip_booked = data.audience.skip_booked
            row.skip_contacted_days = data.audience.skip_contacted_within_days
        if data.recorded is not None:
            self._record(row, data.recorded)
        row.version += 1
        await self._save()
        await self._audit(ctx, client, "Changed campaign", f"{row.name}: {', '.join(sorted(sent))}")
        await self.session.commit()
        await self.session.refresh(row)
        return await self._detail(row)

    @staticmethod
    def _record(row: LeadCampaign, recorded: Recorded) -> None:
        values = {
            name: getattr(recorded, name)
            if name in recorded.model_fields_set
            else getattr(row, name)
            for name in ("sent", "delivered", "responded", "actual_spend")
        }
        _check_recorded(values["sent"], values["delivered"], values["responded"])
        for name, value in values.items():
            setattr(row, name, value)

    async def delete(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, campaign_id: uuid.UUID
    ) -> None:
        row = await self._campaign(ctx, project_id, campaign_id, lock=True)
        if row.status not in ("draft", "cancelled"):
            raise ConflictError(
                "Only a draft or cancelled campaign can be deleted. Cancel or complete it instead."
            )
        name = row.name
        await self.session.delete(row)
        await self._audit(ctx, client, "Deleted campaign", name)
        await self.session.commit()

    async def act(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        campaign_id: uuid.UUID,
        body: CampaignAction,
    ) -> CampaignDetail:
        row = await self._campaign(ctx, project_id, campaign_id, lock=True)
        if row.version != body.version:
            raise ConflictError(STALE)
        allowed_from, target = MOVES[body.action]
        if row.status not in allowed_from:
            raise ConflictError(
                f"A campaign that is {STATUS_WORDS[row.status]} cannot be "
                f"{'started' if body.action == 'start' else body.action + 'd'}."
            )
        detail = row.name
        if body.action == "schedule" and row.start_date is None:
            raise UnprocessableError("Choose a start date to schedule the campaign.")
        if body.action == "start":
            if row.kind == "acquisition":
                if not row.tracking_name:
                    raise UnprocessableError(
                        "Give the campaign name its leads arrive with before starting it."
                    )
            else:
                sources = await self.repo.audience_rows([row.id])
                query = await self._audience_query(
                    row.organization_id, project_id, _audience_of(row, sources)
                )
                if query is None:
                    raise UnprocessableError("Choose at least one list or segment to reach.")
                fixed = await self.repo.freeze(row.organization_id, project_id, row.id, query)
                if fixed == 0:
                    raise UnprocessableError("No one matches this audience yet.")
                detail = f"{row.name}: {fixed} people"
            row.started_at = datetime.now(UTC)
        if body.action == "complete":
            row.completed_at = datetime.now(UTC)
        row.status = target
        row.version += 1
        await self.session.flush()
        verb = {"schedule": "Scheduled", "start": "Started", "complete": "Completed"}
        await self._audit(ctx, client, f"{verb.get(body.action, 'Cancelled')} campaign", detail)
        await self.session.commit()
        await self.session.refresh(row)
        return await self._detail(row)


# --- the calendar: what ``run-campaigns`` does in this module ------------------------------------

JOB_LABEL = "Campaign schedule"
BATCH = 50
ROUNDS = 20  # at most 1,000 campaigns of each kind per run


@dataclass
class Calendar:
    started: int = 0
    completed: int = 0
    # (the occurrence that started, its next occurrence, days between them)
    repeated: list[tuple[uuid.UUID, uuid.UUID, int]] = field(default_factory=list)


def _occurrence_name(base: str, start: date) -> str:
    suffix = f" · {start.strftime('%d %b %Y')}"
    return base[: 120 - len(suffix)].rstrip() + suffix


async def live_audience(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID
) -> Any:
    """The lead ids an engagement campaign that has not started would reach now; None when it
    has started, is not an engagement campaign or has no list or segment yet."""
    service = CampaignService(session)
    row = await service.repo.campaign(org, project, campaign_id)
    if row is None or row.kind != "engagement" or row.started_at is not None:
        return None
    sources = await service.repo.audience_rows([row.id])
    return await service._audience_query(org, project, _audience_of(row, sources))


async def _start_due(service: CampaignService, calendar: Calendar) -> None:
    session, repo = service.session, service.repo
    after: uuid.UUID | None = None
    for _ in range(ROUNDS):
        rows = await repo.due_to_start(BATCH, after)
        if not rows:
            return
        for row in rows:
            after = row.id
            fixed = 0
            if row.kind == "engagement":
                sources = await repo.audience_rows([row.id])
                query = await service._audience_query(
                    row.organization_id, row.project_id, _audience_of(row, sources)
                )
                if query is not None:
                    fixed = await repo.freeze(row.organization_id, row.project_id, row.id, query)
            row.status, row.started_at = "running", datetime.now(UTC)
            row.version += 1
            calendar.started += 1
            await record_system_audit(
                session,
                row.organization_id,
                label=JOB_LABEL,
                category="Leads",
                action="Started campaign",
                detail=f"{row.name}: {fixed} people" if row.kind == "engagement" else row.name,
            )
        await session.commit()


async def _complete_due(service: CampaignService, calendar: Calendar) -> None:
    session, repo = service.session, service.repo
    for _ in range(ROUNDS):
        rows = await repo.due_to_complete(BATCH)
        if not rows:
            return
        for row in rows:
            row.status, row.completed_at = "completed", datetime.now(UTC)
            row.version += 1
            calendar.completed += 1
            await record_system_audit(
                session,
                row.organization_id,
                label=JOB_LABEL,
                category="Leads",
                action="Completed campaign",
                detail=row.name,
            )
        await session.commit()


async def _repeat_due(service: CampaignService, calendar: Calendar) -> None:
    """Each recurring campaign that has started gets its next occurrence: a scheduled copy (same
    audience sources, settings and channels) dated the repeat interval later."""
    session, repo = service.session, service.repo
    for _ in range(ROUNDS):
        rows = await repo.due_to_repeat(BATCH)
        if not rows:
            return
        for row in rows:
            if row.start_date is None or row.repeat_every_days is None:
                continue  # the query only picks recurring campaigns with a start date
            days = int(row.repeat_every_days)
            start = row.start_date + timedelta(days=days)
            series = row.series_id or row.id
            first = (
                row
                if series == row.id
                else await repo.campaign(row.organization_id, row.project_id, series)
            )
            base = (first or row).name
            name = _occurrence_name(base, start)
            taken = await repo.campaign_name_taken(row.organization_id, row.project_id, name)
            if taken:
                name = _occurrence_name(f"{base} {uuid.uuid4().hex[:4]}", start)
            new = LeadCampaign(
                organization_id=row.organization_id,
                project_id=row.project_id,
                name=name,
                kind=row.kind,
                status="scheduled",
                objective=row.objective,
                channels=list(row.channels),
                owner_id=row.owner_id,
                budget=row.budget,
                start_date=start,
                end_date=row.end_date + timedelta(days=days) if row.end_date else None,
                message=row.message,
                tracking_name=row.tracking_name,
                skip_converted=row.skip_converted,
                skip_lost=row.skip_lost,
                skip_booked=row.skip_booked,
                skip_contacted_days=row.skip_contacted_days,
                repeat_every_days=row.repeat_every_days,
                repeat_until=row.repeat_until,
                series_id=series,
                created_by=row.created_by,
            )
            session.add(new)
            await session.flush()
            sources = await repo.audience_rows([row.id])
            await repo.replace_audience(
                row.organization_id, row.project_id, new.id, _sources(_audience_of(row, sources))
            )
            calendar.repeated.append((row.id, new.id, days))
            await record_system_audit(
                session,
                row.organization_id,
                label=JOB_LABEL,
                category="Leads",
                action="Scheduled next campaign occurrence",
                detail=f"{name} (after {row.name})",
            )
        await session.commit()


async def advance_campaigns(session: AsyncSession) -> Calendar:
    """Scheduled campaigns whose start date has come (in their project's timezone) start and fix
    their members, running ones past their end date complete, and each recurring campaign that
    started gets its next occurrence. Bounded batches, ``FOR UPDATE SKIP LOCKED``."""
    service = CampaignService(session)
    calendar = Calendar()
    await _start_due(service, calendar)
    await _complete_due(service, calendar)
    await _repeat_due(service, calendar)
    return calendar
