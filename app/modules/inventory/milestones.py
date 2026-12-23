"""Construction milestones: configurable Tower & Unit templates (S19), 3-date tracking
(Baseline / Revised Forecast / Actual), Construction submission, Verification & Approval Queue
(S20), and atomic ``milestone.approved`` domain event publication (T4).

Preserves the existing sequential ``/milestones`` tower progress workflow.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.errors import ConflictError, ErrorResponse, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import (
    AuthContext,
    ClientDep,
    ClientInfo,
    CurrentAuth,
    record_audit,
    require_permission,
)
from app.modules.automations.interface import publish_domain_event
from app.modules.inventory.milestone_models import (
    MilestoneTemplate,
    MilestoneTemplateItem,
    UnitMilestone,
)
from app.modules.inventory.models import ConstructionMilestone, Unit

MilestoneStatus = Literal["yet_to_start", "in_progress", "completed"]
UnitMilestoneStatus = Literal["yet_to_start", "in_progress", "submitted", "approved", "rejected"]
MilestoneTriggerType = Literal[
    "booking",
    "date",
    "tower_construction",
    "unit_construction",
    "registration_handover",
]
MilestoneApprovalStatus = Literal["pending", "submitted", "approved", "rejected"]
MAX_PER_TOWER = 60


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MilestoneCreate(Strict):
    tower_id: uuid.UUID
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    code: str | None = Field(default=None, max_length=20)
    trigger_type: MilestoneTriggerType = "tower_construction"
    baseline_date: date | None = None
    revised_forecast_date: date | None = None


class MilestoneUpdate(Strict):
    status: MilestoneStatus


class MilestoneDatesUpdate(Strict):
    baseline_date: date | None = None
    revised_forecast_date: date | None = None


class MilestoneSubmitRequest(Strict):
    evidence_doc_ids: list[str] = Field(default_factory=list, max_length=20)
    notes: str | None = Field(default=None, max_length=500)


class MilestoneApproveRequest(Strict):
    actual_approved_date: date | None = None
    notes: str | None = Field(default=None, max_length=500)


class MilestoneRejectRequest(Strict):
    reason: str = Field(min_length=3, max_length=500)


class MilestoneOut(BaseModel):
    id: uuid.UUID
    tower_id: uuid.UUID
    seq: int
    code: str | None = None
    name: str
    trigger_type: MilestoneTriggerType = "tower_construction"
    status: MilestoneStatus
    completed_at: datetime | None
    baseline_date: date | None = None
    revised_forecast_date: date | None = None
    actual_approved_date: date | None = None
    approval_status: MilestoneApprovalStatus = "pending"
    submitted_at: datetime | None = None
    verified_at: datetime | None = None
    rejection_reason: str | None = None
    evidence_doc_ids: list[str] = Field(default_factory=list)
    # True while the step before it is not completed: it cannot be started yet.
    locked: bool
    # The name of the step it waits for, when it is locked.
    opens_after: str | None


class MilestoneProgress(BaseModel):
    total: int
    completed: int
    in_progress: int
    yet_to_start: int
    percent: int
    last_completed: str | None
    in_progress_name: str | None
    up_next: str | None


class MilestoneReport(BaseModel):
    progress: MilestoneProgress
    items: list[MilestoneOut]


class TemplateItemIn(Strict):
    code: str = Field(min_length=1, max_length=20)
    name: str = Field(min_length=1, max_length=120)
    trigger_type: MilestoneTriggerType
    default_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    due_in_days: int = Field(default=7, ge=0, le=3650)
    requires_evidence: bool = True
    slab_number: int | None = Field(default=None, ge=1, le=250)


class TemplateItemOut(BaseModel):
    id: uuid.UUID
    seq: int
    code: str
    name: str
    trigger_type: str
    default_percent: Decimal
    due_in_days: int
    requires_evidence: bool
    slab_number: int | None


class TemplateCreate(Strict):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    total_slabs: int = Field(default=0, ge=0, le=250)
    is_default: bool = False
    items: list[TemplateItemIn] = Field(min_length=1, max_length=60)


class TemplateUpdate(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    total_slabs: int | None = Field(default=None, ge=0, le=250)
    is_default: bool | None = None
    items: list[TemplateItemIn] | None = Field(default=None, min_length=1, max_length=60)


class TemplateSeedRequest(Strict):
    name: str = Field(default="Standard 12-Stage Tower Schedule", min_length=1, max_length=120)
    total_slabs: int = Field(default=18, ge=4, le=250)
    slab_checkpoints: list[int] | None = Field(default=None, min_length=1, max_length=10)
    is_default: bool = True


class TemplateOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    description: str
    total_slabs: int
    is_default: bool
    items: list[TemplateItemOut]
    created_at: datetime
    updated_at: datetime


class ApplyTemplateRequest(Strict):
    tower_id: uuid.UUID
    start_date: date | None = None
    replace_existing: bool = False


class AddMissingRequest(Strict):
    """Keep every step the tower has and add only the template's steps it lacks (safe to repeat)."""

    tower_id: uuid.UUID
    start_date: date | None = None


class ApplyTemplateOut(BaseModel):
    tower_id: uuid.UUID
    tower_milestones_created: int
    unit_milestones_created: int
    report: MilestoneReport


class UnitMilestoneOut(BaseModel):
    id: uuid.UUID
    tower_id: uuid.UUID
    unit_id: uuid.UUID
    unit_number: str | None = None
    seq: int
    code: str
    name: str
    trigger_type: str
    status: UnitMilestoneStatus
    baseline_date: date | None
    revised_forecast_date: date | None
    actual_approved_date: date | None
    submitted_at: datetime | None
    verified_at: datetime | None
    rejection_reason: str | None
    evidence_doc_ids: list[str]


