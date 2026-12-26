# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Stock ledger and site issues (P16): opening, site issue, transfer (two linked legs), site return
and adjustments, all through append-only movements in the accepted bucket of material items. This
is the materials ledger; the saleable flat inventory module is never touched. Outbound quantity is
reserved on approval and moved on posting; balances never go negative, a transfer never stays in
the same store or leaves the project, and service items never hold stock.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.errors import UnprocessableError
from app.modules.procurement.common import rc4
from app.modules.procurement.common.base import Stored, dumped
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import InvalidTransitionError
from app.modules.procurement.common.files import claim_evidence
from app.modules.procurement.common.money import ZERO, dec, qty
from app.modules.procurement.contract import (
    Rc5Balance,
    Rc5BalancePage,
    Rc5Movement,
    Rc5MovementPage,
    Rc5Preview,
    Rc5Ref,
    Rc5Stock,
    Rc5StockAction,
    Rc5StockCheck,
    Rc5StockCreate,
    Rc5StockEdit,
    Rc5StockRecord,
    Rc5Variance,
)
from app.modules.procurement.orders import effects
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.lifecycle import Hooks
from app.modules.procurement.orders.models import (
    ProcurementReceipt,
    ProcurementReceiptLine,
    ProcurementStockDocument,
    ProcurementStockLine,
)
from app.modules.procurement.orders.support import (
    dim_columns,
    issue,
    refuse_blocking,
    snapshot,
    sourcing,
)
from app.modules.procurement.orders.svc_return import ReturnMixin

STOCK = "stock"
OUTBOUND = ("issue", "transfer", "adjust_out")
INBOUND = ("opening", "site_return", "adjust_in")


@dataclass
class StockCheck:
    issues: list[Rc5Variance] = field(default_factory=list)
    receipt_lines: dict[uuid.UUID, ProcurementReceiptLine] = field(
        default_factory=dict
    )  # by stock line key
    departments: set[uuid.UUID] = field(default_factory=set)
    bind: dict[str, Any] = field(default_factory=dict)


def _payload(data: Any, existing: uuid.UUID | None) -> dict[str, Any]:
    return {"data": dumped(data), "existing": str(existing) if existing else None}


