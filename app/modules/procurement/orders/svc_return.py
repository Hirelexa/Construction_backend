# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Supplier returns (P15). A return takes goods out of the bucket they are in (accepted or rejected)
at the receipt's store, with evidence. Accepted goods held for an approved return are reserved, so
nobody issues them meanwhile. Returned accepted quantity leaves its lots (unbilled first); any part
already billed opens one credit exception (``credit_pending``) until payables posts the supplier
credit. A replacement resolution reopens the order line's deliverable quantity exactly once.
"""

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.modules.procurement.common import rc4
from app.modules.procurement.common.base import Stored, dumped
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import (
    HiddenError,
    InvalidTransitionError,
    OverAllocationError,
)
from app.modules.procurement.common.files import claim_evidence
from app.modules.procurement.common.issues import raise_rc5, resolve_rc5
from app.modules.procurement.common.money import ZERO, dec, qty
from app.modules.procurement.contract import (
    Rc5Preview,
    Rc5Return,
    Rc5ReturnAction,
    Rc5ReturnCheck,
    Rc5ReturnCreate,
    Rc5ReturnEdit,
    Rc5ReturnRecord,
    Rc5Variance,
)
from app.modules.procurement.orders import effects
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.lifecycle import Hooks
from app.modules.procurement.orders.models import (
    ProcurementOrder,
    ProcurementReceipt,
    ProcurementReceiptLine,
    ProcurementReturn,
    ProcurementReturnLine,
)
from app.modules.procurement.orders.support import issue, refuse_blocking, snapshot
from app.modules.procurement.orders.svc_receipt import ReceiptMixin

RETURN = "return"


@dataclass
class ReturnLineCheck:
    key: uuid.UUID
    receipt: ProcurementReceipt
    line: ProcurementReceiptLine
    bucket: str
    quantity: Decimal
    billed: Decimal  # the part of an accepted return that is already billed
    invoice_id: uuid.UUID | None
    invoice_line_key: uuid.UUID | None


@dataclass
class ReturnCheck:
    issues: list[Rc5Variance] = field(default_factory=list)
    lines: list[ReturnLineCheck] = field(default_factory=list)
    departments: set[uuid.UUID] = field(default_factory=set)
    bind: dict[str, Any] = field(default_factory=dict)


def _payload(data: Any, existing: uuid.UUID | None) -> dict[str, Any]:
    return {"data": dumped(data), "existing": str(existing) if existing else None}


class ReturnMixin(ReceiptMixin):
    async def _check_return(
        self, rc: Rc5Caller, data: Rc5Return, *, existing: ProcurementReturn | None, lock: bool
    ) -> ReturnCheck:
        out = ReturnCheck()
        add = out.issues.append
        org, project = rc.organization_id, rc.project_id
        receipts: dict[uuid.UUID, ProcurementReceipt] = {}
        rlines: dict[uuid.UUID, dict[uuid.UUID, ProcurementReceiptLine]] = {}
        keys = [ln.key for ln in data.lines]
        if len(set(keys)) != len(keys):
            add(issue("duplicate_line_key", "Each line needs its own key."))
        if not data.documents:
            add(issue("evidence_required", "Attach the dispatch evidence of the return."))
        if data.on > await today(self.session, rc):
            add(issue("future_date", "A return cannot be dated in the future."))
        locked = await rc4.locked_through(self.session, project)
        if locked is not None and data.on <= locked:
            add(
                issue("period_locked", "The return date falls in a closed period.", expected=locked)
            )
        found: list[tuple[Any, ProcurementReceipt, ProcurementReceiptLine]] = []
        for sb in data.lines:
            ref = sb.receipt_line
            if ref.kind != "receipt" or ref.line_key is None:
                add(
                    issue(
                        "line_not_in_receipt", "Return a line of a posted receipt.", line_key=sb.key
                    )
                )
                continue
            if ref.id not in receipts:
                r = await repo.load(
                    self.session, ProcurementReceipt, org, project, ref.id, lock=lock
                )
                if r is None or not rc.sees_all(r.department_ids or []):
                    raise HiddenError
                receipts[ref.id] = r
                rlines[ref.id] = {
                    x.line_key: x
                    for x in await repo.receipt_lines(self.session, project, r.id, lock=lock)
                }
            r = receipts[ref.id]
            rl = rlines[ref.id].get(ref.line_key)
            if rl is None:
                add(
                    issue(
                        "line_not_in_receipt", "Return a line of a posted receipt.", line_key=sb.key
                    )
                )
                continue
            if r.status != "posted":
                add(
                    issue(
                        "receipt_not_posted",
                        "Only goods of a posted receipt can be returned.",
                        line_key=sb.key,
                    )
                )
            if r.version != ref.version:
                add(
                    issue(
                        "stale_source",
                        "The receipt changed. Preview again.",
                        line_key=sb.key,
                        expected=r.version,
                        observed=ref.version,
                    )
                )
            if r.vendor_id != data.vendor_id:
                add(
                    issue(
                        "vendor_mismatch",
                        "The receipt belongs to another supplier.",
                        line_key=sb.key,
                    )
                )
            if rl.nature != "material" or r.store_id is None:
                add(issue("service_no_stock", "A service has no stock to return.", line_key=sb.key))
                continue
            out.departments.update(r.department_ids or [])
            found.append((sb, r, rl))
        pending = await repo.pending_returns(
            self.session, project, [rl.id for _, _, rl in found], existing.id if existing else None
        )
        taken: dict[tuple[uuid.UUID, str], Decimal] = {}
        for sb, r, rl in found:
            k, q = sb.key, dec(sb.quantity, "quantity")
            if q <= 0:
                add(issue("quantity_required", "Return a positive quantity.", line_key=k))
            bucket = sb.from_bucket
            held = pending.get((rl.id, bucket), ZERO) + taken.get((rl.id, bucket), ZERO)
            if bucket == "accepted":
                avail = rl.accepted - rl.returned_accepted - held
            else:
                avail = rl.rejected + rl.damaged - rl.returned_rejected - held
            if q > avail:
                add(
                    issue(
                        "over_return",
                        f"More than remains in the {bucket} bucket of that receipt line.",
                        line_key=k,
                        expected=qty(max(ZERO, avail)),
                        observed=sb.quantity,
                    )
                )
            taken[(rl.id, bucket)] = taken.get((rl.id, bucket), ZERO) + q
            billed = ZERO
            if bucket == "accepted":
                lots = await repo.lots_of_receipt_line(self.session, project, r.id, rl.line_key)
                unbilled = sum((effects.lot_available(x) for x in lots), ZERO)
                billed = max(ZERO, q - unbilled)
            inv = sb.invoice_line
            if inv is not None and (inv.kind != "invoice" or inv.line_key is None):
                add(
                    issue(
                        "invoice_line_invalid",
                        "The invoice reference must be an invoice line.",
                        line_key=k,
                    )
                )
            if billed > 0:
                if data.resolution == "credit" and inv is None:
                    add(
                        issue(
                            "invoice_line_required",
                            "Billed goods are returned against their invoice line.",
                            line_key=k,
                        )
                    )
                add(
                    issue(
                        "credit_pending",
                        "Part of this quantity is billed: a supplier credit will be required.",
                        severity="review",
                        line_key=k,
                        observed=qty(billed),
                    )
                )
            out.lines.append(
                ReturnLineCheck(
                    key=k,
                    receipt=r,
                    line=rl,
                    bucket=bucket,
                    quantity=q,
                    billed=billed,
                    invoice_id=inv.id if inv else None,
                    invoice_line_key=inv.line_key if inv else None,
                )
            )
            if data.on < r.received_on:
                add(
                    issue(
                        "before_receipt", "A return cannot be dated before its receipt.", line_key=k
                    )
                )
        if not rc.sees_all(out.departments):
            add(issue("department_scope", "A receipt holds departments outside your access."))
        out.bind = {
            "receipts": {
                str(i): r.version for i, r in sorted(receipts.items(), key=lambda x: str(x[0]))
            },
            "existing": [str(existing.id), existing.version] if existing else None,
        }
        return out

    def _return_hooks(self) -> Hooks:
        return Hooks(
            kind=RETURN,
            op_id="rc5ActReturn",
            event="return.posted",
            recheck=self._recheck_return,
            post=self._post_return,
            can_reverse=self._can_reverse_return,
            release=self._release_return,
            index=self._index_return,
            event_on=lambda r: r.returned_on,
        )

    async def _recheck_return(self, rc: Rc5Caller, row: ProcurementReturn) -> list[Rc5Variance]:
        return (
            await self._check_return(
                rc, Rc5Return.model_validate(row.data), existing=row, lock=True
            )
        ).issues

    async def _release_return(self, rc: Rc5Caller, row: ProcurementReturn, reason: str) -> None:
        ledger = effects.Ledger(self.session, row.organization_id, row.project_id, rc.actor_id)
        await ledger.release(
            source_kind=RETURN, source_id=row.id, on=await today(self.session, rc), reason=reason
        )

    async def _return_record(self, rc: Rc5Caller, row: ProcurementReturn) -> Rc5ReturnRecord:
        issues: list[Rc5Variance] = []
        if row.status == "posted":
            for ln in await repo.return_lines(self.session, rc.project_id, row.id):
                if ln.billed_quantity > 0:
                    issues.append(
                        issue(
                            "credit_pending",
                            "A supplier credit is required for the billed part.",
                            severity="review",
                            line_key=ln.line_key,
                            observed=qty(ln.billed_quantity),
                        )
                    )
        return Rc5ReturnRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=Rc5Return.model_validate(row.data),
            created_by=row.created_by,
            updated_at=row.updated_at,
            amounts=None,
            actions=await self.shown_actions(rc, RETURN, row),
            issues=issues,
            previous_id=None,
        )

    async def _index_return(self, rc: Rc5Caller | None, row: ProcurementReturn) -> None:
        lines = await repo.return_lines(self.session, row.project_id, row.id)
        await self.index(
            rc,
            kind=RETURN,
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=f"{row.reference} ({row.resolution})",
            status=row.status,
            version=row.version,
            event_on=row.returned_on,
            vendor_id=row.vendor_id,
            item_ids=[ln.item_id for ln in lines],
            store_ids=[ln.store_id for ln in lines],
            source_ids=[ln.receipt_id for ln in lines]
            + [ln.root_order_id for ln in lines]
            + [ln.invoice_id for ln in lines if ln.invoice_id],
            department_ids=row.department_ids or [],
            search=[row.reference, row.reason],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
        )

    def _write_return(
        self, rc: Rc5Caller, row: ProcurementReturn, data: Rc5Return, chk: ReturnCheck
    ) -> None:
        row.vendor_id, row.returned_on, row.reason, row.resolution = (
            data.vendor_id,
            data.on,
            data.reason,
            data.resolution,
        )
        row.data, row.department_ids = dumped(data), sorted(chk.departments, key=str)
        for lc in chk.lines:
            if not (lc.receipt.store_id is not None):
                raise RuntimeError("Inconsistent record: lc.receipt.store_id is not None")
            self.session.add(
                ProcurementReturnLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    return_id=row.id,
                    line_key=lc.key,
                    receipt_id=lc.receipt.id,
                    receipt_line_id=lc.line.id,
                    receipt_line_key=lc.line.line_key,
                    root_order_id=lc.receipt.root_order_id,
                    order_line_key=lc.line.order_line_key,
                    item_id=lc.line.item_id,
                    store_id=lc.receipt.store_id,
                    from_bucket=lc.bucket,
                    quantity=lc.quantity,
                    invoice_id=lc.invoice_id,
                    invoice_line_key=lc.invoice_line_key,
                )
            )

    async def preview_return(self, rc: Rc5Caller, body: Rc5ReturnCheck, key: str) -> Stored:
        async def work() -> Rc5Preview:
            existing = await self._existing(rc, ProcurementReturn, body.existing, RETURN)
            chk = await self._check_return(rc, body.data, existing=existing, lock=False)
            digest, expires = await self.new_preview(
                rc, RETURN, _payload(body.data, existing.id if existing else None), chk.bind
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

    async def create_return(self, rc: Rc5Caller, body: Rc5ReturnCreate, key: str) -> Stored:
        async def work() -> Rc5ReturnRecord:
            chk = await self._check_return(rc, body.data, existing=None, lock=True)
            await self.use_preview(rc, RETURN, _payload(body.data, None), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            row = ProcurementReturn(
                id=uuid.uuid4(),
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, RETURN, "RTV"),
                version=1,
                status="draft",
                created_by=rc.actor_id,
            )
            self.session.add(row)
            self._write_return(rc, row, body.data, chk)
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("receipt", "other"),
                kind=RETURN,
                record_id=row.id,
            )
            await snapshot(self.session, rc, RETURN, row, body.data.reason)
            self.audit(rc, RETURN, row.id, row.version, "create", body.data.reason)
            await self._index_return(rc, row)
            return await self._return_record(rc, row)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def get_return(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5ReturnRecord:
        return await self._return_record(rc, await self.visible(rc, ProcurementReturn, id))

    async def revise_return(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5ReturnEdit, key: str
    ) -> Stored:
        async def work() -> Rc5ReturnRecord:
            row = await self.visible(rc, ProcurementReturn, id, lock=True)
            self.check_version(row, body.expected_version)
            self._only_preparer_drafts(rc, row)
            chk = await self._check_return(rc, body.data, existing=row, lock=True)
            await self.use_preview(rc, RETURN, _payload(body.data, row.id), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            for old in await repo.return_lines(self.session, rc.project_id, row.id):
                await self.session.delete(old)
            await self.session.flush()
            self._write_return(rc, row, body.data, chk)
            row.status = "draft"
            row.version += 1
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("receipt", "other"),
                kind=RETURN,
                record_id=row.id,
            )
            await snapshot(self.session, rc, RETURN, row, body.reason)
            self.audit(rc, RETURN, row.id, row.version, "revise", body.reason)
            await self._index_return(rc, row)
            return await self._return_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_return(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5ReturnAction, key: str
    ) -> Stored:
        async def work() -> Rc5ReturnRecord:
            row = await self.visible(rc, ProcurementReturn, id, lock=True)
            await self.dispatch(rc, self._return_hooks(), row, body)
            return await self._return_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def return_outcome(
        self, rc: Rc5Caller, row: ProcurementReturn, outcome: str, comment: str | None
    ) -> None:
        if outcome == "approve:approved":
            # hold the accepted goods so they cannot be issued while the return is pending
            lines = await repo.return_lines(self.session, row.project_id, row.id)
            ledger = effects.Ledger(self.session, row.organization_id, row.project_id, rc.actor_id)
            await ledger.lock([(ln.store_id, ln.item_id) for ln in lines])
            on = await today(self.session, rc)
            for ln in lines:
                if ln.from_bucket == "accepted":
                    await ledger.reserve(
                        store_id=ln.store_id,
                        item_id=ln.item_id,
                        quantity=ln.quantity,
                        source_kind=RETURN,
                        source_id=row.id,
                        line_key=ln.line_key,
                        on=on,
                    )
        elif outcome == "reversal:approved":
            await self._reverse_return(rc, row, comment)
        await self._index_return(rc, row)

    async def _chain(
        self, rc: Rc5Caller, root_order_id: uuid.UUID
    ) -> tuple[ProcurementOrder, dict[uuid.UUID, Any]]:
        order = await repo.effective_order(
            self.session, rc.organization_id, rc.project_id, root_order_id, lock=True
        )
        if order is None:
            raise InvalidTransitionError("The order of these goods is not in force.")
        return order, {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, rc.project_id, order.id, lock=True)
        }

    async def _post_return(self, rc: Rc5Caller, row: ProcurementReturn) -> None:
        org, project = rc.organization_id, rc.project_id
        lines = await repo.return_lines(self.session, project, row.id)
        rls = await repo.receipt_lines_by_id(
            self.session, project, [ln.receipt_line_id for ln in lines], lock=True
        )
        chains: dict[uuid.UUID, tuple[ProcurementOrder, dict[uuid.UUID, Any]]] = {}
        for root in sorted({ln.root_order_id for ln in lines}, key=str):
            chains[root] = await self._chain(rc, root)
        ledger = effects.Ledger(self.session, org, project, rc.actor_id)
        await ledger.lock([(ln.store_id, ln.item_id) for ln in lines])
        await ledger.release(
            source_kind=RETURN, source_id=row.id, on=row.returned_on, reason="posted"
        )
        moves: list[effects.Move] = []
        credit_lines: list[ProcurementReturnLine] = []
        for ln in lines:
            rl = rls[ln.receipt_line_id]
            order, olines = chains[ln.root_order_id]
            ol = olines.get(ln.order_line_key)
            if ol is None:
                raise InvalidTransitionError(
                    "The order line is not in the order's current version."
                )
            if ln.from_bucket == "accepted":
                if ln.quantity > rl.accepted - rl.returned_accepted:
                    raise OverAllocationError("More than remains accepted on that receipt line.")
                rl.returned_accepted += ln.quantity
                ol.returned_accepted += ln.quantity
                left = ln.quantity
                lots = await repo.lots_of_receipt_line(
                    self.session, project, rl.receipt_id, rl.line_key, lock=True
                )
                for lot in lots:  # unbilled first, oldest first
                    take = min(left, effects.lot_available(lot))
                    lot.returned += take
                    left -= take
                billed = left
                for lot in lots:  # what remains was already billed
                    if left <= 0:
                        break
                    take = min(left, lot.accepted - lot.returned)
                    lot.returned += take
                    left -= take
                if left > 0:
                    raise OverAllocationError("More than remains accepted on that receipt line.")
                ln.billed_quantity = billed
                if billed > 0:
                    credit_lines.append(ln)
            else:
                if ln.quantity > rl.rejected + rl.damaged - rl.returned_rejected:
                    raise OverAllocationError("More than remains rejected on that receipt line.")
                rl.returned_rejected += ln.quantity
                ol.returned_rejected += ln.quantity
            if row.resolution == "replace" and ln.reopened == 0:
                ln.reopened = ln.quantity  # once: a reversal takes it back
                ol.reopened += ln.quantity
            moves.append(
                effects.Move(
                    ln.store_id, ln.item_id, ln.from_bucket, "out", ln.quantity, ln.line_key
                )
            )
        await self.session.flush()
        await ledger.post(
            moves,
            on=row.returned_on,
            source_kind=RETURN,
            source_id=row.id,
            source_version=row.version,
        )
        for order, olines in chains.values():
            for ol in olines.values():
                await effects.refresh_unbilled(
                    self.session, order, ol, event="return_posted", actor_id=rc.actor_id
                )
            effects.refresh_order_status(order, list(olines.values()))
            await self._index_order(rc, order)
        for ln in credit_lines:
            await raise_rc5(
                self.session,
                organization_id=org,
                project_id=project,
                kind=RETURN,
                record_id=row.id,
                code="credit_pending",
                message=f"{row.reference}: {qty(ln.billed_quantity)} returned after billing; a supplier credit is required.",
                blocking=False,
                owner_id=row.created_by,
                dedupe=str(ln.line_key),
            )

    async def _can_reverse_return(self, rc: Rc5Caller, row: ProcurementReturn) -> None:
        lines = await repo.return_lines(self.session, rc.project_id, row.id)
        for ln in lines:
            if ln.billed_quantity > 0:
                raise InvalidTransitionError(
                    "A billed return is settled by its supplier credit, not reversed."
                )
        for root in sorted({ln.root_order_id for ln in lines}, key=str):
            order = await repo.effective_order(
                self.session, rc.organization_id, rc.project_id, root
            )
            if order is None:
                continue
            olines = {
                ol.line_key: ol
                for ol in await repo.order_lines(self.session, rc.project_id, order.id)
            }
            for ln in lines:
                ol = olines.get(ln.order_line_key)
                if (
                    ln.root_order_id == root
                    and ol is not None
                    and ln.reopened > 0
                    and ol.delivered > ol.quantity + ol.reopened - ln.reopened
                ):
                    raise InvalidTransitionError("The replacement quantity was already delivered.")

    async def _reverse_return(
        self, rc: Rc5Caller, row: ProcurementReturn, comment: str | None
    ) -> None:
        if row.status != "posted":
            raise InvalidTransitionError
        on = await self.reversal_date(row)
        await rc4.assert_open(self.session, row.project_id, [on])
        await self._can_reverse_return(rc, row)
        project = row.project_id
        lines = await repo.return_lines(self.session, project, row.id)
        rls = await repo.receipt_lines_by_id(
            self.session, project, [ln.receipt_line_id for ln in lines], lock=True
        )
        chains = {
            root: await self._chain(rc, root)
            for root in sorted({ln.root_order_id for ln in lines}, key=str)
        }
        originals = await repo.movements_of(self.session, project, RETURN, row.id)
        ledger = effects.Ledger(self.session, row.organization_id, project, rc.actor_id)
        await ledger.lock([(m_.store_id, m_.item_id) for m_ in originals])
        await ledger.reverse(originals, on=on, source_version=row.version)
        for ln in lines:
            rl = rls[ln.receipt_line_id]
            _, olines = chains[ln.root_order_id]
            ol = olines[ln.order_line_key]
            if ln.from_bucket == "accepted":
                rl.returned_accepted -= ln.quantity
                ol.returned_accepted -= ln.quantity
                left = ln.quantity
                for lot in reversed(
                    await repo.lots_of_receipt_line(
                        self.session, project, rl.receipt_id, rl.line_key, lock=True
                    )
                ):
                    take = min(left, lot.returned)
                    lot.returned -= take
                    left -= take
            else:
                rl.returned_rejected -= ln.quantity
                ol.returned_rejected -= ln.quantity
            ol.reopened -= ln.reopened
        await self.session.flush()
        for order, olines in chains.values():
            for ol in olines.values():
                await effects.refresh_unbilled(
                    self.session, order, ol, event="return_reversed", actor_id=rc.actor_id
                )
            effects.refresh_order_status(order, list(olines.values()))
            await self._index_order(rc, order)
        for ln in lines:
            await resolve_rc5(
                self.session,
                organization_id=row.organization_id,
                project_id=project,
                kind=RETURN,
                record_id=row.id,
                code="credit_pending",
                dedupe=str(ln.line_key),
            )
        await self.finish_reversal(rc, self._return_hooks(), row, on, comment)


__all__ = ["ReturnMixin"]