class ApprovalQueueItem(BaseModel):
    id: uuid.UUID
    scope: Literal["tower", "unit"]
    tower_id: uuid.UUID
    tower_name: str
    unit_id: uuid.UUID | None = None
    unit_number: str | None = None
    code: str | None = None
    name: str
    trigger_type: str
    approval_status: str
    baseline_date: date | None
    revised_forecast_date: date | None
    actual_approved_date: date | None
    submitted_at: datetime | None
    verified_at: datetime | None
    rejection_reason: str | None
    evidence_doc_ids: list[str]


def _report(rows: list[ConstructionMilestone]) -> MilestoneReport:
    items: list[MilestoneOut] = []
    for i, m in enumerate(rows):
        before = rows[i - 1] if i else None
        locked = before is not None and before.status != "completed"
        items.append(
            MilestoneOut(
                id=m.id,
                tower_id=m.tower_id,
                seq=m.seq,
                code=m.code,
                name=m.name,
                trigger_type=m.trigger_type,
                status=m.status,
                completed_at=m.completed_at,
                baseline_date=m.baseline_date,
                revised_forecast_date=m.revised_forecast_date,
                actual_approved_date=m.actual_approved_date,
                approval_status=m.approval_status,
                submitted_at=m.submitted_at,
                verified_at=m.verified_at,
                rejection_reason=m.rejection_reason,
                evidence_doc_ids=list(m.evidence_doc_ids or []),
                locked=locked,
                opens_after=before.name if locked and before is not None else None,
            )
        )
    done = [m for m in rows if m.status == "completed"]
    running = next((m for m in rows if m.status == "in_progress"), None)
    waiting = next(
        (o for o in items if o.status == "yet_to_start" and not o.locked),
        None,
    )
    total = len(rows)
    return MilestoneReport(
        progress=MilestoneProgress(
            total=total,
            completed=len(done),
            in_progress=sum(1 for m in rows if m.status == "in_progress"),
            yet_to_start=sum(1 for m in rows if m.status == "yet_to_start"),
            percent=round(len(done) * 100 / total) if total else 0,
            last_completed=max(done, key=lambda m: m.seq).name if done else None,
            in_progress_name=running.name if running else None,
            up_next=waiting.name if waiting else None,
        ),
        items=items,
    )


def _template_out(tpl: MilestoneTemplate, items: list[MilestoneTemplateItem]) -> TemplateOut:
    return TemplateOut(
        id=tpl.id,
        project_id=tpl.project_id,
        name=tpl.name,
        description=tpl.description,
        total_slabs=tpl.total_slabs,
        is_default=tpl.is_default,
        items=[
            TemplateItemOut(
                id=it.id,
                seq=it.seq,
                code=it.code,
                name=it.name,
                trigger_type=it.trigger_type,
                default_percent=it.default_percent,
                due_in_days=it.due_in_days,
                requires_evidence=it.requires_evidence,
                slab_number=it.slab_number,
            )
            for it in sorted(items, key=lambda x: x.seq)
        ],
        created_at=tpl.created_at,
        updated_at=tpl.updated_at,
    )