class StockMixin(ReturnMixin):
    async def _check_stock(
        self,
        rc: Rc5Caller,
        data: Rc5Stock,
        *,
        existing: ProcurementStockDocument | None,
        lock: bool,
    ) -> StockCheck:
        S = sourcing()
        out = StockCheck()
        add = out.issues.append
        org, project = rc.organization_id, rc.project_id
        store_ids = [data.store_id] + ([data.destination_id] if data.destination_id else [])
        stores = await S.store_facts(self.session, org, project, store_ids)
        src = stores.get(data.store_id)
        if src is None or not src.active:
            add(issue("store_inactive", "The store is not active in this project."))
        if data.kind == "transfer":
            if data.destination_id is None:
                add(issue("destination_required", "A transfer needs a destination store."))
            elif data.destination_id == data.store_id:
                add(issue("same_store_transfer", "A transfer moves stock to a different store."))
            else:
                dst = stores.get(data.destination_id)
                if dst is None:
                    add(
                        issue(
                            "cross_project_transfer",
                            "The destination is not a store of this project.",
                        )
                    )
                elif not dst.active:
                    add(issue("store_inactive", "The destination store is not active."))
        elif data.destination_id is not None:
            add(issue("destination_not_allowed", "Only a transfer has a destination store."))
        on_today = await today(self.session, rc)
        if data.on > on_today:
            add(issue("future_date", "A stock document cannot be dated in the future."))
        locked = await rc4.locked_through(self.session, project)
        if locked is not None and data.on <= locked:
            add(issue("period_locked", "The date falls in a closed period.", expected=locked))
        keys = [ln.key for ln in data.lines]
        if len(set(keys)) != len(keys):
            add(issue("duplicate_line_key", "Each line needs its own key."))
        items = await S.item_facts(
            self.session, org, project, sorted({ln.item_id for ln in data.lines})
        )
        demand: dict[uuid.UUID, Decimal] = {}
        for ln in data.lines:
            k = ln.key
            q = dec(ln.quantity, "quantity")
            if q <= 0:
                add(issue("quantity_required", "Move a positive quantity.", line_key=k))
            item = items.get(ln.item_id)
            if item is None or not item.active:
                add(issue("item_inactive", "The item is not active in the catalogue.", line_key=k))
            elif item.nature != "material":
                add(issue("service_stock", "A service item holds no stock.", line_key=k))
            demand[ln.item_id] = demand.get(ln.item_id, ZERO) + q
            if ln.dimensions is not None:
                out.departments.add(ln.dimensions.department_id)
                if not rc.sees(ln.dimensions.department_id):
                    add(
                        issue(
                            "department_scope",
                            "The line's department is outside your access.",
                            line_key=k,
                        )
                    )
            elif data.kind == "issue":
                add(
                    issue(
                        "dimensions_missing",
                        "A site issue should carry its cost dimensions.",
                        severity="review",
                        line_key=k,
                    )
                )
            if data.kind in ("opening", "adjust_in") and ln.unit_cost is None:
                add(
                    issue(
                        "unit_cost_missing",
                        "Record the unit cost of stock brought in.",
                        severity="review",
                        line_key=k,
                    )
                )
            if ln.receipt_line is not None:
                ref = ln.receipt_line
                rl = None
                if ref.kind == "receipt" and ref.line_key is not None:
                    r = await repo.load(self.session, ProcurementReceipt, org, project, ref.id)
                    if r is not None and r.status == "posted":
                        rl = next(
                            (
                                x
                                for x in await repo.receipt_lines(self.session, project, r.id)
                                if x.line_key == ref.line_key
                            ),
                            None,
                        )
                if rl is None or rl.item_id != ln.item_id:
                    add(
                        issue(
                            "receipt_line_invalid",
                            "The receipt line is not a posted receipt of this item.",
                            line_key=k,
                        )
                    )
                else:
                    out.receipt_lines[k] = rl
        for item_id, q in sorted(demand.items(), key=lambda x: str(x[0])):
            if data.kind in OUTBOUND:
                bal = (
                    await repo.current_balances(self.session, project, [(data.store_id, item_id)])
                ).get((data.store_id, item_id))
                own = ZERO
                if existing is not None and existing.status == "approved":
                    own = sum(
                        (
                            r.quantity
                            for r in await repo.reservations_of(
                                self.session, project, STOCK, existing.id
                            )
                            if r.item_id == item_id
                        ),
                        ZERO,
                    )
                free = (bal.accepted - bal.reserved + own) if bal is not None else ZERO
                as_of = await repo.bucket_as_of(
                    self.session, project, data.store_id, item_id, "accepted", data.on
                )
                if q > free or q > as_of:
                    add(
                        issue(
                            "negative_stock",
                            "Not enough available stock: balances cannot go negative.",
                            expected=qty(max(ZERO, min(free, as_of))),
                            observed=qty(q),
                        )
                    )
            elif data.kind == "opening":
                if await repo.has_movements(self.session, project, data.store_id, item_id):
                    add(issue("opening_exists", "This store already holds a ledger for the item."))
            elif data.kind == "site_return":
                issued = await repo.site_net_issued(self.session, project, data.store_id, item_id)
                if q > issued:
                    add(
                        issue(
                            "over_site_return",
                            "More than was issued to site from this store.",
                            expected=qty(max(ZERO, issued)),
                            observed=qty(q),
                        )
                    )
        out.bind = {
            "stores": {
                str(i): f.version for i, f in sorted(stores.items(), key=lambda x: str(x[0]))
            },
            "items": {str(i): f.version for i, f in sorted(items.items(), key=lambda x: str(x[0]))},
            "existing": [str(existing.id), existing.version] if existing else None,
        }
        return out

    def _stock_hooks(self) -> Hooks:
        return Hooks(
            kind=STOCK,
            op_id="rc5ActStock",
            event="stock.posted",
            recheck=self._recheck_stock,
            post=self._post_stock,
            can_reverse=self._can_reverse_stock,
            release=self._release_stock,
            index=self._index_stock,
            event_on=lambda r: r.moved_on,
        )

    async def _recheck_stock(
        self, rc: Rc5Caller, row: ProcurementStockDocument
    ) -> list[Rc5Variance]:
        return (
            await self._check_stock(rc, Rc5Stock.model_validate(row.data), existing=row, lock=True)
        ).issues

    async def _release_stock(
        self, rc: Rc5Caller, row: ProcurementStockDocument, reason: str
    ) -> None:
        ledger = effects.Ledger(self.session, row.organization_id, row.project_id, rc.actor_id)
        await ledger.release(
            source_kind=STOCK, source_id=row.id, on=await today(self.session, rc), reason=reason
        )

    async def _stock_record(self, rc: Rc5Caller, row: ProcurementStockDocument) -> Rc5StockRecord:
        return Rc5StockRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=Rc5Stock.model_validate(row.data),
            created_by=row.created_by,
            updated_at=row.updated_at,
            amounts=None,
            actions=await self.shown_actions(rc, STOCK, row),
            issues=[],
            previous_id=None,
        )

    async def _index_stock(self, rc: Rc5Caller | None, row: ProcurementStockDocument) -> None:
        lines = await repo.stock_lines(self.session, row.project_id, row.id)
        await self.index(
            rc,
            kind=STOCK,
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=f"{row.reference} {row.kind.replace('_', ' ')}",
            status=row.status,
            version=row.version,
            event_on=row.moved_on,
            item_ids=[ln.item_id for ln in lines],
            store_ids=[row.store_id] + ([row.destination_id] if row.destination_id else []),
            department_ids=row.department_ids or [],
            search=[row.reference, row.reason],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
        )

    def _write_stock(
        self, rc: Rc5Caller, row: ProcurementStockDocument, data: Rc5Stock, chk: StockCheck
    ) -> None:
        row.kind, row.moved_on, row.store_id = data.kind, data.on, data.store_id
        row.destination_id = data.destination_id if data.kind == "transfer" else None
        row.reason, row.data, row.department_ids = (
            data.reason,
            dumped(data),
            sorted(chk.departments, key=str),
        )
        for ln in data.lines:
            rl = chk.receipt_lines.get(ln.key)
            self.session.add(
                ProcurementStockLine(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    document_id=row.id,
                    line_key=ln.key,
                    item_id=ln.item_id,
                    quantity=dec(ln.quantity),
                    receipt_line_id=rl.id if rl else None,
                    unit_cost=dec(ln.unit_cost) if ln.unit_cost is not None else None,
                    **dim_columns(ln.dimensions),
                )
            )

    async def preview_stock(self, rc: Rc5Caller, body: Rc5StockCheck, key: str) -> Stored:
        async def work() -> Rc5Preview:
            existing = await self._existing(rc, ProcurementStockDocument, body.existing, STOCK)
            chk = await self._check_stock(rc, body.data, existing=existing, lock=False)
            digest, expires = await self.new_preview(
                rc, STOCK, _payload(body.data, existing.id if existing else None), chk.bind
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

    async def create_stock(self, rc: Rc5Caller, body: Rc5StockCreate, key: str) -> Stored:
        async def work() -> Rc5StockRecord:
            chk = await self._check_stock(rc, body.data, existing=None, lock=True)
            await self.use_preview(rc, STOCK, _payload(body.data, None), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            rc.guard_departments(chk.departments)
            row = ProcurementStockDocument(
                id=uuid.uuid4(),
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, STOCK, "STK"),
                version=1,
                status="draft",
                created_by=rc.actor_id,
            )
            self.session.add(row)
            self._write_stock(rc, row, body.data, chk)
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("receipt", "other"),
                kind=STOCK,
                record_id=row.id,
            )
            await snapshot(self.session, rc, STOCK, row, body.data.reason)
            self.audit(rc, STOCK, row.id, row.version, "create", body.data.reason)
            await self._index_stock(rc, row)
            return await self._stock_record(rc, row)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def get_stock(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5StockRecord:
        return await self._stock_record(rc, await self.visible(rc, ProcurementStockDocument, id))

    async def revise_stock(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5StockEdit, key: str
    ) -> Stored:
        async def work() -> Rc5StockRecord:
            row = await self.visible(rc, ProcurementStockDocument, id, lock=True)
            self.check_version(row, body.expected_version)
            self._only_preparer_drafts(rc, row)
            chk = await self._check_stock(rc, body.data, existing=row, lock=True)
            await self.use_preview(rc, STOCK, _payload(body.data, row.id), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            rc.guard_departments(chk.departments)
            for old in await repo.stock_lines(self.session, rc.project_id, row.id):
                await self.session.delete(old)
            await self.session.flush()
            self._write_stock(rc, row, body.data, chk)
            row.status = "draft"
            row.version += 1
            await self.session.flush()
            await claim_evidence(
                self.session,
                rc,
                body.data.documents,
                purposes=("receipt", "other"),
                kind=STOCK,
                record_id=row.id,
            )
            await snapshot(self.session, rc, STOCK, row, body.reason)
            self.audit(rc, STOCK, row.id, row.version, "revise", body.reason)
            await self._index_stock(rc, row)
            return await self._stock_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_stock(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5StockAction, key: str
    ) -> Stored:
        async def work() -> Rc5StockRecord:
            row = await self.visible(rc, ProcurementStockDocument, id, lock=True)
            await self.dispatch(rc, self._stock_hooks(), row, body)
            return await self._stock_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    def _pairs(
        self, row: ProcurementStockDocument, lines: list[ProcurementStockLine]
    ) -> list[tuple[uuid.UUID, uuid.UUID]]:
        pairs = [(row.store_id, ln.item_id) for ln in lines]
        if row.destination_id is not None:
            pairs += [(row.destination_id, ln.item_id) for ln in lines]
        return pairs

    async def stock_outcome(
        self, rc: Rc5Caller, row: ProcurementStockDocument, outcome: str, comment: str | None
    ) -> None:
        if outcome == "approve:approved" and row.kind in OUTBOUND:
            lines = await repo.stock_lines(self.session, row.project_id, row.id)
            ledger = effects.Ledger(self.session, row.organization_id, row.project_id, rc.actor_id)
            await ledger.lock(self._pairs(row, lines))
            on = await today(self.session, rc)
            for ln in lines:
                await ledger.reserve(
                    store_id=row.store_id,
                    item_id=ln.item_id,
                    quantity=ln.quantity,
                    source_kind=STOCK,
                    source_id=row.id,
                    line_key=ln.line_key,
                    on=on,
                )
        elif outcome == "reversal:approved":
            await self._reverse_stock(rc, row, comment)
        await self._index_stock(rc, row)

    async def _post_stock(self, rc: Rc5Caller, row: ProcurementStockDocument) -> None:
        S = sourcing()
        lines = await repo.stock_lines(self.session, rc.project_id, row.id)
        items = await S.item_facts(
            self.session, rc.organization_id, rc.project_id, sorted({ln.item_id for ln in lines})
        )
        if any(
            items.get(ln.item_id) is None or items[ln.item_id].nature != "material" for ln in lines
        ):
            raise UnprocessableError("A service item holds no stock.")
        ledger = effects.Ledger(self.session, rc.organization_id, rc.project_id, rc.actor_id)
        await ledger.lock(self._pairs(row, lines))
        await ledger.release(source_kind=STOCK, source_id=row.id, on=row.moved_on, reason="posted")
        moves: list[effects.Move] = []
        for ln in lines:
            if row.kind in INBOUND:
                moves.append(
                    effects.Move(
                        row.store_id, ln.item_id, "accepted", "in", ln.quantity, ln.line_key
                    )
                )
            elif row.kind in ("issue", "adjust_out"):
                moves.append(
                    effects.Move(
                        row.store_id, ln.item_id, "accepted", "out", ln.quantity, ln.line_key
                    )
                )
            else:
                if not (row.destination_id is not None):
                    raise RuntimeError("Inconsistent record: row.destination_id is not None")
                tag = str(ln.line_key)
                moves.append(
                    effects.Move(
                        row.store_id,
                        ln.item_id,
                        "accepted",
                        "out",
                        ln.quantity,
                        ln.line_key,
                        "out",
                        tag,
                    )
                )
                moves.append(
                    effects.Move(
                        row.destination_id,
                        ln.item_id,
                        "accepted",
                        "in",
                        ln.quantity,
                        ln.line_key,
                        "in",
                        tag,
                    )
                )
        await ledger.post(
            moves, on=row.moved_on, source_kind=STOCK, source_id=row.id, source_version=row.version
        )

    async def _can_reverse_stock(self, rc: Rc5Caller, row: ProcurementStockDocument) -> None:
        if row.kind not in STOCK_KINDS_REVERSIBLE:
            raise InvalidTransitionError

    async def _reverse_stock(
        self, rc: Rc5Caller, row: ProcurementStockDocument, comment: str | None
    ) -> None:
        if row.status != "posted":
            raise InvalidTransitionError
        on = await self.reversal_date(row)
        await rc4.assert_open(self.session, row.project_id, [on])
        originals = await repo.movements_of(self.session, row.project_id, STOCK, row.id)
        ledger = effects.Ledger(self.session, row.organization_id, row.project_id, rc.actor_id)
        await ledger.lock([(m_.store_id, m_.item_id) for m_ in originals])
        await ledger.reverse(originals, on=on, source_version=row.version)
        await self.finish_reversal(rc, self._stock_hooks(), row, on, comment)

    # --- ledger reads -------------------------------------------------------------------------------

    async def list_stock_balances(
        self,
        rc: Rc5Caller,
        *,
        as_of: date,
        store_id: uuid.UUID | None = None,
        item_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc5BalancePage:
        S = sourcing()
        limit = max(1, min(limit, 100))
        raw = self.after(cursor, rc, "stock-balance")
        after = None
        if raw is not None:
            try:
                after = (uuid.UUID(raw[0]), raw[1])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = await repo.balance_page(
            self.session,
            rc.project_id,
            as_of,
            store_id=store_id,
            item_id=item_id,
            after=after,
            limit=limit,
        )
        page = rows[:limit]
        pairs = [(s, i) for s, i, *_ in page]
        reserved = await repo.reserved_as_of(self.session, rc.project_id, as_of, pairs)
        items = await S.item_facts(
            self.session, rc.organization_id, rc.project_id, sorted({i for _, i in pairs})
        )
        out = []
        for s, i, accepted, quarantine, rejected in page:
            facts = items.get(i)
            res = min(max(ZERO, reserved.get((s, i), ZERO)), max(ZERO, accepted))
            out.append(
                Rc5Balance(
                    store_id=s,
                    item_id=i,
                    unit=(facts.base_uom if facts else "unit") or "unit",
                    accepted=qty(max(ZERO, accepted)),
                    quarantine=qty(max(ZERO, quarantine)),
                    rejected=qty(max(ZERO, rejected)),
                    reserved=qty(res),
                    available=qty(max(ZERO, accepted - res)),
                    reorder_level=qty(getattr(facts, "reorder_level", None) or ZERO),
                )
            )
        nxt = (
            self.cursor(rc, "stock-balance", page[-1][0], page[-1][1])
            if len(rows) > limit
            else None
        )
        return Rc5BalancePage(items=out, next_cursor=nxt)

    async def list_stock_movements(
        self,
        rc: Rc5Caller,
        *,
        start: date,
        end: date,
        store_id: uuid.UUID | None = None,
        item_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc5MovementPage:
        if end < start:
            raise UnprocessableError("The end date is before the start date.")
        limit = max(1, min(limit, 100))
        raw = self.after(cursor, rc, "stock-movement")
        after = None
        if raw is not None:
            try:
                after = (date.fromisoformat(raw[0]), raw[1])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = await repo.movement_page(
            self.session,
            rc.project_id,
            start,
            end,
            store_id=store_id,
            item_id=item_id,
            after=after,
            limit=limit,
        )
        page = rows[:limit]
        out = [
            Rc5Movement(
                id=mv.id,
                on=mv.moved_on,
                item_id=mv.item_id,
                store_id=mv.store_id,
                source=Rc5Ref(
                    kind=mv.source_kind,
                    id=mv.source_id,
                    version=max(1, mv.source_version),
                    line_key=mv.source_line_key,
                ),
                direction=mv.direction,
                bucket=mv.bucket,
                quantity=qty(mv.quantity),
            )
            for mv in page
        ]
        nxt = (
            self.cursor(rc, "stock-movement", page[-1].moved_on.isoformat(), page[-1].id)
            if len(rows) > limit
            else None
        )
        return Rc5MovementPage(items=out, next_cursor=nxt)


STOCK_KINDS_REVERSIBLE = ("opening", "issue", "transfer", "site_return", "adjust_in", "adjust_out")

__all__ = ["StockMixin"]
