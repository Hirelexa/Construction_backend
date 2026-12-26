# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Goods receipt and gate entry (P12), service acceptance (P13) and quality inspection (P14).

A goods receipt puts the undamaged quantity in the store's quarantine and the damaged subset in the
rejected bucket. Only when the project's policy does not require QC, the item does not require
inspection and the line is undamaged is the quantity auto-accepted (traceably, on the receipt line).
A service receipt is a documented acceptance and never moves stock. An inspection moves checked
quarantine quantity to accepted or rejected; what it leaves unresolved stays quarantined. Every
accepted quantity becomes an invoiceable lot.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

from app.modules.procurement.common import rc4
from app.modules.procurement.common.base import Stored, dumped
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    DuplicateError,
    HiddenError,
    InvalidTransitionError,
    OverAllocationError,
    StaleVersionError,
)
from app.modules.procurement.common.files import claim_evidence
from app.modules.procurement.common.issues import raise_rc5
from app.modules.procurement.common.money import ZERO, dec, qty
from app.modules.procurement.contract import (
    Rc5Inspection,
    Rc5InspectionAction,
    Rc5InspectionCheck,
    Rc5InspectionCreate,
    Rc5InspectionEdit,
    Rc5InspectionRecord,
    Rc5Preview,
    Rc5Receipt,
    Rc5ReceiptAction,
    Rc5ReceiptCheck,
    Rc5ReceiptCreate,
    Rc5ReceiptEdit,
    Rc5ReceiptRecord,
    Rc5Variance,
)
from app.modules.procurement.orders import effects
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.lifecycle import Hooks
from app.modules.procurement.orders.models import (
    ProcurementInspection,
    ProcurementInspectionLine,
    ProcurementOrder,
    ProcurementOrderLine,
    ProcurementReceipt,
    ProcurementReceiptLine,
)
from app.modules.procurement.orders.support import (
    issue,
    norm_reference,
    refuse_blocking,
    snapshot,
    sourcing,
)
from app.modules.procurement.orders.svc_order import OrderMixin

RECEIPT, INSPECTION = "receipt", "inspection"
RECEIVABLE = ("issued", "partial")


@dataclass
class ReceiptCheck:
    issues: list[Rc5Variance] = field(default_factory=list)
    order: ProcurementOrder | None = None
    order_lines: dict[uuid.UUID, ProcurementOrderLine] = field(default_factory=dict)
    items: dict[uuid.UUID, Any] = field(default_factory=dict)
    bind: dict[str, Any] = field(default_factory=dict)


@dataclass
class InspectionCheck:
    issues: list[Rc5Variance] = field(default_factory=list)
    receipt: ProcurementReceipt | None = None
    lines: dict[uuid.UUID, ProcurementReceiptLine] = field(default_factory=dict)
    bind: dict[str, Any] = field(default_factory=dict)


def _payload(data: Any, existing: uuid.UUID | None) -> dict[str, Any]:
    return {"data": dumped(data), "existing": str(existing) if existing else None}