class MilestoneService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": project_id, "o": ctx.organization.id},
        )
        if found is None:
            raise NotFoundError("Project not found.")

    async def _tower(self, ctx: AuthContext, project_id: uuid.UUID, tower_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM towers WHERE id = :t AND project_id = :p AND organization_id = :o"),
            {"t": tower_id, "p": project_id, "o": ctx.organization.id},
        )
        if found is None:
            raise NotFoundError("Tower not found.")

    async def _rows(
        self, org: uuid.UUID, tower_id: uuid.UUID, *, lock: bool = False
    ) -> list[ConstructionMilestone]:
        statement = (
            select(ConstructionMilestone)
            .where(
                ConstructionMilestone.organization_id == org,
                ConstructionMilestone.tower_id == tower_id,
            )
            .order_by(ConstructionMilestone.seq)
        )
        if lock:
            statement = statement.with_for_update()
        return list(await self.session.scalars(statement))

    async def report(
        self, ctx: AuthContext, project_id: uuid.UUID, tower_id: uuid.UUID
    ) -> MilestoneReport:
        await self._tower(ctx, project_id, tower_id)
        return _report(await self._rows(ctx.organization.id, tower_id))

    async def add(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: MilestoneCreate
    ) -> MilestoneReport:
        await self._tower(ctx, project_id, data.tower_id)
        org = ctx.organization.id
        rows = await self._rows(org, data.tower_id, lock=True)
        if len(rows) >= MAX_PER_TOWER:
            raise ConflictError(f"A tower can have at most {MAX_PER_TOWER} milestones.")
        seq = (max((m.seq for m in rows), default=0)) + 1
        forecast = data.revised_forecast_date or data.baseline_date
        self.session.add(
            ConstructionMilestone(
                organization_id=org,
                project_id=project_id,
                tower_id=data.tower_id,
                seq=seq,
                code=data.code or f"M{seq:02d}",
                name=data.name,
                trigger_type=data.trigger_type,
                baseline_date=data.baseline_date,
                revised_forecast_date=forecast,
            )
        )
        await self.session.flush()
        await self._audit(ctx, client, "Added construction milestone", data.name)
        await self.session.commit()
        return _report(await self._rows(org, data.tower_id))

    async def move(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneUpdate,
    ) -> MilestoneReport:
        """Start, complete, or take a step back. A step cannot start before the one ahead of it is
        completed, and a completed step can only reopen while nothing after it has started."""
        org = ctx.organization.id
        tower_id = await self.session.scalar(
            select(ConstructionMilestone.tower_id).where(
                ConstructionMilestone.id == milestone_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.organization_id == org,
            )
        )
        if tower_id is None:
            raise NotFoundError("Milestone not found.")
        rows = await self._rows(org, tower_id, lock=True)
        index = next(i for i, m in enumerate(rows) if m.id == milestone_id)
        m = rows[index]
        before = rows[index - 1] if index else None
        after = rows[index + 1] if index + 1 < len(rows) else None
        target = data.status
        if target == m.status:
            raise ConflictError(f"This milestone is already {target.replace('_', ' ')}.")
        if target == "in_progress" and m.status == "yet_to_start":
            if before is not None and before.status != "completed":
                raise ConflictError(f'It opens once "{before.name}" is completed.')
        elif target == "completed" and m.status == "in_progress":
            now = datetime.now(UTC)
            m.completed_at = now
            if m.actual_approved_date is None:
                m.actual_approved_date = now.date()
        elif target == "yet_to_start" and m.status == "in_progress":
            pass
        elif target == "in_progress" and m.status == "completed":
            if after is not None and after.status != "yet_to_start":
                raise ConflictError(f'"{after.name}" has already started.')
            m.completed_at = None
            m.actual_approved_date = None
            if m.approval_status == "approved":
                m.approval_status = "pending"
        else:
            raise ConflictError(
                f"A milestone that is {m.status.replace('_', ' ')} cannot become "
                f"{target.replace('_', ' ')}."
            )
        m.status = target
        m.updated_at = func.now()
        await self.session.flush()
        await self._audit(ctx, client, f"Milestone {target.replace('_', ' ')}", f"{m.name}")
        await self.session.commit()
        return _report(await self._rows(org, tower_id))

    async def update_dates(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneDatesUpdate,
    ) -> MilestoneReport:
        org = ctx.organization.id
        m = await self.session.scalar(
            select(ConstructionMilestone)
            .where(
                ConstructionMilestone.id == milestone_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.organization_id == org,
            )
            .with_for_update()
        )
        if m is None:
            raise NotFoundError("Milestone not found.")
        if m.approval_status == "approved":
            raise ConflictError(
                "Approved milestones cannot have baseline or forecast dates altered."
            )
        if "baseline_date" in data.model_fields_set:
            m.baseline_date = data.baseline_date
        if "revised_forecast_date" in data.model_fields_set:
            m.revised_forecast_date = data.revised_forecast_date
        m.updated_at = func.now()
        await self._audit(ctx, client, "Updated milestone dates", m.name)
        await self.session.commit()
        return _report(await self._rows(org, m.tower_id))

    async def submit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneSubmitRequest,
    ) -> MilestoneReport:
        org = ctx.organization.id
        m = await self.session.scalar(
            select(ConstructionMilestone)
            .where(
                ConstructionMilestone.id == milestone_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.organization_id == org,
            )
            .with_for_update()
        )
        if m is None:
            raise NotFoundError("Milestone not found.")
        if m.approval_status == "approved":
            raise ConflictError("This milestone is already approved.")
        await self._require_evidence_if_configured(m.template_item_id, data.evidence_doc_ids)
        now = datetime.now(UTC)
        m.approval_status = "submitted"
        m.submitted_by = ctx.user.id
        m.submitted_at = now
        m.rejection_reason = None
        m.evidence_doc_ids = list(data.evidence_doc_ids)
        if m.status == "yet_to_start":
            m.status = "in_progress"
        m.updated_at = now
        await self._audit(ctx, client, "Submitted milestone for verification", m.name)
        await self.session.commit()
        return _report(await self._rows(org, m.tower_id))

    async def approve(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneApproveRequest,
    ) -> MilestoneReport:
        org = ctx.organization.id
        m = await self.session.scalar(
            select(ConstructionMilestone)
            .where(
                ConstructionMilestone.id == milestone_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.organization_id == org,
            )
            .with_for_update()
        )
        if m is None:
            raise NotFoundError("Milestone not found.")
        if m.approval_status == "approved":
            raise ConflictError("This milestone is already approved.")
        await self._require_evidence_if_configured(
            m.template_item_id, list(m.evidence_doc_ids or [])
        )
        now = datetime.now(UTC)
        approved_date = data.actual_approved_date or now.date()
        m.approval_status = "approved"
        m.status = "completed"
        m.completed_at = m.completed_at or now
        m.actual_approved_date = approved_date
        m.verified_by = ctx.user.id
        m.verified_at = now
        m.rejection_reason = None
        m.updated_at = now
        await publish_domain_event(
            self.session,
            org_id=org,
            project_id=project_id,
            event_type="milestone.approved",
            entity_type="construction_milestone",
            entity_id=m.id,
            payload={
                "scope": "tower",
                "tower_id": str(m.tower_id),
                "milestone_id": str(m.id),
                "template_item_id": str(m.template_item_id) if m.template_item_id else None,
                "code": m.code,
                "name": m.name,
                "trigger_type": m.trigger_type,
                "actual_approved_date": approved_date.isoformat(),
            },
        )
        await self._audit(ctx, client, "Approved construction milestone", m.name)
        await self.session.commit()
        return _report(await self._rows(org, m.tower_id))

    async def reject(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneRejectRequest,
    ) -> MilestoneReport:
        org = ctx.organization.id
        m = await self.session.scalar(
            select(ConstructionMilestone)
            .where(
                ConstructionMilestone.id == milestone_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.organization_id == org,
            )
            .with_for_update()
        )
        if m is None:
            raise NotFoundError("Milestone not found.")
        if m.approval_status == "approved":
            raise ConflictError("An approved milestone cannot be rejected.")
        now = datetime.now(UTC)
        m.approval_status = "rejected"
        m.verified_by = ctx.user.id
        m.verified_at = now
        m.rejection_reason = data.reason
        m.updated_at = now
        await self._audit(
            ctx, client, "Rejected construction milestone", f"{m.name}: {data.reason}"
        )
        await self.session.commit()
        return _report(await self._rows(org, m.tower_id))

    # --- templates (S19) ------------------------------------------------------------------------

    async def list_templates(self, ctx: AuthContext, project_id: uuid.UUID) -> list[TemplateOut]:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        tpls = list(
            await self.session.scalars(
                select(MilestoneTemplate)
                .where(
                    MilestoneTemplate.organization_id == org,
                    MilestoneTemplate.project_id == project_id,
                )
                .order_by(MilestoneTemplate.is_default.desc(), MilestoneTemplate.name)
            )
        )
        if not tpls:
            return []
        items = list(
            await self.session.scalars(
                select(MilestoneTemplateItem)
                .where(
                    MilestoneTemplateItem.organization_id == org,
                    MilestoneTemplateItem.template_id.in_([t.id for t in tpls]),
                )
                .order_by(MilestoneTemplateItem.seq)
            )
        )
        by_tpl: dict[uuid.UUID, list[MilestoneTemplateItem]] = {t.id: [] for t in tpls}
        for it in items:
            by_tpl[it.template_id].append(it)
        return [_template_out(t, by_tpl[t.id]) for t in tpls]

    async def _write_template_items(
        self, org: uuid.UUID, template_id: uuid.UUID, items: list[TemplateItemIn]
    ) -> list[MilestoneTemplateItem]:
        codes = [it.code.upper() for it in items]
        if len(codes) != len(set(codes)):
            raise UnprocessableError("Duplicate milestone item code inside template.")
        rows: list[MilestoneTemplateItem] = []
        for seq, it in enumerate(items, start=1):
            row = MilestoneTemplateItem(
                organization_id=org,
                template_id=template_id,
                seq=seq,
                code=it.code,
                name=it.name,
                trigger_type=it.trigger_type,
                default_percent=it.default_percent,
                due_in_days=it.due_in_days,
                requires_evidence=it.requires_evidence,
                slab_number=it.slab_number,
            )
            self.session.add(row)
            rows.append(row)
        return rows

    async def create_template(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: TemplateCreate
    ) -> TemplateOut:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        existing = await self.session.scalar(
            select(MilestoneTemplate.id).where(
                MilestoneTemplate.organization_id == org,
                MilestoneTemplate.project_id == project_id,
                func.lower(MilestoneTemplate.name) == data.name.lower(),
            )
        )
        if existing is not None:
            raise ConflictError("A milestone template with this name already exists.")
        tpl = MilestoneTemplate(
            organization_id=org,
            project_id=project_id,
            name=data.name,
            description=data.description,
            total_slabs=data.total_slabs,
            is_default=data.is_default,
            created_by=ctx.user.id,
        )
        self.session.add(tpl)
        await self.session.flush()
        items = await self._write_template_items(org, tpl.id, data.items)
        await self._audit(ctx, client, "Created milestone template", tpl.name)
        await self.session.commit()
        return _template_out(tpl, items)

    async def seed_default_template(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: TemplateSeedRequest
    ) -> TemplateOut:
        """Build a configurable M01-M12 construction & payment template using the tower's actual
        slab count (e.g. 18, 30, 72, 120 — never hardcoded)."""
        n = data.total_slabs
        slabs = data.slab_checkpoints or [
            max(1, round(n * 0.25)),
            max(2, round(n * 0.50)),
            max(3, round(n * 0.75)),
            n,
        ]
        slabs = sorted(dict.fromkeys(min(n, max(1, s)) for s in slabs))
        items: list[TemplateItemIn] = [
            TemplateItemIn(
                code="M01",
                name="Booking Token Confirmation",
                trigger_type="booking",
                default_percent=Decimal("10.00"),
                due_in_days=7,
                requires_evidence=False,
            ),
            TemplateItemIn(
                code="M02",
                name="Agreement Execution",
                trigger_type="date",
                default_percent=Decimal("10.00"),
                due_in_days=21,
                requires_evidence=False,
            ),
            TemplateItemIn(
                code="M03",
                name="Excavation & Foundation",
                trigger_type="tower_construction",
                default_percent=Decimal("10.00"),
                due_in_days=45,
            ),
            TemplateItemIn(
                code="M04",
                name="Plinth & Basement Completion",
                trigger_type="tower_construction",
                default_percent=Decimal("10.00"),
                due_in_days=90,
            ),
        ]
        slab_codes = ["M05", "M06", "M07", "M08"]
        for idx, slab_num in enumerate(slabs):
            code = slab_codes[idx] if idx < len(slab_codes) else f"M{idx + 5:02d}"
            items.append(
                TemplateItemIn(
                    code=code,
                    name=f"Slab {slab_num} Casting (of {n})",
                    trigger_type="tower_construction",
                    default_percent=Decimal("10.00"),
                    due_in_days=120 + idx * 45,
                    slab_number=slab_num,
                )
            )
        items.extend(
            [
                TemplateItemIn(
                    code="M09",
                    name="Brickwork & Internal Flooring (Unit)",
                    trigger_type="unit_construction",
                    default_percent=Decimal("10.00"),
                    due_in_days=300,
                ),
                TemplateItemIn(
                    code="M10",
                    name="Internal Plaster, Painting & MEP (Unit)",
                    trigger_type="unit_construction",
                    default_percent=Decimal("5.00"),
                    due_in_days=345,
                ),
                TemplateItemIn(
                    code="M11",
                    name="External Elevation & Finishing",
                    trigger_type="tower_construction",
                    default_percent=Decimal("3.00"),
                    due_in_days=380,
                ),
                TemplateItemIn(
                    code="M12",
                    name="Final Finishing, OC & Handover",
                    trigger_type="registration_handover",
                    default_percent=Decimal("2.00"),
                    due_in_days=420,
                ),
            ]
        )
        return await self.create_template(
            ctx,
            client,
            project_id,
            TemplateCreate(
                name=data.name,
                description=f"Configurable {n}-slab tower & unit schedule",
                total_slabs=n,
                is_default=data.is_default,
                items=items,
            ),
        )

    async def update_template(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        template_id: uuid.UUID,
        data: TemplateUpdate,
    ) -> TemplateOut:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        tpl = await self.session.scalar(
            select(MilestoneTemplate)
            .where(
                MilestoneTemplate.id == template_id,
                MilestoneTemplate.project_id == project_id,
                MilestoneTemplate.organization_id == org,
            )
            .with_for_update()
        )
        if tpl is None:
            raise NotFoundError("Milestone template not found.")
        if data.name is not None:
            tpl.name = data.name
        if data.description is not None:
            tpl.description = data.description
        if data.total_slabs is not None:
            tpl.total_slabs = data.total_slabs
        if data.is_default is not None:
            tpl.is_default = data.is_default
        if data.items is not None:
            await self.session.execute(
                delete(MilestoneTemplateItem).where(MilestoneTemplateItem.template_id == tpl.id)
            )
            items = await self._write_template_items(org, tpl.id, data.items)
        else:
            items = list(
                await self.session.scalars(
                    select(MilestoneTemplateItem).where(MilestoneTemplateItem.template_id == tpl.id)
                )
            )
        await self._audit(ctx, client, "Updated milestone template", tpl.name)
        await self.session.commit()
        return _template_out(tpl, items)

    async def delete_template(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, template_id: uuid.UUID
    ) -> None:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        tpl = await self.session.scalar(
            select(MilestoneTemplate).where(
                MilestoneTemplate.id == template_id,
                MilestoneTemplate.project_id == project_id,
                MilestoneTemplate.organization_id == org,
            )
        )
        if tpl is None:
            raise NotFoundError("Milestone template not found.")
        name = tpl.name
        await self.session.delete(tpl)
        await self._audit(ctx, client, "Deleted milestone template", name)
        await self.session.commit()

    async def apply_template(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        template_id: uuid.UUID,
        data: ApplyTemplateRequest,
        *,
        add_missing: bool = False,
    ) -> ApplyTemplateOut:
        await self._tower(ctx, project_id, data.tower_id)
        org = ctx.organization.id
        tpl = await self.session.scalar(
            select(MilestoneTemplate).where(
                MilestoneTemplate.id == template_id,
                MilestoneTemplate.project_id == project_id,
                MilestoneTemplate.organization_id == org,
            )
        )
        if tpl is None:
            raise NotFoundError("Milestone template not found.")
        tpl_items = list(
            await self.session.scalars(
                select(MilestoneTemplateItem)
                .where(
                    MilestoneTemplateItem.organization_id == org,
                    MilestoneTemplateItem.template_id == tpl.id,
                )
                .order_by(MilestoneTemplateItem.seq)
            )
        )
        existing_tower = await self._rows(org, data.tower_id, lock=True)
        existing_units = list(
            await self.session.scalars(
                select(UnitMilestone)
                .where(
                    UnitMilestone.organization_id == org, UnitMilestone.tower_id == data.tower_id
                )
                .order_by(UnitMilestone.unit_id, UnitMilestone.seq)
                .with_for_update()
            )
        )
        if data.replace_existing and add_missing:
            raise UnprocessableError("Choose add_missing or replace_existing, not both.")
        has_any = bool(existing_tower or existing_units)
        if has_any and not (data.replace_existing or add_missing):
            raise ConflictError(
                "The tower already has milestones. Use the add-missing call to add only the"
                " steps it lacks, or replace_existing=true to start again."
            )
        if has_any and data.replace_existing:
            if any(
                m.approval_status == "approved" or m.status == "completed" for m in existing_tower
            ) or any(
                u.status == "completed" or u.actual_approved_date is not None or u.verified_at
                for u in existing_units
            ):
                raise ConflictError(
                    "Cannot replace milestones after steps are completed or approved."
                )
            linked = await self.session.scalar(
                text(
                    "SELECT 1 FROM payment_milestone_mappings WHERE organization_id = :o"
                    " AND milestone_id = ANY(CAST(:ids AS uuid[])) LIMIT 1"
                ),
                {"o": org, "ids": [m.id for m in existing_tower] + [u.id for u in existing_units]},
            )
            if linked is not None:
                raise ConflictError(
                    "Some milestones are used by payment rules. Remove those rules first, or send"
                    " the add-missing call to keep them and add what is missing."
                )
            await self.session.execute(
                delete(ConstructionMilestone).where(ConstructionMilestone.tower_id == data.tower_id)
            )
            await self.session.execute(
                delete(UnitMilestone).where(UnitMilestone.tower_id == data.tower_id)
            )
            await self.session.flush()
            existing_tower, existing_units = [], []

        tower_items = [it for it in tpl_items if it.trigger_type != "unit_construction"]
        unit_items = [it for it in tpl_items if it.trigger_type == "unit_construction"]

        base_start = data.start_date
        have_codes = {m.code for m in existing_tower}
        next_seq = max((m.seq for m in existing_tower), default=0)
        made_tower = 0
        for it in tower_items:
            if it.code in have_codes:  # a step the tower already has is kept as it is
                continue
            next_seq += 1
            made_tower += 1
            target_date = (base_start + timedelta(days=it.due_in_days)) if base_start else None
            self.session.add(
                ConstructionMilestone(
                    organization_id=org,
                    project_id=project_id,
                    tower_id=data.tower_id,
                    template_item_id=it.id,
                    seq=next_seq,
                    code=it.code,
                    name=it.name,
                    trigger_type=it.trigger_type,
                    baseline_date=target_date,
                    revised_forecast_date=target_date,
                )
            )

        unit_count = 0
        if unit_items:
            units = list(
                await self.session.scalars(
                    select(Unit).where(
                        Unit.organization_id == org,
                        Unit.project_id == project_id,
                        Unit.tower_id == data.tower_id,
                    )
                )
            )
            by_unit: dict[uuid.UUID, list[UnitMilestone]] = {}
            for um in existing_units:
                by_unit.setdefault(um.unit_id, []).append(um)
            for u in units:
                mine = by_unit.get(u.id, [])
                codes = {m.code for m in mine}
                u_seq = max((m.seq for m in mine), default=0)
                for it in unit_items:
                    if it.code in codes:
                        continue
                    u_seq += 1
                    target_date = (
                        (base_start + timedelta(days=it.due_in_days)) if base_start else None
                    )
                    self.session.add(
                        UnitMilestone(
                            organization_id=org,
                            project_id=project_id,
                            tower_id=data.tower_id,
                            unit_id=u.id,
                            template_item_id=it.id,
                            seq=u_seq,
                            code=it.code,
                            name=it.name,
                            trigger_type=it.trigger_type,
                            baseline_date=target_date,
                            revised_forecast_date=target_date,
                        )
                    )
                    unit_count += 1

        await self.session.flush()
        await self._audit(
            ctx, client, "Applied milestone template to tower", f"{tpl.name} -> {data.tower_id}"
        )
        await self.session.commit()
        report = _report(await self._rows(org, data.tower_id))
        return ApplyTemplateOut(
            tower_id=data.tower_id,
            tower_milestones_created=made_tower,
            unit_milestones_created=unit_count,
            report=report,
        )

    # --- unit milestones & approval queue (S19 & S20) -------------------------------------------

    async def list_unit_milestones(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        tower_id: uuid.UUID | None = None,
        unit_id: uuid.UUID | None = None,
    ) -> list[UnitMilestoneOut]:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        stmt = (
            select(UnitMilestone, Unit.number)
            .join(Unit, Unit.id == UnitMilestone.unit_id)
            .where(UnitMilestone.organization_id == org, UnitMilestone.project_id == project_id)
        )
        if tower_id:
            stmt = stmt.where(UnitMilestone.tower_id == tower_id)
        if unit_id:
            stmt = stmt.where(UnitMilestone.unit_id == unit_id)
        rows = (await self.session.execute(stmt.order_by(Unit.number, UnitMilestone.seq))).all()
        return [
            UnitMilestoneOut(
                id=um.id,
                tower_id=um.tower_id,
                unit_id=um.unit_id,
                unit_number=unit_num,
                seq=um.seq,
                code=um.code,
                name=um.name,
                trigger_type=um.trigger_type,
                status=um.status,
                baseline_date=um.baseline_date,
                revised_forecast_date=um.revised_forecast_date,
                actual_approved_date=um.actual_approved_date,
                submitted_at=um.submitted_at,
                verified_at=um.verified_at,
                rejection_reason=um.rejection_reason,
                evidence_doc_ids=list(um.evidence_doc_ids or []),
            )
            for um, unit_num in rows
        ]

    async def _lock_unit_milestone(
        self, org: uuid.UUID, project_id: uuid.UUID, unit_milestone_id: uuid.UUID
    ) -> UnitMilestone:
        um = await self.session.scalar(
            select(UnitMilestone)
            .where(
                UnitMilestone.id == unit_milestone_id,
                UnitMilestone.project_id == project_id,
                UnitMilestone.organization_id == org,
            )
            .with_for_update()
        )
        if um is None:
            raise NotFoundError("Unit milestone not found.")
        return um

    async def update_unit_dates(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        unit_milestone_id: uuid.UUID,
        data: MilestoneDatesUpdate,
    ) -> UnitMilestoneOut:
        um = await self._lock_unit_milestone(ctx.organization.id, project_id, unit_milestone_id)
        if um.status == "approved":
            raise ConflictError("Approved unit milestones cannot have dates altered.")
        if "baseline_date" in data.model_fields_set:
            um.baseline_date = data.baseline_date
        if "revised_forecast_date" in data.model_fields_set:
            um.revised_forecast_date = data.revised_forecast_date
        um.updated_at = func.now()
        await self._audit(ctx, client, "Updated unit milestone dates", f"{um.code} {um.name}")
        await self.session.commit()
        return (await self.list_unit_milestones(ctx, project_id, unit_id=um.unit_id))[0]

    async def submit_unit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        unit_milestone_id: uuid.UUID,
        data: MilestoneSubmitRequest,
    ) -> UnitMilestoneOut:
        um = await self._lock_unit_milestone(ctx.organization.id, project_id, unit_milestone_id)
        if um.status == "approved":
            raise ConflictError("Unit milestone is already approved.")
        await self._require_evidence_if_configured(um.template_item_id, data.evidence_doc_ids)
        now = datetime.now(UTC)
        um.status = "submitted"
        um.submitted_by = ctx.user.id
        um.submitted_at = now
        um.rejection_reason = None
        um.evidence_doc_ids = list(data.evidence_doc_ids)
        um.updated_at = now
        await self._audit(ctx, client, "Submitted unit milestone", f"{um.code} {um.name}")
        await self.session.commit()
        rows = await self.list_unit_milestones(ctx, project_id, unit_id=um.unit_id)
        return next(r for r in rows if r.id == um.id)

    async def approve_unit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        unit_milestone_id: uuid.UUID,
        data: MilestoneApproveRequest,
    ) -> UnitMilestoneOut:
        org = ctx.organization.id
        um = await self._lock_unit_milestone(org, project_id, unit_milestone_id)
        if um.status == "approved":
            raise ConflictError("Unit milestone is already approved.")
        await self._require_evidence_if_configured(
            um.template_item_id, list(um.evidence_doc_ids or [])
        )
        now = datetime.now(UTC)
        approved_date = data.actual_approved_date or now.date()
        um.status = "approved"
        um.actual_approved_date = approved_date
        um.verified_by = ctx.user.id
        um.verified_at = now
        um.rejection_reason = None
        um.updated_at = now
        await publish_domain_event(
            self.session,
            org_id=org,
            project_id=project_id,
            event_type="milestone.approved",
            entity_type="unit_milestone",
            entity_id=um.id,
            payload={
                "scope": "unit",
                "tower_id": str(um.tower_id),
                "unit_id": str(um.unit_id),
                "unit_milestone_id": str(um.id),
                "template_item_id": str(um.template_item_id) if um.template_item_id else None,
                "code": um.code,
                "name": um.name,
                "trigger_type": um.trigger_type,
                "actual_approved_date": approved_date.isoformat(),
            },
        )
        await self._audit(ctx, client, "Approved unit milestone", f"{um.code} {um.name}")
        await self.session.commit()
        rows = await self.list_unit_milestones(ctx, project_id, unit_id=um.unit_id)
        return next(r for r in rows if r.id == um.id)

    async def reject_unit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        unit_milestone_id: uuid.UUID,
        data: MilestoneRejectRequest,
    ) -> UnitMilestoneOut:
        um = await self._lock_unit_milestone(ctx.organization.id, project_id, unit_milestone_id)
        if um.status == "approved":
            raise ConflictError("Approved unit milestone cannot be rejected.")
        now = datetime.now(UTC)
        um.status = "rejected"
        um.verified_by = ctx.user.id
        um.verified_at = now
        um.rejection_reason = data.reason
        um.updated_at = now
        await self._audit(ctx, client, "Rejected unit milestone", f"{um.code}: {data.reason}")
        await self.session.commit()
        rows = await self.list_unit_milestones(ctx, project_id, unit_id=um.unit_id)
        return next(r for r in rows if r.id == um.id)

    async def approvals_queue(
        self, ctx: AuthContext, project_id: uuid.UUID, *, status_filter: str | None = None
    ) -> list[ApprovalQueueItem]:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        target_status = status_filter or "submitted"
        items: list[ApprovalQueueItem] = []

        tower_rows = (
            await self.session.execute(
                text(
                    "SELECT m.id, m.tower_id, t.name AS tower_name, m.code, "
                    "m.name, m.trigger_type, "
                    "m.approval_status, m.baseline_date, m.revised_forecast_date, "
                    "m.actual_approved_date, m.submitted_at, m.verified_at, "
                    "m.rejection_reason, m.evidence_doc_ids "
                    "FROM construction_milestones m "
                    "JOIN towers t ON t.id = m.tower_id AND t.organization_id = m.organization_id "
                    "WHERE m.organization_id = :o AND m.project_id = :p "
                    "AND (:st = 'all' OR m.approval_status = :st) "
                    "ORDER BY m.submitted_at DESC NULLS LAST, m.seq"
                ),
                {"o": org, "p": project_id, "st": target_status},
            )
        ).all()
        for r in tower_rows:
            items.append(
                ApprovalQueueItem(
                    id=r.id,
                    scope="tower",
                    tower_id=r.tower_id,
                    tower_name=r.tower_name,
                    code=r.code,
                    name=r.name,
                    trigger_type=r.trigger_type,
                    approval_status=r.approval_status,
                    baseline_date=r.baseline_date,
                    revised_forecast_date=r.revised_forecast_date,
                    actual_approved_date=r.actual_approved_date,
                    submitted_at=r.submitted_at,
                    verified_at=r.verified_at,
                    rejection_reason=r.rejection_reason,
                    evidence_doc_ids=list(r.evidence_doc_ids or []),
                )
            )

        unit_rows = (
            await self.session.execute(
                text(
                    "SELECT um.id, um.tower_id, t.name AS tower_name, "
                    "um.unit_id, u.number AS unit_number, "
                    "um.code, um.name, um.trigger_type, um.status AS approval_status, "
                    "um.baseline_date, um.revised_forecast_date, um.actual_approved_date, "
                    "um.submitted_at, um.verified_at, um.rejection_reason, um.evidence_doc_ids "
                    "FROM unit_milestones um "
                    "JOIN towers t ON t.id = um.tower_id "
                    "AND t.organization_id = um.organization_id "
                    "JOIN units u ON u.id = um.unit_id AND u.organization_id = um.organization_id "
                    "WHERE um.organization_id = :o AND um.project_id = :p "
                    "AND (:st = 'all' OR um.status = :st) "
                    "ORDER BY um.submitted_at DESC NULLS LAST, um.seq"
                ),
                {"o": org, "p": project_id, "st": target_status},
            )
        ).all()
        for r in unit_rows:
            items.append(
                ApprovalQueueItem(
                    id=r.id,
                    scope="unit",
                    tower_id=r.tower_id,
                    tower_name=r.tower_name,
                    unit_id=r.unit_id,
                    unit_number=r.unit_number,
                    code=r.code,
                    name=r.name,
                    trigger_type=r.trigger_type,
                    approval_status=r.approval_status,
                    baseline_date=r.baseline_date,
                    revised_forecast_date=r.revised_forecast_date,
                    actual_approved_date=r.actual_approved_date,
                    submitted_at=r.submitted_at,
                    verified_at=r.verified_at,
                    rejection_reason=r.rejection_reason,
                    evidence_doc_ids=list(r.evidence_doc_ids or []),
                )
            )
        return items

    async def _require_evidence_if_configured(
        self, template_item_id: uuid.UUID | None, evidence_doc_ids: list[str]
    ) -> None:
        if template_item_id is None or evidence_doc_ids:
            return
        req = await self.session.scalar(
            select(MilestoneTemplateItem.requires_evidence).where(
                MilestoneTemplateItem.id == template_item_id
            )
        )
        if req:
            raise UnprocessableError(
                "Attach at least one evidence document before submitting this milestone."
            )

    async def _audit(self, ctx: AuthContext, client: ClientInfo, action: str, detail: str) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="Inventory",
            action=action,
            detail=detail,
            target_type=None,
            target_id=None,
        )


