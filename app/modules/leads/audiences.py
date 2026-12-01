"""Lists and segments: two ways of grouping the same leads, never copies of them.

A list is static: leads join it when someone adds or imports them and leave when someone removes
them. A segment is a saved set of rules, evaluated whenever it is read, so its members follow the
leads as they change. Both belong to one project.

Duplicates are refused at every step: a lead is in a list at most once (the primary key), a lead id
sent twice counts once, names are unique per project ignoring case, an import matches people who
are already leads instead of creating them again, and a merge moves the merged lead's memberships
to the survivor. Member counts and member rows follow the leads visibility rules.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.models import LeadList, LeadSegment
from app.modules.leads.repository import (
    AudienceRepository,
    CampaignRepository,
    LeadFilters,
    LeadRepository,
    Scoring,
    Viewer,
    leaving_out,
    matching,
    score_sql,
)
from app.modules.leads.schemas import (
    CampaignRef,
    LabelCount,
    LeadAudiences,
    ListCreate,
    ListOut,
    ListUpdate,
    MembersAdded,
    MembersChange,
    MembersRemoved,
    NamedRef,
    SegmentBlock,
    SegmentConditions,
    SegmentCount,
    SegmentCreate,
    SegmentOptions,
    SegmentOut,
    SegmentRules,
    SegmentUpdate,
)
from app.modules.leads.scoring import project_scoring

STALE = "Someone else changed this {0} meanwhile. Reload it and try again."
LABEL_OPTIONS = 200  # labels offered in the segment builder
SEGMENTS_CHECKED = 100  # segments evaluated for one lead


def _together(rules: SegmentConditions, now: datetime, score: Any) -> LeadFilters:
    """All of a set of conditions as one filter (AND). Relative days are turned into moments here,
    at read time. ``score`` is the project's score as SQL, used by the score conditions."""
    return LeadFilters(
        source_id=tuple(rules.source_id or ()),
        source_kind=tuple(rules.source_kind or ()),
        status=tuple(rules.status or ()),
        qualification=tuple(rules.qualification or ()),
        rating=tuple(rules.rating or ()),
        owner_id=tuple(rules.owner_id or ()),
        unassigned=bool(rules.unassigned),
        labels=tuple(rules.labels or ()),
        campaign=rules.campaign,
        created_from=(
            now - timedelta(days=rules.created_within_days) if rules.created_within_days else None
        ),
        inactive_since=(
            now - timedelta(days=rules.inactive_for_days) if rules.inactive_for_days else None
        ),
        site_visit=rules.site_visit == "done" if rules.site_visit in ("done", "none") else None,
        site_visit_state=rules.site_visit
        if rules.site_visit in ("scheduled", "missed", "cancelled")
        else None,
        budget_known=None if rules.budget_known is None else rules.budget_known == "yes",
        property_type_known=None
        if rules.property_type_known is None
        else rules.property_type_known == "yes",
        opportunity_stages=tuple(rules.opportunity_stage or ()),
        booking=None if rules.booking is None else rules.booking == "yes",
        email_replied=None if rules.email_replied is None else rules.email_replied == "yes",
        ai_call_outcomes=tuple(rules.ai_call_outcome or ()),
        ai_call_dispositions=tuple(rules.ai_call_disposition or ()),
        in_campaigns=tuple(rules.in_campaigns or ()),
        message_channel=rules.message_channel,
        message_statuses=tuple(rules.message_status or ()),
        follow_up_due=bool(rules.follow_up_due),
        list_id=rules.list_id,
        in_lists=tuple(rules.in_lists or ()),
        budget_min=rules.budget_min,
        budget_max=rules.budget_max,
        property_types=tuple(rules.property_types or ()),
        purchase_timeline=tuple(rules.purchase_timeline or ()),
        cities=tuple(rules.cities or ()),
        nri=None if rules.nri is None else rules.nri == "yes",
        score_min=rules.score_min,
        score_max=rules.score_max,
        score=score if rules.score_min is not None or rules.score_max is not None else None,
    )


