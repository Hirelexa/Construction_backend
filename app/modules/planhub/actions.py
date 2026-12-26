# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The action centre: who has to do what next, and who is told.

An action is a row of the exception queue (one per problem, resolved through its source). It is
created when a record needs someone (a plan to review, a proof to verify, a refund to approve, a
certificate to check, an overdue demand, a cash shortage), assigned to a person who actually holds
the permission, and resolved when the source record moves on. The notification that tells the
person is a separate row with its own read state; reading it neither completes the action nor
changes any approval, and completing the action does not mark the notification read.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.modules.auth.interface import active_user_ids_with_permission
from app.modules.notifications.interface import notify
from app.modules.planhub.exceptions import raise_issue, resolve_issue
from app.modules.planhub.models import PlanningException
from app.modules.planhub.support import project_today

DEFAULT_DUE_DAYS = 2
ESCALATE_AFTER_DAYS = 2

KINDS = {
    "sales_plan_review": ("sales_planning:approve", "Review the sales plan", "/crm/sales/planning"),
    "marketing_plan_review": (
        "marketing_planning:approve",
        "Review the marketing plan",
        "/crm/marketing/projections",
    ),
    "payment_verification": (
        "payment_evidence:verify",
        "Verify a payment proof",
        "/crm/finance/payments",
    ),
    "refund_approval": (
        "refunds:approve",
        "Decide a refund request",
        "/crm/finance/payments?tab=refunds",
    ),
    "certificate_review": (
        "certification:certify",
        "Review a construction certificate",
        "/crm/milestones?tab=billing",
    ),
    "collection_overdue": (
        "collections:action",
        "Follow up an overdue demand",
        "/crm/finance/payments?tab=followups",
    ),
    # Financial planning (RC4): one action for the approver of each level.
    "fpna_budget_review": (
        "fpna_budget:act",
        "Review an annual budget",
        "/crm/finance/fpna/approvals",
    ),
    "fpna_adjustment_review": (
        "fpna_transfer:act",
        "Review a budget movement",
        "/crm/finance/fpna/approvals",
    ),
    "fpna_revenue_review": (
        "fpna_revenue:act",
        "Review a revenue plan",
        "/crm/finance/fpna/approvals",
    ),
    "fpna_facility_review": (
        "fpna_debt:act",
        "Review a company facility",
        "/crm/finance/fpna/approvals",
    ),
    "fpna_debt_event_review": (
        "fpna_debt:act",
        "Review a facility draw, repayment or fee",
        "/crm/finance/fpna/approvals",
    ),
    "fpna_match_review": ("fpna_bank:act", "Review a bank match", "/crm/finance/fpna/approvals"),
    "fpna_auto_month_end": (
        "fpna_close:prepare",
        "A month is about to end",
        "/crm/finance/fpna/close",
    ),
    "fpna_auto_delayed_collection": (
        "fpna_cash:view",
        "Delayed collections",
        "/crm/finance/fpna/cash",
    ),
    "fpna_auto_cash_shortage": (
        "fpna_forecast:view",
        "A cash shortage is forecast",
        "/crm/finance/fpna/forecasts",
    ),
    "fpna_auto_financing_due": (
        "fpna_debt:view",
        "Financing payments fall due",
        "/crm/finance/fpna/debt",
    ),
    "fpna_auto_channel_efficiency": (
        "fpna_insight:view",
        "A marketing channel costs too much",
        "/crm/finance/fpna/insights",
    ),
    "fpna_auto_borrowing_dependency": (
        "fpna_insight:view",
        "The plan leans on new borrowing",
        "/crm/finance/fpna/insights",
    ),
    "fpna_auto_unreconciled_bank": (
        "fpna_bank:view",
        "Bank rows are not matched",
        "/crm/finance/fpna/matching",
    ),
    "fpna_match_assigned": (
        "fpna_bank:match",
        "A bank match was assigned to you",
        "/crm/finance/fpna/matching",
    ),
    "fpna_transfer_review": (
        "fpna_fundtransfer:act",
        "Review a transfer between projects",
        "/crm/finance/fpna/approvals",
    ),
    "fpna_closure_review": (
        "fpna_close:act",
        "Review a month close",
        "/crm/finance/fpna/approvals",
    ),
    # Procurement and AP (RC5): the assigned reviewer opens the shared approvals queue; the decision
    # itself is made by the record's own action, with its exact grant and the workflow's assignment.
    "procurement_review": (
        "procurement_approval:view",
        "Review a procurement or payables record",
        "/crm/finance/ap/approvals",
    ),
}


def deep_link(kind: str, base: str, source_id: uuid.UUID) -> str:
    """The screen's own route, with the record to open (the app's routes, not module paths)."""
    if kind == "sales_plan_review":
        return f"{base}/{source_id}"  # /crm/sales/planning/:planId
    return f"{base}{'&' if '?' in base else '?'}focus={source_id}"


async def reviewer_for(
    session: AsyncSession,
    organization_id: uuid.UUID,
    permission: str,
    *,
    not_user: uuid.UUID | None,
) -> uuid.UUID | None:
    """The first active person who may do the job, other than the person who asked for it."""
    ids = await active_user_ids_with_permission(session, organization_id, permission)
    ids = sorted((i for i in ids if i != not_user), key=str)
    return ids[0] if ids else None


async def open_action(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str,
    source_type: str,
    source_id: uuid.UUID,
    message: str,
    requested_by: uuid.UUID | None,
    today: datetime | None = None,
    severity: str = "warning",
    owner_id: uuid.UUID | None = None,
) -> PlanningException:
    """Create (or reopen) the one action for this source, assign it and tell the assignee. The owner is
    the first eligible reviewer unless the caller names the person (a hand-over)."""
    permission, title, base = KINDS[kind]
    link = deep_link(kind, base, source_id)
    owner = owner_id or await reviewer_for(
        session, organization_id, permission, not_user=requested_by
    )
    due = (
        today.date()
        if today is not None
        else await project_today(session, organization_id, project_id)
    ) + timedelta(days=DEFAULT_DUE_DAYS)
    row = await raise_issue(
        session,
        organization_id=organization_id,
        project_id=project_id,
        dedupe_key=f"{kind}:{source_id}",
        code=kind,
        message=message,
        severity=severity,
        source_type=source_type,
        source_id=source_id,
        owner_id=owner,
        due_on=due,
        threshold={"permission": permission, "kind": kind},
    )
    if owner is not None:
        await notify(
            session,
            organization_id=organization_id,
            user_id=owner,
            kind=kind,
            title=title,
            body=message[:280],
            link=link,
            project_id=project_id,
            dedupe_key=f"{kind}:{source_id}:{row.version}",
            actor_id=requested_by,
        )
    return row


async def close_action(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str,
    source_id: uuid.UUID,
    actor_id: uuid.UUID | None,
) -> bool:
    return await resolve_issue(
        session,
        organization_id=organization_id,
        project_id=project_id,
        dedupe_key=f"{kind}:{source_id}",
        actor_id=actor_id,
    )


async def escalate_overdue(session: AsyncSession, *, limit: int = 200) -> int:
    """For the scheduled job: an action still open some days after it was due is escalated once to
    the people who manage the queue, and made blocking. Returns how many were escalated."""
    today = datetime.now(UTC).date()
    # "Late" is judged on the calendar of the action's own project, not the server's or UTC.
    late = text(
        "planning_exceptions.due_on < ((CAST(:now AS timestamptz) AT TIME ZONE "
        "(SELECT p.timezone FROM projects p WHERE p.id = planning_exceptions.project_id))::date"
        " - CAST(:days AS integer))"
    ).bindparams(now=utcnow(), days=ESCALATE_AFTER_DAYS - 1)
    rows = await session.scalars(
        select(PlanningException)
        .where(
            PlanningException.status != "resolved",
            PlanningException.due_on.is_not(None),
            late,
            PlanningException.threshold["escalated"].astext.is_(None),
        )
        .order_by(PlanningException.due_on)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    count = 0
    for row in list(rows):
        row.threshold = {**row.threshold, "escalated": today.isoformat()}
        row.severity = "blocking"
        row.version += 1
        for user in await active_user_ids_with_permission(
            session, row.organization_id, "planning:resolve"
        ):
            await notify(
                session,
                organization_id=row.organization_id,
                user_id=user,
                kind="action_escalated",
                title="An action is overdue",
                body=row.message[:280],
                link="/crm/action-center",
                project_id=row.project_id,
                dedupe_key=f"escalated:{row.id}",
            )
        count += 1
    await session.flush()
    _ = text
    return count


async def raise_overdue_collections(session: AsyncSession, *, limit: int = 200) -> int:
    """For the scheduled job: a demand unpaid past its due date plus the project's grace days, with
    no follow-up in progress and no dispute, becomes one action for the collections team."""
    rows = (
        await session.execute(
            text(
                "SELECT i.id, i.organization_id, i.project_id, i.invoice_number,"
                " (i.total_amount - i.received_amount) AS due FROM invoices i"
                " LEFT JOIN planning_configurations c ON c.project_id = i.project_id"
                " WHERE i.voided_at IS NULL AND i.received_amount < i.total_amount"
                " AND i.due_date + coalesce(c.grace_days, 0) < (now() AT TIME ZONE 'UTC')::date"
                " AND NOT EXISTS (SELECT 1 FROM collection_followups f WHERE f.invoice_id = i.id"
                "   AND f.status <> 'resolved')"
                " AND NOT EXISTS (SELECT 1 FROM planning_exceptions e WHERE e.project_id = i.project_id"
                "   AND e.dedupe_key = 'collection_overdue:' || i.id::text AND e.status <> 'resolved')"
                " ORDER BY i.due_date LIMIT :n"
            ),
            {"n": limit},
        )
    ).all()
    for r in rows:
        await open_action(
            session,
            organization_id=r.organization_id,
            project_id=r.project_id,
            kind="collection_overdue",
            source_type="invoice",
            source_id=r.id,
            message=f"Invoice {r.invoice_number} is overdue with {r.due} outstanding and no follow-up.",
            requested_by=None,
        )
    return len(rows)
