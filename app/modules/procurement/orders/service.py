"""The orders domain service the router calls (RC5 P10-P16): orders, receipts, inspections,
supplier returns, stock documents, stock balances and movements.

``OrdersService`` composes the family modules (``svc_order``, ``svc_receipt``, ``svc_return``,
``svc_stock``); every write goes through ``Rc5Base.keyed`` (the only commit). At import time the
module registers its five document kinds and their approval appliers with the shared registry.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.procurement.common.base import register_applier_for
from app.modules.procurement.common.registry import KindSpec, register_kind
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.lifecycle import ORDER_TRANSITIONS, POSTED_TRANSITIONS
from app.modules.procurement.orders.models import (
    ProcurementInspection,
    ProcurementOrder,
    ProcurementReceipt,
    ProcurementReturn,
    ProcurementStockDocument,
)
from app.modules.procurement.orders.support import caller_for
from app.modules.procurement.orders.svc_stock import StockMixin
from app.modules.workflows.choices import SubjectType


class OrdersService(StockMixin):
    """Router methods (exact names and signatures of the generated router):

    preview_order / create_order / get_order / revise_order / act_order, the same five for receipt,
    inspection, return and stock, plus list_stock_balances and list_stock_movements."""

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)


# --- registrations --------------------------------------------------------------------------------


def _loader(
    model: type[Any],
) -> Callable[[AsyncSession, uuid.UUID, uuid.UUID, uuid.UUID], Awaitable[Any]]:
    async def load(session: AsyncSession, org: uuid.UUID, project: uuid.UUID, id: uuid.UUID) -> Any:
        return await repo.load(session, model, org, project, id, lock=True)

    return load


def _outcome(kind: str, op_id: str) -> Callable[..., Awaitable[None]]:
    async def apply(
        session: AsyncSession,
        auth: AuthContext,
        client: ClientInfo,
        row: Any,
        outcome: str,
        comment: str | None,
    ) -> None:
        svc = OrdersService(session)
        rc = caller_for(auth, client, row.project_id, op_id)
        handlers: dict[str, Callable[..., Awaitable[None]]] = {
            "order": svc.order_outcome,
            "receipt": svc.receipt_outcome,
            "inspection": svc.inspection_outcome,
            "return": svc.return_outcome,
            "stock": svc.stock_outcome,
        }
        await handlers[kind](rc, row, outcome, comment)

    return apply


_KINDS: tuple[tuple[str, str, str, type[Any], dict[str, tuple[str, ...]]], ...] = (
    ("order", "procurement_order:view", "rc5ActOrder", ProcurementOrder, ORDER_TRANSITIONS),
    (
        "receipt",
        "procurement_receive:view",
        "rc5ActReceipt",
        ProcurementReceipt,
        POSTED_TRANSITIONS,
    ),
    (
        "inspection",
        "procurement_quality:view",
        "rc5ActInspection",
        ProcurementInspection,
        POSTED_TRANSITIONS,
    ),
    ("return", "procurement_receive:view", "rc5ActReturn", ProcurementReturn, POSTED_TRANSITIONS),
    (
        "stock",
        "procurement_stock:view",
        "rc5ActStock",
        ProcurementStockDocument,
        POSTED_TRANSITIONS,
    ),
)

for _kind, _view, _op, _model, _transitions in _KINDS:
    register_kind(
        KindSpec(
            kind=_kind,
            view_key=_view,
            act_op=_op,
            subject=SubjectType(f"procurement_{_kind}"),
            load=_loader(_model),
            transitions=_transitions,
            on_outcome=_outcome(_kind, _op),
            # "reverse" and "cancel" of a pending request are decisions too: never by its requester
            decisions=frozenset({"approve", "return", "reject", "verify", "reverse"}),
        )
    )
    register_applier_for(_kind)


__all__ = ["OrdersService"]
