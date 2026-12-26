# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""P07 to P09 tendering: RFQs, quotes, comparison and awards.

* An RFQ invites active suppliers to quote for quantities of approved requisition lines, never more
  than each line has left; it holds those quantities from its first draft so competing RFQs and
  direct orders cannot take them twice. Issue locks the suppliers and scope (an immutable revision)
  and publishes an internal notice only. Close is possible only once the deadline has passed (no
  silent backdating) and opens the sealed bids.
* A quote is accepted only from an invited, active supplier, before the deadline, for exactly the
  invited lines, with clean evidence, a validity date and taxes from a configured, dated tax code.
  Until the RFQ closes, a quote is visible only to the person who entered it and carries no amount
  in any list.
* The comparison normalizes each offer to landed cost per item base unit, with validity, warranty,
  schedule and eligibility flags, and highlights the lowest eligible offer. It never selects.
* An award is made by a person, after close: split and partial shares are allowed within what is
  left of each invitation and each offer; fewer eligible quotes than the policy minimum needs a
  reviewed waiver; a share that is not the lowest eligible offer is flagged for review with the
  selection reason. Concurrent awards are serialized on the RFQ's row lock and rechecked at
  approval, so aggregate over-allocation is refused.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.planhub.interface import project_today
from app.modules.procurement.common.base import Rc5Base, dumped, now
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    HiddenError,
    InvalidTransitionError,
    OverAllocationError,
)
from app.modules.procurement.common.money import (
    ZERO,
    LineMoney,
    dec,
    line_money,
    m,
    price,
    q4,
    qty,
    total,
)
from app.modules.procurement.contract import (
    Rc5Award,
    Rc5AwardAction,
    Rc5AwardCheck,
    Rc5AwardCreate,
    Rc5AwardEdit,
    Rc5AwardRecord,
    Rc5Comparison,
    Rc5ComparisonPage,
    Rc5Cost,
    Rc5Invite,
    Rc5Offer,
    Rc5Preview,
    Rc5Quote,
    Rc5QuoteAction,
    Rc5QuoteCheck,
    Rc5QuoteCreate,
    Rc5QuoteEdit,
    Rc5QuoteRecord,
    Rc5Ref,
    Rc5Rfq,
    Rc5RfqAction,
    Rc5RfqCheck,
    Rc5RfqCreate,
    Rc5RfqEdit,
    Rc5RfqRecord,
    Rc5Variance,
    Rc5Winner,
)
from app.modules.procurement.sourcing import ledger
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing import support as sup
from app.modules.procurement.sourcing.models import (
    ProcurementAward,
    ProcurementAwardLine,
    ProcurementQuote,
    ProcurementQuoteLine,
    ProcurementRequisition,
    ProcurementRfq,
    ProcurementRfqLine,
    ProcurementRfqSupplier,
    ProcurementVendor,
)
from app.modules.procurement.sourcing.svc_base import SourcingBase

EDITABLE = ("draft", "returned")
RFQ_DOCS = ("other", "quote")
QUOTE_DOCS = ("quote",)
COMPARED = ("submitted", "approved", "expired")


# --- wire projections -----------------------------------------------------------------------------


def _rfq_data(
    row: ProcurementRfq, lines: list[ProcurementRfqLine], suppliers: list[ProcurementRfqSupplier]
) -> Rc5Rfq:
    return Rc5Rfq(
        issued_on=row.issued_on,
        closes_at=row.closes_at,
        suppliers=[s.vendor_id for s in suppliers],
        terms=row.terms,
        documents=list(row.documents or []),
        lines=[
            Rc5Invite(
                key=x.line_key,
                quantity=qty(x.quantity),
                need=Rc5Ref(
                    kind="requisition",
                    id=x.requisition_id,
                    version=x.requisition_version,
                    line_key=x.requisition_line_key,
                ),
            )
            for x in lines
        ],
    )


def _quote_data(row: ProcurementQuote, lines: list[ProcurementQuoteLine]) -> Rc5Quote:
    return Rc5Quote(
        rfq=Rc5Ref(kind="rfq", id=row.rfq_id, version=row.rfq_version),
        vendor_id=row.vendor_id,
        vendor_reference=row.vendor_reference,
        quoted_on=row.quoted_on,
        valid_until=row.valid_until,
        payment_terms=row.payment_terms,
        documents=list(row.documents or []),
        lines=[
            Rc5Offer(
                key=x.line_key,
                delivery_on=x.delivery_on,
                warranty=x.warranty,
                invitation=Rc5Ref(
                    kind="rfq", id=row.rfq_id, version=row.rfq_version, line_key=x.invitation_key
                ),
                cost=Rc5Cost(
                    quantity=qty(x.quantity),
                    unit_rate=price(x.unit_rate),
                    discount=m(x.discount),
                    tax_code=x.tax_code,
                    tax_rate=sup.fraction(x.tax_rate),
                    freight=m(x.freight),
                    other=m(x.other),
                ),
            )
            for x in lines
        ],
    )


def _award_data(row: ProcurementAward, lines: list[ProcurementAwardLine]) -> Rc5Award:
    return Rc5Award(
        rfq=Rc5Ref(kind="rfq", id=row.rfq_id, version=row.rfq_version),
        selection_reason=row.selection_reason,
        waiver_reason=row.waiver_reason,
        lines=[
            Rc5Winner(
                key=x.line_key,
                quantity=qty(x.quantity),
                offer=Rc5Ref(
                    kind="quote", id=x.quote_id, version=x.quote_version, line_key=x.quote_line_key
                ),
            )
            for x in lines
        ],
    )


def comparable(ql: ProcurementQuoteLine) -> Decimal:
    """Landed cost per item base unit (quotes are made in the item's base unit; nothing is
    converted silently)."""
    return q4(Decimal(ql.gross) / Decimal(ql.quantity)) if ql.quantity else ZERO


def _cost_money(c: Rc5Cost) -> LineMoney:
    return line_money(
        dec(c.quantity, "quantity"),
        dec(c.unit_rate, "rate"),
        discount=dec(c.discount, "discount"),
        tax_rate=dec(c.tax_rate, "tax rate"),
        freight=dec(c.freight, "freight"),
        other=dec(c.other, "other charge"),
    )


def share_money(ql: ProcurementQuoteLine, quantity: Decimal) -> LineMoney:
    """The quoted line's money for an awarded share: discount and charges pro rata."""
    whole = Decimal(ql.quantity)
    return line_money(
        quantity,
        Decimal(ql.unit_rate),
        discount=sup.share(Decimal(ql.discount), quantity, whole),
        tax_rate=Decimal(ql.tax_rate),
        freight=sup.share(Decimal(ql.freight), quantity, whole),
        other=sup.share(Decimal(ql.other), quantity, whole),
    )


@dataclass
class Survey:
    """What the award checks learned about the RFQ's quotes (reused by the create)."""

    rfq: ProcurementRfq
    invites: dict[uuid.UUID, ProcurementRfqLine]
    quotes: dict[uuid.UUID, ProcurementQuote]
    offers: dict[tuple[uuid.UUID, uuid.UUID], ProcurementQuoteLine]
    lowest: dict[uuid.UUID, Decimal] = field(default_factory=dict)
    eligible_count: dict[uuid.UUID, int] = field(default_factory=dict)


async def survey(
    session: AsyncSession,
    rfq: ProcurementRfq,
    on: date,
    *,
    statuses: tuple[str, ...] = ("approved",),
) -> Survey:
    invites = {x.line_key: x for x in await repo.rfq_lines(session, rfq.id)}
    quotes = {q.id: q for q in await repo.quotes_of_rfq(session, rfq.project_id, rfq.id, statuses)}
    lines = await repo.quote_lines(session, list(quotes))
    vendors = await repo.many(
        session,
        ProcurementVendor,
        rfq.organization_id,
        rfq.project_id,
        [q.vendor_id for q in quotes.values()],
    )
    f = Survey(
        rfq=rfq, invites=invites, quotes=quotes, offers={(x.quote_id, x.line_key): x for x in lines}
    )
    for x in lines:
        q = quotes[x.quote_id]
        v = vendors.get(q.vendor_id)
        if q.status != "approved" or q.valid_until < on or v is None or v.status != "active":
            continue
        unit = comparable(x)
        f.eligible_count[x.invitation_key] = f.eligible_count.get(x.invitation_key, 0) + 1
        if x.invitation_key not in f.lowest or unit < f.lowest[x.invitation_key]:
            f.lowest[x.invitation_key] = unit
    return f


class TenderService(SourcingBase):
    # ==== P07 RFQs ================================================================================

    async def _rfq(self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False) -> ProcurementRfq:
        row = await repo.one(
            self.session, ProcurementRfq, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None or not rc.sees_all(row.department_ids or []):
            raise HiddenError
        return row

    async def _rfq_checks(
        self, rc: Rc5Caller, d: Rc5Rfq, row: ProcurementRfq | None, *, lock: bool = False
    ) -> tuple[list[Rc5Variance], dict[str, Any], dict[tuple[uuid.UUID, uuid.UUID | None], Any]]:
        issues: list[Rc5Variance] = []
        if row is not None and row.status not in EDITABLE:
            issues.append(
                sup.issue(
                    "not_editable", f"A {row.status} RFQ cannot be revised: its scope is locked."
                )
            )
        keys = [x.key for x in d.lines]
        needs = [(x.need.id, x.need.line_key) for x in d.lines]
        if len(set(keys)) != len(keys) or len(set(needs)) != len(needs):
            raise UnprocessableError(
                "Each invitation needs its own key and its own requisition line."
            )
        if len(set(d.suppliers)) != len(d.suppliers):
            raise UnprocessableError("A supplier is invited twice.")
        if len(d.lines) > repo.MAX_LINES or len(d.suppliers) > repo.MAX_LINES:
            raise UnprocessableError("Too many lines or suppliers for one RFQ.")
        for x in d.lines:
            if x.need.kind != "requisition" or x.need.line_key is None:
                raise UnprocessableError(
                    "Each invitation must reference a requisition line (kind, id, version, line_key)."
                )
        if d.closes_at.tzinfo is None:
            raise UnprocessableError("The closing time needs a time zone.")
        today = await self.today(rc)
        if d.issued_on < today:
            issues.append(
                sup.issue(
                    "backdated", "The issue date cannot be in the past.", observed=d.issued_on
                )
            )
        if d.closes_at <= now():
            issues.append(sup.issue("deadline_past", "The closing time must be in the future."))
        prs = await repo.many(
            self.session,
            ProcurementRequisition,
            rc.organization_id,
            rc.project_id,
            [n[0] for n in needs],
            lock=lock,
        )
        mine: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
        if row is not None:
            for r in await repo.reservations_of_consumer(
                self.session, rc.project_id, "rfq", row.id, None
            ):
                mine[(r.source_id, r.line_key)] = Decimal(r.quantity)
        found: dict[tuple[uuid.UUID, uuid.UUID | None], Any] = {}
        depts: set[uuid.UUID] = set()
        for x in d.lines:
            pr = prs.get(x.need.id)
            lk = x.need.line_key
            if pr is None or lk is None or not rc.sees_all(pr.department_ids or []):
                issues.append(
                    sup.issue(
                        "need_unknown", "The requisition line is not available.", line_key=x.key
                    )
                )
                continue
            if pr.status not in repo.OPEN_PR:
                issues.append(
                    sup.issue(
                        "need_not_approved",
                        "Only approved requisition lines can be tendered.",
                        line_key=x.key,
                    )
                )
                continue
            if pr.version != x.need.version:
                issues.append(
                    sup.issue(
                        "stale_source",
                        "The requisition changed; preview again.",
                        line_key=x.key,
                        expected=pr.version,
                        observed=x.need.version,
                    )
                )
            line = await repo.requisition_line(self.session, pr.id, lk, lock=lock)
            if line is None:
                issues.append(
                    sup.issue(
                        "need_unknown", "The requisition line is not available.", line_key=x.key
                    )
                )
                continue
            residual = Decimal(line.quantity) - Decimal(line.reserved) + mine.get((pr.id, lk), ZERO)
            q = dec(x.quantity, "quantity")
            if q <= 0:
                issues.append(
                    sup.issue("quantity", "The quantity must be above zero.", line_key=x.key)
                )
            elif q > residual:
                issues.append(
                    sup.issue(
                        "over_allocated",
                        "More than the requisition line has left.",
                        line_key=x.key,
                        expected=qty(residual),
                        observed=x.quantity,
                    )
                )
            depts.add(line.department_id)
            found[(pr.id, lk)] = (pr, line)
        rc.guard_departments(depts)
        vendors = await repo.many(
            self.session, ProcurementVendor, rc.organization_id, rc.project_id, d.suppliers
        )
        for vid in d.suppliers:
            v = vendors.get(vid)
            if v is None or v.status != "active":
                issues.append(
                    sup.issue(
                        "supplier_inactive",
                        "Only active suppliers of this project can be invited.",
                        observed=vid,
                    )
                )
        policy = await repo.effective_policy(
            self.session, rc.organization_id, rc.project_id, today, ("active",)
        )
        if policy is not None and len(d.suppliers) < policy.quote_minimum:
            issues.append(
                sup.issue(
                    "below_quote_minimum",
                    f"The policy asks for {policy.quote_minimum} quotes; an award "
                    "with fewer eligible quotes needs a reviewed waiver.",
                    block=False,
                )
            )
        issues += await self.evidence_issues(
            rc, list(d.documents), RFQ_DOCS, kind="rfq", record_id=None if row is None else row.id
        )
        bind = {
            "needs": {str(k): v.version for k, v in sorted(prs.items())},
            "vendors": {str(k): v.version for k, v in sorted(vendors.items())},
            "row": None if row is None else [str(row.id), row.version],
        }
        return issues, bind, found

    async def _rfq_parts(
        self, row: ProcurementRfq
    ) -> tuple[list[ProcurementRfqLine], list[ProcurementRfqSupplier]]:
        return await repo.rfq_lines(self.session, row.id), await repo.rfq_suppliers(
            self.session, row.id
        )

    async def _rfq_record(
        self, rc: Rc5Caller, row: ProcurementRfq, issues: list[Rc5Variance] | None = None
    ) -> Rc5RfqRecord:
        await self.session.flush()
        lines, suppliers = await self._rfq_parts(row)
        return Rc5RfqRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_rfq_data(row, lines, suppliers),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=None,
            actions=self.actions(rc, "rfq", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _write_rfq(
        self,
        rc: Rc5Caller,
        row: ProcurementRfq,
        d: Rc5Rfq,
        found: dict[tuple[uuid.UUID, uuid.UUID | None], Any],
    ) -> None:
        await ledger.release(
            self.session, rc.organization_id, rc.project_id, consumer_kind="rfq", consumer_id=row.id
        )
        await repo.drop_lines(self.session, ProcurementRfqLine, ProcurementRfqLine.rfq_id, row.id)
        await repo.drop_lines(
            self.session, ProcurementRfqSupplier, ProcurementRfqSupplier.rfq_id, row.id
        )
        vendors = await repo.many(
            self.session, ProcurementVendor, rc.organization_id, rc.project_id, d.suppliers
        )
        for vid in d.suppliers:
            self.session.add(
                ProcurementRfqSupplier(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    rfq_id=row.id,
                    vendor_id=vid,
                    vendor_version=vendors[vid].version,
                )
            )
        depts: set[uuid.UUID] = set()
        for pos, x in enumerate(d.lines):
            pr, line = found[(x.need.id, x.need.line_key)]
            depts.add(line.department_id)
            self.session.add(
                ProcurementRfqLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    rfq_id=row.id,
                    line_key=x.key,
                    position=pos,
                    requisition_id=pr.id,
                    requisition_version=pr.version,
                    requisition_line_key=line.line_key,
                    item_id=line.item_id,
                    quantity=dec(x.quantity),
                    needed_on=line.needed_on,
                    department_id=line.department_id,
                    store_id=line.store_id,
                )
            )
        row.department_ids = sorted(depts)
        await self.session.flush()
        for x in d.lines:
            pr, line = found[(x.need.id, x.need.line_key)]
            await ledger.reserve(
                self.session,
                rc.organization_id,
                rc.project_id,
                kind="requisition",
                source_id=pr.id,
                line_key=line.line_key,
                quantity=dec(x.quantity),
                consumer_kind="rfq",
                consumer_id=row.id,
                consumer_line_key=x.key,
            )

    async def _index_rfq(self, rc: Rc5Caller | None, row: ProcurementRfq) -> None:
        lines = await repo.rfq_lines(self.session, row.id)
        await index_rfq(Rc5Base(self.session), row, lines)

    @staticmethod
    def _apply_rfq(row: ProcurementRfq, d: Rc5Rfq) -> None:
        row.issued_on, row.closes_at, row.terms, row.documents = (
            d.issued_on,
            d.closes_at,
            d.terms,
            list(d.documents),
        )

    async def preview_rfq(self, rc: Rc5Caller, body: Rc5RfqCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            d = body.data.model_copy(update={"documents": list(dict.fromkeys(body.data.documents))})
            existing = self.existing_of(body.existing, "rfq")
            row = None
            if existing is not None:
                row = await self._rfq(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind, _ = await self._rfq_checks(rc, d, row)
            digest, expires = await self.new_preview(rc, "rfq", self.payload(d, existing), bind)
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_rfq(self, rc: Rc5Caller, body: Rc5RfqCreate, key: str) -> Any:
        async def work() -> Rc5RfqRecord:
            d = body.data.model_copy(update={"documents": list(dict.fromkeys(body.data.documents))})
            issues, bind, found = await self._rfq_checks(rc, d, None, lock=True)
            await self.use_preview(rc, "rfq", self.payload(d, None), body.digest, bind)
            sup.refuse_blocking(issues)
            row = ProcurementRfq(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, "rfq", "RFQ"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_rfq(row, d)
            self.session.add(row)
            await self.session.flush()
            await self._write_rfq(rc, row, d, found)
            await self.claim(rc, list(d.documents), RFQ_DOCS, "rfq", row.id)
            await self._after_rfq(rc, row, "create", None)
            return await self._rfq_record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after_rfq(
        self, rc: Rc5Caller, row: ProcurementRfq, event: str, reason: str | None
    ) -> None:
        lines, suppliers = await self._rfq_parts(row)
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="rfq",
            record_id=row.id,
            version=row.version,
            event=event,
            data=_rfq_data(row, lines, suppliers),
            reason=reason,
        )
        await self._index_rfq(rc, row)
        self.audit(rc, "rfq", row.id, row.version, event, reason, [("status", None, row.status)])

    async def get_rfq(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5RfqRecord:
        return await self._rfq_record(rc, await self._rfq(rc, id))

    async def revise_rfq(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5RfqEdit, key: str) -> Any:
        async def work() -> Rc5RfqRecord:
            d = body.data.model_copy(update={"documents": list(dict.fromkeys(body.data.documents))})
            row = await self._rfq(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            issues, bind, found = await self._rfq_checks(rc, d, row, lock=True)
            await self.use_preview(
                rc, "rfq", self.payload(d, (row.id, body.expected_version)), body.digest, bind
            )
            sup.refuse_blocking(issues)
            self._apply_rfq(row, d)
            row.status, row.version = "draft", row.version + 1
            await self._write_rfq(rc, row, d, found)
            await self.claim(rc, list(d.documents), RFQ_DOCS, "rfq", row.id)
            await self._after_rfq(rc, row, "revise", body.reason)
            return await self._rfq_record(rc, row, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_rfq(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5RfqAction, key: str) -> Any:
        rc.require_action("rc5ActRfq", body.action)

        async def work() -> Rc5RfqRecord:
            row = await self._rfq(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("rfq", row, body.action)
            a = body.action
            if a == "issue":
                await self._issue(rc, row, body.reason)
            elif a == "close":
                await self._close(rc, row, body.reason)
            elif a == "cancel" and row.status == "approved":
                row.status, row.version = "cancelled", row.version + 1
                self.audit(
                    rc,
                    "rfq",
                    row.id,
                    row.version,
                    "cancel",
                    body.reason,
                    [("status", "approved", "cancelled")],
                )
            else:

                async def recheck() -> None:
                    lines, suppliers = await self._rfq_parts(row)
                    issues, _, _ = await self._rfq_checks(
                        rc, _rfq_data(row, lines, suppliers), row, lock=True
                    )
                    sup.refuse_blocking([i for i in issues if i.code not in ("backdated",)])

                await self.lifecycle(
                    rc, row, "rfq", a, body.reason, body.approval_id, before_submit=recheck
                )
            await self.session.flush()
            if row.status in ("cancelled", "rejected", "closed"):
                await ledger.sync_rfq(self.session, row)
            lines, suppliers = await self._rfq_parts(row)
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="rfq",
                record_id=row.id,
                version=row.version,
                event=a,
                data=_rfq_data(row, lines, suppliers),
                reason=body.reason,
            )
            await self._index_rfq(rc, row)
            return await self._rfq_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _issue(self, rc: Rc5Caller, row: ProcurementRfq, reason: str) -> None:
        if now() >= row.closes_at:
            raise InvalidTransitionError(
                "The closing time has passed; revise the RFQ before issuing it."
            )
        suppliers = await repo.rfq_suppliers(self.session, row.id)
        vendors = await repo.many(
            self.session,
            ProcurementVendor,
            rc.organization_id,
            rc.project_id,
            [s.vendor_id for s in suppliers],
        )
        if any(
            vendors.get(s.vendor_id) is None or vendors[s.vendor_id].status != "active"
            for s in suppliers
        ):
            raise InvalidTransitionError("An invited supplier is no longer active.")
        row.status, row.version = "issued", row.version + 1
        row.issued_at, row.issued_by, row.issued_version = now(), rc.actor_id, row.version
        self.audit(
            rc, "rfq", row.id, row.version, "issue", reason, [("status", "approved", "issued")]
        )
        await self.emit(
            rc,
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            event="rfq.issued",
            kind="rfq",
            id=row.id,
            version=row.version,
            payload={
                "rfq_id": str(row.id),
                "closes_at": row.closes_at.isoformat(),
                "suppliers": [str(s.vendor_id) for s in suppliers],
            },
        )

    async def _close(self, rc: Rc5Caller, row: ProcurementRfq, reason: str) -> None:
        if now() < row.closes_at:
            raise InvalidTransitionError(
                "The deadline has not passed; bids stay sealed until it does."
            )
        row.status, row.version = "closed", row.version + 1
        row.closed_at, row.closed_by = now(), rc.actor_id
        self.audit(
            rc, "rfq", row.id, row.version, "close", reason, [("status", "issued", "closed")]
        )
        await self.session.flush()
        # late drafts can no longer be submitted; every bid is now opened in the lists
        for q in await repo.quotes_of_rfq(
            self.session, rc.project_id, row.id, ("draft", "returned", "submitted", "approved")
        ):
            if q.status in EDITABLE:
                q.status, q.version = "expired", q.version + 1
                self.audit(
                    rc,
                    "quote",
                    q.id,
                    q.version,
                    "expire",
                    "The RFQ closed before it was submitted.",
                    [("status", None, "expired")],
                )
            await self._index_quote(q, row)
        await self.emit(
            rc,
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            event="rfq.closed",
            kind="rfq",
            id=row.id,
            version=row.version,
            payload={"rfq_id": str(row.id)},
        )

    # ==== P09 comparison ==========================================================================

    async def compare_quotes(
        self, rc: Rc5Caller, id: uuid.UUID, cursor: str | None = None, limit: int = 50
    ) -> Rc5ComparisonPage:
        rfq = await self._rfq(rc, id)
        if rfq.status != "closed":
            raise InvalidTransitionError("Bids are compared only after the RFQ has closed.")
        size = max(1, min(limit or 50, 100))
        on = await self.today(rc)
        f = await survey(self.session, rfq, on, statuses=COMPARED)
        vendors = await repo.many(
            self.session,
            ProcurementVendor,
            rc.organization_id,
            rc.project_id,
            [q.vendor_id for q in f.quotes.values()],
        )
        rows: list[tuple[int, Decimal, uuid.UUID, Rc5Comparison]] = []
        for (qid, _), ql in f.offers.items():
            q = f.quotes[qid]
            invite = f.invites.get(ql.invitation_key)
            if invite is None:
                continue
            v = vendors.get(q.vendor_id)
            unit = comparable(ql)
            flags: list[str] = []
            expired = q.valid_until < on
            if q.status != "approved":
                flags.append("not_approved")
            if expired:
                flags.append("expired")
            if v is None or v.status != "active":
                flags.append("supplier_inactive")
            if Decimal(ql.quantity) < Decimal(invite.quantity):
                flags.append("partial_quantity")
            flags.append("late_delivery" if ql.delivery_on > invite.needed_on else "on_schedule")
            flags.append(f"warranty: {ql.warranty}"[:500] if ql.warranty else "no_warranty")
            flags.append(f"valid_until: {q.valid_until.isoformat()}")
            eligible = (
                q.status == "approved" and not expired and v is not None and v.status == "active"
            )
            if eligible and f.lowest.get(ql.invitation_key) == unit:
                flags.append("lowest_eligible")
            rows.append(
                (
                    invite.position,
                    unit,
                    ql.id,
                    Rc5Comparison(
                        need=Rc5Ref(
                            kind="requisition",
                            id=invite.requisition_id,
                            version=invite.requisition_version,
                            line_key=invite.requisition_line_key,
                        ),
                        quote_line=Rc5Ref(
                            kind="quote", id=q.id, version=q.version, line_key=ql.line_key
                        ),
                        vendor_id=q.vendor_id,
                        offered=qty(ql.quantity),
                        landed=m(ql.gross),
                        comparable_unit=price(unit),
                        delivery_on=ql.delivery_on,
                        eligible=eligible,
                        flags=flags,
                    ),
                )
            )
        rows.sort(key=lambda r: (r[0], r[1], r[2]))
        start = 0
        after = self.after(cursor, rc, f"cmp:{rfq.id}"[:40])
        if after is not None:
            start = next((i + 1 for i, r in enumerate(rows) if r[2] == after[1]), len(rows))
        page = rows[start : start + size]
        more = start + size < len(rows)
        nxt = (
            self.cursor(rc, f"cmp:{rfq.id}"[:40], start + size, page[-1][2])
            if more and page
            else None
        )
        return Rc5ComparisonPage(items=[r[3] for r in page], next_cursor=nxt)

    # ==== P08 quotes ==============================================================================

    async def _quote(
        self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False
    ) -> tuple[ProcurementQuote, ProcurementRfq]:
        row = await repo.one(
            self.session, ProcurementQuote, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None:
            raise HiddenError
        rfq = await repo.one(
            self.session, ProcurementRfq, rc.organization_id, rc.project_id, row.rfq_id
        )
        if rfq is None or not rc.sees_all(rfq.department_ids or []):
            raise HiddenError
        # a sealed bid: before the RFQ closes only the person who entered or sent it can see it
        if rfq.status != "closed" and rc.actor_id not in (row.created_by, row.submitted_by):
            raise HiddenError
        return row, rfq

    async def _quote_checks(
        self, rc: Rc5Caller, d: Rc5Quote, row: ProcurementQuote | None, *, lock: bool = False
    ) -> tuple[
        list[Rc5Variance],
        dict[str, Any],
        tuple[ProcurementRfq, dict[uuid.UUID, ProcurementRfqLine], dict[uuid.UUID, LineMoney]],
    ]:
        if d.rfq.kind != "rfq":
            raise UnprocessableError("A quote answers an RFQ.")
        rfq = await self._rfq(rc, d.rfq.id, lock=lock)
        issues: list[Rc5Variance] = []
        if row is not None:
            if row.status not in EDITABLE:
                issues.append(sup.issue("not_editable", f"A {row.status} quote cannot be revised."))
            if row.rfq_id != rfq.id or row.vendor_id != d.vendor_id:
                issues.append(sup.issue("fixed", "A quote stays with its RFQ and supplier."))
        if rfq.status != "issued":
            issues.append(sup.issue("rfq_not_open", "The RFQ is not open for quotes."))
        if rfq.version != d.rfq.version:
            issues.append(
                sup.issue(
                    "stale_source",
                    "The RFQ changed; preview again.",
                    expected=rfq.version,
                    observed=d.rfq.version,
                )
            )
        if now() >= rfq.closes_at:
            issues.append(
                sup.issue(
                    "deadline_passed", "The RFQ deadline has passed; late quotes are not accepted."
                )
            )
        invited = {s.vendor_id for s in await repo.rfq_suppliers(self.session, rfq.id)}
        vendor = await repo.one(
            self.session, ProcurementVendor, rc.organization_id, rc.project_id, d.vendor_id
        )
        if d.vendor_id not in invited:
            issues.append(sup.issue("not_invited", "This supplier was not invited to the RFQ."))
        if vendor is None or vendor.status != "active":
            issues.append(sup.issue("supplier_inactive", "The supplier is not active."))
        if (
            await repo.live_quote(
                self.session, rfq.id, d.vendor_id, None if row is None else row.id
            )
            is not None
        ):
            issues.append(
                sup.issue("duplicate", "This supplier already has a live quote for the RFQ.")
            )
        today = await self.today(rc)
        if d.quoted_on > today:
            issues.append(sup.issue("future_quote", "A quote cannot be dated in the future."))
        if d.valid_until < d.quoted_on:
            issues.append(sup.issue("validity", "The validity ends before the quote date."))
        elif d.valid_until < today:
            issues.append(sup.issue("expired", "The quote's validity has already ended."))
        invites = {x.line_key: x for x in await repo.rfq_lines(self.session, rfq.id)}
        keys = [o.key for o in d.lines]
        inv_keys = [o.invitation.line_key for o in d.lines]
        if len(set(keys)) != len(keys) or len(set(inv_keys)) != len(inv_keys):
            raise UnprocessableError("Each quoted line needs its own key and its own invitation.")
        money: dict[uuid.UUID, LineMoney] = {}
        taxes: dict[str, int] = {}
        for o in d.lines:
            inv = o.invitation
            invite = invites.get(inv.line_key) if inv.line_key is not None else None
            if inv.kind != "rfq" or inv.id != rfq.id or invite is None:
                issues.append(
                    sup.issue(
                        "not_invited_line",
                        "The quoted line does not match an invitation of this RFQ.",
                        line_key=o.key,
                    )
                )
                continue
            if inv.version != rfq.version:
                issues.append(
                    sup.issue("stale_source", "The RFQ changed; preview again.", line_key=o.key)
                )
            c = o.cost
            q = dec(c.quantity, "quantity")
            if q <= 0:
                issues.append(
                    sup.issue("quantity", "The quantity must be above zero.", line_key=o.key)
                )
            elif q > Decimal(invite.quantity):
                issues.append(
                    sup.issue(
                        "over_invited",
                        "More than the invited quantity.",
                        line_key=o.key,
                        expected=qty(invite.quantity),
                        observed=c.quantity,
                    )
                )
            elif q < Decimal(invite.quantity):
                issues.append(
                    sup.issue(
                        "partial_quantity",
                        "Less than the invited quantity.",
                        block=False,
                        line_key=o.key,
                    )
                )
            if min(dec(c.discount), dec(c.freight), dec(c.other)) < 0:
                issues.append(
                    sup.issue(
                        "negative", "Discounts and charges cannot be negative.", line_key=o.key
                    )
                )
                continue
            rate = dec(c.tax_rate, "tax rate")
            if c.tax_code is not None:
                ref = await repo.reference_by_code(
                    self.session, rc.project_id, "tax_code", sup.code_key(c.tax_code)
                )
                ver = (
                    None
                    if ref is None
                    else await repo.reference_version_on(
                        self.session, rc.project_id, ref.id, d.quoted_on
                    )
                )
                if ref is None or ver is None or not ver.active or ver.rate is None:
                    issues.append(
                        sup.issue(
                            "tax_code",
                            "The tax code is not configured for the quote date.",
                            line_key=o.key,
                            observed=c.tax_code,
                        )
                    )
                else:
                    taxes[ref.code_key] = ver.version
                    if Decimal(ver.rate) != rate:
                        issues.append(
                            sup.issue(
                                "tax_rate",
                                "The tax rate differs from the configured rate.",
                                line_key=o.key,
                                expected=sup.fraction(ver.rate),
                                observed=c.tax_rate,
                            )
                        )
            elif rate != 0:
                issues.append(
                    sup.issue(
                        "tax_code_required",
                        "A tax rate needs a configured tax code.",
                        line_key=o.key,
                    )
                )
            if o.delivery_on < d.quoted_on:
                issues.append(
                    sup.issue("delivery", "Delivery cannot precede the quote.", line_key=o.key)
                )
            try:
                money[o.key] = _cost_money(c)
            except UnprocessableError as exc:
                issues.append(sup.issue("discount", exc.message, line_key=o.key))
        issues += await self.evidence_issues(
            rc,
            list(d.documents),
            QUOTE_DOCS,
            kind="quote",
            record_id=None if row is None else row.id,
            required=True,
            what="quote documents",
        )
        bind = {
            "rfq": rfq.version,
            "vendor": None if vendor is None else vendor.version,
            "tax": dict(sorted(taxes.items())),
            "row": None if row is None else [str(row.id), row.version],
        }
        return issues, bind, (rfq, invites, money)

    async def _quote_record(
        self,
        rc: Rc5Caller,
        row: ProcurementQuote,
        rfq: ProcurementRfq,
        issues: list[Rc5Variance] | None = None,
    ) -> Rc5QuoteRecord:
        await self.session.flush()
        lines = await repo.quote_lines(self.session, [row.id])
        extra = list(issues or [])
        if row.status in ("submitted", "approved") and row.valid_until < await self.today(rc):
            extra.append(sup.issue("expired", "The quote's validity has ended.", block=False))
        return Rc5QuoteRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_quote_data(row, lines),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=sup.amounts(Decimal(row.base), Decimal(row.tax), Decimal(row.charges)),
            actions=self.actions(rc, "quote", row),
            issues=extra,
            previous_id=row.previous_id,
        )

    async def _index_quote(self, row: ProcurementQuote, rfq: ProcurementRfq) -> None:
        await index_quote(
            Rc5Base(self.session), row, rfq, await repo.quote_lines(self.session, [row.id])
        )

    async def _write_quote(
        self,
        rc: Rc5Caller,
        row: ProcurementQuote,
        d: Rc5Quote,
        invites: dict[uuid.UUID, ProcurementRfqLine],
        money: dict[uuid.UUID, LineMoney],
    ) -> None:
        await repo.drop_lines(
            self.session, ProcurementQuoteLine, ProcurementQuoteLine.quote_id, row.id
        )
        for pos, o in enumerate(d.lines):
            c, lm = o.cost, money[o.key]
            invite = (
                invites.get(o.invitation.line_key) if o.invitation.line_key is not None else None
            )
            if invite is None:  # refused by the checks before any write
                raise UnprocessableError(
                    "The quoted line does not match an invitation of this RFQ."
                )
            self.session.add(
                ProcurementQuoteLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    quote_id=row.id,
                    rfq_id=row.rfq_id,
                    line_key=o.key,
                    position=pos,
                    invitation_key=invite.line_key,
                    item_id=invite.item_id,
                    quantity=dec(c.quantity),
                    unit_rate=dec(c.unit_rate),
                    discount=dec(c.discount),
                    tax_code=c.tax_code,
                    tax_rate=dec(c.tax_rate),
                    freight=dec(c.freight),
                    other=dec(c.other),
                    base=lm.base,
                    tax=lm.tax,
                    charges=lm.charges,
                    gross=lm.gross,
                    delivery_on=o.delivery_on,
                    warranty=o.warranty,
                )
            )
        t = total(list(money.values()))
        row.base, row.tax, row.charges, row.gross = t.base, t.tax, t.charges, t.gross
        await self.session.flush()

    @staticmethod
    def _apply_quote(row: ProcurementQuote, d: Rc5Quote) -> None:
        row.rfq_version, row.vendor_reference = d.rfq.version, d.vendor_reference
        row.quoted_on, row.valid_until, row.payment_terms = (
            d.quoted_on,
            d.valid_until,
            d.payment_terms,
        )
        row.documents = list(d.documents)

    def _quote_preview(
        self,
        digest: str,
        expires: Any,
        issues: list[Rc5Variance],
        money: dict[uuid.UUID, LineMoney],
    ) -> Rc5Preview:
        t = total(list(money.values()))
        return Rc5Preview(
            digest=digest,
            expires_at=expires,
            amounts=sup.amounts(t.base, t.tax, t.charges),
            impact=[],
            issues=issues,
            authority_changes=[],
        )

    async def preview_quote(self, rc: Rc5Caller, body: Rc5QuoteCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            d = body.data.model_copy(update={"documents": list(dict.fromkeys(body.data.documents))})
            existing = self.existing_of(body.existing, "quote")
            row = None
            if existing is not None:
                row, _ = await self._quote(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind, (_, _, money) = await self._quote_checks(rc, d, row)
            digest, expires = await self.new_preview(rc, "quote", self.payload(d, existing), bind)
            return self._quote_preview(digest, expires, issues, money)

        return await self.keyed(rc, key, dumped(body), work)

    async def create_quote(self, rc: Rc5Caller, body: Rc5QuoteCreate, key: str) -> Any:
        async def work() -> Rc5QuoteRecord:
            d = body.data.model_copy(update={"documents": list(dict.fromkeys(body.data.documents))})
            await repo.advisory(self.session, f"procurement.quote:{d.rfq.id}:{d.vendor_id}")
            issues, bind, (rfq, invites, money) = await self._quote_checks(rc, d, None, lock=True)
            await self.use_preview(rc, "quote", self.payload(d, None), body.digest, bind)
            sup.refuse_blocking(issues)
            row = ProcurementQuote(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                rfq_id=rfq.id,
                vendor_id=d.vendor_id,
                reference=await self.next_reference(rc, "quote", "QT"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_quote(row, d)
            self.session.add(row)
            await self.session.flush()
            await self._write_quote(rc, row, d, invites, money)
            await self.claim(rc, list(d.documents), QUOTE_DOCS, "quote", row.id)
            await self._after_quote(rc, row, rfq, "create", None)
            return await self._quote_record(rc, row, rfq, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after_quote(
        self,
        rc: Rc5Caller,
        row: ProcurementQuote,
        rfq: ProcurementRfq,
        event: str,
        reason: str | None,
    ) -> None:
        lines = await repo.quote_lines(self.session, [row.id])
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="quote",
            record_id=row.id,
            version=row.version,
            event=event,
            data=_quote_data(row, lines),
            reason=reason,
        )
        await self._index_quote(row, rfq)
        # the amount of a sealed bid stays out of the audit trail until the RFQ closes
        self.audit(
            rc,
            "quote",
            row.id,
            row.version,
            event,
            reason,
            [("status", None, row.status)],
            amount=Decimal(row.gross) if rfq.status == "closed" else None,
        )

    async def get_quote(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5QuoteRecord:
        row, rfq = await self._quote(rc, id)
        return await self._quote_record(rc, row, rfq)

    async def revise_quote(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5QuoteEdit, key: str) -> Any:
        async def work() -> Rc5QuoteRecord:
            d = body.data.model_copy(update={"documents": list(dict.fromkeys(body.data.documents))})
            row, _ = await self._quote(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            issues, bind, (rfq, invites, money) = await self._quote_checks(rc, d, row, lock=True)
            await self.use_preview(
                rc, "quote", self.payload(d, (row.id, body.expected_version)), body.digest, bind
            )
            sup.refuse_blocking(issues)
            self._apply_quote(row, d)
            row.status, row.version = "draft", row.version + 1
            await self._write_quote(rc, row, d, invites, money)
            await self.claim(rc, list(d.documents), QUOTE_DOCS, "quote", row.id)
            await self._after_quote(rc, row, rfq, "revise", body.reason)
            return await self._quote_record(rc, row, rfq, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_quote(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5QuoteAction, key: str) -> Any:
        rc.require_action("rc5ActQuote", body.action)

        async def work() -> Rc5QuoteRecord:
            row, rfq = await self._quote(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("quote", row, body.action)
            a = body.action
            if a in ("approve", "return", "reject") and rfq.status != "closed":
                raise InvalidTransitionError("Bids are reviewed only after the RFQ has closed.")
            if a == "withdraw":
                if rfq.status != "issued" or now() >= rfq.closes_at:
                    raise InvalidTransitionError(
                        "A quote can be withdrawn only before the deadline."
                    )
                if rc.actor_id not in (row.created_by, row.submitted_by):
                    raise ActionForbiddenError(
                        "Only the person who entered or sent the quote can withdraw it."
                    )
                await self.cancel_draft(rc, row, "quote", body.reason)
                row.withdrawn_at = now()
                self.audit(rc, "quote", row.id, row.version, "withdraw", body.reason)
            else:

                async def recheck() -> None:
                    lines = await repo.quote_lines(self.session, [row.id])
                    issues, _, _ = await self._quote_checks(
                        rc, _quote_data(row, lines), row, lock=True
                    )
                    sup.refuse_blocking(issues)

                await self.lifecycle(
                    rc, row, "quote", a, body.reason, body.approval_id, before_submit=recheck
                )
            await self.session.flush()
            lines = await repo.quote_lines(self.session, [row.id])
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="quote",
                record_id=row.id,
                version=row.version,
                event=a,
                data=_quote_data(row, lines),
                reason=body.reason,
            )
            await self._index_quote(row, rfq)
            return await self._quote_record(rc, row, rfq)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    # ==== P09 awards ==============================================================================

    async def _award(self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False) -> ProcurementAward:
        row = await repo.one(
            self.session, ProcurementAward, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None or not rc.sees_all(row.department_ids or []):
            raise HiddenError
        return row

    async def _award_checks(
        self, rc: Rc5Caller, d: Rc5Award, row: ProcurementAward | None, *, lock: bool = False
    ) -> tuple[list[Rc5Variance], dict[str, Any], Survey]:
        if d.rfq.kind != "rfq":
            raise UnprocessableError("An award is made on an RFQ.")
        # the RFQ's row lock serializes every award of it: aggregate shares are checked one at a time
        rfq = await self._rfq(rc, d.rfq.id, lock=lock)
        rc.guard_departments(rfq.department_ids or [])
        issues: list[Rc5Variance] = []
        if row is not None:
            if row.status not in EDITABLE:
                issues.append(sup.issue("not_editable", f"A {row.status} award cannot be revised."))
            if row.rfq_id != rfq.id:
                issues.append(sup.issue("fixed", "An award stays with its RFQ."))
        if rfq.status != "closed":
            issues.append(
                sup.issue("rfq_not_closed", "Awards are made only after the RFQ has closed.")
            )
        if rfq.version != d.rfq.version:
            issues.append(
                sup.issue(
                    "stale_source",
                    "The RFQ changed; preview again.",
                    expected=rfq.version,
                    observed=d.rfq.version,
                )
            )
        today = await self.today(rc)
        policy = await repo.effective_policy(self.session, rc.organization_id, rc.project_id, today)
        if policy is None or policy.status != "active":
            issues.append(
                sup.issue(
                    "policy_missing", "No active purchasing policy: the award cannot be submitted."
                )
            )
        f = await survey(self.session, rfq, today)
        offers = [(w.offer.id, w.offer.line_key) for w in d.lines]
        keys = [w.key for w in d.lines]
        if len(set(offers)) != len(offers) or len(set(keys)) != len(keys):
            raise UnprocessableError(
                "Each awarded share needs its own key and its own quoted line."
            )
        by_invite, by_offer = await repo.awarded_by_invitation(
            self.session, rc.project_id, rfq.id, None if row is None else row.id
        )
        vendors = await repo.many(
            self.session,
            ProcurementVendor,
            rc.organization_id,
            rc.project_id,
            [q.vendor_id for q in f.quotes.values()],
        )
        mine: dict[uuid.UUID, Decimal] = {}
        for w in d.lines:
            o = w.offer
            q = f.quotes.get(o.id) if o.kind == "quote" else None
            ql = (
                f.offers.get((o.id, o.line_key))
                if (q is not None and o.line_key is not None)
                else None
            )
            if q is None or ql is None:
                issues.append(
                    sup.issue(
                        "offer_ineligible",
                        "Only approved quotes of this RFQ can be awarded.",
                        line_key=w.key,
                    )
                )
                continue
            if q.version != o.version:
                issues.append(
                    sup.issue("stale_source", "The quote changed; preview again.", line_key=w.key)
                )
            if q.valid_until < today:
                issues.append(
                    sup.issue("expired", "The quote's validity has ended.", line_key=w.key)
                )
            v = vendors.get(q.vendor_id)
            if v is None or v.status != "active":
                issues.append(
                    sup.issue("supplier_inactive", "The supplier is not active.", line_key=w.key)
                )
            amount = dec(w.quantity, "quantity")
            if amount <= 0:
                issues.append(
                    sup.issue("quantity", "The quantity must be above zero.", line_key=w.key)
                )
                continue
            invite = f.invites.get(ql.invitation_key)
            if invite is None:
                issues.append(
                    sup.issue(
                        "offer_ineligible",
                        "The quoted line no longer matches the RFQ.",
                        line_key=w.key,
                    )
                )
                continue
            mine[ql.invitation_key] = mine.get(ql.invitation_key, ZERO) + amount
            if by_offer.get(ql.id, ZERO) + amount > Decimal(ql.quantity):
                issues.append(
                    sup.issue(
                        "over_allocated",
                        "More than the supplier offered.",
                        line_key=w.key,
                        expected=qty(Decimal(ql.quantity) - by_offer.get(ql.id, ZERO)),
                        observed=w.quantity,
                    )
                )
            if by_invite.get(ql.invitation_key, ZERO) + mine[ql.invitation_key] > Decimal(
                invite.quantity
            ):
                issues.append(
                    sup.issue(
                        "over_allocated",
                        "More than the invitation has left.",
                        line_key=w.key,
                        expected=qty(
                            Decimal(invite.quantity) - by_invite.get(ql.invitation_key, ZERO)
                        ),
                        observed=w.quantity,
                    )
                )
            lowest = f.lowest.get(ql.invitation_key)
            if lowest is not None and comparable(ql) > lowest:
                issues.append(
                    sup.issue(
                        "non_lowest",
                        "This share is not the lowest eligible offer; the selection reason is reviewed.",
                        block=False,
                        line_key=w.key,
                        expected=price(lowest),
                        observed=price(comparable(ql)),
                    )
                )
        if policy is not None:
            short = [k for k in mine if f.eligible_count.get(k, 0) < policy.quote_minimum]
            if short and not d.waiver_reason:
                issues.append(
                    sup.issue(
                        "waiver_required",
                        f"Fewer than {policy.quote_minimum} eligible quotes: record a waiver reason.",
                    )
                )
            elif short:
                issues.append(
                    sup.issue(
                        "waiver",
                        "Awarded under a waiver of the minimum number of quotes.",
                        block=False,
                    )
                )
        bind = {
            "rfq": rfq.version,
            "quotes": {str(k): q.version for k, q in sorted(f.quotes.items())},
            "policy": None if policy is None else [str(policy.id), policy.version],
            "row": None if row is None else [str(row.id), row.version],
        }
        return issues, bind, f

    async def _award_record(
        self, rc: Rc5Caller, row: ProcurementAward, issues: list[Rc5Variance] | None = None
    ) -> Rc5AwardRecord:
        await self.session.flush()
        lines = await repo.award_lines(self.session, row.id)
        t = total(
            [
                LineMoney(Decimal(x.base), Decimal(x.tax), Decimal(x.charges), Decimal(x.amount))
                for x in lines
            ]
        )
        return Rc5AwardRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_award_data(row, lines),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=sup.amounts(t.base, t.tax, t.charges),
            actions=self.actions(rc, "award", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _write_award(
        self, rc: Rc5Caller, row: ProcurementAward, d: Rc5Award, f: Survey
    ) -> None:
        await repo.drop_lines(
            self.session, ProcurementAwardLine, ProcurementAwardLine.award_id, row.id
        )
        amounts: list[LineMoney] = []
        for pos, w in enumerate(d.lines):
            q = f.quotes[w.offer.id]
            ql = (
                f.offers.get((w.offer.id, w.offer.line_key))
                if w.offer.line_key is not None
                else None
            )
            if ql is None:  # refused by the checks before any write
                raise UnprocessableError("Only approved quotes of this RFQ can be awarded.")
            invite = f.invites[ql.invitation_key]
            n = dec(w.quantity)
            lm = share_money(ql, n)
            amounts.append(lm)
            self.session.add(
                ProcurementAwardLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    award_id=row.id,
                    rfq_id=row.rfq_id,
                    line_key=w.key,
                    position=pos,
                    quote_id=q.id,
                    quote_version=q.version,
                    quote_line_id=ql.id,
                    quote_line_key=ql.line_key,
                    invitation_key=ql.invitation_key,
                    vendor_id=q.vendor_id,
                    item_id=ql.item_id,
                    requisition_id=invite.requisition_id,
                    requisition_line_key=invite.requisition_line_key,
                    quantity=n,
                    unit_rate=ql.unit_rate,
                    tax_rate=ql.tax_rate,
                    base=lm.base,
                    tax=lm.tax,
                    charges=lm.charges,
                    amount=lm.gross,
                    delivery_on=ql.delivery_on,
                    reserved=ZERO,
                )
            )
        row.total = total(amounts).gross
        row.department_ids = list(f.rfq.department_ids or [])
        await self.session.flush()

    @staticmethod
    def _apply_award(row: ProcurementAward, d: Rc5Award) -> None:
        row.rfq_version, row.selection_reason, row.waiver_reason = (
            d.rfq.version,
            d.selection_reason,
            d.waiver_reason,
        )

    def _award_preview(
        self, digest: str, expires: Any, d: Rc5Award, f: Survey, issues: list[Rc5Variance]
    ) -> Rc5Preview:
        parts = []
        for w in d.lines:
            ql = f.offers.get((w.offer.id, w.offer.line_key)) if w.offer.line_key else None
            if ql is not None and dec(w.quantity) > 0:
                try:
                    parts.append(share_money(ql, dec(w.quantity)))
                except UnprocessableError:
                    continue
        t = total(parts)
        return Rc5Preview(
            digest=digest,
            expires_at=expires,
            amounts=sup.amounts(t.base, t.tax, t.charges),
            impact=[],
            issues=issues,
            authority_changes=[],
        )

    async def preview_award(self, rc: Rc5Caller, body: Rc5AwardCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            existing = self.existing_of(body.existing, "award")
            row = None
            if existing is not None:
                row = await self._award(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind, f = await self._award_checks(rc, body.data, row)
            digest, expires = await self.new_preview(
                rc, "award", self.payload(body.data, existing), bind
            )
            return self._award_preview(digest, expires, body.data, f, issues)

        return await self.keyed(rc, key, dumped(body), work)

    async def create_award(self, rc: Rc5Caller, body: Rc5AwardCreate, key: str) -> Any:
        async def work() -> Rc5AwardRecord:
            issues, bind, f = await self._award_checks(rc, body.data, None, lock=True)
            await self.use_preview(rc, "award", self.payload(body.data, None), body.digest, bind)
            if any(i.code == "over_allocated" for i in issues):
                raise OverAllocationError(
                    details=[
                        i.model_dump(mode="json") for i in issues if i.code == "over_allocated"
                    ]
                )
            sup.refuse_blocking(issues)
            row = ProcurementAward(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                rfq_id=f.rfq.id,
                reference=await self.next_reference(rc, "award", "AWD"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply_award(row, body.data)
            self.session.add(row)
            await self.session.flush()
            await self._write_award(rc, row, body.data, f)
            await self._after_award(rc, row, "create", body.data.selection_reason)
            return await self._award_record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after_award(
        self, rc: Rc5Caller, row: ProcurementAward, event: str, reason: str | None
    ) -> None:
        lines = await repo.award_lines(self.session, row.id)
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="award",
            record_id=row.id,
            version=row.version,
            event=event,
            data=_award_data(row, lines),
            reason=reason,
        )
        await index_award(Rc5Base(self.session), row, lines)
        self.audit(
            rc,
            "award",
            row.id,
            row.version,
            event,
            reason,
            [("status", None, row.status), ("waiver_reason", None, row.waiver_reason)],
            amount=Decimal(row.total),
        )

    async def get_award(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5AwardRecord:
        return await self._award_record(rc, await self._award(rc, id))

    async def revise_award(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5AwardEdit, key: str) -> Any:
        async def work() -> Rc5AwardRecord:
            row = await self._award(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            issues, bind, f = await self._award_checks(rc, body.data, row, lock=True)
            await self.use_preview(
                rc,
                "award",
                self.payload(body.data, (row.id, body.expected_version)),
                body.digest,
                bind,
            )
            if any(i.code == "over_allocated" for i in issues):
                raise OverAllocationError(
                    details=[
                        i.model_dump(mode="json") for i in issues if i.code == "over_allocated"
                    ]
                )
            sup.refuse_blocking(issues)
            self._apply_award(row, body.data)
            row.status, row.version = "draft", row.version + 1
            await self._write_award(rc, row, body.data, f)
            await self._after_award(rc, row, "revise", body.reason)
            return await self._award_record(rc, row, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_award(self, rc: Rc5Caller, id: uuid.UUID, body: Rc5AwardAction, key: str) -> Any:
        rc.require_action("rc5ActAward", body.action)

        async def work() -> Rc5AwardRecord:
            # lock order: the RFQ first (every award writer does), then the award
            peek = await self._award(rc, id)
            rfq = await self._rfq(rc, peek.rfq_id, lock=True)
            row = await self._award(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("award", row, body.action)
            a = body.action
            if a == "cancel" and row.status == "approved":
                lines = await repo.award_lines(self.session, row.id, lock=True)
                if any(Decimal(x.reserved) > 0 for x in lines):
                    raise InvalidTransitionError(
                        "Orders already draw on this award; cancel them first."
                    )
                row.status, row.version = "cancelled", row.version + 1
                self.audit(
                    rc,
                    "award",
                    row.id,
                    row.version,
                    "cancel",
                    body.reason,
                    [("status", "approved", "cancelled")],
                    amount=Decimal(row.total),
                )
            else:

                async def recheck() -> None:
                    lines = await repo.award_lines(self.session, row.id)
                    issues, _, _ = await self._award_checks(
                        rc, _award_data(row, lines), row, lock=True
                    )
                    sup.refuse_blocking(issues)

                depts = set(row.department_ids or [])
                await self.lifecycle(
                    rc,
                    row,
                    "award",
                    a,
                    body.reason,
                    body.approval_id,
                    amount=Decimal(row.total),
                    department_id=next(iter(depts)) if len(depts) == 1 else None,
                    before_submit=recheck,
                )
            await self.session.flush()
            await ledger.sync_rfq(self.session, rfq)
            lines = await repo.award_lines(self.session, row.id)
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="award",
                record_id=row.id,
                version=row.version,
                event=a,
                data=_award_data(row, lines),
                reason=body.reason,
            )
            await index_award(Rc5Base(self.session), row, lines)
            return await self._award_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)


# --- index rows and approval effects (also used by the shared applier, without a caller) ----------


async def index_rfq(base: Rc5Base, row: ProcurementRfq, lines: list[ProcurementRfqLine]) -> None:
    await base.index(
        None,
        kind="rfq",
        id=row.id,
        organization_id=row.organization_id,
        project_id=row.project_id,
        reference=row.reference,
        label=row.terms[:200],
        status=row.status,
        version=row.version,
        event_on=row.issued_on,
        due_on=row.closes_at.date(),
        item_ids=[x.item_id for x in lines],
        store_ids=[x.store_id for x in lines if x.store_id],
        source_ids=[x.requisition_id for x in lines],
        department_ids=list(row.department_ids or []),
        search=[row.reference, row.terms],
        created_by=row.created_by,
        submitted_by=row.submitted_by,
        approval_id=row.approval_id,
        previous_id=row.previous_id,
    )


async def index_quote(
    base: Rc5Base, row: ProcurementQuote, rfq: ProcurementRfq, lines: list[ProcurementQuoteLine]
) -> None:
    sealed = rfq.status != "closed"
    await base.index(
        None,
        kind="quote",
        id=row.id,
        organization_id=row.organization_id,
        project_id=row.project_id,
        reference=row.reference,
        label=f"{rfq.reference} {row.vendor_reference}",
        status=row.status,
        version=row.version,
        event_on=row.quoted_on,
        due_on=row.valid_until,
        vendor_id=row.vendor_id,
        item_ids=[x.item_id for x in lines],
        source_ids=[rfq.id],
        department_ids=list(rfq.department_ids or []),
        amount=None if sealed else Decimal(row.gross),
        search=[row.reference, row.vendor_reference, rfq.reference],
        created_by=row.created_by,
        submitted_by=row.submitted_by,
        approval_id=row.approval_id,
        previous_id=row.previous_id,
    )


async def index_award(
    base: Rc5Base, row: ProcurementAward, lines: list[ProcurementAwardLine]
) -> None:
    vendors = {x.vendor_id for x in lines}
    remaining = sum(
        (
            Decimal(x.amount) * (Decimal(x.quantity) - Decimal(x.reserved)) / Decimal(x.quantity)
            for x in lines
            if x.quantity
        ),
        ZERO,
    )
    await base.index(
        None,
        kind="award",
        id=row.id,
        organization_id=row.organization_id,
        project_id=row.project_id,
        reference=row.reference,
        label=row.selection_reason[:200],
        status=row.status,
        version=row.version,
        event_on=row.created_at.date(),
        vendor_id=next(iter(vendors)) if len(vendors) == 1 else None,
        item_ids=[x.item_id for x in lines],
        source_ids=[row.rfq_id, *{x.requisition_id for x in lines}],
        department_ids=list(row.department_ids or []),
        amount=Decimal(row.total),
        open_amount=remaining.quantize(Decimal("0.01")) if row.status == "approved" else None,
        search=[row.reference, row.selection_reason],
        created_by=row.created_by,
        submitted_by=row.submitted_by,
        approval_id=row.approval_id,
        previous_id=row.previous_id,
    )


async def rfq_outcome(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    row: Any,
    outcome: str,
    comment: str | None,
) -> None:
    rfq: ProcurementRfq = row
    if outcome == "approve:rejected":
        await ledger.sync_rfq(session, rfq)  # a rejected tender gives its quantities back
    await index_rfq(Rc5Base(session), rfq, await repo.rfq_lines(session, rfq.id))


async def quote_outcome(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    row: Any,
    outcome: str,
    comment: str | None,
) -> None:
    q: ProcurementQuote = row
    rfq = await repo.one(session, ProcurementRfq, q.organization_id, q.project_id, q.rfq_id)
    if rfq is None:
        raise HiddenError
    if outcome.startswith("approve:") and rfq.status != "closed":
        raise InvalidTransitionError("Bids are reviewed only after the RFQ has closed.")
    await index_quote(Rc5Base(session), q, rfq, await repo.quote_lines(session, [q.id]))


async def award_outcome(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    row: Any,
    outcome: str,
    comment: str | None,
) -> None:
    """Final approval of an award (also from the Action Center): recheck the aggregate shares under
    the RFQ's lock, lock the awarded quantities and announce them; never creates an order."""
    award: ProcurementAward = row
    rfq = await repo.one(
        session, ProcurementRfq, award.organization_id, award.project_id, award.rfq_id, lock=True
    )
    if rfq is None:
        raise HiddenError
    lines = await repo.award_lines(session, award.id, lock=True)
    base = Rc5Base(session)
    if outcome == "approve:approved":
        on = await project_today(session, award.organization_id, award.project_id)
        f = await survey(session, rfq, on)
        by_invite, by_offer = await repo.awarded_by_invitation(
            session, award.project_id, rfq.id, award.id
        )
        mine: dict[uuid.UUID, Decimal] = {}
        for x in lines:
            q = f.quotes.get(x.quote_id)
            ql = f.offers.get((x.quote_id, x.quote_line_key))
            invite = f.invites.get(x.invitation_key)
            if (
                q is None
                or ql is None
                or invite is None
                or q.version != x.quote_version
                or q.valid_until < on
            ):
                raise InvalidTransitionError(
                    "A quoted line of this award is no longer approved and valid."
                )
            mine[x.invitation_key] = mine.get(x.invitation_key, ZERO) + Decimal(x.quantity)
            if by_offer.get(ql.id, ZERO) + Decimal(x.quantity) > Decimal(ql.quantity) or (
                by_invite.get(x.invitation_key, ZERO) + mine[x.invitation_key]
                > Decimal(invite.quantity)
            ):
                raise OverAllocationError("Other awards now hold part of these quantities.")
        base.write_audit(
            auth,
            client,
            award.project_id,
            "award",
            award.id,
            award.version,
            "lock_quantities",
            comment,
            amount=Decimal(award.total),
        )
        await base.emit(
            None,
            organization_id=award.organization_id,
            project_id=award.project_id,
            event="award.approved",
            kind="award",
            id=award.id,
            version=award.version,
            payload={
                "award_id": str(award.id),
                "rfq_id": str(rfq.id),
                "amount": m(award.total),
                "vendors": sorted({str(x.vendor_id) for x in lines}),
            },
        )
    if outcome in ("approve:approved", "approve:rejected"):
        await ledger.sync_rfq(session, rfq)
    await index_award(base, award, lines)


__all__ = [
    "TenderService",
    "award_outcome",
    "comparable",
    "quote_outcome",
    "rfq_outcome",
    "share_money",
]
