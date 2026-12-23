# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""A buyer's financial position, the receivables ageing and the collection follow-ups.

Everything is read from the live records on the project's calendar; nothing here is stored or
guessed. A legacy receipt is "cleared" only when a bank match or a verified submission says so, and
a payment that is not allocated to an invoice is reported as unapplied, never as paid.
"""

import hashlib
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import FileStorage, new_key
from app.core.textpdf import make_pdf
from app.core.wording import past
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.rcv_models import CollectionFollowup
from app.modules.finance.repository import RECON_STATE
from app.modules.planhub.interface import (
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    project_today,
    raise_issue,
    require_project,
    resolve_issue,
)
from app.modules.planhub.models import PlanningAudit, PlanningFile

CENT = Decimal("0.01")
SOURCE = "collection_followup"


def _not_in_the_past(day: date | None, today: date, what: str) -> None:
    if day is not None and day < today:
        raise UnprocessableError(f"{what} cannot be in the past (today is {today.isoformat()}).")


async def close_paid_followups(
    session: AsyncSession,
    auth: Any,
    client: Any,
    project_id: uuid.UUID,
    invoice_ids: list[uuid.UUID],
) -> int:
    """Close the live follow-up of every one of these invoices that is now paid in full, so a
    collector is not chased for money already received. Returns how many were closed. Call it
    in the same transaction that applies a payment to an invoice."""
    ids = list(dict.fromkeys(invoice_ids))
    if not ids:
        return 0
    org = auth.organization_id
    rows = await session.scalars(
        select(CollectionFollowup)
        .where(
            CollectionFollowup.organization_id == org,
            CollectionFollowup.project_id == project_id,
            CollectionFollowup.invoice_id.in_(ids),
            CollectionFollowup.status != "resolved",
        )
        .with_for_update()
    )
    closed = 0
    for row in list(rows):
        paid = await session.scalar(
            text(
                "SELECT 1 FROM invoices WHERE id = :i AND organization_id = :o"
                " AND received_amount >= total_amount"
            ),
            {"i": row.invoice_id, "o": org},
        )
        if paid is None:
            continue
        row.status = "resolved"
        row.version += 1
        await session.flush()
        add_audit(
            session,
            auth,
            client,
            project_id=project_id,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            action="resolve",
            reason="The invoice was paid in full.",
        )
        await resolve_issue(
            session,
            organization_id=org,
            project_id=project_id,
            dedupe_key=f"followup-escalated:{row.id}",
            actor_id=auth.actor_id,
        )
        closed += 1
    await session.flush()
    return closed


_STAGE = {
    "on_booking": "booking",
    "booking": "booking",
    "on_agreement": "aos",
    "on_registration": "clp",
    "registration_handover": "clp",
}
OPEN_ACTIONS = ("assign", "promise", "snooze", "dispute", "escalate", "resolve")
STATE_ACTIONS = {
    "open": OPEN_ACTIONS,
    "snoozed": OPEN_ACTIONS,
    "disputed": ("assign", "escalate", "resolve"),
}
ACTION_PERMISSION = {"assign": "collections:assign"}
BUCKET_SQL = """
  CASE WHEN d < 0 THEN 'future' WHEN d = 0 THEN 'today' WHEN d <= 7 THEN '1-7'
       WHEN d <= 15 THEN '8-15' WHEN d <= 30 THEN '16-30' WHEN d <= 60 THEN '31-60'
       WHEN d <= 90 THEN '61-90' ELSE '91+' END"""


def bucket_of(days_late: int) -> str:
    """Where an unpaid demand falls on a given day: ahead of its due date, today, or late."""
    if days_late < 0:
        return "future"
    if days_late == 0:
        return "today"
    for limit, name in ((7, "1-7"), (15, "8-15"), (30, "16-30"), (60, "31-60"), (90, "61-90")):
        if days_late <= limit:
            return name
    return "91+"


class PositionService:
    def __init__(self, session: AsyncSession, storage: FileStorage | None = None) -> None:
        self.session = session
        self.storage = storage
        self.idem = Idempotency(session)

    # --- position ----------------------------------------------------------------------------

    async def _booking(self, org: uuid.UUID, project_id: uuid.UUID, booking_id: uuid.UUID) -> Any:
        row = (
            await self.session.execute(
                text(
                    "SELECT b.id, b.booking_number, b.status, b.agreement_value, b.buyer_name"
                    " FROM bookings b WHERE b.id = :b AND b.project_id = :p AND b.organization_id = :o"
                ),
                {"b": booking_id, "p": project_id, "o": org},
            )
        ).first()
        if row is None:
            raise NotFoundError("Booking not found.")
        return row

    async def _currency(self, org: uuid.UUID, project_id: uuid.UUID) -> str:
        found = await self.session.scalar(
            text(
                "SELECT currency FROM planning_configurations WHERE project_id = :p"
                " AND organization_id = :o"
            ),
            {"p": project_id, "o": org},
        )
        return str(found or "INR")

    async def position(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        as_of: date | None,
    ) -> c.Position:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        booking = await self._booking(org, project_id, booking_id)
        today = await project_today(self.session, org, project_id)
        day = as_of or today
        invoices = list(
            (
                await self.session.execute(
                    text(
                        "SELECT id, milestone_id, total_amount, received_amount, due_date"
                        " FROM invoices WHERE booking_id = :b AND voided_at IS NULL"
                        " AND issued_on <= :d ORDER BY due_date, id"
                    ),
                    {"b": booking_id, "d": day},
                )
            ).all()
        )
        payments = list(
            (
                await self.session.execute(
                    text(
                        "SELECT p.id, p.amount, p.allocated_amount, "
                        + RECON_STATE
                        + " AS recon_state,"
                        " EXISTS (SELECT 1 FROM payment_submissions s WHERE s.payment_id = p.id"
                        "   AND s.settlement = 'cleared' AND s.verification = 'verified') AS cleared"
                        " FROM payments p WHERE p.booking_id = :b AND p.status = 'recorded'"
                        " AND p.received_on <= :d"
                    ),
                    {"b": booking_id, "d": day},
                )
            ).all()
        )
        milestones = list(
            (
                await self.session.execute(
                    text(
                        "SELECT id, seq, amount, trigger, due_date, expected_on, due_in_days"
                        " FROM booking_milestones WHERE booking_id = :b ORDER BY seq"
                    ),
                    {"b": booking_id},
                )
            ).all()
        )
        demanded = sum((Decimal(i.total_amount) for i in invoices), Decimal(0))
        allocated = sum((Decimal(i.received_amount) for i in invoices), Decimal(0))
        overdue = sum(
            (
                Decimal(i.total_amount) - Decimal(i.received_amount)
                for i in invoices
                if i.due_date < day and i.received_amount < i.total_amount
            ),
            Decimal(0),
        )
        cleared = sum(
            (Decimal(p.amount) for p in payments if p.recon_state == "reconciled" or p.cleared),
            Decimal(0),
        )
        unapplied = sum(
            (Decimal(p.amount) - Decimal(p.allocated_amount) for p in payments), Decimal(0)
        )
        contractual = Decimal(booking.agreement_value)
        by_milestone = {i.milestone_id: i for i in invoices if i.milestone_id is not None}
        schedule = []
        for m in milestones:
            inv = by_milestone.get(m.id)
            due = inv.due_date if inv else (m.due_date or m.expected_on)
            schedule.append(
                c.Instalment(
                    id=m.id,
                    stage=_STAGE.get(m.trigger, "clp"),
                    amount=Decimal(m.amount),
                    due_on=due,
                    invoice_id=inv.id if inv else None,
                    paid=Decimal(inv.received_amount) if inv else Decimal(0),
                )
            )
        upcoming = [
            i.due_date for i in invoices if i.received_amount < i.total_amount and i.due_date >= day
        ]
        upcoming += [
            s.due_on for s in schedule if s.invoice_id is None and s.due_on and s.due_on >= day
        ]
        issues: list[c.Issue] = []
        if unapplied > 0:
            issues.append(
                c.Issue(
                    code="unapplied_funds",
                    message="Some money received is not allocated to an invoice yet.",
                    severity="info",
                    source_id=booking_id,
                )
            )
        if not milestones:
            issues.append(
                c.Issue(
                    code="no_schedule",
                    message="The booking has no payment schedule.",
                    severity="warning",
                    source_id=booking_id,
                )
            )
        return c.Position(
            booking_id=booking_id,
            as_of=day,
            currency=await self._currency(org, project_id),
            contractual=contractual,
            demanded=demanded,
            allocated=allocated,
            cleared=cleared,
            unapplied=unapplied,
            overdue=overdue,
            outstanding=demanded - allocated,
            future=max(Decimal(0), contractual - demanded),
            next_due=min(upcoming) if upcoming else None,
            schedule=schedule,
            statement=None,
            issues=issues,
        )

    async def statement(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        as_of: date | None,
    ) -> c.Document:
        """A PDF statement of the booking as at a date. The same statement is stored once."""
        if self.storage is None:
            raise ConflictError("File storage is not available.")
        org = caller.organization_id
        pos = await self.position(caller, project_id, booking_id, as_of)
        booking = await self._booking(org, project_id, booking_id)
        lines = [
            f"Statement of account: booking {booking.booking_number}",
            f"Buyer: {booking.buyer_name}",
            f"As at {pos.as_of.isoformat()}  ({pos.currency})",
            "",
            f"Agreement value      {pos.contractual:>16}",
            f"Demanded             {pos.demanded:>16}",
            f"Allocated            {pos.allocated:>16}",
            f"Outstanding          {pos.outstanding:>16}",
            f"Overdue              {pos.overdue:>16}",
            f"Money not allocated  {pos.unapplied:>16}",
            f"Cleared by the bank  {pos.cleared:>16}",
            f"Still to be demanded {pos.future:>16}",
            "",
            "Schedule",
        ]
        for s in pos.schedule:
            lines.append(
                f"  {s.stage:<8} {s.amount:>14}  due {s.due_on or 'not set'}  paid {s.paid}"
                f"{'  invoiced' if s.invoice_id else ''}"
            )
        raw = make_pdf("\n".join(lines), labelled=False)
        digest = hashlib.sha256(raw).hexdigest()
        existing = await self.session.scalar(
            select(PlanningFile).where(
                PlanningFile.project_id == project_id,
                PlanningFile.organization_id == org,
                PlanningFile.purpose == "export",
                PlanningFile.sha256 == digest,
            )
        )
        if existing is None:
            key = new_key(org)
            await self.storage.put(key, raw)
            existing = PlanningFile(
                organization_id=org,
                project_id=project_id,
                purpose="export",
                file_name=f"statement-{booking.booking_number}-{pos.as_of.isoformat()}.pdf",
                media_type="application/pdf",
                size_bytes=len(raw),
                sha256=digest,
                storage_key=key,
                scan_status="clean",  # made by this system, not uploaded
                uploaded_by=caller.context.actor_id,
            )
            self.session.add(existing)
            await self.session.flush()
        add_audit(
            self.session,
            caller.context,
            caller.client,
            project_id=project_id,
            source_type="booking_statement",
            source_id=booking_id,
            source_version=1,
            action="statement_made",
            detail={"as_of": pos.as_of.isoformat()},
        )
        out = c.Document(
            document_id=existing.id, file_name=existing.file_name, media_type=existing.media_type
        )
        await self.session.commit()
        return out

    # --- ageing --------------------------------------------------------------------------------

    async def ageing(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        as_of: date | None,
        bucket: str | None,
        tower_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        collector_id: uuid.UUID | None,
        disputed: bool | None,
    ) -> c.ReceivablePage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        day = as_of or await project_today(self.session, org, project_id)
        currency = await self._currency(org, project_id)
        after = decode_cursor(cursor, 2)
        rows = await self.session.execute(
            text(
                "SELECT * FROM (SELECT i.id, i.booking_id, (i.total_amount - i.received_amount) AS"
                " outstanding, i.due_date, (CAST(:d AS date) - i.due_date) AS d, u.tower_id,"
                " f.promise_on, f.owner_id, coalesce(f.status = 'disputed', false) AS disputed"
                " FROM invoices i JOIN bookings b ON b.id = i.booking_id AND b.organization_id ="
                " i.organization_id JOIN units u ON u.id = b.unit_id LEFT JOIN collection_followups f"
                " ON f.invoice_id = i.id AND f.status <> 'resolved'"
                " WHERE i.project_id = :p AND i.organization_id = :o AND i.voided_at IS NULL"
                " AND i.received_amount < i.total_amount AND i.issued_on <= CAST(:d AS date)"
                " AND b.status <> 'cancelled'"
                " AND (CAST(:t AS uuid) IS NULL OR u.tower_id = CAST(:t AS uuid))"
                " AND (CAST(:b AS uuid) IS NULL OR i.booking_id = CAST(:b AS uuid))"
                " AND (CAST(:c AS uuid) IS NULL OR f.owner_id = CAST(:c AS uuid))) x"
                " WHERE (CAST(:dis AS boolean) IS NULL OR x.disputed = CAST(:dis AS boolean))"
                " AND (CAST(:bk AS text) IS NULL OR " + BUCKET_SQL + " = CAST(:bk AS text))"
                " AND (CAST(:ad AS date) IS NULL OR (x.due_date, x.id) > (CAST(:ad AS date),"
                " CAST(:ai AS uuid))) ORDER BY x.due_date, x.id LIMIT :n"
            ),
            {
                "p": project_id,
                "o": org,
                "d": day,
                "t": tower_id,
                "b": booking_id,
                "c": collector_id,
                "dis": disputed,
                "bk": bucket,
                "ad": date.fromisoformat(after[0]) if after else None,
                "ai": after[1] if after else None,
                "n": limit + 1,
            },
        )
        found = list(rows)
        page = found[:limit]
        items = [
            c.Receivable(
                invoice_id=r.id,
                booking_id=r.booking_id,
                currency=currency,
                outstanding=Decimal(r.outstanding),
                bucket=bucket_of(int(r.d)),
                due_on=r.due_date,
                promise_on=r.promise_on,
                expected_on=r.promise_on,
                collector_id=r.owner_id,
                disputed=bool(r.disputed),
            )
            for r in page
        ]
        nxt = (
            encode_cursor(page[-1].due_date.isoformat(), page[-1].id)
            if len(found) > limit
            else None
        )
        return c.ReceivablePage(items=items, next_cursor=nxt)

    # --- follow-ups --------------------------------------------------------------------------

    async def _history(self, followup_id: uuid.UUID) -> list[c.Audit]:
        rows = await self.session.scalars(
            select(PlanningAudit)
            .where(PlanningAudit.source_id == followup_id, PlanningAudit.source_type == SOURCE)
            .order_by(PlanningAudit.occurred_at, PlanningAudit.id)
            .limit(100)
        )
        return [
            c.Audit(
                id=r.id,
                actor_id=r.actor_id,
                source_type=r.source_type,
                source_id=r.source_id,
                source_version=r.source_version,
                action=r.action,
                occurred_at=r.occurred_at,
                reason=r.reason,
            )
            for r in rows
        ]

    async def dto(self, row: CollectionFollowup) -> c.Followup:
        return c.Followup(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            invoice_id=row.invoice_id,
            owner_id=row.owner_id,
            promise_on=row.promise_on,
            next_on=row.next_on,
            reason=row.reason,
            status=row.status,
            history=await self._history(row.id),
        )

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, fid: uuid.UUID, *, lock: bool = False
    ) -> CollectionFollowup:
        stmt = select(CollectionFollowup).where(
            CollectionFollowup.id == fid,
            CollectionFollowup.organization_id == org,
            CollectionFollowup.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Follow-up not found.")
        return row

    async def list_followups(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        invoice_id: uuid.UUID | None,
        owner_id: uuid.UUID | None,
    ) -> c.FollowupPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(CollectionFollowup).where(
            CollectionFollowup.organization_id == org, CollectionFollowup.project_id == project_id
        )
        stmt = stmt.where(
            text(
                "NOT EXISTS (SELECT 1 FROM invoices i JOIN bookings b ON b.id = i.booking_id"
                " WHERE i.id = collection_followups.invoice_id AND b.status = 'cancelled')"
            )
        )
        if invoice_id:
            stmt = stmt.where(CollectionFollowup.invoice_id == invoice_id)
        if owner_id:
            stmt = stmt.where(CollectionFollowup.owner_id == owner_id)
        after = decode_cursor(cursor, 2)
        if after:
            try:
                key = (date.fromisoformat(after[0]), uuid.UUID(after[1]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(
                (CollectionFollowup.next_on > key[0])
                | ((CollectionFollowup.next_on == key[0]) & (CollectionFollowup.id > key[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(CollectionFollowup.next_on, CollectionFollowup.id).limit(limit + 1)
            )
        )
        page = rows[:limit]
        nxt = (
            encode_cursor(page[-1].next_on.isoformat(), page[-1].id) if len(rows) > limit else None
        )
        return c.FollowupPage(items=[await self.dto(r) for r in page], next_cursor=nxt)

    async def get(self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID) -> c.Followup:
        await require_project(self.session, caller.organization_id, project_id)
        return await self.dto(await self._row(caller.organization_id, project_id, fid))

    async def _owner(self, org: uuid.UUID, owner_id: uuid.UUID) -> None:
        known = await self.session.scalar(
            text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
            {"u": owner_id, "o": org},
        )
        if known is None:
            raise UnprocessableError("The owner is not in this organization.")

    async def create_row(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.FollowupCreate
    ) -> CollectionFollowup:
        """One follow-up, inside the caller's transaction (also used by the receivables import)."""
        org = caller.organization_id
        invoice = (
            await self.session.execute(
                text(
                    "SELECT id, total_amount, received_amount FROM invoices WHERE id = :i"
                    " AND project_id = :p AND organization_id = :o AND voided_at IS NULL"
                ),
                {"i": body.invoice_id, "p": project_id, "o": org},
            )
        ).first()
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.received_amount >= invoice.total_amount:
            raise ConflictError("The invoice is paid; there is nothing to follow up.")
        await self._owner(org, body.owner_id)
        row = CollectionFollowup(
            organization_id=org,
            project_id=project_id,
            invoice_id=body.invoice_id,
            owner_id=body.owner_id,
            promise_on=body.promise_on,
            next_on=body.next_on,
            reason=body.reason,
            created_by=caller.context.actor_id,
        )
        self.session.add(row)
        try:
            await self.session.flush()
        except Exception as exc:
            if "uq_collection_followups_live" in str(exc):
                raise ConflictError("This invoice already has a follow-up in progress.") from exc
            raise
        add_audit(
            self.session,
            caller.context,
            caller.client,
            project_id=project_id,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            action="opened",
            reason=body.reason[:300],
        )
        await self.session.flush()
        return row

    async def create(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.FollowupCreate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        today = await project_today(self.session, org, project_id)
        _not_in_the_past(body.next_on, today, "The date to follow up")
        _not_in_the_past(body.promise_on, today, "The promised date")

        async def work() -> tuple[int, c.Followup]:
            return 201, await self.dto(await self.create_row(caller, project_id, body))

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="collection_followup.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        fid: uuid.UUID,
        body: c.FollowupAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        today = await project_today(self.session, org, project_id)
        _not_in_the_past(body.promise_on, today, "The promised date")
        _not_in_the_past(body.next_on, today, "The date to look at this again")

        async def work() -> tuple[int, c.Followup]:
            row = await self._row(org, project_id, fid, lock=True)
            needed = ACTION_PERMISSION.get(body.action)
            if needed and not caller.can(needed):
                raise ForbiddenError
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action not in STATE_ACTIONS.get(row.status, ()):
                raise ConflictError(f"A {row.status} follow-up cannot be {past(body.action)}.")
            if body.action in ("snooze", "dispute", "escalate", "resolve") and not body.reason:
                raise UnprocessableError("Give a reason.")
            if body.action == "assign":
                if body.owner_id is None:
                    raise UnprocessableError("Choose who collects.")
                await self._owner(org, body.owner_id)
                row.owner_id = body.owner_id
            elif body.action == "promise":
                if body.promise_on is None:
                    raise UnprocessableError("Give the date promised.")
                row.promise_on = body.promise_on
                if body.next_on is not None:
                    row.next_on = body.next_on
                row.status = "open"
            elif body.action == "snooze":
                if body.next_on is None:
                    raise UnprocessableError("Give the date to look at this again.")
                row.next_on, row.status = body.next_on, "snoozed"
            elif body.action == "dispute":
                row.status = "disputed"
            elif body.action == "escalate":
                row.escalated_at = datetime.now(UTC)
                await raise_issue(
                    self.session,
                    organization_id=org,
                    project_id=project_id,
                    dedupe_key=f"followup-escalated:{row.id}",
                    code="collection_escalated",
                    message=(body.reason or "")[:300],
                    severity="warning",
                    source_type=SOURCE,
                    source_id=row.id,
                    owner_id=None,
                )
            else:  # resolve
                row.status = "resolved"
                await resolve_issue(
                    self.session,
                    organization_id=org,
                    project_id=project_id,
                    dedupe_key=f"followup-escalated:{row.id}",
                    actor_id=caller.context.actor_id,
                )
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=SOURCE,
                source_id=row.id,
                source_version=row.version,
                action=body.action,
                reason=body.reason,
            )
            await self.session.flush()
            return 200, await self.dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"collection_followup.act.{fid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )
