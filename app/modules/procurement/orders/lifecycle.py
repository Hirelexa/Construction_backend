# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The action dispatch every orders-domain document shares (RC5_Rules wire rules 4 to 6).

draft/returned -> submit -> approve | return | reject (independent approver, approval_id)
approved -> post (receipts, inspections, returns, stock) or issue (orders)
posted -> request_reversal (effective_on in an open period) -> reverse | reject (independent)
before any downstream effect: cancel (preparer or submitter; an approved, unposted document too)
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.errors import UnprocessableError
from app.modules.procurement.common import rc4
from app.modules.procurement.common.base import Rc5Base
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    HiddenError,
    InvalidTransitionError,
)
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.support import deciding, refuse_blocking, snapshot

POSTED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": ("submit", "cancel"),
    "returned": ("submit", "cancel"),
    "submitted": ("approve", "return", "reject", "cancel"),
    "approved": ("post", "cancel"),
    "posted": ("request_reversal", "reverse", "reject"),
}
ORDER_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": ("submit", "cancel"),
    "returned": ("submit", "cancel"),
    "submitted": ("approve", "return", "reject", "cancel"),
    "approved": ("issue", "request_cancel", "cancel", "reject"),
    "issued": ("close", "request_cancel", "cancel", "reject"),
    "partial": ("close", "cancel", "reject"),
    "fulfilled": ("close",),
}
FOLLOWUP_DECISIONS = {"cancel": ("cancel", "reject"), "reversal": ("reverse", "reject")}


@dataclass(frozen=True)
class Hooks:
    kind: str
    op_id: str
    event: str  # "<kind>.posted"
    recheck: Callable[
        [Rc5Caller, Any], Awaitable[list[Any]]
    ]  # blocking issues before submit / post
    post: Callable[[Rc5Caller, Any], Awaitable[None]]
    can_reverse: Callable[[Rc5Caller, Any], Awaitable[None]]  # raise if downstream effects remain
    release: Callable[[Rc5Caller, Any, str], Awaitable[None]]  # give back holds (cancel / reject)
    index: Callable[[Rc5Caller | None, Any], Awaitable[None]]
    event_on: Callable[[Any], date]
    amount: Callable[[Any], Decimal | None] = lambda row: None


def single_department(ids: list[uuid.UUID] | None) -> uuid.UUID | None:
    unique = set(ids or [])
    return next(iter(unique)) if len(unique) == 1 else None


