"""Finance & Collections Automation (E9): Demand Letters & Bank Disbursal Packs (S21),
Multi-Stage Payment Reminders (S22), and Dynamic Inflow Projections (S23)."""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import CurrentAuth, require_module_permission
from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.automations.outbox import emit_domain_event, register_outbox_handler
from app.modules.finance.models import (
    FinanceDemandLetter,
    FinancePaymentReminderLog,
    FinancePaymentReminderRule,
    Invoice,
)
from app.modules.finance.rcv_models import CollectionFollowup
from app.modules.inventory.milestone_models import MilestoneTemplateItem, UnitMilestone
from app.modules.inventory.models import Unit
from app.modules.sales.models import Booking

Viewer = require_module_permission("crm", "finance:view")
# Recording collections work: finance:record was renamed finance:payments (migration 0015).
Manager = require_module_permission("crm", "finance:payments")

router = APIRouter(tags=["finance"])


class DemandLetterCreateIn(BaseModel):
    booking_id: uuid.UUID
    milestone_id: uuid.UUID | None = None
    invoice_id: uuid.UUID | None = None
    milestone_name: str = Field(min_length=2, max_length=160)
    amount_due: Decimal = Field(gt=0)
    due_date: date
    notes: str | None = None


class DemandLetterOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    booking_id: uuid.UUID
    milestone_id: uuid.UUID | None
    invoice_id: uuid.UUID | None
    letter_number: str
    milestone_name: str
    amount_due: str
    due_date: date
    status: str
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    sent_at: datetime | None
    bank_disbursal_pack_url: str | None
    notes: str | None
    created_at: datetime


class DisbursalPackOut(BaseModel):
    demand_letter_id: uuid.UUID
    letter_number: str
    booking_number: str
    milestone_name: str
    amount_due: str
    due_date: date
    checklist: list[dict[str, str]]


class ReminderRuleIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    stage: str = Field(pattern="^(t_minus_3|due_today|overdue_7|overdue_15|overdue_30)$")
    offset_days: int = 0
    channel: str = Field(default="whatsapp", pattern="^(whatsapp|email|sms)$")
    template_body: str = Field(min_length=5, max_length=2000)
    is_active: bool = True


class ReminderRuleOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    stage: str
    offset_days: int
    channel: str
    template_body: str
    is_active: bool