class ReceiptMixin(OrderMixin):
    # === receipts =================================================================================

    async def _check_receipt(
        self, rc: Rc5Caller, data: Rc5Receipt, *, existing: ProcurementReceipt | None, lock: bool
    ) -> ReceiptCheck:
        S = sourcing()
        out = ReceiptCheck()
        add = out.issues.append
        org, project = rc.organization_id, rc.project_id
        if data.order.kind != "order":
            raise HiddenError
        order = await repo.load(
            self.session, ProcurementOrder, org, project, data.order.id, lock=lock
        )
        if order is None or not rc.sees_all(order.department_ids or []):
            raise HiddenError
        out.order = order
        if order.status not in RECEIVABLE:
            add(issue("order_not_open", "Only an issued order with open quantity can be received."))
        if order.version != data.order.version:
            add(
                issue(
                    "stale_source",
                    "The order changed. Preview again.",
                    expected=order.version,
                    observed=data.order.version,
                )
            )
        if existing is not None and existing.root_order_id != order.root_id:
            add(issue("order_changed", "A revision cannot move the receipt to another order."))
        out.order_lines = {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, project, order.id, lock=lock)
        }
        out.items = await S.item_facts(
            self.session, org, project, sorted({ln.item_id for ln in out.order_lines.values()})
        )
        on_today = await today(self.session, rc)
        if data.received_on > on_today:
            add(issue("future_date", "A receipt cannot be dated in the future."))
        if data.received_on < order.ordered_on:
            add(issue("before_order", "A receipt cannot be dated before its order."))
        locked = await rc4.locked_through(self.session, project)
        if locked is not None and data.received_on <= locked:
            add(
                issue(
                    "period_locked", "The receipt date falls in a closed period.", expected=locked
                )
            )
        store = None
        if data.kind == "goods":
            if data.store_id is None:
                add(issue("store_required", "Goods are received into a store."))
            else:
                store = (await S.store_facts(self.session, org, project, [data.store_id])).get(
                    data.store_id
                )
                if store is None or not store.active:
                    add(issue("store_inactive", "The store is not active in this project."))
        elif data.store_id is not None:
            add(issue("service_no_store", "A service acceptance has no store and moves no stock."))
        if data.kind == "service" and not data.documents:
            add(issue("evidence_required", "A service acceptance needs completion evidence."))
        norm = norm_reference(data.delivery_reference)
        if await repo.delivery_taken(
            self.session,
            project,
            order.vendor_id,
            order.root_id,
            norm,
            existing.id if existing else None,
        ):
            add(
                issue(
                    "duplicate_delivery",
                    "This supplier delivery reference is already recorded for the order.",
                )
            )
        pending = await repo.open_receipts_quantity(
            self.session, project, order.root_id, existing.id if existing else None
        )
        policy = await S.effective_policy(self.session, org, project, data.received_on)
        if policy is None:
            add(issue("policy_missing", "No procurement policy is in effect on the receipt date."))
        seen: set[uuid.UUID] = set()
        keys = [ln.key for ln in data.lines]
        if len(set(keys)) != len(keys):
            add(issue("duplicate_line_key", "Each line needs its own key."))
        for rec in data.lines:
            k = rec.key
            ref = rec.order_line
            if ref.kind != "order" or ref.id != order.id or ref.line_key is None:
                add(issue("line_not_in_order", "The line is not a line of this order.", line_key=k))
                continue
            if ref.version != order.version:
                add(issue("stale_source", "The order changed. Preview again.", line_key=k))
            ol = out.order_lines.get(ref.line_key)
            if ol is None:
                add(issue("line_not_in_order", "The line is not a line of this order.", line_key=k))
                continue
            if ref.line_key in seen:
                add(
                    issue(
                        "duplicate_order_line",
                        "Receive each order line once per delivery.",
                        line_key=k,
                    )
                )
            seen.add(ref.line_key)
            if (data.kind == "goods") != (ol.nature == "material"):
                add(
                    issue(
                        "kind_mismatch", "Goods and services are received separately.", line_key=k
                    )
                )
            delivered, damaged = dec(rec.delivered, "quantity"), dec(rec.damaged, "quantity")
            if delivered <= 0:
                add(issue("quantity_required", "Record the delivered quantity.", line_key=k))
            if damaged > delivered:
                add(
                    issue(
                        "damaged_over_delivered",
                        "Damaged quantity is a subset of the delivered quantity.",
                        line_key=k,
                    )
                )
            remaining = ol.quantity + ol.reopened - ol.delivered - pending.get(ol.line_key, ZERO)
            if delivered > remaining:
                add(
                    issue(
                        "over_receipt",
                        "More than remains open on the order line.",
                        line_key=k,
                        expected=qty(max(ZERO, remaining)),
                        observed=rec.delivered,
                    )
                )
            item = out.items.get(ol.item_id)
            if item is None or not item.active:
                add(issue("item_inactive", "The item is not active in the catalogue.", line_key=k))
            elif data.kind == "goods" and (
                policy is None or policy.require_qc or item.qc_required or damaged > 0
            ):
                add(
                    issue(
                        "inspection_required",
                        "This quantity stays in quarantine until it is inspected.",
                        severity="review",
                        line_key=k,
                    )
                )
            if rec.expires_on is not None and rec.expires_on <= data.received_on:
                add(
                    issue(
                        "expired_on_receipt",
                        "The batch is already expired.",
                        severity="review",
                        line_key=k,
                    )
                )
            if data.received_on > ol.delivery_on:
                add(
                    issue(
                        "delivery_late",
                        "The delivery is later than promised.",
                        severity="review",
                        line_key=k,
                    )
                )
        out.bind = {
            "order": [str(order.id), order.version],
            "policy": [str(policy.id), policy.version] if policy else None,
            "store": store.version if store else None,
            "items": {
                str(i): f.version for i, f in sorted(out.items.items(), key=lambda x: str(x[0]))
            },
            "existing": [str(existing.id), existing.version] if existing else None,
        }
        return out

    def _receipt_hooks(self) -> Hooks:
        return Hooks(
            kind=RECEIPT,
            op_id="rc5ActReceipt",
            event="receipt.posted",
            recheck=self._recheck_receipt,
            post=self._post_receipt,
            can_reverse=self._can_reverse_receipt,
            release=self._release_nothing,
            index=self._index_receipt,
            event_on=lambda r: r.received_on,
        )

    async def _release_nothing(self, rc: Rc5Caller, row: Any, reason: str) -> None:
        return None

    async def _recheck_receipt(self, rc: Rc5Caller, row: ProcurementReceipt) -> list[Rc5Variance]:
        return (
            await self._check_receipt(
                rc, Rc5Receipt.model_validate(row.data), existing=row, lock=True
            )
        ).issues

    async def _receipt_record(self, rc: Rc5Caller, row: ProcurementReceipt) -> Rc5ReceiptRecord:
        issues: list[Rc5Variance] = []
        if row.status == "posted" and row.kind == "goods":
            for rl in await repo.receipt_lines(self.session, rc.project_id, row.id):
                unchecked = rl.delivered - rl.damaged - rl.accepted - rl.rejected
                if unchecked > 0:
                    issues.append(
                        issue(
                            "inspection_pending",
                            "Quantity is waiting in quarantine for inspection.",
                            severity="review",
                            line_key=rl.line_key,
                            observed=qty(unchecked),
                        )
                    )
        return Rc5ReceiptRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=Rc5Receipt.model_validate(row.data),
            created_by=row.created_by,
            updated_at=row.updated_at,
            amounts=None,
            actions=await self.shown_actions(rc, RECEIPT, row),
            issues=issues,
            previous_id=None,
        )

    async def _index_receipt(self, rc: Rc5Caller | None, row: ProcurementReceipt) -> None:
        lines = await repo.receipt_lines(self.session, row.project_id, row.id)
        await self.index(
            rc,
            kind=RECEIPT,
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=f"{row.reference} {row.delivery_reference}",
            status=row.status,
            version=row.version,
            event_on=row.received_on,
            vendor_id=row.vendor_id,
            item_ids=[ln.item_id for ln in lines],
            store_ids=[row.store_id] if row.store_id else [],
            source_ids=[row.order_id, row.root_order_id],
            department_ids=row.department_ids or [],
            search=[row.reference, row.delivery_reference, row.gate_entry],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
        )

    def _write_receipt(
        self, rc: Rc5Caller, row: ProcurementReceipt, data: Rc5Receipt, chk: ReceiptCheck
    ) -> None:
        if not (chk.order is not None):
            raise RuntimeError("Inconsistent record: chk.order is not None")
        row.order_id, row.order_version, row.root_order_id = (
            chk.order.id,
            chk.order.version,
            chk.order.root_id,
        )
        row.vendor_id, row.kind = chk.order.vendor_id, data.kind
        row.store_id = data.store_id if data.kind == "goods" else None
        row.received_on, row.delivery_reference = data.received_on, data.delivery_reference
        row.delivery_reference_norm = norm_reference(data.delivery_reference)
        row.gate_entry, row.data = data.gate_entry, dumped(data)
        row.department_ids = list(chk.order.department_ids or [])
        for rec in data.lines:
            if not (rec.order_line.line_key is not None):
                raise RuntimeError("Inconsistent record: rec.order_line.line_key is not None")
            ol = chk.order_lines[rec.order_line.line_key]
            self.session.add(
                ProcurementReceiptLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    receipt_id=row.id,
                    line_key=rec.key,
                    order_line_key=ol.line_key,
                    item_id=ol.item_id,
                    nature=ol.nature,
                    delivered=dec(rec.delivered),
                    damaged=dec(rec.damaged),
                    batch=rec.batch,
                    expires_on=rec.expires_on,
                )
            )

    async def preview_receipt(self, rc: Rc5Caller, body: Rc5ReceiptCheck, key: str) -> Stored:
        async def work() -> Rc5Preview:
            existing = await self._existing(rc, ProcurementReceipt, body.existing, RECEIPT)
            chk = await self._check_receipt(rc, body.data, existing=existing, lock=False)
            digest, expires = await self.new_preview(
                rc, RECEIPT, _payload(body.data, existing.id if existing else None), chk.bind
            )
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=chk.issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def _existing(self, rc: Rc5Caller, model: type[Any], ref: Any, kind: str) -> Any:
        if ref is None:
            return None
        if ref.kind != kind:
            raise HiddenError
        row = await self.visible(rc, model, ref.id)
        if row.version != ref.version:
            raise StaleVersionError
        return row

    async def create_receipt(self, rc: Rc5Caller, body: Rc5ReceiptCreate, key: str) -> Stored:
        async def work() -> Rc5ReceiptRecord:
            chk = await self._check_receipt(rc, body.data, existing=None, lock=True)
            await self.use_preview(rc, RECEIPT, _payload(body.data, None), body.digest, chk.bind)
            if any(i.code == "duplicate_delivery" for i in chk.issues):
                raise DuplicateError(
                    "This supplier delivery reference is already recorded for the order."
                )
            refuse_blocking(chk.issues)
            row = ProcurementReceipt(
                id=uuid.uuid4(),
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(
                    rc, RECEIPT, "GRN" if body.data.kind == "goods" else "SRN"
                ),
                version=1,
                status="draft",
                created_by=rc.actor_id,
            )
            self.session.add(row)
            self._write_receipt(rc, row, body.data, chk)
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("receipt", "other"),
                kind=RECEIPT,
                record_id=row.id,
            )
            await snapshot(self.session, rc, RECEIPT, row, None)
            self.audit(rc, RECEIPT, row.id, row.version, "create", body.data.delivery_reference)
            await self._index_receipt(rc, row)
            return await self._receipt_record(rc, row)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def get_receipt(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5ReceiptRecord:
        return await self._receipt_record(rc, await self.visible(rc, ProcurementReceipt, id))

    async def revise_receipt(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5ReceiptEdit, key: str
    ) -> Stored:
        async def work() -> Rc5ReceiptRecord:
            row = await self.visible(rc, ProcurementReceipt, id, lock=True)
            self.check_version(row, body.expected_version)
            self._only_preparer_drafts(rc, row)
            chk = await self._check_receipt(rc, body.data, existing=row, lock=True)
            await self.use_preview(rc, RECEIPT, _payload(body.data, row.id), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            for old in await repo.receipt_lines(self.session, rc.project_id, row.id, lock=True):
                await self.session.delete(old)
            await self.session.flush()
            self._write_receipt(rc, row, body.data, chk)
            row.status = "draft"
            row.version += 1
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("receipt", "other"),
                kind=RECEIPT,
                record_id=row.id,
            )
            await snapshot(self.session, rc, RECEIPT, row, body.reason)
            self.audit(rc, RECEIPT, row.id, row.version, "revise", body.reason)
            await self._index_receipt(rc, row)
            return await self._receipt_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    def _only_preparer_drafts(self, rc: Rc5Caller, row: Any) -> None:
        if row.status not in ("draft", "returned"):
            raise InvalidTransitionError("Only a draft or returned document can be revised.")
        if row.created_by != rc.actor_id:
            raise ActionForbiddenError("Only the document's preparer can revise it.")

    async def act_receipt(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5ReceiptAction, key: str
    ) -> Stored:
        async def work() -> Rc5ReceiptRecord:
            row = await self.visible(rc, ProcurementReceipt, id, lock=True)
            await self.dispatch(rc, self._receipt_hooks(), row, body)
            return await self._receipt_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _post_receipt(self, rc: Rc5Caller, row: ProcurementReceipt) -> None:
        S = sourcing()
        org, project = rc.organization_id, rc.project_id
        order = await repo.load(
            self.session, ProcurementOrder, org, project, row.order_id, lock=True
        )
        if order is None or order.status not in RECEIVABLE or order.version != row.order_version:
            raise InvalidTransitionError("The order changed after this receipt was prepared.")
        lines = {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, project, order.id, lock=True)
        }
        rlines = await repo.receipt_lines(self.session, project, row.id, lock=True)
        policy = await S.effective_policy(self.session, org, project, row.received_on)
        items = await S.item_facts(
            self.session, org, project, sorted({rl.item_id for rl in rlines})
        )
        ledger = effects.Ledger(self.session, org, project, rc.actor_id)
        if row.kind == "goods":
            if not (row.store_id is not None):
                raise RuntimeError("Inconsistent record: row.store_id is not None")
            await ledger.lock([(row.store_id, rl.item_id) for rl in rlines])
        moves: list[effects.Move] = []
        lots = []
        for rl in rlines:
            ol = lines[rl.order_line_key]
            if rl.delivered > ol.quantity + ol.reopened - ol.delivered:
                raise OverAllocationError("More than remains open on the order line.")
            good = rl.delivered - rl.damaged
            ol.delivered += rl.delivered
            ol.damaged += rl.damaged
            item = items.get(rl.item_id)
            if row.kind == "service":
                rl.accepted, rl.auto_accepted = good, True  # documented acceptance, no stock
                ol.accepted += good
                if good > 0:
                    lots.append((ol, good))
            else:
                if not (row.store_id is not None):
                    raise RuntimeError("Inconsistent record: row.store_id is not None")
                auto = (
                    policy is not None
                    and not policy.require_qc
                    and item is not None
                    and not item.qc_required
                    and rl.damaged == 0
                )
                if auto:
                    rl.accepted, rl.auto_accepted = good, True
                    ol.accepted += good
                    lots.append((ol, good))
                    moves.append(
                        effects.Move(row.store_id, rl.item_id, "accepted", "in", good, rl.line_key)
                    )
                elif good > 0:
                    moves.append(
                        effects.Move(
                            row.store_id, rl.item_id, "quarantine", "in", good, rl.line_key
                        )
                    )
                if rl.damaged > 0:
                    moves.append(
                        effects.Move(
                            row.store_id, rl.item_id, "rejected", "in", rl.damaged, rl.line_key
                        )
                    )
            if row.received_on > ol.delivery_on:
                await self.note_late(rc, order, ol, row.received_on)
        rl_by_order_line = {rl.order_line_key: rl for rl in rlines}
        for ol, q in lots:
            rl = rl_by_order_line[ol.line_key]
            self.session.add(
                effects.new_lot(
                    order,
                    ol.line_key,
                    receipt_id=row.id,
                    receipt_line_key=rl.line_key,
                    inspection_id=None,
                    accepted_on=row.received_on,
                    quantity=q,
                )
            )
        await self.session.flush()
        if moves:
            await ledger.post(
                moves,
                on=row.received_on,
                source_kind=RECEIPT,
                source_id=row.id,
                source_version=row.version,
            )
        for ol in {
            lines[rl.order_line_key].line_key: lines[rl.order_line_key] for rl in rlines
        }.values():
            await effects.refresh_unbilled(
                self.session, order, ol, event="receipt_posted", actor_id=rc.actor_id
            )
        effects.refresh_order_status(order, list(lines.values()))
        await self._index_order(rc, order)

    async def _can_reverse_receipt(self, rc: Rc5Caller, row: ProcurementReceipt) -> None:
        if await repo.inspections_of_receipt(self.session, rc.project_id, row.id):
            raise InvalidTransitionError("Reverse the receipt's inspections first.")
        if await repo.returns_of_receipt(self.session, rc.project_id, row.id):
            raise InvalidTransitionError("Reverse the supplier returns of this receipt first.")
        for lot in await repo.lots_of_source(self.session, rc.project_id, row.id):
            if lot.status == "active" and (lot.billed > 0 or lot.returned > 0):
                raise InvalidTransitionError(
                    "Accepted quantity of this receipt is billed; reverse the invoice first."
                )

    async def receipt_outcome(
        self, rc: Rc5Caller, row: ProcurementReceipt, outcome: str, comment: str | None
    ) -> None:
        if outcome == "reversal:approved":
            await self._reverse_receipt(rc, row, comment)
        await self._index_receipt(rc, row)

    async def _reverse_receipt(
        self, rc: Rc5Caller, row: ProcurementReceipt, comment: str | None
    ) -> None:
        if row.status != "posted":
            raise InvalidTransitionError
        on = await self.reversal_date(row)
        await rc4.assert_open(self.session, row.project_id, [on])
        await self._can_reverse_receipt(rc, row)
        org, project = row.organization_id, row.project_id
        order = await repo.effective_order(self.session, org, project, row.order_id, lock=True)
        if order is None:
            raise InvalidTransitionError("The order of this receipt is not in force.")
        lines = {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, project, order.id, lock=True)
        }
        rlines = await repo.receipt_lines(self.session, project, row.id, lock=True)
        originals = await repo.movements_of(self.session, project, RECEIPT, row.id)
        ledger = effects.Ledger(self.session, org, project, rc.actor_id)
        await ledger.lock([(m_.store_id, m_.item_id) for m_ in originals])
        await ledger.reverse(originals, on=on, source_version=row.version)
        for lot in await repo.lots_of_source(self.session, project, row.id, lock=True):
            lot.status = "reversed"
        for rl in rlines:
            ol = lines.get(rl.order_line_key)
            if ol is None:
                continue
            ol.delivered -= rl.delivered
            ol.damaged -= rl.damaged
            ol.accepted -= rl.accepted if rl.auto_accepted else ZERO
        await self.session.flush()
        for ol in lines.values():
            await effects.refresh_unbilled(
                self.session, order, ol, event="receipt_reversed", actor_id=rc.actor_id
            )
        effects.refresh_order_status(order, list(lines.values()))
        await self._index_order(rc, order)
        await self.finish_reversal(rc, self._receipt_hooks(), row, on, comment)

    # === inspections ==============================================================================

    async def _check_inspection(
        self,
        rc: Rc5Caller,
        data: Rc5Inspection,
        *,
        existing: ProcurementInspection | None,
        lock: bool,
    ) -> InspectionCheck:
        out = InspectionCheck()
        add = out.issues.append
        org, project = rc.organization_id, rc.project_id
        if data.receipt.kind != RECEIPT:
            raise HiddenError
        receipt = await repo.load(
            self.session, ProcurementReceipt, org, project, data.receipt.id, lock=lock
        )
        if receipt is None or not rc.sees_all(receipt.department_ids or []):
            raise HiddenError
        out.receipt = receipt
        if receipt.status != "posted":
            add(issue("receipt_not_posted", "Only a posted receipt can be inspected."))
        if receipt.kind != "goods":
            add(issue("service_not_inspected", "A service acceptance is not inspected."))
        if receipt.version != data.receipt.version:
            add(
                issue(
                    "stale_source",
                    "The receipt changed. Preview again.",
                    expected=receipt.version,
                    observed=data.receipt.version,
                )
            )
        if existing is not None and existing.receipt_id != receipt.id:
            add(
                issue(
                    "receipt_changed", "A revision cannot move the inspection to another receipt."
                )
            )
        if await repo.open_inspection(
            self.session, project, receipt.id, existing.id if existing else None
        ):
            add(
                issue("duplicate_inspection", "This receipt already has an inspection in progress.")
            )
        out.lines = {
            rl.line_key: rl
            for rl in await repo.receipt_lines(self.session, project, receipt.id, lock=lock)
        }
        if data.inspected_on > await today(self.session, rc):
            add(issue("future_date", "An inspection cannot be dated in the future."))
        if data.inspected_on < receipt.received_on:
            add(issue("before_receipt", "An inspection cannot be dated before its receipt."))
        locked = await rc4.locked_through(self.session, project)
        if locked is not None and data.inspected_on <= locked:
            add(
                issue(
                    "period_locked",
                    "The inspection date falls in a closed period.",
                    expected=locked,
                )
            )
        keys = [q.key for q in data.lines]
        if len(set(keys)) != len(keys):
            add(issue("duplicate_line_key", "Each line needs its own key."))
        seen: set[uuid.UUID] = set()
        any_rejected = False
        for q in data.lines:
            k, ref = q.key, q.receipt_line
            rl = out.lines.get(ref.line_key) if ref.line_key else None
            if ref.kind != RECEIPT or ref.id != receipt.id or rl is None:
                add(
                    issue(
                        "line_not_in_receipt", "The line is not a line of this receipt.", line_key=k
                    )
                )
                continue
            if rl.line_key in seen:
                add(issue("duplicate_receipt_line", "Inspect each receipt line once.", line_key=k))
            seen.add(rl.line_key)
            acc, rej = dec(q.accepted, "quantity"), dec(q.rejected, "quantity")
            if acc + rej <= 0:
                add(issue("quantity_required", "Record accepted or rejected quantity.", line_key=k))
            unchecked = rl.delivered - rl.damaged - rl.accepted - rl.rejected
            if acc + rej > unchecked:
                add(
                    issue(
                        "over_inspection",
                        "Accepted and rejected cannot exceed the unchecked quantity.",
                        line_key=k,
                        expected=qty(unchecked),
                        observed=qty(acc + rej),
                    )
                )
            if rej > 0:
                any_rejected = True
                if not q.reason:
                    add(issue("reason_required", "Give the reason for the rejection.", line_key=k))
        if any_rejected and not data.documents:
            add(
                issue(
                    "evidence_recommended",
                    "Attach the inspection report for rejected goods.",
                    severity="review",
                )
            )
        out.bind = {
            "receipt": [str(receipt.id), receipt.version],
            "existing": [str(existing.id), existing.version] if existing else None,
        }
        return out

    def _inspection_hooks(self) -> Hooks:
        return Hooks(
            kind=INSPECTION,
            op_id="rc5ActInspection",
            event="inspection.posted",
            recheck=self._recheck_inspection,
            post=self._post_inspection,
            can_reverse=self._can_reverse_inspection,
            release=self._release_nothing,
            index=self._index_inspection,
            event_on=lambda r: r.inspected_on,
        )

    async def _recheck_inspection(
        self, rc: Rc5Caller, row: ProcurementInspection
    ) -> list[Rc5Variance]:
        data = Rc5Inspection.model_validate(row.data)
        return (await self._check_inspection(rc, data, existing=row, lock=True)).issues

    async def _inspection_record(
        self, rc: Rc5Caller, row: ProcurementInspection
    ) -> Rc5InspectionRecord:
        return Rc5InspectionRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=Rc5Inspection.model_validate(row.data),
            created_by=row.created_by,
            updated_at=row.updated_at,
            amounts=None,
            actions=await self.shown_actions(rc, INSPECTION, row),
            issues=[],
            previous_id=None,
        )

    async def _index_inspection(self, rc: Rc5Caller | None, row: ProcurementInspection) -> None:
        lines = await repo.inspection_lines(self.session, row.project_id, row.id)
        await self.index(
            rc,
            kind=INSPECTION,
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=row.reference,
            status=row.status,
            version=row.version,
            event_on=row.inspected_on,
            vendor_id=row.vendor_id,
            item_ids=[ln.item_id for ln in lines],
            store_ids=[row.store_id],
            source_ids=[row.receipt_id, row.order_id, row.root_order_id],
            department_ids=row.department_ids or [],
            search=[row.reference],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
        )

    def _write_inspection(
        self, rc: Rc5Caller, row: ProcurementInspection, data: Rc5Inspection, chk: InspectionCheck
    ) -> None:
        r = chk.receipt
        if not (r is not None and r.store_id is not None):
            raise RuntimeError("Inconsistent record: r is not None and r.store_id is not None")
        row.receipt_id, row.receipt_version, row.order_id, row.root_order_id = (
            r.id,
            r.version,
            r.order_id,
            r.root_order_id,
        )
        row.vendor_id, row.store_id, row.inspected_on = r.vendor_id, r.store_id, data.inspected_on
        row.data, row.department_ids = dumped(data), list(r.department_ids or [])
        for q in data.lines:
            if not (q.receipt_line.line_key is not None):
                raise RuntimeError("Inconsistent record: q.receipt_line.line_key is not None")
            rl = chk.lines[q.receipt_line.line_key]
            self.session.add(
                ProcurementInspectionLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    inspection_id=row.id,
                    line_key=q.key,
                    receipt_line_id=rl.id,
                    receipt_line_key=rl.line_key,
                    order_line_key=rl.order_line_key,
                    item_id=rl.item_id,
                    accepted=dec(q.accepted),
                    rejected=dec(q.rejected),
                    reason=q.reason,
                )
            )

    async def preview_inspection(self, rc: Rc5Caller, body: Rc5InspectionCheck, key: str) -> Stored:
        async def work() -> Rc5Preview:
            existing = await self._existing(rc, ProcurementInspection, body.existing, INSPECTION)
            chk = await self._check_inspection(rc, body.data, existing=existing, lock=False)
            digest, expires = await self.new_preview(
                rc, INSPECTION, _payload(body.data, existing.id if existing else None), chk.bind
            )
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=None,
                impact=[],
                issues=chk.issues,
                authority_changes=[],
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_inspection(self, rc: Rc5Caller, body: Rc5InspectionCreate, key: str) -> Stored:
        async def work() -> Rc5InspectionRecord:
            chk = await self._check_inspection(rc, body.data, existing=None, lock=True)
            await self.use_preview(rc, INSPECTION, _payload(body.data, None), body.digest, chk.bind)
            if any(i.code == "duplicate_inspection" for i in chk.issues):
                raise DuplicateError("This receipt already has an inspection in progress.")
            refuse_blocking(chk.issues)
            row = ProcurementInspection(
                id=uuid.uuid4(),
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, INSPECTION, "QC"),
                version=1,
                status="draft",
                created_by=rc.actor_id,
            )
            self.session.add(row)
            self._write_inspection(rc, row, body.data, chk)
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("inspection", "other"),
                kind=INSPECTION,
                record_id=row.id,
            )
            await snapshot(self.session, rc, INSPECTION, row, None)
            self.audit(rc, INSPECTION, row.id, row.version, "create")
            await self._index_inspection(rc, row)
            return await self._inspection_record(rc, row)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def get_inspection(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5InspectionRecord:
        return await self._inspection_record(rc, await self.visible(rc, ProcurementInspection, id))

    async def revise_inspection(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5InspectionEdit, key: str
    ) -> Stored:
        async def work() -> Rc5InspectionRecord:
            row = await self.visible(rc, ProcurementInspection, id, lock=True)
            self.check_version(row, body.expected_version)
            self._only_preparer_drafts(rc, row)
            chk = await self._check_inspection(rc, body.data, existing=row, lock=True)
            await self.use_preview(
                rc, INSPECTION, _payload(body.data, row.id), body.digest, chk.bind
            )
            refuse_blocking(chk.issues)
            for old in await repo.inspection_lines(self.session, rc.project_id, row.id):
                await self.session.delete(old)
            await self.session.flush()
            self._write_inspection(rc, row, body.data, chk)
            row.status = "draft"
            row.version += 1
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("inspection", "other"),
                kind=INSPECTION,
                record_id=row.id,
            )
            await snapshot(self.session, rc, INSPECTION, row, body.reason)
            self.audit(rc, INSPECTION, row.id, row.version, "revise", body.reason)
            await self._index_inspection(rc, row)
            return await self._inspection_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_inspection(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5InspectionAction, key: str
    ) -> Stored:
        async def work() -> Rc5InspectionRecord:
            row = await self.visible(rc, ProcurementInspection, id, lock=True)
            await self.dispatch(rc, self._inspection_hooks(), row, body)
            return await self._inspection_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _post_inspection(self, rc: Rc5Caller, row: ProcurementInspection) -> None:
        org, project = rc.organization_id, rc.project_id
        receipt = await repo.load(
            self.session, ProcurementReceipt, org, project, row.receipt_id, lock=True
        )
        if receipt is None or receipt.status != "posted":
            raise InvalidTransitionError("The receipt is no longer posted.")
        order = await repo.effective_order(self.session, org, project, receipt.order_id, lock=True)
        if order is None:
            raise InvalidTransitionError("The order of this receipt is not in force.")
        lines = {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, project, order.id, lock=True)
        }
        ilines = await repo.inspection_lines(self.session, project, row.id)
        rls = await repo.receipt_lines_by_id(
            self.session, project, [il.receipt_line_id for il in ilines], lock=True
        )
        ledger = effects.Ledger(self.session, org, project, rc.actor_id)
        await ledger.lock([(row.store_id, il.item_id) for il in ilines])
        moves: list[effects.Move] = []
        rejected_total = ZERO
        for il in ilines:
            rl, ol = rls[il.receipt_line_id], lines.get(il.order_line_key)
            if ol is None:
                raise InvalidTransitionError(
                    "The order line is not in the order's current version."
                )
            if il.accepted + il.rejected > rl.delivered - rl.damaged - rl.accepted - rl.rejected:
                raise OverAllocationError("Accepted and rejected exceed the unchecked quantity.")
            rl.accepted += il.accepted
            rl.rejected += il.rejected
            ol.accepted += il.accepted
            ol.rejected += il.rejected
            moves.append(
                effects.Move(
                    row.store_id,
                    il.item_id,
                    "quarantine",
                    "out",
                    il.accepted + il.rejected,
                    il.line_key,
                )
            )
            if il.accepted > 0:
                moves.append(
                    effects.Move(
                        row.store_id, il.item_id, "accepted", "in", il.accepted, il.line_key
                    )
                )
                self.session.add(
                    effects.new_lot(
                        order,
                        ol.line_key,
                        receipt_id=receipt.id,
                        receipt_line_key=rl.line_key,
                        inspection_id=row.id,
                        accepted_on=row.inspected_on,
                        quantity=il.accepted,
                    )
                )
            if il.rejected > 0:
                moves.append(
                    effects.Move(
                        row.store_id, il.item_id, "rejected", "in", il.rejected, il.line_key
                    )
                )
                rejected_total += il.rejected
                await raise_rc5(
                    self.session,
                    organization_id=org,
                    project_id=project,
                    kind=INSPECTION,
                    record_id=row.id,
                    code="qc_failed",
                    message=f"{row.reference}: {qty(il.rejected)} rejected ({il.reason or 'no reason'}).",
                    blocking=False,
                    owner_id=order.buyer_id or order.created_by,
                    dedupe=str(il.line_key),
                )
        await self.session.flush()
        await ledger.post(
            moves,
            on=row.inspected_on,
            source_kind=INSPECTION,
            source_id=row.id,
            source_version=row.version,
        )
        for ol in {
            lines[il.order_line_key].line_key: lines[il.order_line_key] for il in ilines
        }.values():
            await effects.refresh_unbilled(
                self.session, order, ol, event="inspection_posted", actor_id=rc.actor_id
            )
        if rejected_total > 0:
            await self.emit(
                rc,
                organization_id=org,
                project_id=project,
                event="qc.failed",
                kind=INSPECTION,
                id=row.id,
                version=row.version + 1,
                payload={
                    "id": str(row.id),
                    "receipt_id": str(receipt.id),
                    "order_id": str(order.id),
                    "rejected": qty(rejected_total),
                },
            )

    async def _can_reverse_inspection(self, rc: Rc5Caller, row: ProcurementInspection) -> None:
        for lot in await repo.lots_of_source(self.session, rc.project_id, row.id):
            if lot.status == "active" and (lot.billed > 0 or lot.returned > 0):
                raise InvalidTransitionError(
                    "Accepted quantity of this inspection is billed or returned."
                )
        ilines = await repo.inspection_lines(self.session, rc.project_id, row.id)
        rls = await repo.receipt_lines_by_id(
            self.session, rc.project_id, [il.receipt_line_id for il in ilines]
        )
        for il in ilines:
            rl = rls[il.receipt_line_id]
            if rl.returned_rejected > rl.rejected - il.rejected + rl.damaged:
                raise InvalidTransitionError(
                    "Rejected goods of this inspection were already returned."
                )

    async def inspection_outcome(
        self, rc: Rc5Caller, row: ProcurementInspection, outcome: str, comment: str | None
    ) -> None:
        if outcome == "reversal:approved":
            await self._reverse_inspection(rc, row, comment)
        await self._index_inspection(rc, row)

    async def _reverse_inspection(
        self, rc: Rc5Caller, row: ProcurementInspection, comment: str | None
    ) -> None:
        if row.status != "posted":
            raise InvalidTransitionError
        on = await self.reversal_date(row)
        await rc4.assert_open(self.session, row.project_id, [on])
        await self._can_reverse_inspection(rc, row)
        org, project = row.organization_id, row.project_id
        order = await repo.effective_order(self.session, org, project, row.order_id, lock=True)
        if order is None:
            raise InvalidTransitionError("The order of this inspection is not in force.")
        lines = {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, project, order.id, lock=True)
        }
        ilines = await repo.inspection_lines(self.session, project, row.id)
        rls = await repo.receipt_lines_by_id(
            self.session, project, [il.receipt_line_id for il in ilines], lock=True
        )
        originals = await repo.movements_of(self.session, project, INSPECTION, row.id)
        ledger = effects.Ledger(self.session, org, project, rc.actor_id)
        await ledger.lock([(m_.store_id, m_.item_id) for m_ in originals])
        await ledger.reverse(originals, on=on, source_version=row.version)
        for lot in await repo.lots_of_source(self.session, project, row.id, lock=True):
            lot.status = "reversed"
        for il in ilines:
            rl, ol = rls[il.receipt_line_id], lines.get(il.order_line_key)
            rl.accepted -= il.accepted
            rl.rejected -= il.rejected
            if ol is not None:
                ol.accepted -= il.accepted
                ol.rejected -= il.rejected
        await self.session.flush()
        for ol in lines.values():
            await effects.refresh_unbilled(
                self.session, order, ol, event="inspection_reversed", actor_id=rc.actor_id
            )
        await self.finish_reversal(rc, self._inspection_hooks(), row, on, comment)


__all__ = ["ReceiptMixin"]
