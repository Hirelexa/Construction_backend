# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Purchase orders (P10, P11): one vendor per order, awarded or reviewed direct route, schedule
reconciled to gross, commitment once on final approval, versioned replacements after issue.

Amendment model: an issued order changes only through a *replacement* order (``data.replaces``) in
the same chain. The replacement reserves source quantity for the chain (never twice), on approval
moves the chain's commitment by the line deltas only (and converts or restores the PR earmark for
quantity deltas), and on issue atomically supersedes its predecessor, carrying the delivered,
accepted, returned and billed position line by line. A line can never drop below what was already
delivered (net of replacement returns), and a delivered or billed line keeps its item and price.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.errors import UnprocessableError
from app.modules.procurement.common import obligations, rc4
from app.modules.procurement.common.base import Stored, dumped, now
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    HiddenError,
    InvalidTransitionError,
    OverAllocationError,
    StaleVersionError,
)
from app.modules.procurement.common.files import claim_evidence
from app.modules.procurement.common.issues import raise_rc5
from app.modules.procurement.common.money import ZERO, LineMoney, dec, line_money, m, q2, total
from app.modules.procurement.contract import (
    Rc5BudgetSlice,
    Rc5Impact,
    Rc5Order,
    Rc5OrderAction,
    Rc5OrderCheck,
    Rc5OrderCreate,
    Rc5OrderEdit,
    Rc5OrderLine,
    Rc5OrderRecord,
    Rc5Preview,
    Rc5Variance,
)
from app.modules.procurement.orders import effects
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.lifecycle import SupplyBase, single_department
from app.modules.procurement.orders.models import (
    ProcurementOrder,
    ProcurementOrderLine,
    ProcurementOrderTerm,
)
from app.modules.procurement.orders.support import (
    amounts,
    budget,
    deciding,
    dim_columns,
    issue,
    refuse_blocking,
    snapshot,
    sourcing,
)

KIND = "order"
OP = "rc5ActOrder"
EFFECTIVE = ("issued", "partial", "fulfilled")


@dataclass
class LineCheck:
    data: Rc5OrderLine
    money: LineMoney | None = None
    item: Any = None
    source: Any = None  # the reserved source line (award or requisition)
    need: Any = None  # the requisition line
    prev: ProcurementOrderLine | None = None  # the predecessor's line (amendment)
    held: Decimal = ZERO  # what this chain line already reserves on its source


@dataclass
class OrderCheck:
    issues: list[Rc5Variance] = field(default_factory=list)
    lines: list[LineCheck] = field(default_factory=list)
    totals: LineMoney = field(default_factory=lambda: LineMoney(ZERO, ZERO, ZERO, ZERO))
    policy: Any = None
    vendor: Any = None
    predecessor: ProcurementOrder | None = None
    pred_lines: dict[uuid.UUID, ProcurementOrderLine] = field(default_factory=dict)
    bind: dict[str, Any] = field(default_factory=dict)
    slices: list[Rc5BudgetSlice] = field(default_factory=list)
    impact: list[Rc5Impact] = field(default_factory=list)
    commitment: Decimal = ZERO


def _payload(data: Rc5Order, existing: uuid.UUID | None) -> dict[str, Any]:
    return {"data": dumped(data), "existing": str(existing) if existing else None}


