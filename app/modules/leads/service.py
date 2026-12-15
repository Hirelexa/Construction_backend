"""Lead business rules and transaction boundaries (commit happens here, once per use case).

- A lead is created only by ``capture_lead``. Manual entry, import and intake all go through it.
- Status, owner, archive state and favourites change only through ``act``: one function for a single
  lead and for a bulk selection, with the rows locked in id order, an activity row per change and
  one audit entry per call.
- Editing never changes status, owner, archive or merge state, and needs the version it was based
  on, so two people editing one lead cannot overwrite each other silently.
- Phone numbers and emails never go into audit text, activity text or logs: only the lead number.
"""

import csv
import io
import re
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import MAX_FILE_BYTES, FileStorage, Upload, display_name, new_key, read_bounded
from app.core.mailer import Email, EmailSender
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads import importer
from app.modules.leads.assigned import notify_assigned
from app.modules.leads.audiences import segment_filters
from app.modules.leads.capture import CaptureCommand, capture_lead
from app.modules.leads.models import Lead, LeadDocument
from app.modules.leads.normalise import (
    normalise_email,
    normalise_phone,
    normalise_phones,
    spreadsheet_safe,
)
from app.modules.leads.repository import (
    STAT_GROUPS,
    AudienceRepository,
    CampaignRepository,
    LeadFilters,
    LeadRepository,
    Scoring,
    Viewer,
    format_number,
    score_sql,
)
from app.modules.leads.schemas import (
    MAX_BULK,
    ActionRequest,
    ActionResult,
    ActivityCreate,
    ActivityOut,
    AlsoEnquired,
    BotConversationItem,
    CreateResult,
    DraftMessageOut,
    DuplicateOut,
    ImportIssue,
    ImportReport,
    LeadCreate,
    LeadDetail,
    LeadDocumentOut,
    LeadEmailCreate,
    LeadFilterBody,
    LeadInsightsOut,
    LeadKeyword,
    LeadPage,
    LeadRow,
    LeadUpdate,
    MergeRequest,
    SegmentRules,
    Skipped,
    StatRow,
    StatsOut,
)
from app.modules.leads.scoring import breakdown, project_scoring
from app.modules.leads.stages import lead_stage

DETAIL_LIMIT = 50
EXPORT_LIMIT = 50_000
EXPORT_BATCH = 1000
# What each action needs, on top of being able to see the lead.
_ACTION_PERMISSION = {
    "assign": "sales:assign",
    "set_status": "sales:edit",
    "archive": "sales:delete",
    "restore": "sales:delete",
    "anonymise": "sales:delete",
    "favourite": "sales:view",
    "unfavourite": "sales:view",
}
_ACTION_AUDIT = {
    "assign": "Assigned leads",
    "set_status": "Changed lead status",
    "archive": "Archived leads",
    "restore": "Restored leads",
    "anonymise": "Anonymised leads",
}
_EXTRA_FIELDS = (
    "description",
    "referral_name",
    "cp_accompanied_customer",
    "labels",
    "qualification_status",
    "rating",
    "budget",
    "property_types",
    "purchase_timeline",
    "city",
    "nri",
    "age",
    "annual_income",
    "company",
    "designation",
    "next_follow_up_at",
    "ad_info",
)
_EDITABLE = (
    "first_name",
    "last_name",
    "campaign",
    "description",
    "referral_name",
    "cp_accompanied_customer",
    "labels",
    "qualification_status",
    "rating",
    "budget",
    "property_types",
    "purchase_timeline",
    "city",
    "nri",
    "age",
    "annual_income",
    "company",
    "designation",
    "next_follow_up_at",
    "profile",
    "re_engaged_count",
    "ivr_missed",
    "email_replied",
)
_NOT_NULL = {
    "first_name",
    "last_name",
    "labels",
    "description",
    "qualification_status",
    "profile",
    "property_types",
    "nri",
}


def to_filters(body: LeadFilterBody | None) -> LeadFilters:
    if body is None:
        return LeadFilters()
    return LeadFilters(
        source_id=tuple(body.source_id),
        sub_source_id=tuple(body.sub_source_id),
        campaign=body.campaign,
        status=tuple(body.status),
        qualification=tuple(body.qualification),
        rating=tuple(body.rating),
        owner_id=tuple(body.owner_id),
        unassigned=body.unassigned,
        created_from=body.created_from,
        created_to=body.created_to,
        follow_up_due=body.follow_up_due,
        archived=body.archived,
        q=(body.q or "").strip() or None,
        budget_min=body.budget_min,
        budget_max=body.budget_max,
        property_types=tuple(body.property_type),
        purchase_timeline=tuple(body.purchase_timeline),
        cities=tuple(body.city),
        nri=body.nri,
        score_min=body.score_min,
        score_max=body.score_max,
    )


def activity_out(a: Any) -> ActivityOut:
    return ActivityOut(
        id=a.id,
        lead_id=a.lead_id,
        type=a.type,
        actor_label=a.actor_label,
        detail=a.detail,
        created_at=a.created_at,
        follow_up_at=a.follow_up_at,
        ref_id=a.ref_id,
    )