# Pairs that make one condition for "any of": a range, an AI call's outcome and disposition, and
# a message's channel and status.
RANGES = (
    ("budget_min", "budget_max"),
    ("score_min", "score_max"),
    ("ai_call_outcome", "ai_call_disposition"),
    ("message_channel", "message_status"),
)


def _each(rules: SegmentConditions, now: datetime, score: Any) -> list[LeadFilters]:
    """One filter per chosen condition, for "any of". A budget range is one condition, and so is
    a score range."""
    chosen = rules.chosen()
    ranges = [{k: chosen.pop(k) for k in pair if k in chosen} for pair in RANGES]
    singles = [{name: value} for name, value in chosen.items()] + [r for r in ranges if r]
    return [_together(SegmentConditions.model_construct(**one), now, score) for one in singles]


def _block(block: SegmentBlock, now: datetime, score: Any) -> LeadFilters:
    if block.match == "all":
        return _together(block, now, score)
    return LeadFilters(predicate=matching(_each(block, now, score), "any"))


def rules_to_filters(rules: SegmentRules, now: datetime, score: Any = None) -> LeadFilters:
    """The leads filter for a segment. With ``match`` all (rules saved before groups existed are
    all), the top-level conditions are one filter, as before; groups and the leave-out block are
    added to it as SQL predicates. With any, every condition and every group is one alternative.
    Rules with a score condition need ``score``, the project's score as SQL (``segment_filters``
    reads it)."""
    groups = [_block(g, now, score) for g in rules.groups or ()]
    if rules.match == "all":
        base, terms = _together(rules, now, score), groups
    else:
        alternatives = _each(rules, now, score) + groups
        base = LeadFilters()
        terms = [LeadFilters(predicate=matching(alternatives, "any"))] if alternatives else []
    if rules.exclude is not None:
        terms.append(LeadFilters(predicate=leaving_out([_block(rules.exclude, now, score)])))
    if not terms:
        return base
    return replace(base, predicate=matching(terms))


async def segment_filters(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    rules: SegmentRules,
    scoring: Scoring | None = None,
) -> LeadFilters:
    """A segment's rules as a leads filter, as of now. The project's scoring model (``scoring``
    when the caller has read it already) is needed only when the rules use the score."""
    score = None
    if rules.uses_score():
        score = score_sql(scoring or await project_scoring(session, org, project))
    return rules_to_filters(rules, datetime.now(UTC), score)


def _conflict(exc: IntegrityError, message: str) -> Exception:
    if "uq_lead_lists_project_id_name" in str(
        exc.orig
    ) or "uq_lead_segments_project_id_name" in str(exc.orig):
        return ConflictError(message)
    raise exc


class AudienceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = AudienceRepository(session)
        self.leads = LeadRepository(session)

    @staticmethod
    def viewer(ctx: AuthContext) -> Viewer:
        return Viewer(user_id=ctx.user.id, see_all="sales:view_all" in ctx.permissions)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.leads.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    async def _audit(self, ctx: AuthContext, client: ClientInfo, action: str, detail: str) -> None:
        # Names and counts only: no lead's personal data goes into the audit log.
        await record_audit(
            self.session, ctx, client, category="Leads", action=action, detail=detail[:500]
        )

    async def _flush(self, message: str, new: LeadList | LeadSegment | None = None) -> None:
        """Writes inside a savepoint. A new row is added inside it too, so a refused name takes
        the row out of the session again instead of leaving it to fail the next write."""
        try:
            async with self.session.begin_nested():
                if new is not None:
                    self.session.add(new)
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc, message) from exc

    # --- lists ---------------------------------------------------------------------------------

    @staticmethod
    def _list_out(row: LeadList, member_count: int, created_by_name: str | None) -> ListOut:
        return ListOut(
            id=row.id,
            name=row.name,
            category=row.category,
            description=row.description,
            member_count=member_count,
            created_by_name=created_by_name,
            created_at=row.created_at,
            updated_at=row.updated_at,
            version=row.version,
        )

    async def _list_out_counted(self, ctx: AuthContext, row: LeadList) -> ListOut:
        count = await self.repo.count_leads(
            row.organization_id, row.project_id, LeadFilters(list_id=row.id), self.viewer(ctx)
        )
        return self._list_out(row, count, await self.repo.user_name(row.created_by))

    async def _list(
        self, ctx: AuthContext, project_id: uuid.UUID, list_id: uuid.UUID, *, lock: bool = False
    ) -> LeadList:
        org = await self._project(ctx, project_id)
        row = await self.repo.list_one(org, project_id, list_id, lock=lock)
        if row is None:
            raise NotFoundError("List not found.")
        return row

    async def lists(
        self, ctx: AuthContext, project_id: uuid.UUID, q: str | None, page: PageParams
    ) -> Page[ListOut]:
        org = await self._project(ctx, project_id)
        rows, total = await self.repo.lists(
            org, project_id, self.viewer(ctx), q=q, limit=page.limit, offset=page.offset
        )
        return Page[ListOut](
            items=[self._list_out(r[0], int(r.member_count), r.created_by_name) for r in rows],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    async def get_list(
        self, ctx: AuthContext, project_id: uuid.UUID, list_id: uuid.UUID
    ) -> ListOut:
        return await self._list_out_counted(ctx, await self._list(ctx, project_id, list_id))

    async def create_list(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: ListCreate
    ) -> ListOut:
        org = await self._project(ctx, project_id)
        row = LeadList(
            organization_id=org,
            project_id=project_id,
            name=data.name,
            category=data.category,
            description=data.description,
            created_by=ctx.user.id,
        )
        await self._flush("A list with this name already exists.", new=row)
        await self._audit(ctx, client, "Created lead list", data.name)
        await self.session.commit()
        return self._list_out(row, 0, ctx.user.name)

    async def update_list(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        list_id: uuid.UUID,
        data: ListUpdate,
    ) -> ListOut:
        row = await self._list(ctx, project_id, list_id, lock=True)
        if row.version != data.version:
            raise ConflictError(STALE.format("list"))
        changed = sorted(n for n in data.model_fields_set - {"version"})
        for name in changed:
            value = getattr(data, name)
            if value is None:
                raise UnprocessableError(f"{name} cannot be empty.")
            setattr(row, name, value)
        row.version += 1
        await self._flush("A list with this name already exists.")
        await self._audit(ctx, client, "Changed lead list", f"{row.name}: {', '.join(changed)}")
        await self.session.commit()
        await self.session.refresh(row)
        return await self._list_out_counted(ctx, row)

    async def delete_list(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, list_id: uuid.UUID
    ) -> None:
        row = await self._list(ctx, project_id, list_id, lock=True)
        using = await self.repo.segments_using_list(row.organization_id, project_id, list_id)
        if using:
            raise ConflictError(
                "Segments use this list: " + ", ".join(using) + ". Change them first."
            )
        planned = await CampaignRepository(self.session).campaigns_using(
            row.organization_id, project_id, list_id=list_id
        )
        if planned:
            raise ConflictError(
                "Campaigns that have not started use this list: "
                + ", ".join(planned)
                + ". Change them first."
            )
        name = row.name
        await self.session.delete(row)  # memberships go with it; the leads stay
        await self._audit(ctx, client, "Deleted lead list", name)
        await self.session.commit()

    async def add_members(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        list_id: uuid.UUID,
        data: MembersChange,
    ) -> MembersAdded:
        row = await self._list(ctx, project_id, list_id)
        wanted = list(dict.fromkeys(data.lead_ids))  # an id sent twice counts once
        visible = await self.leads.select_ids(
            row.organization_id,
            project_id,
            LeadFilters(ids=tuple(wanted)),
            self.viewer(ctx),
            len(wanted),
        )
        added = await self.repo.add_members(
            row.organization_id, project_id, list_id, visible, ctx.user.id
        )
        if added:
            await self.repo.touch_list(list_id)
            await self._audit(ctx, client, "Added leads to list", f"{row.name}: {added} added")
        await self.session.commit()
        return MembersAdded(
            added=added, already_in_list=len(visible) - added, skipped=len(wanted) - len(visible)
        )

    async def remove_members(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        list_id: uuid.UUID,
        data: MembersChange,
    ) -> MembersRemoved:
        row = await self._list(ctx, project_id, list_id)
        wanted = list(dict.fromkeys(data.lead_ids))
        # Only leads the caller may see; archived ones can still be taken out.
        visible = await self.leads.select_ids(
            row.organization_id,
            project_id,
            LeadFilters(ids=tuple(wanted), archived=None),
            self.viewer(ctx),
            len(wanted),
        )
        removed = await self.repo.remove_members(list_id, visible) if visible else 0
        if removed:
            await self.repo.touch_list(list_id)
            await self._audit(
                ctx, client, "Removed leads from list", f"{row.name}: {removed} removed"
            )
        await self.session.commit()
        return MembersRemoved(removed=removed)

    # --- segments ------------------------------------------------------------------------------

    async def _segment_out(
        self, ctx: AuthContext, row: LeadSegment, created_by_name: str | None
    ) -> SegmentOut:
        rules = SegmentRules.model_validate(row.rules)
        segment = await segment_filters(self.session, row.organization_id, row.project_id, rules)
        count = await self.repo.count_leads(
            row.organization_id, row.project_id, LeadFilters(segment=segment), self.viewer(ctx)
        )
        return SegmentOut(
            id=row.id,
            name=row.name,
            description=row.description,
            rules=rules,
            member_count=count,
            created_by_name=created_by_name,
            created_at=row.created_at,
            updated_at=row.updated_at,
            version=row.version,
        )

    async def _segment(
        self, ctx: AuthContext, project_id: uuid.UUID, segment_id: uuid.UUID, *, lock: bool = False
    ) -> LeadSegment:
        org = await self._project(ctx, project_id)
        row = await self.repo.segment(org, project_id, segment_id, lock=lock)
        if row is None:
            raise NotFoundError("Segment not found.")
        return row

    async def _check_rules(
        self, org: uuid.UUID, project_id: uuid.UUID, rules: SegmentRules
    ) -> None:
        for list_id in rules.list_ids():
            if await self.repo.list_one(org, project_id, list_id) is None:
                raise UnprocessableError("The list in these rules does not exist in this project.")
        wanted = rules.campaign_ids()
        if wanted:
            found = await CampaignRepository(self.session).campaign_names(org, project_id, wanted)
            if set(wanted) - set(found):
                raise UnprocessableError("A campaign in these rules is not in this project.")

    async def segments(
        self, ctx: AuthContext, project_id: uuid.UUID, q: str | None, page: PageParams
    ) -> Page[SegmentOut]:
        org = await self._project(ctx, project_id)
        rows, total = await self.repo.segments(
            org, project_id, q=q, limit=page.limit, offset=page.offset
        )
        return Page[SegmentOut](
            items=[await self._segment_out(ctx, r[0], r.created_by_name) for r in rows],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    async def get_segment(
        self, ctx: AuthContext, project_id: uuid.UUID, segment_id: uuid.UUID
    ) -> SegmentOut:
        row = await self._segment(ctx, project_id, segment_id)
        return await self._segment_out(ctx, row, await self.repo.user_name(row.created_by))

    async def preview(
        self, ctx: AuthContext, project_id: uuid.UUID, rules: SegmentRules
    ) -> SegmentCount:
        org = await self._project(ctx, project_id)
        await self._check_rules(org, project_id, rules)
        segment = await segment_filters(self.session, org, project_id, rules)
        viewer = self.viewer(ctx)
        count = await self.repo.count_leads(org, project_id, LeadFilters(segment=segment), viewer)
        total = await self.repo.count_leads(org, project_id, LeadFilters(), viewer)
        return SegmentCount(count=count, of_total=total)

    async def options(self, ctx: AuthContext, project_id: uuid.UUID) -> SegmentOptions:
        org = await self._project(ctx, project_id)
        labels = await self.repo.label_counts(org, project_id, LABEL_OPTIONS)
        return SegmentOptions(
            labels=[LabelCount(label=r.label, leads=int(r.leads)) for r in labels],
            opportunity_stages=await self.repo.stage_names(org, project_id),
        )

    async def lead_audiences(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> LeadAudiences:
        """The lists, the segments matched now and the campaigns of one lead the caller may
        open."""
        org = await self._project(ctx, project_id)
        visible = await self.leads.select_ids(
            org, project_id, LeadFilters(ids=(lead_id,), archived=None), self.viewer(ctx), 1
        )
        if not visible:
            raise NotFoundError("Lead not found.")
        campaigns = CampaignRepository(self.session)
        rows, _ = await self.repo.segments(
            org, project_id, q=None, limit=SEGMENTS_CHECKED, offset=0
        )
        scoring = None
        checks: list[tuple[uuid.UUID, LeadFilters]] = []
        names: dict[uuid.UUID, str] = {}
        for r in rows:
            segment = r[0]
            rules = SegmentRules.model_validate(segment.rules)
            if rules.uses_score() and scoring is None:
                scoring = await project_scoring(self.session, org, project_id)
            checks.append(
                (segment.id, await segment_filters(self.session, org, project_id, rules, scoring))
            )
            names[segment.id] = segment.name
        matched = await campaigns.segments_matching(org, project_id, lead_id, checks)
        return LeadAudiences(
            lists=[
                NamedRef(id=r.id, name=r.name) for r in await campaigns.lists_of_lead(org, lead_id)
            ],
            segments=[NamedRef(id=i, name=names[i]) for i, _ in checks if i in matched],
            campaigns=[
                CampaignRef(id=r.id, name=r.name, status=r.status)
                for r in await campaigns.campaigns_of_lead(org, lead_id)
            ],
            segments_checked=len(checks),
        )

    async def create_segment(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: SegmentCreate
    ) -> SegmentOut:
        org = await self._project(ctx, project_id)
        await self._check_rules(org, project_id, data.rules)
        row = LeadSegment(
            organization_id=org,
            project_id=project_id,
            name=data.name,
            description=data.description,
            rules=data.rules.stored(),
            created_by=ctx.user.id,
        )
        await self._flush("A segment with this name already exists.", new=row)
        await self._audit(ctx, client, "Created lead segment", data.name)
        await self.session.commit()
        return await self._segment_out(ctx, row, ctx.user.name)

    async def update_segment(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        segment_id: uuid.UUID,
        data: SegmentUpdate,
    ) -> SegmentOut:
        row = await self._segment(ctx, project_id, segment_id, lock=True)
        if row.version != data.version:
            raise ConflictError(STALE.format("segment"))
        changed = sorted(n for n in data.model_fields_set - {"version"})
        values: dict[str, Any] = {}
        for name in changed:
            value = getattr(data, name)
            if value is None:
                raise UnprocessableError(f"{name} cannot be empty.")
            if isinstance(value, SegmentRules):
                await self._check_rules(row.organization_id, project_id, value)
                value = value.stored()
            values[name] = value
        for name, value in values.items():
            setattr(row, name, value)
        row.version += 1
        await self._flush("A segment with this name already exists.")
        await self._audit(ctx, client, "Changed lead segment", f"{row.name}: {', '.join(changed)}")
        await self.session.commit()
        await self.session.refresh(row)
        return await self._segment_out(ctx, row, await self.repo.user_name(row.created_by))

    async def delete_segment(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, segment_id: uuid.UUID
    ) -> None:
        row = await self._segment(ctx, project_id, segment_id, lock=True)
        planned = await CampaignRepository(self.session).campaigns_using(
            row.organization_id, project_id, segment_id=segment_id
        )
        if planned:
            raise ConflictError(
                "Campaigns that have not started use this segment: "
                + ", ".join(planned)
                + ". Change them first."
            )
        name = row.name
        await self.session.delete(row)
        await self._audit(ctx, client, "Deleted lead segment", name)
        await self.session.commit()