class ReminderLogOut(BaseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    booking_id: uuid.UUID
    stage: str
    channel: str
    status: str
    sent_at: datetime


class ReminderRunOut(BaseModel):
    evaluated_invoices: int
    reminders_sent: int


class InflowBucketOut(BaseModel):
    month: str
    milestone_inflow: str
    demand_inflow: str
    invoice_receivable: str
    total_projected: str


class InflowProjectionOut(BaseModel):
    project_id: uuid.UUID
    total_open_receivables: str
    total_pending_demands: str
    total_upcoming_milestones: str
    buckets: list[InflowBucketOut]


def _to_letter_out(row: FinanceDemandLetter) -> DemandLetterOut:
    return DemandLetterOut(
        id=row.id,
        project_id=row.project_id,
        booking_id=row.booking_id,
        milestone_id=row.milestone_id,
        invoice_id=row.invoice_id,
        letter_number=row.letter_number,
        milestone_name=row.milestone_name,
        amount_due=f"{row.amount_due:.2f}",
        due_date=row.due_date,
        status=row.status,
        reviewed_by=row.reviewed_by,
        reviewed_at=row.reviewed_at,
        sent_at=row.sent_at,
        bank_disbursal_pack_url=row.bank_disbursal_pack_url,
        notes=row.notes,
        created_at=row.created_at,
    )


async def _assert_project(session: AsyncSession, org_id: uuid.UUID, project_id: uuid.UUID) -> None:
    found = await session.scalar(
        text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
        {"p": project_id, "o": org_id},
    )
    if found is None:
        raise NotFoundError("Project not found.")


@router.get(
    "/demand-letters",
    response_model=list[DemandLetterOut],
    dependencies=[Viewer],
)
async def list_demand_letters(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
) -> list[DemandLetterOut]:
    await _assert_project(session, auth.organization.id, project_id)
    stmt = select(FinanceDemandLetter).where(
        FinanceDemandLetter.organization_id == auth.organization.id,
        FinanceDemandLetter.project_id == project_id,
    )
    if status_filter:
        stmt = stmt.where(FinanceDemandLetter.status == status_filter)
    rows = list(await session.scalars(stmt.order_by(FinanceDemandLetter.created_at.desc())))
    return [_to_letter_out(r) for r in rows]


@router.post(
    "/demand-letters",
    response_model=DemandLetterOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def create_demand_letter(
    project_id: uuid.UUID,
    data: DemandLetterCreateIn,
    session: SessionDep,
    auth: CurrentAuth,
) -> DemandLetterOut:
    await _assert_project(session, auth.organization.id, project_id)
    booking = await session.scalar(
        select(Booking).where(
            Booking.id == data.booking_id,
            Booking.project_id == project_id,
            Booking.organization_id == auth.organization.id,
        )
    )
    if booking is None:
        raise NotFoundError("Booking not found.")

    count = (
        await session.scalar(
            select(func.count())
            .select_from(FinanceDemandLetter)
            .where(FinanceDemandLetter.project_id == project_id)
        )
    ) or 0
    letter_number = f"DL-{count + 1:04d}"

    row = FinanceDemandLetter(
        organization_id=auth.organization.id,
        project_id=project_id,
        booking_id=booking.id,
        milestone_id=data.milestone_id,
        invoice_id=data.invoice_id,
        letter_number=letter_number,
        milestone_name=data.milestone_name.strip(),
        amount_due=data.amount_due,
        due_date=data.due_date,
        status="draft",
        notes=data.notes,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _to_letter_out(row)


@router.post(
    "/demand-letters/{letter_id}/review",
    response_model=DemandLetterOut,
    dependencies=[Manager],
)
async def review_demand_letter(
    project_id: uuid.UUID,
    letter_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> DemandLetterOut:
    row = await session.scalar(
        select(FinanceDemandLetter).where(
            FinanceDemandLetter.id == letter_id,
            FinanceDemandLetter.project_id == project_id,
            FinanceDemandLetter.organization_id == auth.organization.id,
        )
    )
    if row is None:
        raise NotFoundError("Demand letter not found.")
    row.status = "reviewed"
    row.reviewed_by = auth.user.id
    row.reviewed_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(row)
    return _to_letter_out(row)


@router.post(
    "/demand-letters/{letter_id}/send",
    response_model=DemandLetterOut,
    dependencies=[Manager],
)
async def send_demand_letter(
    project_id: uuid.UUID,
    letter_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> DemandLetterOut:
    row = await session.scalar(
        select(FinanceDemandLetter).where(
            FinanceDemandLetter.id == letter_id,
            FinanceDemandLetter.project_id == project_id,
            FinanceDemandLetter.organization_id == auth.organization.id,
        )
    )
    if row is None:
        raise NotFoundError("Demand letter not found.")
    if row.status == "draft":
        raise UnprocessableError("Demand letter must be reviewed before sending.")
    row.status = "sent"
    row.sent_at = datetime.now(UTC)
    row.bank_disbursal_pack_url = (
        f"/api/v1/projects/{project_id}/demand-letters/{row.id}/disbursal-pack"
    )
    await emit_domain_event(
        session,
        organization_id=auth.organization.id,
        project_id=project_id,
        event_type="demand_letter.sent",
        entity_type="finance_demand_letter",
        entity_id=row.id,
        payload={
            "letter_number": row.letter_number,
            "amount_due": f"{row.amount_due:.2f}",
            "due_date": row.due_date.isoformat(),
        },
    )
    await session.commit()
    await session.refresh(row)
    return _to_letter_out(row)


@router.get(
    "/demand-letters/{letter_id}/disbursal-pack",
    response_model=DisbursalPackOut,
    dependencies=[Viewer],
)
async def get_disbursal_pack(
    project_id: uuid.UUID,
    letter_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> DisbursalPackOut:
    row = await session.scalar(
        select(FinanceDemandLetter).where(
            FinanceDemandLetter.id == letter_id,
            FinanceDemandLetter.project_id == project_id,
            FinanceDemandLetter.organization_id == auth.organization.id,
        )
    )
    if row is None:
        raise NotFoundError("Demand letter not found.")
    booking = await session.scalar(select(Booking).where(Booking.id == row.booking_id))
    return DisbursalPackOut(
        demand_letter_id=row.id,
        letter_number=row.letter_number,
        booking_number=booking.booking_number if booking else "N/A",
        milestone_name=row.milestone_name,
        amount_due=f"{row.amount_due:.2f}",
        due_date=row.due_date,
        checklist=[
            {"item": "Demand Letter", "status": row.status},
            {
                "item": "Architect Completion Certificate",
                "status": "attached" if row.milestone_id else "pending",
            },
            {
                "item": "Agreement for Sale (AOS)",
                "status": "verified" if booking and booking.aos_registered_at else "pending",
            },
            {"item": "Escrow Bank Details", "status": "ready"},
        ],
    )


@router.get(
    "/payment-reminders/rules",
    response_model=list[ReminderRuleOut],
    dependencies=[Viewer],
)
async def list_reminder_rules(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> list[ReminderRuleOut]:
    await _assert_project(session, auth.organization.id, project_id)
    rows = list(
        await session.scalars(
            select(FinancePaymentReminderRule)
            .where(
                FinancePaymentReminderRule.organization_id == auth.organization.id,
                FinancePaymentReminderRule.project_id == project_id,
            )
            .order_by(FinancePaymentReminderRule.offset_days)
        )
    )
    return [
        ReminderRuleOut(
            id=r.id,
            project_id=r.project_id,
            name=r.name,
            stage=r.stage,
            offset_days=r.offset_days,
            channel=r.channel,
            template_body=r.template_body,
            is_active=r.is_active,
        )
        for r in rows
    ]


@router.post(
    "/payment-reminders/rules",
    response_model=ReminderRuleOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def create_reminder_rule(
    project_id: uuid.UUID,
    data: ReminderRuleIn,
    session: SessionDep,
    auth: CurrentAuth,
) -> ReminderRuleOut:
    await _assert_project(session, auth.organization.id, project_id)
    row = FinancePaymentReminderRule(
        organization_id=auth.organization.id,
        project_id=project_id,
        name=data.name.strip(),
        stage=data.stage,
        offset_days=data.offset_days,
        channel=data.channel,
        template_body=data.template_body,
        is_active=data.is_active,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return ReminderRuleOut(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        stage=row.stage,
        offset_days=row.offset_days,
        channel=row.channel,
        template_body=row.template_body,
        is_active=row.is_active,
    )


@router.post(
    "/payment-reminders/run",
    response_model=ReminderRunOut,
    dependencies=[Manager],
)
async def run_payment_reminders(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> ReminderRunOut:
    """Evaluate unpaid invoices against active reminder rules and log dispatches (S22)."""
    await _assert_project(session, auth.organization.id, project_id)
    # Two runs at once would each see "not sent yet": one at a time per project.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 6))"),
        {"k": f"payment-reminders:{project_id}"},
    )
    rules = list(
        await session.scalars(
            select(FinancePaymentReminderRule).where(
                FinancePaymentReminderRule.organization_id == auth.organization.id,
                FinancePaymentReminderRule.project_id == project_id,
                FinancePaymentReminderRule.is_active.is_(True),
            )
        )
    )
    invoices = list(
        await session.scalars(
            select(Invoice).where(
                Invoice.organization_id == auth.organization.id,
                Invoice.project_id == project_id,
                Invoice.voided_at.is_(None),
                Invoice.received_amount < Invoice.total_amount,
                # A demand in dispute is not chased until the dispute is resolved.
                Invoice.id.not_in(
                    select(CollectionFollowup.invoice_id).where(
                        CollectionFollowup.organization_id == auth.organization.id,
                        CollectionFollowup.project_id == project_id,
                        CollectionFollowup.status == "disputed",
                    )
                ),
            )
        )
    )
    today = datetime.now(UTC).date()
    sent_count = 0
    for inv in invoices:
        for rule in rules:
            target_date = inv.due_date + timedelta(days=rule.offset_days)
            if today >= target_date:
                exists = await session.scalar(
                    select(FinancePaymentReminderLog.id).where(
                        FinancePaymentReminderLog.invoice_id == inv.id,
                        FinancePaymentReminderLog.stage == rule.stage,
                        FinancePaymentReminderLog.status == "sent",
                    )
                )
                if exists is None:
                    from app.modules.finance.rcv_reminders import reminder_blocker

                    why = await reminder_blocker(
                        session, auth.organization.id, inv.id, rule.channel, rule.name
                    )
                    if why is not None:
                        already = await session.scalar(
                            select(FinancePaymentReminderLog.id).where(
                                FinancePaymentReminderLog.invoice_id == inv.id,
                                FinancePaymentReminderLog.stage == rule.stage,
                                FinancePaymentReminderLog.skip_reason == why,
                            )
                        )
                        if already is None:
                            session.add(
                                FinancePaymentReminderLog(
                                    organization_id=auth.organization.id,
                                    project_id=project_id,
                                    invoice_id=inv.id,
                                    booking_id=inv.booking_id,
                                    rule_id=rule.id,
                                    stage=rule.stage,
                                    channel=rule.channel,
                                    status="skipped",
                                    skip_reason=why,
                                )
                            )
                        continue
                    log = FinancePaymentReminderLog(
                        organization_id=auth.organization.id,
                        project_id=project_id,
                        invoice_id=inv.id,
                        booking_id=inv.booking_id,
                        rule_id=rule.id,
                        stage=rule.stage,
                        channel=rule.channel,
                        status="sent",
                    )
                    session.add(log)
                    await emit_domain_event(
                        session,
                        organization_id=auth.organization.id,
                        project_id=project_id,
                        event_type="payment.reminder_triggered",
                        entity_type="invoice",
                        entity_id=inv.id,
                        payload={"stage": rule.stage, "channel": rule.channel, "rule": rule.name},
                    )
                    sent_count += 1
    await session.commit()
    return ReminderRunOut(evaluated_invoices=len(invoices), reminders_sent=sent_count)


@router.get(
    "/payment-reminders/logs",
    response_model=list[ReminderLogOut],
    dependencies=[Viewer],
)
async def list_reminder_logs(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> list[ReminderLogOut]:
    await _assert_project(session, auth.organization.id, project_id)
    rows = list(
        await session.scalars(
            select(FinancePaymentReminderLog)
            .where(
                FinancePaymentReminderLog.organization_id == auth.organization.id,
                FinancePaymentReminderLog.project_id == project_id,
            )
            .order_by(FinancePaymentReminderLog.sent_at.desc())
            .limit(100)
        )
    )
    return [
        ReminderLogOut(
            id=r.id,
            invoice_id=r.invoice_id,
            booking_id=r.booking_id,
            stage=r.stage,
            channel=r.channel,
            status=r.status,
            sent_at=r.sent_at,
        )
        for r in rows
    ]


@router.get(
    "/inflow-projections",
    response_model=InflowProjectionOut,
    dependencies=[Viewer],
)
async def get_inflow_projections(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> InflowProjectionOut:
    """Dynamic 6-month inflow projection combining invoices, demand letters, & milestones (S23)."""
    await _assert_project(session, auth.organization.id, project_id)
    today = datetime.now(UTC).date()
    months: list[str] = []
    y, m = today.year, today.month
    for _ in range(6):
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1

    buckets: dict[str, dict[str, Decimal]] = {
        mo: {"milestone": Decimal(0), "demand": Decimal(0), "invoice": Decimal(0)} for mo in months
    }

    invoices = list(
        await session.scalars(
            select(Invoice).where(
                Invoice.organization_id == auth.organization.id,
                Invoice.project_id == project_id,
                Invoice.voided_at.is_(None),
                Invoice.received_amount < Invoice.total_amount,
            )
        )
    )
    total_inv = Decimal(0)
    for inv in invoices:
        bal = max(
            Decimal(0), (inv.total_amount or Decimal(0)) - (inv.received_amount or Decimal(0))
        )
        total_inv += bal
        key = inv.due_date.strftime("%Y-%m") if inv.due_date else months[0]
        if key not in buckets:
            key = months[0] if inv.due_date and inv.due_date < today else months[-1]
        buckets[key]["invoice"] += bal

    demands = list(
        await session.scalars(
            select(FinanceDemandLetter).where(
                FinanceDemandLetter.organization_id == auth.organization.id,
                FinanceDemandLetter.project_id == project_id,
                FinanceDemandLetter.status.in_(("draft", "reviewed", "sent", "overdue")),
            )
        )
    )
    total_dem = Decimal(0)
    for dl in demands:
        total_dem += dl.amount_due
        key = dl.due_date.strftime("%Y-%m")
        if key not in buckets:
            key = months[0] if dl.due_date < today else months[-1]
        buckets[key]["demand"] += dl.amount_due

    milestones = list(
        await session.scalars(
            select(UnitMilestone).where(
                UnitMilestone.organization_id == auth.organization.id,
                UnitMilestone.project_id == project_id,
                UnitMilestone.status.in_(("yet_to_start", "in_progress", "submitted_for_approval")),
            )
        )
    )
    total_ms = Decimal(0)
    for ms in milestones:
        amt = getattr(ms, "amount", None) or Decimal(0)
        total_ms += amt
        dt = ms.revised_forecast_date or ms.baseline_date or today
        key = dt.strftime("%Y-%m")
        if key not in buckets:
            key = months[0] if dt < today else months[-1]
        buckets[key]["milestone"] += amt

    bucket_list = [
        InflowBucketOut(
            month=mo,
            milestone_inflow=f"{buckets[mo]['milestone']:.2f}",
            demand_inflow=f"{buckets[mo]['demand']:.2f}",
            invoice_receivable=f"{buckets[mo]['invoice']:.2f}",
            total_projected=(
                f"{(buckets[mo]['milestone'] + buckets[mo]['demand'] + buckets[mo]['invoice']):.2f}"
            ),
        )
        for mo in months
    ]

    return InflowProjectionOut(
        project_id=project_id,
        total_open_receivables=f"{total_inv:.2f}",
        total_pending_demands=f"{total_dem:.2f}",
        total_upcoming_milestones=f"{total_ms:.2f}",
        buckets=bucket_list,
    )


async def _on_milestone_approved(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    """Auto-generate draft FinanceDemandLetter rows when a milestone is approved (E9 S21)."""
    payload = dict(event.payload or {})
    scope = payload.get("scope")
    unit_id_raw = payload.get("unit_id")
    tower_id_raw = payload.get("tower_id")
    template_item_id_raw = payload.get("template_item_id")
    milestone_name = str(payload.get("name") or payload.get("code") or "Construction Milestone")

    pct = Decimal("10.00")
    due_days = 15
    if template_item_id_raw:
        item = await session.scalar(
            select(MilestoneTemplateItem).where(
                MilestoneTemplateItem.id == uuid.UUID(str(template_item_id_raw))
            )
        )
        if item is not None:
            if item.default_percent and item.default_percent > 0:
                pct = item.default_percent
            if item.due_in_days and item.due_in_days > 0:
                due_days = item.due_in_days

    booking_stmt = select(Booking).where(
        Booking.organization_id == event.organization_id,
        Booking.project_id == event.project_id,
        Booking.status != "cancelled",
    )
    if scope == "unit" and unit_id_raw:
        booking_stmt = booking_stmt.where(Booking.unit_id == uuid.UUID(str(unit_id_raw)))
    elif tower_id_raw:
        unit_ids = select(Unit.id).where(Unit.tower_id == uuid.UUID(str(tower_id_raw)))
        booking_stmt = booking_stmt.where(Booking.unit_id.in_(unit_ids))
    else:
        return

    from app.modules.finance.rcv_billing import booking_has_managed_schedule

    bookings = [
        b
        for b in await session.scalars(booking_stmt)
        # A booking whose stages follow payment rules is billed through a billing batch only.
        if not await booking_has_managed_schedule(session, event.organization_id, b.id)
    ]
    if not bookings:
        return

    existing_count = (
        await session.scalar(
            select(func.count())
            .select_from(FinanceDemandLetter)
            .where(FinanceDemandLetter.project_id == event.project_id)
        )
    ) or 0
    due_date = datetime.now(UTC).date() + timedelta(days=due_days)
    unit_milestone_id = (
        uuid.UUID(str(payload["unit_milestone_id"])) if payload.get("unit_milestone_id") else None
    )

    for idx, booking in enumerate(bookings, start=1):
        amount_due = ((booking.agreement_value or Decimal(0)) * pct / Decimal(100)).quantize(
            Decimal("0.01")
        )
        if amount_due <= 0:
            continue
        letter = FinanceDemandLetter(
            organization_id=event.organization_id,
            project_id=event.project_id,
            booking_id=booking.id,
            milestone_id=unit_milestone_id,
            letter_number=f"DL-{existing_count + idx:04d}",
            milestone_name=milestone_name[:160],
            amount_due=amount_due,
            due_date=due_date,
            status="draft",
            notes=f"Auto-generated from approved milestone ({event.entity_id}).",
        )
        session.add(letter)


async def _recheck_reminder(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    """Immediately before the reminder goes out: ask again. If it no longer should, say so on the
    log, so a paid, disputed or opted-out buyer is not chased by a message queued earlier."""
    from app.modules.finance.rcv_reminders import reminder_blocker

    payload = dict(event.payload or {})
    why = await reminder_blocker(
        session,
        event.organization_id,
        event.entity_id,
        str(payload.get("channel", "")),
        str(payload.get("rule", "")),
    )
    if why is None:
        return
    log = await session.scalar(
        select(FinancePaymentReminderLog)
        .where(
            FinancePaymentReminderLog.invoice_id == event.entity_id,
            FinancePaymentReminderLog.stage == str(payload.get("stage", "")),
            FinancePaymentReminderLog.status == "sent",
        )
        .order_by(FinancePaymentReminderLog.created_at.desc())
        .limit(1)
    )
    if log is not None:
        log.status, log.skip_reason = "cancelled", why[:80]


register_outbox_handler("payment.reminder_triggered", _recheck_reminder)
register_outbox_handler("milestone.approved", _on_milestone_approved)

# Certificates and the billing rules share this module's event: loading one registers both.
from app.modules.finance import rcv_billing as _rcv_billing  # noqa: E402, F401