def lead_row(row: Any) -> LeadRow:
    """The one mapper for a list row, so formatting lives in one place."""
    return LeadRow(
        id=row.id,
        lead_number=format_number(row.lead_number),
        first_name=row.first_name,
        last_name=row.last_name,
        email=row.email,
        phone=row.phone,
        status=row.status,
        stage=lead_stage(row.status, row.site_visit_count, row.rating),
        qualification_status=row.qualification_status,
        rating=row.rating,
        source_id=row.source_id,
        source_name=row.source_name,
        sub_source_id=row.sub_source_id,
        sub_source_name=row.sub_source_name,
        partner_id=row.partner_id,
        partner_name=row.partner_name,
        campaign=row.campaign,
        owner_id=row.owner_id,
        owner_name=row.owner_name,
        next_follow_up_at=row.next_follow_up_at,
        site_visit_count=row.site_visit_count,
        labels=list(row.labels or []),
        budget=row.budget,
        lost_reason=row.lost_reason,
        property_types=list(row.property_types or []),
        purchase_timeline=row.purchase_timeline,
        city=row.city,
        nri=row.nri,
        duplicate_count=row.duplicate_count,
        notes_count=row.notes_count,
        is_favourite=row.is_favourite,
        archived=row.archived,
        created_at=row.created_at,
        activity_at=row.activity_at,
        score=row.score,
        score_band=row.score_band,
        source_kind=getattr(row, "source_kind", None),
        latest_note=getattr(row, "latest_note", None),
        latest_note_at=getattr(row, "latest_note_at", None),
        email_replied=bool(getattr(row, "email_replied", False)),
        latest_whatsapp_status=getattr(row, "latest_whatsapp_status", None),
        latest_email_status=getattr(row, "latest_email_status", None),
        latest_call_outcome=getattr(row, "latest_call_outcome", None),
        latest_call_disposition=getattr(row, "latest_call_disposition", None),
    )