class OrderMixin(SupplyBase):
    # --- validation shared by preview, create, revise, submit ------------------------------------

    async def _check_order(
        self, rc: Rc5Caller, data: Rc5Order, *, existing: ProcurementOrder | None, lock: bool
    ) -> OrderCheck:
        S = sourcing()
        out = OrderCheck()
        org, project = rc.organization_id, rc.project_id
        add = out.issues.append

        out.policy = await S.effective_policy(self.session, org, project, data.ordered_on)
        if out.policy is None:
            add(issue("policy_missing", "No procurement policy is in effect on the order date."))
        out.vendor = await S.vendor_facts(self.session, org, project, data.vendor_id, lock=lock)
        if out.vendor is None or not out.vendor.active:
            add(issue("vendor_inactive", "The supplier is not active for this project."))
        if data.mode == "direct":
            if out.policy is not None and not out.policy.allow_direct:
                add(
                    issue(
                        "direct_not_allowed", "The project's policy does not allow direct orders."
                    )
                )
            if not data.justification:
                add(issue("justification_required", "A direct order needs a justification."))
        if data.ordered_on > await today(self.session, rc):
            add(issue("future_date", "The order date cannot be in the future."))
        locked = await rc4.locked_through(self.session, project)
        if locked is not None and data.ordered_on <= locked:
            add(issue("period_locked", "The order date falls in a closed period.", expected=locked))

        # amendment: the predecessor must be the chain's issued version
        if data.replaces is not None:
            pred = await repo.load(
                self.session, ProcurementOrder, org, project, data.replaces.id, lock=lock
            )
            if (
                pred is None
                or data.replaces.kind != KIND
                or not rc.sees_all(pred.department_ids or [])
            ):
                raise HiddenError
            out.predecessor = pred
            if pred.status not in EFFECTIVE:
                add(issue("not_amendable", "Only an issued order can be amended by a replacement."))
            if pred.version != data.replaces.version:
                add(
                    issue(
                        "stale_source",
                        "The order being replaced changed. Preview again.",
                        expected=pred.version,
                        observed=data.replaces.version,
                    )
                )
            if pred.vendor_id != data.vendor_id:
                add(issue("vendor_changed", "A replacement keeps the same supplier."))
            if not data.amendment_reason:
                add(issue("amendment_reason_required", "Give the reason for the amendment."))
            other = await repo.live_replacement(self.session, project, pred.id)
            if other is not None and (existing is None or other.id != existing.id):
                add(
                    issue(
                        "amendment_open", "Another amendment of this order is already in progress."
                    )
                )
            out.pred_lines = {
                ln.line_key: ln
                for ln in await repo.order_lines(self.session, project, pred.id, lock=lock)
            }
        elif data.amendment_reason:
            add(
                issue(
                    "not_an_amendment",
                    "An amendment reason belongs to a replacement order.",
                    severity="review",
                )
            )
        if existing is not None and existing.previous_id != (
            data.replaces.id if data.replaces else None
        ):
            add(issue("replaces_changed", "A revision cannot change which order it replaces."))
        existing_lines = (
            {
                ln.line_key: ln
                for ln in await repo.order_lines(self.session, project, existing.id, lock=lock)
            }
            if existing is not None
            else {}
        )

        keys = [ln.key for ln in data.lines]
        if len(set(keys)) != len(keys):
            add(issue("duplicate_line_key", "Each line needs its own key."))
        term_keys = [t.key for t in data.schedule]
        if len(set(term_keys)) != len(term_keys):
            add(issue("duplicate_term_key", "Each term needs its own key."))
        items = await S.item_facts(
            self.session, org, project, sorted({ln.item_id for ln in data.lines})
        )
        store_ids = sorted({ln.store_id for ln in data.lines if ln.store_id is not None})
        stores = await S.store_facts(self.session, org, project, store_ids) if store_ids else {}
        req_cache: dict[uuid.UUID, dict[uuid.UUID, Any]] = {}
        award_cache: dict[uuid.UUID, dict[uuid.UUID, Any]] = {}
        sources_bind: dict[str, int] = {}

        async def req_line(rid: uuid.UUID, lk: uuid.UUID | None) -> Any:
            if rid not in req_cache:
                req_cache[rid] = {
                    s.line_key: s
                    for s in await S.requisition_lines(self.session, org, project, rid)
                }
            return req_cache[rid].get(lk) if lk else None

        async def award_line(aid: uuid.UUID, lk: uuid.UUID | None) -> Any:
            if aid not in award_cache:
                award_cache[aid] = {
                    s.line_key: s for s in await S.award_lines(self.session, org, project, aid)
                }
            return award_cache[aid].get(lk) if lk else None

        moneys: list[LineMoney] = []
        for ln in data.lines:
            lc = LineCheck(data=ln)
            out.lines.append(lc)
            k = ln.key
            lc.prev = out.pred_lines.get(k)
            mine = existing_lines.get(k)
            lc.held = (
                mine.reserved
                if mine is not None
                else (lc.prev.reserved if lc.prev is not None else ZERO)
            )
            qty_ = dec(ln.cost.quantity, "quantity")
            rate_ = dec(ln.cost.unit_rate, "rate")
            if qty_ <= 0:
                add(issue("quantity_required", "Order a positive quantity.", line_key=k))
            for name in ("discount", "freight", "other"):
                if dec(getattr(ln.cost, name)) < 0:
                    add(issue("negative_amount", f"The {name} cannot be negative.", line_key=k))
            item = items.get(ln.item_id)
            lc.item = item
            if item is None or not item.active:
                add(issue("item_inactive", "The item is not active in the catalogue.", line_key=k))
            if not rc.sees(ln.dimensions.department_id):
                add(
                    issue(
                        "department_scope",
                        "The line's department is outside your access.",
                        line_key=k,
                    )
                )
            if ln.delivery_on < data.ordered_on:
                add(
                    issue(
                        "delivery_before_order",
                        "Delivery cannot be before the order date.",
                        line_key=k,
                    )
                )
            if item is not None and item.nature == "material":
                if ln.store_id is None:
                    add(issue("store_required", "Goods need a receiving store.", line_key=k))
                elif ln.store_id not in stores or not stores[ln.store_id].active:
                    add(
                        issue(
                            "store_inactive",
                            "The receiving store is not active in this project.",
                            line_key=k,
                        )
                    )
            # source: the approved requisition line, and the award line on the competitive route
            if ln.need.kind != "requisition" or ln.need.line_key is None:
                add(
                    issue(
                        "need_required",
                        "Each line references an approved requisition line.",
                        line_key=k,
                    )
                )
            else:
                lc.need = await req_line(ln.need.id, ln.need.line_key)
                if lc.need is None:
                    add(
                        issue(
                            "source_missing",
                            "The requisition line is not approved or not in this project.",
                            line_key=k,
                        )
                    )
                else:
                    sources_bind[f"requisition:{ln.need.id}"] = lc.need.version
                    if lc.need.version != ln.need.version:
                        add(
                            issue(
                                "stale_source",
                                "The requisition changed. Preview again.",
                                line_key=k,
                                expected=lc.need.version,
                                observed=ln.need.version,
                            )
                        )
                    if lc.need.item_id != ln.item_id:
                        add(
                            issue(
                                "item_mismatch",
                                "The item differs from the requisition line.",
                                line_key=k,
                            )
                        )
                    if lc.need.needed_on and ln.delivery_on > lc.need.needed_on:
                        add(
                            issue(
                                "late_vs_need",
                                "Delivery is after the date the site needs it.",
                                severity="review",
                                line_key=k,
                            )
                        )
            if data.mode == "competitive":
                if (
                    ln.award_line is None
                    or ln.award_line.kind != "award"
                    or ln.award_line.line_key is None
                ):
                    add(
                        issue(
                            "award_required",
                            "A competitive order line references its award line.",
                            line_key=k,
                        )
                    )
                else:
                    src = await award_line(ln.award_line.id, ln.award_line.line_key)
                    lc.source = src
                    if src is None:
                        add(
                            issue(
                                "source_missing",
                                "The award line is not approved or not in this project.",
                                line_key=k,
                            )
                        )
                    else:
                        sources_bind[f"award:{ln.award_line.id}"] = src.version
                        if src.version != ln.award_line.version:
                            add(
                                issue(
                                    "stale_source",
                                    "The award changed. Preview again.",
                                    line_key=k,
                                    expected=src.version,
                                    observed=ln.award_line.version,
                                )
                            )
                        if src.vendor_id is not None and src.vendor_id != data.vendor_id:
                            add(
                                issue(
                                    "vendor_mismatch",
                                    "The award line belongs to another supplier.",
                                    line_key=k,
                                )
                            )
                        if src.item_id != ln.item_id:
                            add(
                                issue(
                                    "item_mismatch",
                                    "The item differs from the award line.",
                                    line_key=k,
                                )
                            )
                        if (src.requisition_id, src.requisition_line_key) != (
                            ln.need.id,
                            ln.need.line_key,
                        ):
                            add(
                                issue(
                                    "need_mismatch",
                                    "The award line was made for another requisition line.",
                                    line_key=k,
                                )
                            )
                        if src.rate is not None and rate_ > src.rate:
                            add(
                                issue(
                                    "rate_above_award",
                                    "The rate is above the awarded rate.",
                                    line_key=k,
                                    expected=src.rate,
                                    observed=rate_,
                                )
                            )
            else:
                if ln.award_line is not None:
                    add(
                        issue(
                            "award_on_direct", "A direct order line has no award line.", line_key=k
                        )
                    )
                lc.source = lc.need
                if lc.need is not None and lc.need.rate is not None and out.policy is not None:
                    ceiling = lc.need.rate * (1 + out.policy.price_tolerance)
                    if rate_ > ceiling:
                        add(
                            issue(
                                "price_over_estimate",
                                "The rate is above the requisition estimate and tolerance.",
                                severity="review",
                                line_key=k,
                                expected=lc.need.rate,
                                observed=rate_,
                            )
                        )
            if lc.source is not None and qty_ > lc.source.remaining + lc.held:
                add(
                    issue(
                        "over_source",
                        "More than remains approved on the source line.",
                        line_key=k,
                        expected=lc.source.remaining + lc.held,
                        observed=qty_,
                    )
                )
            # amendment rules: never below what already happened
            if lc.prev is not None:
                p = lc.prev
                if qty_ + p.reopened < p.delivered:
                    add(
                        issue(
                            "below_delivered",
                            "A line cannot drop below its delivered quantity.",
                            line_key=k,
                            expected=p.delivered - p.reopened,
                            observed=qty_,
                        )
                    )
                if p.delivered > 0 and p.item_id != ln.item_id:
                    add(issue("retroactive_change", "A delivered line keeps its item.", line_key=k))
                if (p.accepted > 0 or p.billed > 0) and (
                    p.rate != rate_
                    or p.tax_rate != dec(ln.cost.tax_rate)
                    or p.discount != dec(ln.cost.discount)
                ):
                    add(
                        issue(
                            "retroactive_change",
                            "Price and tax of accepted or billed quantity cannot change.",
                            line_key=k,
                        )
                    )
                src_now = (
                    (ln.award_line.id, ln.award_line.line_key)
                    if ln.award_line
                    else (ln.need.id, ln.need.line_key)
                )
                src_was = (
                    (p.award_id, p.award_line_key)
                    if p.award_id
                    else (p.requisition_id, p.requisition_line_key)
                )
                if src_now != src_was:
                    add(
                        issue(
                            "source_changed", "An amended line keeps its source line.", line_key=k
                        )
                    )
            # tax: the item's configured code, dated on the order date
            tax_rate_ = dec(ln.cost.tax_rate, "tax rate")
            if item is not None:
                if item.tax_code_id is None:
                    if tax_rate_ > 0:
                        add(
                            issue(
                                "tax_code_missing",
                                "The item has no configured tax code.",
                                line_key=k,
                            )
                        )
                else:
                    configured = await S.tax_rate(
                        self.session, org, project, item.tax_code_id, data.ordered_on
                    )
                    if configured is None:
                        add(
                            issue(
                                "tax_unknown",
                                "The item's tax rate is not configured on the order date.",
                                line_key=k,
                            )
                        )
                    elif configured != tax_rate_:
                        add(
                            issue(
                                "tax_rate_mismatch",
                                "The tax rate differs from the configured rate.",
                                line_key=k,
                                expected=configured,
                                observed=tax_rate_,
                            )
                        )
            try:
                lc.money = line_money(
                    qty_,
                    rate_,
                    discount=max(ZERO, dec(ln.cost.discount)),
                    tax_rate=tax_rate_,
                    freight=max(ZERO, dec(ln.cost.freight)),
                    other=max(ZERO, dec(ln.cost.other)),
                )
                moneys.append(lc.money)
            except UnprocessableError as exc:
                add(issue("line_amount", exc.message, line_key=k))
        # lines of the predecessor left out of the replacement
        kept = set(keys)
        for k, p in out.pred_lines.items():
            if k not in kept and (p.delivered > 0 or p.billed > 0):
                add(
                    issue(
                        "line_removed", "A delivered or billed line cannot be removed.", line_key=k
                    )
                )

        out.totals = total(moneys)
        sched = ZERO
        for t in data.schedule:
            amount = dec(t.amount)
            if amount < 0:
                add(issue("negative_term", "A term amount cannot be negative."))
            if t.due_on < data.ordered_on:
                add(issue("term_before_order", "A term cannot fall due before the order date."))
            sched += amount
        if sched != out.totals.gross:
            add(
                issue(
                    "schedule_mismatch",
                    "The payment schedule must add up exactly to the order gross.",
                    expected=m(out.totals.gross),
                    observed=m(sched),
                )
            )

        # budget authority of the effect approval will have (deltas only for an amendment)
        if all(lc.money is not None for lc in out.lines):
            await self._order_authority(rc, out, lock=lock)

        out.bind = {
            "policy": [str(out.policy.id), out.policy.version] if out.policy else None,
            "vendor": out.vendor.version if out.vendor else None,
            "items": {str(i): f.version for i, f in sorted(items.items(), key=lambda x: str(x[0]))},
            "stores": {
                str(i): f.version for i, f in sorted(stores.items(), key=lambda x: str(x[0]))
            },
            "sources": dict(sorted(sources_bind.items())),
            "replaces": [str(out.predecessor.id), out.predecessor.version]
            if out.predecessor
            else None,
            "existing": [str(existing.id), existing.version] if existing else None,
        }
        return out

    async def _order_authority(self, rc: Rc5Caller, out: OrderCheck, *, lock: bool) -> None:
        B = budget()
        effects_: list[Any] = []
        per_line: dict[uuid.UUID, tuple[Decimal, Any]] = {}
        for lc in out.lines:
            if not (lc.money is not None):
                raise RuntimeError("Inconsistent record: lc.money is not None")
            d = lc.data.dimensions
            p = lc.prev
            delta = lc.money.gross - (p.gross if p else ZERO)
            dq = dec(lc.data.cost.quantity) - (p.quantity if p else ZERO)
            earmark = ZERO
            if dq > 0 and lc.need is not None:
                portion = await obligations.get(
                    self.session,
                    rc.project_id,
                    f"pr:{lc.data.need.id}:{lc.data.need.line_key}",
                    lock=False,
                )
                held = portion.earmarked if portion is not None else ZERO
                per_unit = (
                    lc.need.rate
                    if lc.need.rate is not None
                    else (lc.money.gross / dec(lc.data.cost.quantity))
                )
                earmark = -min(held, q2(per_unit * dq))
            elif dq < 0 and p is not None and p.converted_qty > 0:
                back = min(p.converted_qty, -dq)
                earmark = q2(p.converted_amount * back / p.converted_qty)
            e = B.Effect(
                department_id=d.department_id,
                budget_plan_id=d.budget_plan_id,
                budget_line_key=d.budget_line_key,
                month=B.month_of(d.budget_month),
                earmark_delta=earmark,
                commitment_delta=delta,
            )
            effects_.append(e)
            per_line[lc.data.key] = (delta, e)
            out.commitment += delta
        kept = {lc.data.key for lc in out.lines}
        for k, p in out.pred_lines.items():
            if k in kept:
                continue
            effects_.append(
                B.Effect(
                    department_id=p.department_id,
                    budget_plan_id=p.budget_plan_id,
                    budget_line_key=p.budget_line_key,
                    month=p.budget_month,
                    earmark_delta=p.converted_amount,
                    commitment_delta=-p.gross,
                )
            )
            out.commitment -= p.gross
        slices, problems = await B.check_authority(self.session, rc, effects_, lock=lock)
        out.slices = slices
        out.issues.extend(problems)
        by_line = {(s.department_id, s.budget_line_key): s for s in slices}
        for lc in out.lines:
            delta, e = per_line[lc.data.key]
            s = by_line.get((e.department_id, e.budget_line_key))
            out.impact.append(
                Rc5Impact(
                    line_key=lc.data.key,
                    budget_available=s.available_before if s else None,
                    proposed=m(delta),
                    resulting_available=s.available_after if s else None,
                    warnings=[i for i in out.issues if i.line_key == lc.data.key],
                )
            )

    # --- records ----------------------------------------------------------------------------------

    async def _order_record(self, rc: Rc5Caller, row: ProcurementOrder) -> Rc5OrderRecord:
        committed = consumed = cleared = ZERO
        if row.status in ("approved", *EFFECTIVE, "closed") and row.committed_at is not None:
            for p in await obligations.by_prefix(
                self.session, rc.project_id, f"po:{row.root_id}:", lock=False
            ):
                committed += p.committed
                consumed += p.consumed
                cleared += p.cleared
        actions = await self.shown_actions(rc, KIND, row)
        issues = []
        if row.late:
            issues.append(
                issue(
                    "delivery_late",
                    "A delivery arrived after its promised date.",
                    severity="review",
                )
            )
        if any(a == "request_cancel" for a in actions):
            lines = await repo.order_lines(self.session, rc.project_id, row.id)
            if any(ln.delivered > 0 or ln.billed > 0 for ln in lines):
                actions = [a for a in actions if a != "request_cancel"]
        return Rc5OrderRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=Rc5Order.model_validate(row.data),
            created_by=row.created_by,
            updated_at=row.updated_at,
            amounts=amounts(
                row.base,
                row.tax,
                row.charges,
                row.gross,
                committed=committed,
                consumed=consumed,
                cleared=cleared,
            ),
            actions=actions,
            issues=issues,
            previous_id=row.previous_id,
        )

    async def _index_order(self, rc: Rc5Caller | None, row: ProcurementOrder) -> None:
        lines = await repo.order_lines(self.session, row.project_id, row.id)
        open_lines = [ln for ln in lines if ln.delivered - ln.reopened < ln.quantity]
        open_amount = None
        if row.committed_at is not None and row.status in ("approved", *EFFECTIVE, "closed"):
            open_amount = sum(
                (
                    p.committed
                    for p in await obligations.by_prefix(
                        self.session, row.project_id, f"po:{row.root_id}:", lock=False
                    )
                ),
                ZERO,
            )
        await self.index(
            rc,
            kind=KIND,
            id=row.id,
            organization_id=row.organization_id,
            project_id=row.project_id,
            reference=row.reference,
            label=f"{row.reference}" + (" (amendment)" if row.previous_id else ""),
            status=row.status,
            version=row.version,
            event_on=row.ordered_on,
            due_on=min((ln.delivery_on for ln in open_lines), default=None),
            vendor_id=row.vendor_id,
            item_ids=[ln.item_id for ln in lines],
            store_ids=[ln.store_id for ln in lines if ln.store_id],
            source_ids=[ln.requisition_id for ln in lines]
            + [ln.award_id for ln in lines if ln.award_id]
            + ([row.previous_id] if row.previous_id else []),
            department_ids=row.department_ids or [],
            amount=row.gross,
            open_amount=open_amount,
            search=[
                row.reference,
                row.justification,
                row.amendment_reason,
                (row.data or {}).get("terms"),
            ],
            created_by=row.created_by,
            submitted_by=row.submitted_by,
            approval_id=row.approval_id,
            previous_id=row.previous_id,
        )

    # --- operations -------------------------------------------------------------------------------

    async def preview_order(self, rc: Rc5Caller, body: Rc5OrderCheck, key: str) -> Stored:
        async def work() -> Rc5Preview:
            existing = None
            if body.existing is not None:
                if body.existing.kind != KIND:
                    raise HiddenError
                existing = await self.visible(rc, ProcurementOrder, body.existing.id)
                if existing.version != body.existing.version:
                    raise StaleVersionError
            chk = await self._check_order(rc, body.data, existing=existing, lock=False)
            digest, expires = await self.new_preview(
                rc, KIND, _payload(body.data, existing.id if existing else None), chk.bind
            )
            t = chk.totals
            return Rc5Preview(
                digest=digest,
                expires_at=expires,
                amounts=amounts(
                    t.base, t.tax, t.charges, t.gross, committed=chk.commitment, open=chk.commitment
                ),
                impact=chk.impact,
                issues=chk.issues,
                authority_changes=chk.slices,
            )

        return await self.keyed(rc, key, dumped(body), work)

    async def create_order(self, rc: Rc5Caller, body: Rc5OrderCreate, key: str) -> Stored:
        async def work() -> Rc5OrderRecord:
            data = body.data
            chk = await self._check_order(rc, data, existing=None, lock=True)
            await self.use_preview(rc, KIND, _payload(data, None), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            rc.guard_departments([ln.dimensions.department_id for ln in data.lines])
            oid = uuid.uuid4()
            pred = chk.predecessor
            row = ProcurementOrder(
                id=oid,
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, KIND, "PO"),
                version=1,
                status="draft",
                created_by=rc.actor_id,
                buyer_id=rc.actor_id,
                vendor_id=data.vendor_id,
                root_id=pred.root_id if pred else oid,
                previous_id=pred.id if pred else None,
                mode=data.mode,
                ordered_on=data.ordered_on,
                justification=data.justification,
                amendment_reason=data.amendment_reason,
                data=dumped(data),
            )
            self.session.add(row)
            await self.session.flush()
            await self._write_order(rc, row, data, chk, previous_lines={})
            await claim_evidence(
                self.session,
                rc,
                data.documents,
                purposes=("order", "other"),
                kind=KIND,
                record_id=row.id,
            )
            await snapshot(self.session, rc, KIND, row, data.amendment_reason)
            self.audit(
                rc,
                KIND,
                row.id,
                row.version,
                "create",
                data.amendment_reason or data.justification,
                amount=row.gross,
            )
            await self._index_order(rc, row)
            return await self._order_record(rc, row)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def get_order(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5OrderRecord:
        return await self._order_record(rc, await self.visible(rc, ProcurementOrder, id))

    async def revise_order(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5OrderEdit, key: str
    ) -> Stored:
        async def work() -> Rc5OrderRecord:
            row = await self.visible(rc, ProcurementOrder, id, lock=True)
            self.check_version(row, body.expected_version)
            if row.status not in ("draft", "returned"):
                raise InvalidTransitionError(
                    "Only a draft or returned order can be revised; amend an issued one."
                )
            if row.created_by != rc.actor_id:
                raise ActionForbiddenError("Only the order's preparer can revise it.")
            data = body.data
            chk = await self._check_order(rc, data, existing=row, lock=True)
            await self.use_preview(rc, KIND, _payload(data, row.id), body.digest, chk.bind)
            refuse_blocking(chk.issues)
            rc.guard_departments([ln.dimensions.department_id for ln in data.lines])
            previous = {
                ln.line_key: ln
                for ln in await repo.order_lines(self.session, rc.project_id, row.id, lock=True)
            }
            before = (row.gross, row.status)
            row.vendor_id, row.mode, row.ordered_on = data.vendor_id, data.mode, data.ordered_on
            row.justification, row.amendment_reason, row.data = (
                data.justification,
                data.amendment_reason,
                dumped(data),
            )
            row.status = "draft"
            row.version += 1
            await self._write_order(rc, row, data, chk, previous_lines=previous)
            await claim_evidence(
                self.session,
                rc,
                data.documents,
                purposes=("order", "other"),
                kind=KIND,
                record_id=row.id,
            )
            await snapshot(self.session, rc, KIND, row, body.reason)
            self.audit(
                rc,
                KIND,
                row.id,
                row.version,
                "revise",
                body.reason,
                [("gross", before[0], row.gross), ("status", before[1], row.status)],
                amount=row.gross,
            )
            await self._index_order(rc, row)
            return await self._order_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _write_order(
        self,
        rc: Rc5Caller,
        row: ProcurementOrder,
        data: Rc5Order,
        chk: OrderCheck,
        *,
        previous_lines: dict[uuid.UUID, ProcurementOrderLine],
    ) -> None:
        """Replace the draft's lines and terms, then hold the source quantity for the chain (an
        amendment holds the larger of old and new until it is issued or dropped)."""
        S = sourcing()
        for old in previous_lines.values():
            await self.session.delete(old)
        for t in await repo.order_terms(self.session, rc.project_id, row.id):
            await self.session.delete(t)
        await self.session.flush()
        policy = chk.policy
        row.policy_id = policy.id if policy else None
        row.policy_version = policy.version if policy else None
        row.base, row.tax, row.charges, row.gross = (
            chk.totals.base,
            chk.totals.tax,
            chk.totals.charges,
            chk.totals.gross,
        )
        row.department_ids = sorted({ln.dimensions.department_id for ln in data.lines}, key=str)
        new_keys = set()
        for lc in chk.lines:
            ln, money, item = lc.data, lc.money, lc.item
            if not (money is not None and item is not None):
                raise RuntimeError("Inconsistent record: money is not None and item is not None")
            new_keys.add(ln.key)
            line = ProcurementOrderLine(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                order_id=row.id,
                line_key=ln.key,
                item_id=ln.item_id,
                nature=item.nature,
                unit=item.base_uom[:40],
                source_kind="award" if ln.award_line else "requisition",
                requisition_id=ln.need.id,
                requisition_line_key=ln.need.line_key,
                requisition_version=ln.need.version,
                award_id=ln.award_line.id if ln.award_line else None,
                award_line_key=ln.award_line.line_key if ln.award_line else None,
                award_version=ln.award_line.version if ln.award_line else None,
                quantity=dec(ln.cost.quantity),
                rate=dec(ln.cost.unit_rate),
                discount=dec(ln.cost.discount),
                tax_code=(ln.cost.tax_code or None) and ln.cost.tax_code[:60],
                tax_rate=dec(ln.cost.tax_rate),
                freight=dec(ln.cost.freight),
                other=dec(ln.cost.other),
                base=money.base,
                tax=money.tax,
                gross=money.gross,
                delivery_on=ln.delivery_on,
                needed_on=lc.need.needed_on if lc.need is not None else None,
                store_id=ln.store_id if item.nature == "material" else None,
                **dim_columns(ln.dimensions),
            )
            hold = max(line.quantity, lc.prev.reserved if lc.prev is not None else ZERO)
            await S.reserve_source(
                self.session,
                rc.organization_id,
                rc.project_id,
                kind=line.source_kind,
                source_id=line.award_id or line.requisition_id,
                line_key=line.award_line_key or line.requisition_line_key,
                quantity=hold,
                consumer_kind=KIND,
                consumer_id=row.root_id,
                consumer_line_key=line.line_key,
            )
            line.reserved = hold
            self.session.add(line)
        for k in previous_lines:
            if k in new_keys:
                continue
            p = chk.pred_lines.get(k)
            if p is not None:  # back to what the predecessor holds
                await self._hold(rc, row.root_id, p, p.reserved)
            else:
                await S.release_source(
                    self.session,
                    rc.organization_id,
                    rc.project_id,
                    consumer_kind=KIND,
                    consumer_id=row.root_id,
                    consumer_line_key=k,
                )
        for term in data.schedule:
            self.session.add(
                ProcurementOrderTerm(
                    organization_id=rc.organization_id,
                    project_id=rc.project_id,
                    order_id=row.id,
                    term_key=term.key,
                    kind=term.kind,
                    due_on=term.due_on,
                    amount=dec(term.amount),
                )
            )
        await self.session.flush()

    async def _hold(
        self, rc: Rc5Caller, root_id: uuid.UUID, line: ProcurementOrderLine, quantity: Decimal
    ) -> None:
        S = sourcing()
        if quantity <= 0:
            await S.release_source(
                self.session,
                rc.organization_id,
                rc.project_id,
                consumer_kind=KIND,
                consumer_id=root_id,
                consumer_line_key=line.line_key,
            )
        else:
            await S.reserve_source(
                self.session,
                rc.organization_id,
                rc.project_id,
                kind=line.source_kind,
                source_id=line.award_id or line.requisition_id,
                line_key=line.award_line_key or line.requisition_line_key,
                quantity=quantity,
                consumer_kind=KIND,
                consumer_id=root_id,
                consumer_line_key=line.line_key,
            )
        line.reserved = max(ZERO, quantity)

    async def _predecessor(
        self, row: ProcurementOrder, *, lock: bool
    ) -> tuple[ProcurementOrder | None, dict[uuid.UUID, ProcurementOrderLine]]:
        if row.previous_id is None:
            return None, {}
        pred = await repo.load(
            self.session,
            ProcurementOrder,
            row.organization_id,
            row.project_id,
            row.previous_id,
            lock=lock,
        )
        if pred is None:
            return None, {}
        return pred, {
            ln.line_key: ln
            for ln in await repo.order_lines(self.session, row.project_id, pred.id, lock=lock)
        }

    # --- actions ----------------------------------------------------------------------------------

    async def act_order(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5OrderAction, key: str
    ) -> Stored:
        async def work() -> Rc5OrderRecord:
            row = await self.visible(rc, ProcurementOrder, id, lock=True)
            rc.require_action(OP, body.action)
            self.check_version(row, body.expected_version)
            before, action = row.status, body.action
            if action == "submit":
                if row.status not in ("draft", "returned"):
                    raise InvalidTransitionError
                chk = await self._check_order(
                    rc, Rc5Order.model_validate(row.data), existing=row, lock=True
                )
                refuse_blocking(chk.issues)
                await self.submit(
                    rc,
                    row,
                    KIND,
                    reference=row.reference,
                    reason=body.reason,
                    amount=row.gross,
                    department_id=single_department(row.department_ids),
                )
                await snapshot(self.session, rc, KIND, row, body.reason)
            elif action in ("approve", "return"):
                with deciding(rc):
                    await self.decide(rc, row, KIND, action, body.approval_id, body.reason)
            elif action == "reject":
                with deciding(rc):
                    if row.status == "submitted":
                        await self.decide(rc, row, KIND, "reject", body.approval_id, body.reason)
                    else:
                        await self.deny_followup(rc, row, KIND, body.approval_id, body.reason)
            elif action == "cancel":
                if row.status in ("draft", "returned", "submitted"):
                    await self.cancel_draft(rc, row, KIND, body.reason)
                    await self._order_release(rc, row)
                else:
                    with deciding(rc):
                        await self.decide_followup(
                            rc, row, KIND, "cancel", body.approval_id, body.reason
                        )
            elif action == "request_cancel":
                if row.status not in ("approved", "issued", "partial"):
                    raise InvalidTransitionError
                await self._cancel_blockers(rc, row)
                await self.request_followup(
                    rc,
                    row,
                    KIND,
                    "cancel",
                    reference=row.reference,
                    reason=body.reason,
                    amount=row.gross,
                    department_id=single_department(row.department_ids),
                )
            elif action == "issue":
                await self._issue_order(rc, row, body.reason)
            elif action == "close":
                await self._close_order(rc, row, body.reason)
            else:
                raise InvalidTransitionError
            if action != "cancel" and (
                row.status != before or action in ("submit", "request_cancel")
            ):
                self.audit(
                    rc,
                    KIND,
                    row.id,
                    row.version,
                    action,
                    body.reason,
                    [("status", before, row.status)],
                    amount=row.gross,
                )
            await self._index_order(rc, row)
            return await self._order_record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _cancel_blockers(self, rc: Rc5Caller, row: ProcurementOrder) -> None:
        lines = await repo.order_lines(self.session, rc.project_id, row.id, lock=True)
        if any(ln.delivered > 0 or ln.billed > 0 for ln in lines):
            raise InvalidTransitionError(
                "Goods or services were received or billed; close the residual instead."
            )
        if await repo.chain_receipts_live(
            self.session, rc.project_id, row.root_id, order_id=row.id
        ):
            raise InvalidTransitionError(
                "A receipt against this order is open; cancel or reverse it first."
            )

    async def _order_release(self, rc: Rc5Caller, row: ProcurementOrder) -> None:
        """A draft, rejected or cancelled-before-commitment order gives back its source holds: an
        amendment returns the chain to what its predecessor holds."""
        S = sourcing()
        lines = await repo.order_lines(self.session, row.project_id, row.id, lock=True)
        pred, pred_lines = await self._predecessor(row, lock=True)
        if pred is not None and pred.status in EFFECTIVE:
            for ln in lines:
                p = pred_lines.get(ln.line_key)
                if p is not None:
                    await self._hold(rc, row.root_id, p, p.reserved)
                else:
                    await self._hold(rc, row.root_id, ln, ZERO)
            return
        await S.release_source(
            self.session,
            row.organization_id,
            row.project_id,
            consumer_kind=KIND,
            consumer_id=row.root_id,
        )
        for ln in lines:
            ln.reserved = ZERO

    async def order_outcome(
        self, rc: Rc5Caller, row: ProcurementOrder, outcome: str, comment: str | None
    ) -> None:
        """Final decisions of the approval engine (the applier already moved an approve purpose)."""
        if outcome == "approve:approved":
            await self._order_approved(rc, row)
        elif outcome == "approve:rejected":
            await self._order_release(rc, row)
        elif outcome == "cancel:approved":
            await self._order_cancelled(rc, row, comment)
        await self._index_order(rc, row)

    async def _order_approved(self, rc: Rc5Caller, row: ProcurementOrder) -> None:
        """The commitment, exactly once: convert (or restore) the PR earmark for quantity deltas,
        check authority for the commitment deltas under the line lock, replace the portions."""
        if row.committed_at is not None:
            return
        S, B = sourcing(), budget()
        org, project = row.organization_id, row.project_id
        await rc4.assert_open(self.session, project, [row.ordered_on])
        vendor = await S.vendor_facts(self.session, org, project, row.vendor_id, lock=True)
        if vendor is None or not vendor.active:
            raise InvalidTransitionError("The supplier is no longer active.")
        lines = await repo.order_lines(self.session, project, row.id, lock=True)
        pred, pred_lines = await self._predecessor(row, lock=True)
        if pred is not None and pred.status not in EFFECTIVE:
            raise InvalidTransitionError("The order being replaced is no longer in force.")
        kept = {ln.line_key for ln in lines}
        removed = [p for k, p in pred_lines.items() if k not in kept]
        for ln in lines:
            p = pred_lines.get(ln.line_key)
            ln.converted_qty = p.converted_qty if p else ZERO
            ln.converted_amount = p.converted_amount if p else ZERO
            dq = ln.quantity - (p.quantity if p else ZERO)
            if dq > 0:
                got = await S.convert_earmark(
                    self.session,
                    org,
                    project,
                    requisition_id=ln.requisition_id,
                    line_key=ln.requisition_line_key,
                    quantity=dq,
                    order_id=row.id,
                    actor_id=rc.actor_id,
                )
                ln.converted_qty += dq
                ln.converted_amount += max(ZERO, dec(got))
            elif dq < 0 and ln.converted_qty > 0:
                back = min(ln.converted_qty, -dq)
                await S.restore_earmark(
                    self.session,
                    org,
                    project,
                    requisition_id=ln.requisition_id,
                    line_key=ln.requisition_line_key,
                    quantity=back,
                    order_id=row.id,
                    actor_id=rc.actor_id,
                )
                ln.converted_amount -= q2(ln.converted_amount * back / ln.converted_qty)
                ln.converted_qty -= back
        for p in removed:
            if p.converted_qty > 0:
                await S.restore_earmark(
                    self.session,
                    org,
                    project,
                    requisition_id=p.requisition_id,
                    line_key=p.requisition_line_key,
                    quantity=p.converted_qty,
                    order_id=row.id,
                    actor_id=rc.actor_id,
                )
        await self.session.flush()
        effs = [
            B.Effect(
                department_id=ln.department_id,
                budget_plan_id=ln.budget_plan_id,
                budget_line_key=ln.budget_line_key,
                month=ln.budget_month,
                commitment_delta=ln.gross
                - (pred_lines[ln.line_key].gross if ln.line_key in pred_lines else ZERO),
            )
            for ln in lines
        ] + [
            B.Effect(
                department_id=p.department_id,
                budget_plan_id=p.budget_plan_id,
                budget_line_key=p.budget_line_key,
                month=p.budget_month,
                commitment_delta=-p.gross,
            )
            for p in removed
        ]
        _, problems = await B.check_authority(self.session, rc, effs, lock=True)
        refuse_blocking(problems)
        for ln in lines:
            current = await obligations.get(
                self.session, project, effects.po_key(row.root_id, ln.line_key)
            )
            consumed = current.consumed if current is not None else ZERO
            await effects.put_commitment(
                self.session,
                row,
                ln,
                committed=ln.gross - consumed,
                event="order_amended" if pred else "order_approved",
                actor_id=rc.actor_id,
            )
        for p in removed:
            await effects.put_commitment(
                self.session,
                row,
                p,
                committed=ZERO,
                event="order_line_removed",
                actor_id=rc.actor_id,
                closed=True,
            )
        row.committed_at = now()
        await self.session.flush()
        await self.emit(
            rc,
            organization_id=org,
            project_id=project,
            event="order.approved",
            kind=KIND,
            id=row.id,
            version=row.version,
            payload={
                "id": str(row.id),
                "reference": row.reference,
                "gross": m(row.gross),
                "previous_id": str(row.previous_id) if row.previous_id else None,
            },
        )
        await rc4.mark_forecasts_stale(self.session, org, project)

    async def _issue_order(self, rc: Rc5Caller, row: ProcurementOrder, reason: str) -> None:
        """Publish the approved order; an amendment atomically supersedes its predecessor and takes
        over its delivered, accepted, returned and billed position. No second commitment."""
        if row.status != "approved" or row.committed_at is None:
            raise InvalidTransitionError("Only an approved order can be issued.")
        S = sourcing()
        on = await today(self.session, rc)
        await rc4.assert_open(self.session, rc.project_id, [on])
        vendor = await S.vendor_facts(
            self.session, rc.organization_id, rc.project_id, row.vendor_id, lock=True
        )
        if vendor is None or not vendor.active:
            raise InvalidTransitionError("The supplier is not active; the order cannot be issued.")
        lines = await repo.order_lines(self.session, rc.project_id, row.id, lock=True)
        pred, pred_lines = await self._predecessor(row, lock=True)
        if pred is not None:
            if pred.status not in EFFECTIVE:
                raise InvalidTransitionError("The order being replaced is no longer in force.")
            if await repo.open_receipts_quantity(self.session, rc.project_id, row.root_id, None):
                raise InvalidTransitionError(
                    "Post or cancel the open receipts of the current version first."
                )
            kept = {ln.line_key for ln in lines}
            for k, p in pred_lines.items():
                if k not in kept and (p.delivered > 0 or p.billed > 0):
                    raise InvalidTransitionError("A delivered or billed line cannot be removed.")
            for ln in lines:
                prior = pred_lines.get(ln.line_key)
                if prior is None:
                    continue
                if ln.quantity + prior.reopened < prior.delivered:
                    raise OverAllocationError("A line would drop below its delivered quantity.")
                for f in (
                    "delivered",
                    "damaged",
                    "accepted",
                    "rejected",
                    "returned_accepted",
                    "returned_rejected",
                    "reopened",
                    "billed",
                ):
                    setattr(ln, f, getattr(prior, f))
                ln.late_days = prior.late_days
            for ln in lines:
                await self._hold(rc, row.root_id, ln, ln.quantity)
            for k, p in pred_lines.items():
                if k not in kept:
                    await self._hold(rc, row.root_id, p, ZERO)
            pred.status = "superseded"
            pred.version += 1
            row.late = pred.late
            self.audit(
                rc,
                KIND,
                pred.id,
                pred.version,
                "superseded",
                reason,
                [("status", "issued", "superseded")],
            )
            await self._index_order(rc, pred)
        row.status = "issued"
        row.issued_on = on
        row.version += 1
        effects.refresh_order_status(row, lines)
        await self.session.flush()
        for ln in lines:  # the unit value may have changed: unbilled within the commitment
            await effects.put_commitment(
                self.session, row, ln, committed=None, event="order_issued", actor_id=rc.actor_id
            )
        payload = {
            "id": str(row.id),
            "reference": row.reference,
            "gross": m(row.gross),
            "issued_on": on.isoformat(),
        }
        await self.emit(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            event="order.issued",
            kind=KIND,
            id=row.id,
            version=row.version,
            payload=payload,
        )
        if pred is not None:
            await self.emit(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                event="order.amended",
                kind=KIND,
                id=row.id,
                version=row.version,
                payload={**payload, "previous_id": str(pred.id)},
            )
        await rc4.mark_forecasts_stale(self.session, row.organization_id, row.project_id)

    async def _order_cancelled(
        self, rc: Rc5Caller, row: ProcurementOrder, comment: str | None
    ) -> None:
        """An approved cancellation: nothing was received or billed (rechecked). The commitment and
        source holds go back; an unissued amendment returns the chain to its predecessor."""
        S = sourcing()
        org, project = row.organization_id, row.project_id
        await self._cancel_blockers(rc, row)
        lines = await repo.order_lines(self.session, project, row.id, lock=True)
        pred, pred_lines = await self._predecessor(row, lock=True)
        reverting = pred is not None and pred.status in EFFECTIVE
        if row.committed_at is not None:
            if reverting:
                if not (pred is not None):
                    raise RuntimeError("Inconsistent record: pred is not None")
                for ln in lines:
                    p = pred_lines.get(ln.line_key)
                    extra = ln.converted_qty - (p.converted_qty if p else ZERO)
                    if extra > 0:
                        await S.restore_earmark(
                            self.session,
                            org,
                            project,
                            requisition_id=ln.requisition_id,
                            line_key=ln.requisition_line_key,
                            quantity=extra,
                            order_id=row.id,
                            actor_id=rc.actor_id,
                        )
                    elif extra < 0:
                        await S.convert_earmark(
                            self.session,
                            org,
                            project,
                            requisition_id=ln.requisition_id,
                            line_key=ln.requisition_line_key,
                            quantity=-extra,
                            order_id=pred.id,
                            actor_id=rc.actor_id,
                        )
                kept = {ln.line_key for ln in lines}
                for k, p in pred_lines.items():
                    if k not in kept and p.converted_qty > 0:
                        await S.convert_earmark(
                            self.session,
                            org,
                            project,
                            requisition_id=p.requisition_id,
                            line_key=p.requisition_line_key,
                            quantity=p.converted_qty,
                            order_id=pred.id,
                            actor_id=rc.actor_id,
                        )
                for k, p in pred_lines.items():
                    current = await obligations.get(
                        self.session, project, effects.po_key(row.root_id, k)
                    )
                    consumed = current.consumed if current is not None else ZERO
                    await effects.put_commitment(
                        self.session,
                        pred,
                        p,
                        committed=p.gross - consumed,
                        event="amendment_cancelled",
                        actor_id=rc.actor_id,
                    )
                for ln in lines:
                    if ln.line_key not in pred_lines:
                        await effects.put_commitment(
                            self.session,
                            row,
                            ln,
                            committed=ZERO,
                            event="amendment_cancelled",
                            actor_id=rc.actor_id,
                            closed=True,
                        )
            else:
                for ln in lines:
                    if ln.converted_qty > 0:
                        await S.restore_earmark(
                            self.session,
                            org,
                            project,
                            requisition_id=ln.requisition_id,
                            line_key=ln.requisition_line_key,
                            quantity=ln.converted_qty,
                            order_id=row.id,
                            actor_id=rc.actor_id,
                        )
                    await effects.put_commitment(
                        self.session,
                        row,
                        ln,
                        committed=ZERO,
                        event="order_cancelled",
                        actor_id=rc.actor_id,
                        closed=True,
                    )
        await self._order_release(rc, row)
        before = row.status
        row.status = "cancelled"
        row.version += 1
        await self.session.flush()
        self.audit(
            rc,
            KIND,
            row.id,
            row.version,
            "cancel",
            comment,
            [("status", before, "cancelled")],
            amount=row.gross,
        )
        await self.emit(
            rc,
            organization_id=org,
            project_id=project,
            event="order.cancelled",
            kind=KIND,
            id=row.id,
            version=row.version,
            payload={"id": str(row.id), "reference": row.reference, "gross": m(row.gross)},
        )
        await rc4.mark_forecasts_stale(self.session, org, project)

    async def _close_order(self, rc: Rc5Caller, row: ProcurementOrder, reason: str) -> None:
        """Documented residual disposition: the undelivered remainder's commitment and source hold are
        released; what was received and not yet billed stays committed."""
        if row.status not in EFFECTIVE:
            raise InvalidTransitionError("Only an issued order can be closed.")
        if await repo.live_replacement(self.session, rc.project_id, row.id) is not None:
            raise InvalidTransitionError("An amendment of this order is in progress.")
        if await repo.open_receipts_quantity(self.session, rc.project_id, row.root_id, None):
            raise InvalidTransitionError("Post or cancel the open receipts first.")
        on = await today(self.session, rc)
        await rc4.assert_open(self.session, rc.project_id, [on])
        lines = await repo.order_lines(self.session, rc.project_id, row.id, lock=True)
        if any(ln.delivered - ln.damaged - ln.accepted - ln.rejected > 0 for ln in lines):
            raise InvalidTransitionError("Inspect the quarantined quantity before closing.")
        for ln in lines:
            kept = max(ZERO, ln.delivered - ln.damaged - ln.rejected - ln.returned_accepted)
            current = await obligations.get(
                self.session, rc.project_id, effects.po_key(row.root_id, ln.line_key)
            )
            residual = q2(effects.unit_value(ln) * max(ZERO, kept - ln.billed))
            committed = min(current.committed, residual) if current is not None else ZERO
            await effects.put_commitment(
                self.session,
                row,
                ln,
                committed=committed,
                event="order_closed",
                actor_id=rc.actor_id,
                closed=committed == 0,
            )
            await self._hold(rc, row.root_id, ln, max(ZERO, ln.delivered - ln.reopened))
        row.status = "closed"
        row.closed_on = on
        row.close_reason = reason[:1000]
        row.version += 1
        await self.session.flush()
        await rc4.mark_forecasts_stale(self.session, row.organization_id, row.project_id)

    # --- delivery tracking (used by receipts) ------------------------------------------------------

    async def note_late(
        self, rc: Rc5Caller, order: ProcurementOrder, line: ProcurementOrderLine, received_on: date
    ) -> None:
        days = (received_on - line.delivery_on).days
        if days <= 0:
            return
        first = not order.late
        line.late_days = max(line.late_days, days)
        order.late = True
        await raise_rc5(
            self.session,
            organization_id=order.organization_id,
            project_id=order.project_id,
            kind=KIND,
            record_id=order.id,
            code="delivery_late",
            message=f"{order.reference}: delivered {days} day(s) late.",
            blocking=False,
            owner_id=order.buyer_id or order.created_by,
            dedupe=str(line.line_key),
        )
        await self.emit(
            rc,
            organization_id=order.organization_id,
            project_id=order.project_id,
            event="delivery.late",
            kind=KIND,
            id=order.id,
            version=order.version,
            payload={
                "id": str(order.id),
                "line_key": str(line.line_key),
                "days_late": days,
                "first": first,
                "buyer_id": str(order.buyer_id or order.created_by),
            },
        )