# --- routes ---------------------------------------------------------------------------------

router = APIRouter(
    tags=["inventory"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
Reader = require_permission("inventory:view")
Manager = require_permission("inventory:manage")


def _service(session: SessionDep) -> MilestoneService:
    return MilestoneService(session)


ServiceDep = Annotated[MilestoneService, Depends(_service)]


@router.get("/milestones/approvals", response_model=list[ApprovalQueueItem], dependencies=[Reader])
async def list_milestone_approvals(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    approval_status: Annotated[str | None, Query(max_length=20)] = None,
) -> list[ApprovalQueueItem]:
    """Queue of tower and unit milestones awaiting verification (or filtered by status)."""
    return await service.approvals_queue(auth, project_id, status_filter=approval_status)


@router.get("/milestones", response_model=MilestoneReport, dependencies=[Reader])
async def list_milestones(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    tower_id: Annotated[uuid.UUID, Query()],
) -> MilestoneReport:
    """One tower's construction milestones in order, with the progress worked out from them."""
    return await service.report(auth, project_id, tower_id)


@router.post(
    "/milestones",
    response_model=MilestoneReport,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def add_milestone(
    project_id: uuid.UUID,
    data: MilestoneCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    """Add a milestone at the end of the tower's list."""
    return await service.add(auth, client, project_id, data)


@router.patch("/milestones/{milestone_id}", response_model=MilestoneReport, dependencies=[Manager])
async def move_milestone(
    project_id: uuid.UUID,
    milestone_id: uuid.UUID,
    data: MilestoneUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    """Start, complete or take a step back. Steps open in order."""
    return await service.move(auth, client, project_id, milestone_id, data)


@router.patch(
    "/milestones/{milestone_id}/dates", response_model=MilestoneReport, dependencies=[Manager]
)
async def update_milestone_dates(
    project_id: uuid.UUID,
    milestone_id: uuid.UUID,
    data: MilestoneDatesUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    return await service.update_dates(auth, client, project_id, milestone_id, data)


@router.post(
    "/milestones/{milestone_id}/submit", response_model=MilestoneReport, dependencies=[Manager]
)
async def submit_milestone(
    project_id: uuid.UUID,
    milestone_id: uuid.UUID,
    data: MilestoneSubmitRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    return await service.submit(auth, client, project_id, milestone_id, data)


@router.post(
    "/milestones/{milestone_id}/approve", response_model=MilestoneReport, dependencies=[Manager]
)
async def approve_milestone(
    project_id: uuid.UUID,
    milestone_id: uuid.UUID,
    data: MilestoneApproveRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    return await service.approve(auth, client, project_id, milestone_id, data)


@router.post(
    "/milestones/{milestone_id}/reject", response_model=MilestoneReport, dependencies=[Manager]
)
async def reject_milestone(
    project_id: uuid.UUID,
    milestone_id: uuid.UUID,
    data: MilestoneRejectRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    return await service.reject(auth, client, project_id, milestone_id, data)


@router.get("/milestone-templates", response_model=list[TemplateOut], dependencies=[Reader])
async def list_milestone_templates(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[TemplateOut]:
    return await service.list_templates(auth, project_id)


@router.post(
    "/milestone-templates",
    response_model=TemplateOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def create_milestone_template(
    project_id: uuid.UUID,
    data: TemplateCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    return await service.create_template(auth, client, project_id, data)


@router.post(
    "/milestone-templates/seed-default",
    response_model=TemplateOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def seed_default_milestone_template(
    project_id: uuid.UUID,
    data: TemplateSeedRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    return await service.seed_default_template(auth, client, project_id, data)


@router.patch(
    "/milestone-templates/{template_id}", response_model=TemplateOut, dependencies=[Manager]
)
async def update_milestone_template(
    project_id: uuid.UUID,
    template_id: uuid.UUID,
    data: TemplateUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    return await service.update_template(auth, client, project_id, template_id, data)


@router.delete(
    "/milestone-templates/{template_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
)
async def delete_milestone_template(
    project_id: uuid.UUID,
    template_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_template(auth, client, project_id, template_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/milestone-templates/{template_id}/apply",
    response_model=ApplyTemplateOut,
    dependencies=[Manager],
)
async def apply_milestone_template(
    project_id: uuid.UUID,
    template_id: uuid.UUID,
    data: ApplyTemplateRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ApplyTemplateOut:
    return await service.apply_template(auth, client, project_id, template_id, data)


@router.post(
    "/milestone-templates/{template_id}/add-missing",
    response_model=ApplyTemplateOut,
    dependencies=[Manager],
    operation_id="rc43AddMissingMilestones",
    tags=["rc4_3"],
    openapi_extra={"x-permission": "inventory:manage"},
)
async def add_missing_milestones(
    project_id: uuid.UUID,
    template_id: uuid.UUID,
    data: AddMissingRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ApplyTemplateOut:
    """RC4.3: add only the template's steps the tower lacks; repeating it adds nothing."""
    return await service.apply_template(
        auth,
        client,
        project_id,
        template_id,
        ApplyTemplateRequest(tower_id=data.tower_id, start_date=data.start_date),
        add_missing=True,
    )


@router.get("/unit-milestones", response_model=list[UnitMilestoneOut], dependencies=[Reader])
async def list_unit_milestones(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    tower_id: uuid.UUID | None = None,
    unit_id: uuid.UUID | None = None,
) -> list[UnitMilestoneOut]:
    return await service.list_unit_milestones(auth, project_id, tower_id=tower_id, unit_id=unit_id)


@router.patch(
    "/unit-milestones/{unit_milestone_id}/dates",
    response_model=UnitMilestoneOut,
    dependencies=[Manager],
)
async def update_unit_milestone_dates(
    project_id: uuid.UUID,
    unit_milestone_id: uuid.UUID,
    data: MilestoneDatesUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitMilestoneOut:
    return await service.update_unit_dates(auth, client, project_id, unit_milestone_id, data)


@router.post(
    "/unit-milestones/{unit_milestone_id}/submit",
    response_model=UnitMilestoneOut,
    dependencies=[Manager],
)
async def submit_unit_milestone(
    project_id: uuid.UUID,
    unit_milestone_id: uuid.UUID,
    data: MilestoneSubmitRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitMilestoneOut:
    return await service.submit_unit(auth, client, project_id, unit_milestone_id, data)


@router.post(
    "/unit-milestones/{unit_milestone_id}/approve",
    response_model=UnitMilestoneOut,
    dependencies=[Manager],
)
async def approve_unit_milestone(
    project_id: uuid.UUID,
    unit_milestone_id: uuid.UUID,
    data: MilestoneApproveRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitMilestoneOut:
    return await service.approve_unit(auth, client, project_id, unit_milestone_id, data)


@router.post(
    "/unit-milestones/{unit_milestone_id}/reject",
    response_model=UnitMilestoneOut,
    dependencies=[Manager],
)
async def reject_unit_milestone(
    project_id: uuid.UUID,
    unit_milestone_id: uuid.UUID,
    data: MilestoneRejectRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitMilestoneOut:
    return await service.reject_unit(auth, client, project_id, unit_milestone_id, data)