class LeadService:
    def __init__(self, session: AsyncSession, *, default_region: str) -> None:
        self.session = session
        self.repo = LeadRepository(session)
        self.region = default_region

    # --- shared helpers ------------------------------------------------------------------------

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.repo.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    @staticmethod
    def viewer(ctx: AuthContext) -> Viewer:
        return Viewer(user_id=ctx.user.id, see_all="sales:view_all" in ctx.permissions)

    async def _audit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str = "",
        target: uuid.UUID | None = None,
    ) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="Leads",
            action=action,
            detail=detail,
            target_type="lead" if target else None,
            target_id=target,
        )

    async def _check_source(
        self, org: uuid.UUID, source_id: uuid.UUID, sub_id: uuid.UUID | None
    ) -> None:
        source = await self.repo.source(org, source_id)
        if source is None or not source.is_active:
            raise UnprocessableError("The source does not exist or is not active.")
        if sub_id is not None:
            sub = await self.repo.sub_source(org, sub_id)
            if sub is None or sub.source_id != source_id or not sub.is_active:
                raise UnprocessableError("The sub-source does not belong to that source.")

    async def _check_partner(self, org: uuid.UUID, partner_id: uuid.UUID | None) -> None:
        if partner_id is not None and await self.repo.partner_name(org, partner_id) is None:
            raise UnprocessableError("The partner does not exist or is no longer a partner.")

    # --- reads ---------------------------------------------------------------------------------

    async def _audience(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID | None,
        filters: LeadFilters,
        scoring: Scoring | None = None,
    ) -> LeadFilters:
        """Checks a ``list_id``, turns a ``segment_id`` into that segment's rules and gives a
        score filter the project's score (``scoring`` when the caller has read it already)."""
        scored = filters.score_min is not None or filters.score_max is not None
        if scored:
            if project_id is None:
                raise UnprocessableError("A score filter belongs to one project.")
            scoring = scoring or await project_scoring(self.session, org, project_id)
            filters = replace(filters, score=score_sql(scoring))
        if filters.list_id is None and filters.segment_id is None and filters.campaign_id is None:
            return filters
        if project_id is None:
            raise UnprocessableError("Lists and segments belong to one project.")
        audiences = AudienceRepository(self.session)
        if filters.list_id is not None and (
            await audiences.list_one(org, project_id, filters.list_id) is None
        ):
            raise NotFoundError("List not found.")
        if filters.segment_id is not None:
            segment = await audiences.segment(org, project_id, filters.segment_id)
            if segment is None:
                raise NotFoundError("Segment not found.")
            rules = SegmentRules.model_validate(segment.rules)
            filters = replace(
                filters,
                segment=await segment_filters(self.session, org, project_id, rules, scoring),
            )
        if filters.campaign_id is not None:
            # Imported here: the campaigns service builds on this module's leads service.
            from app.modules.leads.campaigns import CampaignService

            people = await CampaignService(self.session).people(
                org, project_id, filters.campaign_id
            )
            filters = replace(filters, audience_ids=people)
        return filters

    async def list_leads(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        filters: LeadFilters,
        *,
        limit: int,
        cursor: str | None,
    ) -> LeadPage:
        org = await self._project(ctx, project_id)
        scoring = await project_scoring(self.session, org, project_id)
        filters = await self._audience(org, project_id, filters, scoring)
        rows, next_cursor = await self.repo.list_rows(
            org, project_id, filters, self.viewer(ctx), limit=limit, cursor=cursor, scoring=scoring
        )
        return LeadPage(items=[lead_row(r) for r in rows], next_cursor=next_cursor)

    async def stats(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID | None,
        filters: LeadFilters,
        group_by: str,
    ) -> StatsOut:
        if group_by not in STAT_GROUPS:
            raise UnprocessableError("Unknown grouping.")
        org = ctx.organization.id
        if project_id is not None:
            await self._project(ctx, project_id)
        filters = await self._audience(org, project_id, filters)
        rows = await self.repo.stats(org, project_id, filters, self.viewer(ctx), group_by)
        return StatsOut(
            group_by=group_by,
            total=sum(r[2] for r in rows),
            rows=[StatRow(key=k, label=lab, count=c) for k, lab, c in rows],
        )

    async def detail(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        *,
        include: set[str],
    ) -> LeadDetail:
        org = await self._project(ctx, project_id)
        viewer = self.viewer(ctx)
        scoring = await project_scoring(self.session, org, project_id)
        row = await self.repo.any_state_row(org, project_id, lead_id, viewer, scoring)
        lead = await self.repo.lead_full(org, project_id, lead_id, viewer)
        if row is None or lead is None:
            raise NotFoundError("Lead not found.")
        return await self._detail(org, row, lead, include, scoring)

    async def _detail(
        self, org: uuid.UUID, row: Any, lead: Lead, include: set[str], scoring: Scoring
    ) -> LeadDetail:
        base = lead_row(row).model_dump()
        base.pop("email_replied", None)
        detail = LeadDetail(
            **base,
            country_code=lead.country_code,
            secondary_phones=list(lead.secondary_phones or []),
            description=lead.description,
            referral_name=lead.referral_name,
            cp_accompanied_customer=lead.cp_accompanied_customer,
            ad_info=lead.ad_info,
            profile=lead.profile,
            age=lead.age,
            annual_income=lead.annual_income,
            company=lead.company,
            designation=lead.designation,
            re_engaged_count=lead.re_engaged_count,
            ivr_missed=lead.ivr_missed,
            email_replied=lead.email_replied,
            version=lead.version,
            created_via=lead.created_via,
            anonymized=lead.anonymized_at is not None,
            assigned_at=lead.assigned_at,
        )
        parts = await self.repo.score_parts(org, lead.project_id, lead.id, scoring)
        if parts is not None:
            detail.score_breakdown = breakdown(parts)
        if lead.phone_e164:
            detail.also_enquired = [
                AlsoEnquired(project_id=p, project_name=n, lead_id=i)
                for p, n, i in await self.repo.also_enquired(org, lead.project_id, lead.phone_e164)
            ]
        if "activities" in include:
            detail.activities = [
                activity_out(a) for a in await self.repo.activities(org, lead.id, DETAIL_LIMIT)
            ]
        if "duplicates" in include:
            detail.duplicates = [
                DuplicateOut(
                    id=d.id,
                    source_name=name,
                    campaign=d.campaign,
                    via=d.via,
                    possible=d.possible,
                    other_lead_id=d.other_lead_id,
                    arrived_at=d.arrived_at,
                )
                for d, name in await self.repo.duplicates(org, lead.id, DETAIL_LIMIT)
            ]
        return detail

    # --- create (through capture_lead) ---------------------------------------------------------

    async def create(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: LeadCreate
    ) -> CreateResult:
        org = await self._project(ctx, project_id)
        await self._check_source(org, data.source_id, data.sub_source_id)
        await self._check_partner(org, data.partner_id)
        if data.owner_id is not None:
            if "sales:assign" not in ctx.permissions:
                raise ForbiddenError("Choosing an owner needs permission to assign leads.")
            if data.owner_id not in await self.repo.active_user_ids(org, [data.owner_id]):
                raise UnprocessableError("The owner is not an active user.")
        if len(str(data.ad_info)) > 8000:
            raise UnprocessableError("The ad details are too large.")
        extras = {k: getattr(data, k) for k in _EXTRA_FIELDS if k != "ad_info"}
        extras["ad_info"] = data.ad_info
        command = CaptureCommand(
            organization_id=org,
            project_id=project_id,
            via="manual",
            source_id=data.source_id,
            sub_source_id=data.sub_source_id,
            campaign=data.campaign,
            first_name=data.first_name or "",
            last_name=data.last_name or "",
            email=data.email,
            phone=data.phone,
            secondary_phones=list(data.secondary_phones),
            owner_id=data.owner_id,
            created_by=ctx.user.id,
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
            default_region=self.region,
            extras=extras,
        )
        result = await capture_lead(self.repo, command)
        if data.partner_id is not None and result.outcome == "created":
            await self.repo.set_partner(org, result.lead_id, data.partner_id)
        await self._audit(
            ctx,
            client,
            "Created lead" if result.outcome == "created" else "Lead enquired again",
            f"{result.lead_number} via manual entry",
            result.lead_id,
        )
        await self.session.commit()
        # Show the lead only to someone who may see it: a duplicate may belong to a colleague.
        scoring = await project_scoring(self.session, org, project_id)
        row = await self.repo.any_state_row(
            org, project_id, result.lead_id, self.viewer(ctx), scoring
        )
        lead = await self.repo.lead_full(org, project_id, result.lead_id, self.viewer(ctx))
        detail = (
            await self._detail(org, row, lead, {"activities", "duplicates"}, scoring)
            if row and lead
            else None
        )
        return CreateResult(
            outcome=result.outcome,
            lead_id=result.lead_id,
            lead_number=result.lead_number,
            lead=detail,
        )

    # --- edit ----------------------------------------------------------------------------------

    async def update(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        data: LeadUpdate,
    ) -> LeadDetail:
        org = await self._project(ctx, project_id)
        lead = await self.repo.lock_for_update(org, project_id, lead_id, self.viewer(ctx))
        if lead is None or lead.merged_into_id is not None:
            raise NotFoundError("Lead not found.")
        if lead.anonymized_at is not None:
            raise ConflictError("An anonymised lead cannot be edited.")
        if lead.version != data.version:
            raise ConflictError("Someone else changed this lead. Reload it and try again.")
        sent = data.model_fields_set - {"version"}
        activities: list[dict[str, Any]] = []

        for name in _EDITABLE:
            if name not in sent:
                continue
            value = getattr(data, name)
            if value is None and name in _NOT_NULL:
                value = {
                    "labels": [],
                    "profile": {},
                    "qualification_status": "Qualification Pending",
                    "property_types": [],
                    "nri": False,
                }.get(name, "")
            if name == "profile" and len(str(value)) > 8000:
                raise UnprocessableError("The profile is too large.")
            setattr(lead, name, value)

        if "email" in sent:
            if data.email is not None:
                lead.email = normalise_email(data.email)
            else:
                lead.email = None
        if "phone" in sent:
            if data.phone is None:
                lead.phone_e164, lead.country_code = None, None
            else:
                number, code = normalise_phone(data.phone, self.region)
                if number is None:
                    raise UnprocessableError("The phone number is not valid.")
                lead.phone_e164, lead.country_code = number, code
        if "secondary_phones" in sent and data.secondary_phones is not None:
            lead.secondary_phones = normalise_phones(data.secondary_phones, self.region)
        if lead.phone_e164 is None and lead.email is None:
            raise UnprocessableError("A lead needs a phone number or an email.")

        if "partner_id" in sent and data.partner_id != lead.partner_id:
            await self._check_partner(org, data.partner_id)
            lead.partner_id = data.partner_id

        source_changed = False
        if "source_id" in sent or "sub_source_id" in sent:
            new_source = data.source_id if "source_id" in sent else lead.source_id
            new_sub = (
                data.sub_source_id
                if "sub_source_id" in sent
                else (lead.sub_source_id if new_source == lead.source_id else None)
            )
            if new_source is None:
                raise UnprocessableError("A lead keeps a source.")
            await self._check_source(org, new_source, new_sub)
            if (new_source, new_sub) != (lead.source_id, lead.sub_source_id):
                old = await self.repo.source(org, lead.source_id) if lead.source_id else None
                new = await self.repo.source(org, new_source)
                lead.source_id, lead.sub_source_id = new_source, new_sub
                lead.source_updated_at = datetime.now(UTC)
                source_changed = True
                activities.append(
                    {
                        "id": uuid.uuid4(),
                        "organization_id": org,
                        "lead_id": lead.id,
                        "type": "source_change",
                        "actor_id": ctx.user.id,
                        "actor_label": ctx.user.name,
                        "detail": f"Source changed from {old.name if old else 'none'} to "
                        f"{new.name if new else 'none'}",
                    }
                )
        lead.version += 1
        lead.activity_at = datetime.now(UTC)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_leads_phone" in str(exc.orig):
                raise ConflictError(
                    "Another lead in this project already has this number."
                ) from exc
            raise
        await self.repo.add_activities(activities)
        if source_changed:
            await self._audit(
                ctx, client, "Changed lead source", format_number(lead.lead_number), lead.id
            )
        await self.session.commit()
        return await self.detail(ctx, project_id, lead_id, include={"activities", "duplicates"})

    # --- activities ----------------------------------------------------------------------------

    async def add_activity(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        data: ActivityCreate,
    ) -> ActivityOut:
        org = await self._project(ctx, project_id)
        lead = await self.repo.lock_for_update(org, project_id, lead_id, self.viewer(ctx))
        if lead is None or lead.merged_into_id is not None:
            raise NotFoundError("Lead not found.")
        if lead.anonymized_at is not None:
            raise ConflictError("An anonymised lead cannot be changed.")
        row_id = uuid.uuid4()
        await self.repo.add_activities(
            [
                {
                    "id": row_id,
                    "organization_id": org,
                    "lead_id": lead.id,
                    "type": data.type,
                    "actor_id": ctx.user.id,
                    "actor_label": ctx.user.name,
                    "detail": data.detail,
                    "follow_up_at": data.follow_up_at,
                }
            ]
        )
        lead.activity_at = datetime.now(UTC)
        if data.type == "follow_up":
            # The lead's next follow-up is the earliest one still open, not simply the newest.
            await self.session.flush()
            lead.next_follow_up_at = await self.repo.earliest_open_follow_up(org, lead.id)
        else:
            await self.session.flush()
        from app.modules.leads.scoring import recompute_lead_temperature

        await recompute_lead_temperature(self.session, org, lead.id)
        await self.session.commit()
        activity = next(a for a in await self.repo.activities(org, lead.id, 5) if a.id == row_id)
        return activity_out(activity)

    async def complete_follow_up(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        activity_id: uuid.UUID,
    ) -> ActivityOut:
        """Mark a follow-up done. The log is never edited, so this adds a ``follow_up_done`` entry
        that points at it, and moves the lead's next follow-up to the earliest one still open.
        Completing a follow-up twice returns the first completion."""
        org = await self._project(ctx, project_id)
        lead = await self.repo.lock_for_update(org, project_id, lead_id, self.viewer(ctx))
        if lead is None or lead.merged_into_id is not None:
            raise NotFoundError("Lead not found.")
        if lead.anonymized_at is not None:
            raise ConflictError("An anonymised lead cannot be changed.")
        target = await self.repo.get_activity(org, lead.id, activity_id)
        if target is None:
            raise NotFoundError("Follow-up not found.")
        if target.type != "follow_up":
            raise UnprocessableError("Only a follow-up can be completed.")
        existing = await self.repo.completion_of(org, target.id)
        if existing is not None:
            return activity_out(existing)
        row_id = uuid.uuid4()
        await self.repo.add_activities(
            [
                {
                    "id": row_id,
                    "organization_id": org,
                    "lead_id": lead.id,
                    "type": "follow_up_done",
                    "actor_id": ctx.user.id,
                    "actor_label": ctx.user.name,
                    "detail": target.detail,
                    "ref_id": target.id,
                }
            ]
        )
        lead.activity_at = datetime.now(UTC)
        await self.session.flush()
        lead.next_follow_up_at = await self.repo.earliest_open_follow_up(org, lead.id)
        from app.modules.leads.scoring import recompute_lead_temperature

        await recompute_lead_temperature(self.session, org, lead.id)
        await self.session.commit()
        done = next(a for a in await self.repo.activities(org, lead.id, 5) if a.id == row_id)
        return activity_out(done)

    # --- actions (single and bulk are the same call) -------------------------------------------

    async def act(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        body: ActionRequest,
    ) -> ActionResult:
        org = await self._project(ctx, project_id)
        if _ACTION_PERMISSION[body.action] not in ctx.permissions:
            raise ForbiddenError
        viewer = self.viewer(ctx)
        if body.lead_ids:
            wanted = list(dict.fromkeys(body.lead_ids))
            selection = LeadFilters(ids=tuple(wanted), archived=None)
        else:
            wanted = []
            selection = await self._audience(org, project_id, to_filters(body.filters))
        ids = await self.repo.select_ids(org, project_id, selection, viewer, MAX_BULK + 1)
        if len(ids) > MAX_BULK:
            raise UnprocessableError(f"Narrow the selection: at most {MAX_BULK} leads at a time.")
        skipped = [
            Skipped(lead_id=i, reason="Lead not found.") for i in wanted if i not in set(ids)
        ]
        leads = await self.repo.lock_many(org, ids)

        owner_name: str | None = None
        if body.action == "assign" and body.owner_id is not None:
            if body.owner_id not in await self.repo.active_user_ids(org, [body.owner_id]):
                raise UnprocessableError("The owner is not an active user.")
            owner_name = (await self.repo.user_names(org, [body.owner_id])).get(body.owner_id)

        now = datetime.now(UTC)
        changed: list[Lead] = []
        activities: list[dict[str, Any]] = []

        def log(lead: Lead, kind: str, detail: str) -> None:
            activities.append(
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "lead_id": lead.id,
                    "type": kind,
                    "actor_id": ctx.user.id,
                    "actor_label": ctx.user.name,
                    "detail": detail,
                }
            )

        for lead in leads:
            reason = self._apply(lead, body, now, owner_name, log)
            if reason is None:
                changed.append(lead)
            else:
                skipped.append(Skipped(lead_id=lead.id, reason=reason))
        if body.action == "anonymise" and changed:
            await self.repo.erase_intake_payloads(org, [lead.id for lead in changed])
        if body.action == "favourite":
            await self.repo.add_favourites(org, ctx.user.id, [lead.id for lead in changed])
        elif body.action == "unfavourite":
            await self.repo.remove_favourites(ctx.user.id, [lead.id for lead in changed])
        await self.session.flush()
        await self.repo.add_activities(activities)
        if body.action == "assign" and body.owner_id is not None:
            for lead in changed:
                await notify_assigned(
                    self.session,
                    organization_id=org,
                    project_id=project_id,
                    owner_id=body.owner_id,
                    lead_name=f"{lead.first_name} {lead.last_name}".strip()
                    or format_number(lead.lead_number),
                    actor_id=ctx.user.id,
                )
        if body.action in _ACTION_AUDIT and changed:
            await self._audit(
                ctx,
                client,
                _ACTION_AUDIT[body.action],
                f"{len(changed)} lead(s); first {format_number(changed[0].lead_number)}",
                changed[0].id if len(changed) == 1 else None,
            )
        await self.session.commit()
        return ActionResult(changed=len(changed), skipped=skipped)

    @staticmethod
    def _apply(
        lead: Lead,
        body: ActionRequest,
        now: datetime,
        owner_name: str | None,
        log: Any,
    ) -> str | None:
        """Change one locked lead. Returns why it was skipped, or None when it changed."""
        action = body.action
        if lead.merged_into_id is not None:
            return "The lead was merged into another."
        if lead.anonymized_at is not None and action not in {"favourite", "unfavourite"}:
            return "The lead is anonymised."
        if action == "assign":
            if lead.owner_id == body.owner_id:
                return "Already has this owner."
            lead.owner_id, lead.assigned_at = body.owner_id, now
            log(lead, "assignment", f"Assigned to {owner_name}" if owner_name else "Unassigned")
        elif action == "set_status":
            if lead.status == "Converted to Opportunity":
                return "Already converted to an opportunity."
            new_status = body.status
            if new_status is None:
                return "A status is required."
            if lead.status == new_status and lead.lost_reason == body.lost_reason:
                return f"Already {new_status}."
            log(lead, "status_change", f"Status: {lead.status} to {new_status}")
            lead.status, lead.lost_reason = new_status, body.lost_reason
        elif action == "archive":
            if lead.archived_at is not None:
                return "Already archived."
            lead.archived_at = now
            log(lead, "archive", "Archived")
        elif action == "restore":
            if lead.archived_at is None:
                return "Not archived."
            lead.archived_at = None
            log(lead, "restore", "Restored")
        elif action == "anonymise":
            lead.first_name = lead.last_name = ""
            lead.email = lead.phone_e164 = lead.country_code = None
            lead.secondary_phones, lead.labels = [], []
            lead.description, lead.profile, lead.ad_info = "", {}, {}
            lead.referral_name = lead.cp_accompanied_customer = None
            lead.annual_income = lead.company = lead.designation = lead.age = None
            lead.city = None  # where they live; what they are looking for stays, like the budget
            lead.anonymized_at = now
            log(lead, "note", "Personal details erased (anonymised)")
        lead.activity_at = now
        lead.version += 1
        return None

    # --- merge ---------------------------------------------------------------------------------

    async def merge(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        body: MergeRequest,
    ) -> LeadDetail:
        org = await self._project(ctx, project_id)
        if body.duplicate_id == lead_id:
            raise UnprocessableError("Choose a different lead to merge.")
        viewer = self.viewer(ctx)
        visible = await self.repo.select_ids(
            org,
            project_id,
            LeadFilters(ids=(lead_id, body.duplicate_id), archived=None, include_merged=True),
            viewer,
            2,
        )
        if len(visible) != 2:
            raise NotFoundError("Lead not found.")
        locked = {lead.id: lead for lead in await self.repo.lock_many(org, visible)}
        keep, drop = locked[lead_id], locked[body.duplicate_id]
        if keep.merged_into_id or drop.merged_into_id:
            raise ConflictError("One of these leads was already merged.")
        if keep.anonymized_at or drop.anonymized_at:
            raise ConflictError("An anonymised lead cannot be merged.")
        carry_phone = (drop.phone_e164, drop.country_code) if keep.phone_e164 is None else None
        carry_email = drop.email if keep.email is None else None
        follow_up = drop.next_follow_up_at
        drop.merged_into_id = keep.id
        drop.version += 1
        await self.session.flush()  # frees the merged lead's phone before the survivor can take it
        if carry_phone and carry_phone[0]:
            keep.phone_e164, keep.country_code = carry_phone
        if carry_email:
            keep.email = carry_email
        if follow_up and (keep.next_follow_up_at is None or follow_up < keep.next_follow_up_at):
            keep.next_follow_up_at = follow_up
        keep.version += 1
        keep.activity_at = datetime.now(UTC)
        await self.repo.move_duplicates(org, drop.id, keep.id)
        await AudienceRepository(self.session).move_memberships(org, drop.id, keep.id)
        await CampaignRepository(self.session).move_memberships(org, drop.id, keep.id)
        await CampaignRepository(self.session).merge_consents(org, drop.id, keep.id)
        await self.repo.add_activities(
            [
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "lead_id": keep.id,
                    "type": "merge",
                    "actor_id": ctx.user.id,
                    "actor_label": ctx.user.name,
                    "detail": f"Merged {format_number(drop.lead_number)} into this lead",
                }
            ]
        )
        await self._audit(
            ctx,
            client,
            "Merged leads",
            f"{format_number(drop.lead_number)} into {format_number(keep.lead_number)}",
            keep.id,
        )
        await self.session.commit()
        return await self.detail(ctx, project_id, keep.id, include={"activities", "duplicates"})

    # --- export --------------------------------------------------------------------------------

    async def export(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        filters: LeadFilters,
    ) -> AsyncIterator[str]:
        """Check and audit first (a refused export streams nothing), then stream CSV in batches."""
        org = await self._project(ctx, project_id)
        viewer = self.viewer(ctx)
        filters = await self._audience(org, project_id, filters)
        used = [
            name
            for name in (
                "source_id", "sub_source_id", "campaign", "status", "qualification", "rating",
                "owner_id", "unassigned", "created_from", "created_to", "follow_up_due", "archived",
                "q", "list_id", "segment_id", "budget_min", "budget_max", "property_types",
                "purchase_timeline", "cities", "campaign_id",
            )
            if getattr(filters, name)
        ] + (["nri"] if filters.nri is not None else []) + [
            name for name in ("score_min", "score_max") if getattr(filters, name) is not None
        ]  # fmt: skip
        await self._audit(ctx, client, "Exported leads", "filters: " + (", ".join(used) or "none"))
        await self.session.commit()
        return self._export_rows(org, project_id, filters, viewer)

    async def _export_rows(
        self, org: uuid.UUID, project_id: uuid.UUID, filters: LeadFilters, viewer: Viewer
    ) -> AsyncIterator[str]:
        header = [
            "lead_number", "first_name", "last_name", "email", "phone", "status", "qualification",
            "rating", "budget", "property_types", "purchase_timeline", "city", "nri", "source",
            "sub_source", "campaign", "owner", "created_at",
        ]  # fmt: skip
        yield self._csv_line(header)
        sent = 0
        after: tuple[datetime, uuid.UUID] | None = None
        while sent < EXPORT_LIMIT:
            rows = await self.repo.export_batch(
                org,
                project_id,
                filters,
                viewer,
                after=after,
                limit=min(EXPORT_BATCH, EXPORT_LIMIT - sent),
            )
            if not rows:
                break
            out = io.StringIO()
            writer = csv.writer(out, lineterminator="\r\n")
            for r in rows:
                writer.writerow(
                    [
                        spreadsheet_safe(str(v)) if v is not None else ""
                        for v in (
                            format_number(r.lead_number), r.first_name, r.last_name, r.email,
                            r.phone, r.status, r.qualification_status, r.rating, r.budget,
                            ", ".join(r.property_types or []), r.purchase_timeline, r.city,
                            "yes" if r.nri else "no", r.source_name,
                            r.sub_source_name, r.campaign, r.owner_name, r.created_at.isoformat(),
                        )
                    ]
                )  # fmt: skip
            yield out.getvalue()
            sent += len(rows)
            after = (rows[-1].created_at, rows[-1].id)
            if len(rows) < EXPORT_BATCH:
                break

    @staticmethod
    def _csv_line(values: Iterable[str]) -> str:
        out = io.StringIO()
        csv.writer(out, lineterminator="\r\n").writerow(values)
        return out.getvalue()

    # --- import --------------------------------------------------------------------------------

    async def import_csv(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        *,
        raw: bytes,
        file_name: str,
        default_source_id: uuid.UUID | None,
        dry_run: bool,
        list_id: uuid.UUID | None = None,
    ) -> ImportReport:
        org = await self._project(ctx, project_id)
        if list_id is not None:
            if "marketing:campaign" not in ctx.permissions:
                raise ForbiddenError("You need permission to change lists to import into one.")
            if await AudienceRepository(self.session).list_one(org, project_id, list_id) is None:
                raise NotFoundError("List not found.")
        default_source = None
        if default_source_id is not None:
            default_source = await self.repo.source(org, default_source_id)
            if default_source is None or not default_source.is_active:
                raise UnprocessableError("The default source does not exist or is not active.")
        parsed = importer.parse_csv(raw)
        rows, issues = importer.check_rows(parsed, self.region)

        # Resolve source and sub-source names once each (unknown names are errors, not created).
        sources: dict[str, Any] = {}
        subs: dict[tuple[uuid.UUID, str], Any] = {}
        resolved: list[tuple[importer.ImportRow, uuid.UUID, uuid.UUID | None]] = []
        for row in rows:
            source = default_source
            if row.source:
                key = row.source.lower()
                if key not in sources:
                    sources[key] = await self.repo.source_by_name(org, row.source)
                source = sources[key]
                if source is None or not source.is_active:
                    issues.append(
                        ImportIssue(row=row.line, field="source", message="is not a known source")
                    )
                    continue
            if source is None:
                issues.append(
                    ImportIssue(
                        row=row.line,
                        field="source",
                        message="is required (or choose a default source)",
                    )
                )
                continue
            sub_id = None
            if row.sub_source:
                skey = (source.id, row.sub_source.lower())
                if skey not in subs:
                    subs[skey] = await self.repo.sub_source_by_name(org, source.id, row.sub_source)
                sub = subs[skey]
                if sub is None or not sub.is_active:
                    issues.append(
                        ImportIssue(
                            row=row.line, field="sub_source", message="is not a known sub-source"
                        )
                    )
                    continue
                sub_id = sub.id
            resolved.append((row, source.id, sub_id))
        issues.sort(key=lambda i: i.row)

        total = len(parsed)
        if issues:
            return await self._import_failed(
                ctx, org, project_id, file_name, default_source_id, total, issues, dry_run
            )

        if dry_run:
            phones = [r.phone_e164 for r, _, _ in resolved if r.phone_e164]
            existing = await self.repo.existing_phones(project_id, phones)
            seen: set[str] = set()
            duplicates = 0
            for phone in phones:
                if phone in existing or phone in seen:
                    duplicates += 1
                seen.add(phone)
            return ImportReport(
                import_id=None,
                dry_run=True,
                status="validated",
                total_rows=total,
                created=total - duplicates,
                duplicates=duplicates,
                errors=[],
            )

        record = await self.repo.add_import(
            organization_id=org,
            project_id=project_id,
            uploaded_by=ctx.user.id,
            file_name=file_name[:255],
            source_id=default_source_id,
            status="validated",
            total_rows=total,
        )
        created = duplicates = 0
        lead_ids: dict[uuid.UUID, None] = {}  # every person once, new or repeat, in file order
        for row, source_id, sub_id in resolved:
            result = await capture_lead(
                self.repo,
                CaptureCommand(
                    organization_id=org,
                    project_id=project_id,
                    via="import",
                    source_id=source_id,
                    sub_source_id=sub_id,
                    campaign=row.campaign,
                    first_name=row.first_name,
                    last_name=row.last_name,
                    email=row.email,
                    phone=row.phone,
                    created_by=ctx.user.id,
                    actor_id=ctx.user.id,
                    actor_label=ctx.user.name,
                    default_region=self.region,
                    import_id=record.id,
                    extras={
                        "description": row.description,
                        "budget": row.budget,
                        "property_types": list(row.property_types),
                        "purchase_timeline": row.purchase_timeline,
                        "city": row.city,
                        "nri": row.nri,
                    },
                ),
            )
            lead_ids[result.lead_id] = None
            if result.outcome == "created":
                created += 1
            else:
                duplicates += 1
        list_added = list_already = 0
        if list_id is not None and lead_ids:
            audiences = AudienceRepository(self.session)
            list_added = await audiences.add_members(
                org, project_id, list_id, list(lead_ids), ctx.user.id
            )
            list_already = len(lead_ids) - list_added
            if list_added:
                await audiences.touch_list(list_id)
        record.status, record.created_count, record.duplicate_count = (
            "completed",
            created,
            duplicates,
        )
        record.completed_at = datetime.now(UTC)
        await self._audit(
            ctx,
            client,
            "Imported leads",
            f"{created} created, {duplicates} repeat, import {record.id}"
            + (f", {list_added} added to a list" if list_id is not None else ""),
        )
        await self.session.commit()
        return ImportReport(
            import_id=record.id,
            dry_run=False,
            status="completed",
            total_rows=total,
            created=created,
            duplicates=duplicates,
            errors=[],
            list_added=list_added,
            list_already=list_already,
        )

    async def _import_failed(
        self,
        ctx: AuthContext,
        org: uuid.UUID,
        project_id: uuid.UUID,
        file_name: str,
        source_id: uuid.UUID | None,
        total: int,
        issues: list[ImportIssue],
        dry_run: bool,
    ) -> ImportReport:
        if dry_run:
            return ImportReport(
                import_id=None, dry_run=True, status="validated", total_rows=total,
                created=0, duplicates=0, errors=issues[:500],
            )  # fmt: skip
        record = await self.repo.add_import(
            organization_id=org,
            project_id=project_id,
            uploaded_by=ctx.user.id,
            file_name=file_name[:255],
            source_id=source_id,
            status="failed",
            total_rows=total,
            error_count=len(issues),
            completed_at=datetime.now(UTC),
        )
        await self.repo.add_import_errors(
            record.id,
            [
                {"row_number": i.row, "field": i.field, "message": i.message[:300]}
                for i in issues[:500]
            ],
        )
        await self.session.commit()
        return ImportReport(
            import_id=record.id, dry_run=False, status="failed", total_rows=total,
            created=0, duplicates=0, errors=issues[:500],
        )  # fmt: skip

    async def get_import(
        self, ctx: AuthContext, project_id: uuid.UUID, import_id: uuid.UUID
    ) -> ImportReport:
        org = await self._project(ctx, project_id)
        record = await self.repo.get_import(org, project_id, import_id)
        if record is None:
            raise NotFoundError("Import not found.")
        errors = await self.repo.import_errors(record.id, 500)
        return ImportReport(
            import_id=record.id,
            dry_run=False,
            status=record.status,
            total_rows=record.total_rows,
            created=record.created_count,
            duplicates=record.duplicate_count,
            errors=[
                ImportIssue(row=e.row_number, field=e.field, message=e.message) for e in errors
            ],
        )

    async def send_email(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        data: LeadEmailCreate,
        mailer: EmailSender,
    ) -> ActivityOut:
        org = await self._project(ctx, project_id)
        lead = await self.repo.lock_for_update(org, project_id, lead_id, self.viewer(ctx))
        if lead is None or lead.merged_into_id is not None:
            raise NotFoundError("Lead not found.")
        if lead.anonymized_at is not None:
            raise ConflictError("An anonymised lead cannot be emailed.")
        if not lead.email:
            raise UnprocessableError("Lead has no email address.")
        detail = f"Subject: {data.subject}\n{data.body}"[:1000]
        row_id = uuid.uuid4()
        await self.repo.add_activities(
            [
                {
                    "id": row_id,
                    "organization_id": org,
                    "lead_id": lead.id,
                    "type": "email",
                    "actor_id": ctx.user.id,
                    "actor_label": ctx.user.name,
                    "detail": detail,
                }
            ]
        )
        lead.activity_at = datetime.now(UTC)
        await self.session.commit()
        await mailer.send(Email(to=lead.email, subject=data.subject, text=data.body))
        activity = next(a for a in await self.repo.activities(org, lead.id, 5) if a.id == row_id)
        return activity_out(activity)

    async def _visible_lead(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> tuple[uuid.UUID, Lead]:
        org = await self._project(ctx, project_id)
        lead = await self.repo.get_lead(org, project_id, lead_id, self.viewer(ctx))
        if lead is None or lead.merged_into_id is not None:
            raise NotFoundError("Lead not found.")
        return org, lead

    async def list_documents(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> list[LeadDocumentOut]:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        rows = await self.repo.list_documents(org, lead.id)
        return [
            LeadDocumentOut(
                id=r.id,
                lead_id=r.lead_id,
                file_name=r.file_name,
                content_type=r.content_type,
                size_bytes=r.size_bytes,
                uploaded_by=r.uploaded_by,
                uploaded_by_name=r.uploaded_by_name,
                created_at=r.created_at,
            )
            for r in rows
        ]

    async def upload_document(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        upload: Upload,
        storage: FileStorage,
    ) -> LeadDocumentOut:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        if lead.anonymized_at is not None:
            raise ConflictError("An anonymised lead cannot be changed.")
        data, content_type, sha256 = await read_bounded(
            upload,
            max_bytes=MAX_FILE_BYTES,
            allowed=("application/pdf", "image/png", "image/jpeg"),
        )
        key = new_key(org)
        await storage.put(key, data)
        doc = LeadDocument(
            id=uuid.uuid4(),
            organization_id=org,
            project_id=project_id,
            lead_id=lead.id,
            file_name=display_name(upload.filename),
            content_type=content_type,
            size_bytes=len(data),
            storage_key=key,
            sha256=sha256,
            uploaded_by=ctx.user.id,
        )
        await self.repo.add_document(doc)
        try:
            await self.session.commit()
        except Exception:
            await storage.delete(key)
            raise
        return LeadDocumentOut(
            id=doc.id,
            lead_id=doc.lead_id,
            file_name=doc.file_name,
            content_type=doc.content_type,
            size_bytes=doc.size_bytes,
            uploaded_by=doc.uploaded_by,
            uploaded_by_name=ctx.user.name,
            created_at=doc.created_at,
        )

    async def download_document(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        document_id: uuid.UUID,
        storage: FileStorage,
    ) -> tuple[LeadDocument, AsyncIterator[bytes]]:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        doc = await self.repo.get_document(org, lead.id, document_id)
        if doc is None:
            raise NotFoundError("Document not found.")
        return doc, storage.stream(doc.storage_key)

    async def delete_document(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        document_id: uuid.UUID,
        storage: FileStorage,
    ) -> None:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        doc = await self.repo.get_document(org, lead.id, document_id)
        if doc is None:
            raise NotFoundError("Document not found.")
        key = doc.storage_key
        await self.repo.delete_document(doc)
        await self.session.commit()
        await storage.delete(key)

    async def get_insights(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> LeadInsightsOut:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        activities = await self.repo.activities(org, lead.id, 200)
        outreach = await self.repo.list_outreach_for_lead(org, lead.id, 10)
        profile = lead.profile or {}
        professional = [
            str(v).strip()
            for v in (profile.get("designation"), profile.get("company"))
            if isinstance(v, str) and v.strip()
        ]
        counts: Counter[str] = Counter(a.type for a in activities)
        words: Counter[str] = Counter()
        for a in activities:
            if a.type in ("note", "call", "email", "follow_up") and a.detail:
                for token in re.findall(r"[a-zA-Z]{4,}", a.detail.lower()):
                    if token not in _STOP_WORDS:
                        words[token] += 1
        keywords = [LeadKeyword(word=w, count=c) for w, c in words.most_common(12)]
        latest_bot = next(
            (
                f"[{m.channel.upper()} · {m.status}] {m.subject or m.body or ''}".strip()
                for m in outreach
                if (m.subject or m.body)
            ),
            None,
        )
        return LeadInsightsOut(
            professional=professional,
            salary=lead.annual_income,
            keywords=keywords,
            activity_counts=dict(counts),
            bot_summary=latest_bot,
        )

    async def draft_message(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        channel: Literal["whatsapp", "email"],
    ) -> DraftMessageOut:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        project = (await self.repo.project_name(org, project_id)) or "our project"
        name = (lead.first_name or "there").strip()
        interest = ", ".join(lead.property_types) if lead.property_types else "our homes"
        if channel == "whatsapp":
            body = (
                f"Hi {name}, thanks for your enquiry about {interest} at {project}. "
                "Would you like to schedule a site visit this week?"
            )
            return DraftMessageOut(channel="whatsapp", subject=None, body=body)
        subject = f"Your enquiry about {project}"
        body = (
            f"Dear {name},\n\n"
            f"Thank you for your interest in {interest} at {project}. "
            "We would be glad to share floor plans, pricing details, and arrange a site visit "
            "at your convenience.\n\n"
            f"Regards,\n{ctx.user.name}"
        )
        return DraftMessageOut(channel="email", subject=subject, body=body)

    async def list_bot_conversations(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> list[BotConversationItem]:
        org, lead = await self._visible_lead(ctx, project_id, lead_id)
        rows = await self.repo.list_outreach_for_lead(org, lead.id, 50)
        return [
            BotConversationItem(
                id=r.id,
                channel=r.channel,
                status=r.status,
                subject=r.subject,
                body=r.body or "",
                created_at=r.created_at,
            )
            for r in rows
        ]


_STOP_WORDS = frozenset(
    {
        "that",
        "this",
        "with",
        "from",
        "have",
        "will",
        "your",
        "about",
        "they",
        "their",
        "were",
        "been",
        "what",
        "when",
        "where",
        "which",
        "would",
        "could",
        "should",
        "subject",
        "call",
        "lead",
        "note",
    }
)
