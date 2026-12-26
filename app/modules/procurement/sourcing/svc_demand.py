"""P05/P06 purchase requisitions.

A requester states each need by item, quantity, required date, site store and budget dimensions
(department, cost code, cost centre, budget plan, line and month, optional WBS and BOQ line). The
preview prices it at the estimated rate and shows the earmark each line would take against open
RC4 authority (RC4 headroom less open RC5 obligations). A draft has no financial effect. Final
approval earmarks each line once (``pr:{id}:{line_key}``), rechecked under lock; a return or
rejection takes nothing; closing or cancelling releases only the unconverted rest. Approved
quantities are then drawn on, without double reservation, by RFQ invitations and direct orders.
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.planhub.interface import project_today
from app.modules.procurement.common.base import Rc5Base, dumped
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.errors import (
    BlockingIssuesError,
    HiddenError,
    InvalidTransitionError,
)
from app.modules.procurement.common.money import ZERO, dec, line_money, m, price, qty
from app.modules.procurement.contract import (
    Rc5Dim,
    Rc5Need,
    Rc5Preview,
    Rc5Requisition,
    Rc5RequisitionAction,
    Rc5RequisitionCheck,
    Rc5RequisitionCreate,
    Rc5RequisitionEdit,
    Rc5RequisitionRecord,
    Rc5Variance,
)
from app.modules.procurement.sourcing import ledger
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing import support as sup
from app.modules.procurement.sourcing.models import (
    ProcurementItem,
    ProcurementRequisition,
    ProcurementRequisitionLine,
    ProcurementStore,
)
from app.modules.procurement.sourcing.svc_base import SourcingBase

DOC_PURPOSES = ("other",)
EDITABLE = ("draft", "returned")


def _lines_data(lines: list[ProcurementRequisitionLine]) -> list[Rc5Need]:
    return [
        Rc5Need(
            key=x.line_key,
            item_id=x.item_id,
            quantity=qty(x.quantity),
            estimated_rate=price(x.estimated_rate),
            needed_on=x.needed_on,
            store_id=x.store_id,
            specification=x.specification,
            dimensions=Rc5Dim(
                department_id=x.department_id,
                cost_code_id=x.cost_code_id,
                cost_center_id=x.cost_center_id,
                budget_plan_id=x.budget_plan_id,
                budget_line_key=x.budget_line_key,
                budget_month=sup.month_text(x.budget_month),
                wbs_id=x.wbs_id,
                boq_line_id=x.boq_line_id,
            ),
        )
        for x in lines
    ]


def _data(row: ProcurementRequisition, lines: list[ProcurementRequisitionLine]) -> Rc5Requisition:
    return Rc5Requisition(
        requested_on=row.requested_on,
        priority=row.priority,
        justification=row.justification,
        lines=_lines_data(lines),
        documents=list(row.documents or []),
    )


def _clean(d: Rc5Requisition) -> Rc5Requisition:
    return d.model_copy(update={"documents": list(dict.fromkeys(d.documents))})


def line_amount(n: Rc5Need) -> Decimal:
    return line_money(dec(n.quantity, "quantity"), dec(n.estimated_rate, "rate")).base


def needs_of(d: Rc5Requisition) -> list[sup.Need]:
    return [
        sup.Need(
            line_key=n.key,
            department_id=n.dimensions.department_id,
            budget_plan_id=n.dimensions.budget_plan_id,
            budget_line_key=n.dimensions.budget_line_key,
            month=sup.month_start(n.dimensions.budget_month),
            amount=line_amount(n),
        )
        for n in d.lines
    ]


def needs_of_rows(lines: list[ProcurementRequisitionLine]) -> list[sup.Need]:
    return [
        sup.Need(
            line_key=x.line_key,
            department_id=x.department_id,
            budget_plan_id=x.budget_plan_id,
            budget_line_key=x.budget_line_key,
            month=x.budget_month,
            amount=Decimal(x.amount) - Decimal(x.converted),
        )
        for x in lines
    ]


class DemandService(SourcingBase):
    async def _requisition(
        self, rc: Rc5Caller, id: uuid.UUID, *, lock: bool = False
    ) -> ProcurementRequisition:
        row = await repo.one(
            self.session, ProcurementRequisition, rc.organization_id, rc.project_id, id, lock=lock
        )
        if row is None or not rc.sees_all(row.department_ids or []):
            raise HiddenError  # a requisition with any hidden department is withheld whole
        return row

    async def _checks(
        self, rc: Rc5Caller, d: Rc5Requisition, row: ProcurementRequisition | None
    ) -> tuple[list[Rc5Variance], dict[str, Any], sup.Authority]:
        issues: list[Rc5Variance] = []
        rc.guard_departments([n.dimensions.department_id for n in d.lines])
        if row is not None and row.status not in EDITABLE:
            issues.append(
                sup.issue("not_editable", f"A {row.status} requisition cannot be revised.")
            )
        keys = [n.key for n in d.lines]
        if len(set(keys)) != len(keys):
            raise UnprocessableError("Each line needs its own key.")
        if len(d.lines) > repo.MAX_LINES:
            raise UnprocessableError(f"A requisition holds at most {repo.MAX_LINES} lines.")
        today = await self.today(rc)
        if d.requested_on > today:
            issues.append(
                sup.issue(
                    "future_request",
                    "A requisition cannot be dated in the future.",
                    observed=d.requested_on,
                )
            )
        items = await repo.many(
            self.session,
            ProcurementItem,
            rc.organization_id,
            rc.project_id,
            [n.item_id for n in d.lines],
        )
        stores = await repo.many(
            self.session,
            ProcurementStore,
            rc.organization_id,
            rc.project_id,
            [n.store_id for n in d.lines if n.store_id],
        )
        for n in d.lines:
            item = items.get(n.item_id)
            if dec(n.quantity) <= 0:
                issues.append(
                    sup.issue("quantity", "The quantity must be above zero.", line_key=n.key)
                )
            if item is None or item.status != "active":
                issues.append(
                    sup.issue(
                        "item_inactive",
                        "Choose an active item of this project.",
                        line_key=n.key,
                        observed=n.item_id,
                    )
                )
            elif item.nature == "material" and n.store_id is None:
                issues.append(
                    sup.issue(
                        "store_required",
                        "Name the store that receives this material.",
                        line_key=n.key,
                    )
                )
            if n.store_id is not None:
                store = stores.get(n.store_id)
                if store is None or store.status != "active":
                    issues.append(
                        sup.issue(
                            "store_inactive",
                            "Choose an active store of this project.",
                            line_key=n.key,
                            observed=n.store_id,
                        )
                    )
            if n.needed_on < d.requested_on:
                issues.append(
                    sup.issue(
                        "needed_on", "The need cannot fall before the request date.", line_key=n.key
                    )
                )
            elif n.needed_on < today:
                issues.append(
                    sup.issue(
                        "needed_past", "The required date has passed.", block=False, line_key=n.key
                    )
                )
            sup.month_start(n.dimensions.budget_month)
        policy = await repo.effective_policy(self.session, rc.organization_id, rc.project_id, today)
        if policy is None or policy.status != "active":
            issues.append(
                sup.issue(
                    "policy_missing",
                    "No active purchasing policy: the requisition cannot be submitted.",
                )
            )
        issues += await self.evidence_issues(
            rc,
            list(d.documents),
            DOC_PURPOSES,
            kind="requisition",
            record_id=None if row is None else row.id,
        )
        auth = await sup.preview_authority(self.session, rc, needs_of(d))
        issues += auth.issues
        bind = {
            "items": {str(k): v.version for k, v in sorted(items.items())},
            "stores": {str(k): v.version for k, v in sorted(stores.items())},
            "policy": None if policy is None else [str(policy.id), policy.version],
            "row": None if row is None else [str(row.id), row.version],
        }
        return issues, bind, auth

    def _amounts(self, row: ProcurementRequisition, lines: list[ProcurementRequisitionLine]) -> Any:
        open_earmark = ZERO
        if row.status in repo.OPEN_PR:
            open_earmark = sum((Decimal(x.amount) - Decimal(x.converted) for x in lines), ZERO)
        converted = sum((Decimal(x.converted) for x in lines), ZERO)
        return sup.amounts(
            Decimal(row.estimated_total), committed=converted, open_amount=open_earmark
        )

    async def _record(
        self, rc: Rc5Caller, row: ProcurementRequisition, issues: list[Rc5Variance] | None = None
    ) -> Rc5RequisitionRecord:
        await self.session.flush()
        lines = await repo.requisition_lines(self.session, row.id)
        return Rc5RequisitionRecord(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            reference=row.reference,
            data=_data(row, lines),
            created_by=self.author(row),
            updated_at=self.stamp(row),
            amounts=self._amounts(row, lines),
            actions=self.actions(rc, "requisition", row),
            issues=issues or [],
            previous_id=row.previous_id,
        )

    async def _write_lines(
        self, rc: Rc5Caller, row: ProcurementRequisition, d: Rc5Requisition
    ) -> list[ProcurementRequisitionLine]:
        items = await repo.many(
            self.session,
            ProcurementItem,
            rc.organization_id,
            rc.project_id,
            [n.item_id for n in d.lines],
        )
        await repo.drop_lines(
            self.session,
            ProcurementRequisitionLine,
            ProcurementRequisitionLine.requisition_id,
            row.id,
        )
        out = []
        for pos, n in enumerate(d.lines):
            dim = n.dimensions
            line = ProcurementRequisitionLine(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                requisition_id=row.id,
                line_key=n.key,
                position=pos,
                item_id=n.item_id,
                item_version=items[n.item_id].version,
                quantity=dec(n.quantity),
                estimated_rate=dec(n.estimated_rate),
                amount=line_amount(n),
                needed_on=n.needed_on,
                store_id=n.store_id,
                specification=n.specification,
                department_id=dim.department_id,
                cost_code_id=dim.cost_code_id,
                cost_center_id=dim.cost_center_id,
                budget_plan_id=dim.budget_plan_id,
                budget_line_key=dim.budget_line_key,
                budget_month=sup.month_start(dim.budget_month),
                wbs_id=dim.wbs_id,
                boq_line_id=dim.boq_line_id,
                reserved=ZERO,
                converted=ZERO,
            )
            self.session.add(line)
            out.append(line)
        row.estimated_total = sum((x.amount for x in out), ZERO)
        row.department_ids = sorted({x.department_id for x in out})
        await self.session.flush()
        return out

    @staticmethod
    def _apply(row: ProcurementRequisition, d: Rc5Requisition) -> None:
        row.requested_on, row.priority = d.requested_on, d.priority
        row.justification, row.documents = d.justification, list(d.documents)

    def _preview(
        self,
        digest: str,
        expires: Any,
        d: Rc5Requisition,
        issues: list[Rc5Variance],
        auth: sup.Authority,
    ) -> Rc5Preview:
        total = sum((line_amount(n) for n in d.lines), ZERO)
        return Rc5Preview(
            digest=digest,
            expires_at=expires,
            amounts=sup.amounts(total),
            impact=auth.impact,
            issues=issues,
            authority_changes=auth.slices,
        )

    async def preview_requisition(self, rc: Rc5Caller, body: Rc5RequisitionCheck, key: str) -> Any:
        async def work() -> Rc5Preview:
            d = _clean(body.data)
            existing = self.existing_of(body.existing, "requisition")
            row = None
            if existing is not None:
                row = await self._requisition(rc, existing[0])
                self.check_version(row, existing[1])
            issues, bind, auth = await self._checks(rc, d, row)
            digest, expires = await self.new_preview(
                rc, "requisition", self.payload(d, existing), bind
            )
            return self._preview(digest, expires, d, issues, auth)

        return await self.keyed(rc, key, dumped(body), work)

    async def create_requisition(self, rc: Rc5Caller, body: Rc5RequisitionCreate, key: str) -> Any:
        async def work() -> Rc5RequisitionRecord:
            d = _clean(body.data)
            issues, bind, _ = await self._checks(rc, d, None)
            await self.use_preview(rc, "requisition", self.payload(d, None), body.digest, bind)
            sup.refuse_blocking(issues)
            row = ProcurementRequisition(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                reference=await self.next_reference(rc, "requisition", "PR"),
                status="draft",
                version=1,
                created_by=rc.actor_id,
            )
            self._apply(row, d)
            self.session.add(row)
            await self.session.flush()
            lines = await self._write_lines(rc, row, d)
            await self.claim(rc, list(d.documents), DOC_PURPOSES, "requisition", row.id)
            await self._after(rc, row, lines, "create", None)
            return await self._record(rc, row, issues)

        return await self.keyed(rc, key, dumped(body), work, status=201)

    async def _after(
        self,
        rc: Rc5Caller,
        row: ProcurementRequisition,
        lines: list[ProcurementRequisitionLine],
        event: str,
        reason: str | None,
    ) -> None:
        self.snapshot(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="requisition",
            record_id=row.id,
            version=row.version,
            event=event,
            data=_data(row, lines),
            reason=reason,
        )
        await ledger.index_requisition(self.session, row, lines)
        self.audit(
            rc,
            "requisition",
            row.id,
            row.version,
            event,
            reason,
            [("status", None, row.status)],
            amount=Decimal(row.estimated_total),
        )

    async def get_requisition(self, rc: Rc5Caller, id: uuid.UUID) -> Rc5RequisitionRecord:
        return await self._record(rc, await self._requisition(rc, id))

    async def revise_requisition(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5RequisitionEdit, key: str
    ) -> Any:
        async def work() -> Rc5RequisitionRecord:
            d = _clean(body.data)
            row = await self._requisition(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            issues, bind, _ = await self._checks(rc, d, row)
            await self.use_preview(
                rc,
                "requisition",
                self.payload(d, (row.id, body.expected_version)),
                body.digest,
                bind,
            )
            sup.refuse_blocking(issues)
            before = Decimal(row.estimated_total)
            self._apply(row, d)
            lines = await self._write_lines(rc, row, d)  # drafts hold no reservation or earmark
            row.status, row.version = "draft", row.version + 1
            await self.session.flush()
            await self.claim(rc, list(d.documents), DOC_PURPOSES, "requisition", row.id)
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="requisition",
                record_id=row.id,
                version=row.version,
                event="revise",
                data=_data(row, lines),
                reason=body.reason,
            )
            await ledger.index_requisition(self.session, row, lines)
            self.audit(
                rc,
                "requisition",
                row.id,
                row.version,
                "revise",
                body.reason,
                [("estimated_total", before, row.estimated_total)],
                amount=Decimal(row.estimated_total),
            )
            return await self._record(rc, row, issues)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def act_requisition(
        self, rc: Rc5Caller, id: uuid.UUID, body: Rc5RequisitionAction, key: str
    ) -> Any:
        rc.require_action("rc5ActRequisition", body.action)

        async def work() -> Rc5RequisitionRecord:
            row = await self._requisition(rc, id, lock=True)
            self.check_version(row, body.expected_version)
            self.allowed("requisition", row, body.action)
            lines = await repo.requisition_lines(self.session, row.id, lock=True)
            a = body.action
            if a == "close" or (a == "cancel" and row.status in repo.OPEN_PR):
                await self._wind_up(rc, row, lines, a, body.reason)
            else:

                async def recheck() -> None:
                    issues, _, _ = await self._checks(rc, _data(row, lines), row)
                    sup.refuse_blocking(issues)

                depts = {x.department_id for x in lines}
                await self.lifecycle(
                    rc,
                    row,
                    "requisition",
                    a,
                    body.reason,
                    body.approval_id,
                    amount=Decimal(row.estimated_total),
                    department_id=next(iter(depts)) if len(depts) == 1 else None,
                    before_submit=recheck,
                )
            await self.session.flush()
            lines = await repo.requisition_lines(self.session, row.id)
            self.snapshot(
                rc,
                organization_id=row.organization_id,
                project_id=row.project_id,
                kind="requisition",
                record_id=row.id,
                version=row.version,
                event=a,
                data=_data(row, lines),
                reason=body.reason,
            )
            await ledger.index_requisition(self.session, row, lines)
            return await self._record(rc, row)

        return await self.keyed(rc, key, {**dumped(body), "id": str(id)}, work, resource=id)

    async def _wind_up(
        self,
        rc: Rc5Caller,
        row: ProcurementRequisition,
        lines: list[ProcurementRequisitionLine],
        action: str,
        reason: str,
    ) -> None:
        """Close (documented residual disposition) or cancel an approved requisition: refused while
        an open tender still holds it; cancellation also needs nothing drawn on at all."""
        if await repo.open_tenders_holding(self.session, rc.project_id, row.id):
            raise InvalidTransitionError(
                "An RFQ still open holds this requisition; close or cancel it first."
            )
        if action == "cancel" and any(
            Decimal(x.reserved) > 0 or Decimal(x.converted) > 0 for x in lines
        ):
            raise InvalidTransitionError(
                "Part of this requisition is already sourced; close it with a reason instead."
            )
        before = row.status
        row.status = "closed" if action == "close" else "cancelled"
        row.version += 1
        row.closed_reason = reason
        await self.session.flush()
        await ledger.release_earmark(
            self.session, row, lines, rc.actor_id, f"requisition.{row.status}"
        )
        residual = sum((Decimal(x.amount) - Decimal(x.converted) for x in lines), ZERO)
        self.audit(
            rc,
            "requisition",
            row.id,
            row.version,
            action,
            reason,
            [("status", before, row.status), ("earmark_released", None, m(residual))],
            amount=residual,
        )


async def requisition_outcome(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    row: Any,
    outcome: str,
    comment: str | None,
) -> None:
    """Final decision effects. Approval earmarks every line once, after rechecking open authority
    under lock (no overdraft without an approved RC4 budget change); a return or rejection takes
    nothing (a draft never earmarked)."""
    doc: ProcurementRequisition = row
    base = Rc5Base(session)
    lines = await repo.requisition_lines(session, doc.id, lock=True)
    if outcome == "approve:approved":
        auth_check = await sup.authority(
            session,
            doc.organization_id,
            doc.project_id,
            needs_of_rows(lines),
            exclude_prefix=f"pr:{doc.id}:",
        )
        hard = sup.blocking(auth_check.issues)
        if hard:
            raise BlockingIssuesError(
                hard[0].message, details=[h.model_dump(mode="json") for h in hard]
            )
        await ledger.earmark(session, doc, lines, auth.actor_id)
        base.write_audit(
            auth,
            client,
            doc.project_id,
            "requisition",
            doc.id,
            doc.version,
            "earmark",
            comment,
            amount=Decimal(doc.estimated_total),
        )
        await base.emit(
            None,
            organization_id=doc.organization_id,
            project_id=doc.project_id,
            event="requisition.approved",
            kind="requisition",
            id=doc.id,
            version=doc.version,
            payload={
                "requisition_id": str(doc.id),
                "amount": m(doc.estimated_total),
                "on": (
                    await project_today(session, doc.organization_id, doc.project_id)
                ).isoformat(),
            },
        )
    elif outcome == "approve:returned":
        await base.emit(
            None,
            organization_id=doc.organization_id,
            project_id=doc.project_id,
            event="requisition.returned",
            kind="requisition",
            id=doc.id,
            version=doc.version,
            payload={"requisition_id": str(doc.id)},
        )
    await ledger.index_requisition(session, doc, lines)


__all__ = ["DemandService", "needs_of", "requisition_outcome"]