class SupplyBase(Rc5Base):
    """Loading with scope, actions shown, and the shared action dispatch."""

    async def visible(
        self, rc: Rc5Caller, model: type[Any], id: uuid.UUID, *, lock: bool = False
    ) -> Any:
        """The record if it is in this project and every department it holds is the caller's;
        otherwise not found (never half a document)."""
        row = await repo.load(self.session, model, rc.organization_id, rc.project_id, id, lock=lock)
        self.check_project(row, rc)
        if row is None or not rc.sees_all(row.department_ids or []):
            raise HiddenError
        return row

    async def shown_actions(self, rc: Rc5Caller, kind: str, row: Any) -> list[str]:
        actions = self.actions_for(
            rc, kind, row.status, created_by=row.created_by, submitted_by=row.submitted_by
        )
        pending = await repo.pending_followup(self.session, rc.project_id, row.id)
        decisions = {a for p in FOLLOWUP_DECISIONS.values() for a in p}
        if row.status in ("draft", "returned", "submitted"):
            return actions
        if pending is not None:
            allowed = FOLLOWUP_DECISIONS.get(pending.purpose, ())
            if rc.actor_id == pending.requested_by:
                return []
            return [a for a in actions if a in allowed]
        return [
            a
            for a in actions
            if a not in decisions
            or (a == "cancel" and row.status == "approved" and kind != "order")
        ]

    async def dispatch(self, rc: Rc5Caller, hooks: Hooks, row: Any, body: Any) -> None:
        """One click, one domain operation. The route already checked that the caller holds one of
        the action keys; here the exact key, the version, the state and the maker-checker rules."""
        kind, action = hooks.kind, body.action
        rc.require_action(hooks.op_id, action)
        self.check_version(row, body.expected_version)
        before = row.status
        if action == "submit":
            if row.status not in ("draft", "returned"):
                raise InvalidTransitionError
            refuse_blocking(await hooks.recheck(rc, row))
            await self.submit(
                rc,
                row,
                kind,
                reference=row.reference,
                reason=body.reason,
                amount=hooks.amount(row),
                department_id=single_department(row.department_ids),
            )
            await snapshot(self.session, rc, kind, row, body.reason)
        elif action in ("approve", "return"):
            with deciding(rc):
                await self.decide(rc, row, kind, action, body.approval_id, body.reason)
        elif action == "reject":
            with deciding(rc):
                if row.status == "submitted":
                    await self.decide(rc, row, kind, "reject", body.approval_id, body.reason)
                else:
                    await self.deny_followup(rc, row, kind, body.approval_id, body.reason)
        elif action == "cancel":
            await self.cancel(rc, hooks, row, body)
        elif action == "post":
            await self.post(rc, hooks, row, body)
        elif action == "request_reversal":
            if row.status != "posted":
                raise InvalidTransitionError("Only a posted document can be reversed.")
            if body.effective_on is None:
                raise UnprocessableError("A reversal needs effective_on, in an open period.")
            if body.effective_on > await today(self.session, rc):
                raise UnprocessableError("A reversal cannot be dated in the future.")
            await rc4.assert_open(self.session, rc.project_id, [body.effective_on])
            await hooks.can_reverse(rc, row)
            await self.request_followup(
                rc,
                row,
                kind,
                "reversal",
                reference=row.reference,
                reason=body.reason,
                amount=hooks.amount(row),
                department_id=single_department(row.department_ids),
                effective_on=body.effective_on,
            )
        elif action == "reverse":
            if row.status != "posted":
                raise InvalidTransitionError
            with deciding(rc):
                await self.decide_followup(rc, row, kind, "reversal", body.approval_id, body.reason)
        else:
            raise InvalidTransitionError
        # cancel and reverse write their own history; decisions are recorded when they moved the record
        if action in ("submit", "post", "request_reversal") or (
            action in ("approve", "return", "reject") and row.status != before
        ):
            self.audit(
                rc, kind, row.id, row.version, action, body.reason, [("status", before, row.status)]
            )
        await hooks.index(rc, row)

    async def cancel(self, rc: Rc5Caller, hooks: Hooks, row: Any, body: Any) -> None:
        if row.status in ("draft", "returned", "submitted"):
            await self.cancel_draft(rc, row, hooks.kind, body.reason)
            await hooks.release(rc, row, "cancelled")
            return
        if row.status == "approved":
            # approved but not posted: no downstream effect yet; only its preparer or submitter
            if rc.actor_id not in (row.created_by, row.submitted_by):
                raise ActionForbiddenError("Only the person who prepared or sent it can cancel it.")
            await hooks.release(rc, row, "cancelled")
            row.status = "cancelled"
            row.version += 1
            self.audit(
                rc,
                hooks.kind,
                row.id,
                row.version,
                "cancel",
                body.reason,
                [("status", "approved", "cancelled")],
            )
            return
        raise InvalidTransitionError(
            f"A {row.status} record cannot be cancelled; request a reversal."
        )

    async def post(self, rc: Rc5Caller, hooks: Hooks, row: Any, body: Any) -> None:
        if row.status != "approved":
            raise InvalidTransitionError("Only an approved document can be posted.")
        on = hooks.event_on(row)
        if on > await today(self.session, rc):
            raise UnprocessableError("A document cannot be posted before its date.")
        await rc4.assert_open(self.session, rc.project_id, [on])
        refuse_blocking(await hooks.recheck(rc, row))
        await hooks.post(rc, row)
        row.status = "posted"
        row.posted_on = await today(self.session, rc)
        row.version += 1
        await self.session.flush()
        await self.emit(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            event=hooks.event,
            kind=hooks.kind,
            id=row.id,
            version=row.version,
            payload={"id": str(row.id), "reference": row.reference, "on": on.isoformat()},
        )

    async def reversal_date(self, row: Any) -> date:
        approval = await repo.decided_followup(self.session, row.project_id, row.id, "reversal")
        if approval is None or approval.effective_on is None:
            raise InvalidTransitionError("The reversal request has no effective date.")
        return approval.effective_on

    async def finish_reversal(
        self, rc: Rc5Caller, hooks: Hooks, row: Any, on: date, comment: str | None
    ) -> None:
        row.status = "reversed"
        row.reversed_on = on
        row.version += 1
        await self.session.flush()
        self.audit(
            rc,
            hooks.kind,
            row.id,
            row.version,
            "reverse",
            comment,
            [("status", "posted", "reversed")],
        )
        await self.emit(
            rc,
            organization_id=row.organization_id,
            project_id=row.project_id,
            event=hooks.event,
            kind=hooks.kind,
            id=row.id,
            version=row.version,
            payload={
                "id": str(row.id),
                "reference": row.reference,
                "on": on.isoformat(),
                "reversal": True,
            },
        )
        await hooks.index(rc, row)
