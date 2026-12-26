"""Specialist A: masters and sourcing (P02 to P09). ``SourcingService`` is the one class the
router facade calls; the work lives in the family modules it combines. Importing this module
registers the sourcing kinds, their approval appliers, the lookups and the policy resolver."""

import uuid
from typing import Any

from sqlalchemy import true
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common.base import Rc5Base, register_applier_for
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.registry import (
    KindSpec,
    OnOutcome,
    register_kind,
    register_options,
    register_policy_resolver,
)
from app.modules.procurement.contract import Rc5Option
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing import support as sup
from app.modules.procurement.sourcing.models import (
    ProcurementAward,
    ProcurementBeneficiary,
    ProcurementItem,
    ProcurementPolicy,
    ProcurementQuote,
    ProcurementReference,
    ProcurementRequisition,
    ProcurementRfq,
    ProcurementStore,
    ProcurementVendor,
)
from app.modules.procurement.sourcing.svc_beneficiary import (
    BeneficiaryService,
    beneficiary_outcome,
    masked,
)
from app.modules.procurement.sourcing.svc_demand import DemandService, requisition_outcome
from app.modules.procurement.sourcing.svc_masters import MastersService, vendor_outcome
from app.modules.procurement.sourcing.svc_tender import (
    TenderService,
    award_outcome,
    quote_outcome,
    rfq_outcome,
)


class SourcingService(MastersService, BeneficiaryService, DemandService, TenderService):
    """Policy, suppliers, beneficiaries, reference data, items, stores, requisitions, RFQs,
    quotes, comparison and awards. Constructed per request with the request's session."""


# --- kinds ----------------------------------------------------------------------------------------

DECIDE = ("approve", "return", "reject", "cancel")
MASTER = {
    "draft": ("submit", "cancel"),
    "returned": ("submit", "cancel"),
    "submitted": DECIDE,
    "approved": ("activate",),
    "active": ("suspend",),
    "suspended": ("activate",),
}
FLOWS: dict[str, dict[str, tuple[str, ...]]] = {
    "policy": MASTER,
    "vendor": MASTER,
    "item": MASTER,
    "store": MASTER,
    "beneficiary": {
        "draft": ("submit",),
        "returned": ("submit",),
        "submitted": ("verify", "approve", "reject"),
        "approved": ("suspend",),
    },
    "requisition": {
        "draft": ("submit", "cancel"),
        "returned": ("submit", "cancel"),
        "submitted": DECIDE,
        "approved": ("close", "cancel"),
        "partial": ("close",),
        "fulfilled": ("close",),
    },
    "rfq": {
        "draft": ("submit", "cancel"),
        "returned": ("submit", "cancel"),
        "submitted": DECIDE,
        "approved": ("issue", "cancel"),
        "issued": ("close",),
    },
    "quote": {
        "draft": ("submit", "cancel", "withdraw"),
        "returned": ("submit", "cancel", "withdraw"),
        "submitted": (*DECIDE, "withdraw"),
    },
    "award": {
        "draft": ("submit", "cancel"),
        "returned": ("submit", "cancel"),
        "submitted": DECIDE,
        "approved": ("cancel",),
    },
}
MODELS: dict[str, Any] = {
    "policy": ProcurementPolicy,
    "vendor": ProcurementVendor,
    "item": ProcurementItem,
    "store": ProcurementStore,
    "beneficiary": ProcurementBeneficiary,
    "requisition": ProcurementRequisition,
    "rfq": ProcurementRfq,
    "quote": ProcurementQuote,
    "award": ProcurementAward,
}
VIEW = {
    "policy": "procurement_setup:view",
    "vendor": "procurement_vendor:view",
    "item": "procurement_catalogue:view",
    "store": "procurement_catalogue:view",
    "beneficiary": "procurement_beneficiary:view",
    "requisition": "procurement_request:view",
    "rfq": "procurement_sourcing:view",
    "quote": "procurement_quote:view",
    "award": "procurement_sourcing:view",
}
ACT = {
    "policy": "rc5ActPolicy",
    "vendor": "rc5ActVendor",
    "item": "rc5ActItem",
    "store": "rc5ActStore",
    "beneficiary": "rc5ActBeneficiary",
    "requisition": "rc5ActRequisition",
    "rfq": "rc5ActRfq",
    "quote": "rc5ActQuote",
    "award": "rc5ActAward",
}
OUTCOMES: dict[str, OnOutcome] = {
    "vendor": vendor_outcome,
    "beneficiary": beneficiary_outcome,
    "requisition": requisition_outcome,
    "rfq": rfq_outcome,
    "quote": quote_outcome,
    "award": award_outcome,
}


def _loader(model: Any) -> Any:
    async def load(
        session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, id: uuid.UUID
    ) -> Any:
        return await repo.one(session, model, organization_id, project_id, id, lock=True)

    return load


# --- lookups --------------------------------------------------------------------------------------


def _options(
    model: Any,
    *,
    tag: str,
    code_col: Any,
    label_col: Any,
    label: Any,
    active: Any,
    filters: Any = None,
    parent_col: Any = None,
) -> Any:
    async def source(
        session: AsyncSession,
        rc: Rc5Caller,
        search: str | None,
        parent_id: uuid.UUID | None,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[Rc5Option], str | None]:
        size = max(1, min(limit or 50, 100))
        conds = list(filters() if filters else [true()])
        if parent_id is not None and parent_col is not None:
            conds.append(parent_col == parent_id)
        after = Rc5Base.after(cursor, rc, f"opt:{tag}")
        rows = await repo.option_rows(
            session,
            model,
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            code_col=code_col,
            label_col=label_col,
            search=search,
            filters=conds,
            after=after,
            limit=size,
        )
        more = len(rows) > size
        rows = rows[:size]
        out = [
            Rc5Option(
                id=r.id,
                label=label(r)[:500] or r.id.hex,
                code=(getattr(r, "code", None) or r.reference)[:500],
                version=r.version,
                active=active(r),
            )
            for r in rows
        ]
        nxt = None
        if more and rows:
            last = rows[-1]
            nxt = Rc5Base.cursor(rc, f"opt:{tag}", str(getattr(last, code_col.key)), last.id)
        return out, nxt

    return source


def _reference_options(kind: str) -> Any:
    return _options(
        ProcurementReference,
        tag=kind,
        code_col=ProcurementReference.code_key,
        label_col=ProcurementReference.label,
        label=lambda r: r.label,
        active=lambda r: bool(r.active),
        filters=lambda: [ProcurementReference.kind == kind],
    )


def register() -> None:
    for kind, model in MODELS.items():
        register_kind(
            KindSpec(
                kind=kind,
                view_key=VIEW[kind],
                act_op=ACT[kind],
                subject=sup.subject_of(kind),
                load=_loader(model),
                transitions=FLOWS[kind],
                on_outcome=OUTCOMES.get(kind),
            )
        )
        register_applier_for(kind)
    register_options(
        "vendor",
        VIEW["vendor"],
        _options(
            ProcurementVendor,
            tag="vendor",
            code_col=ProcurementVendor.code,
            label_col=ProcurementVendor.legal_name,
            label=lambda r: r.legal_name,
            active=lambda r: r.status == "active",
            filters=lambda: [
                ProcurementVendor.status.notin_(("cancelled", "rejected", "superseded"))
            ],
        ),
    )
    register_options(
        "beneficiary",
        VIEW["beneficiary"],
        _options(
            ProcurementBeneficiary,
            tag="beneficiary",
            code_col=ProcurementBeneficiary.reference,
            label_col=ProcurementBeneficiary.holder,
            label=lambda r: f"{r.holder} {r.bank_name} {masked(r)}",
            active=lambda r: r.status == "approved",
            parent_col=ProcurementBeneficiary.vendor_id,
            filters=lambda: [
                ProcurementBeneficiary.status.in_(("approved", "submitted", "draft", "returned"))
            ],
        ),
    )
    register_options(
        "item",
        VIEW["item"],
        _options(
            ProcurementItem,
            tag="item",
            code_col=ProcurementItem.code,
            label_col=ProcurementItem.name,
            label=lambda r: f"{r.name} ({r.unit})",
            active=lambda r: r.status == "active",
            parent_col=ProcurementItem.category_id,
            filters=lambda: [
                ProcurementItem.status.notin_(("cancelled", "rejected", "superseded"))
            ],
        ),
    )
    register_options(
        "store",
        VIEW["store"],
        _options(
            ProcurementStore,
            tag="store",
            code_col=ProcurementStore.code,
            label_col=ProcurementStore.name,
            label=lambda r: r.name,
            active=lambda r: r.status == "active",
            filters=lambda: [
                ProcurementStore.status.notin_(("cancelled", "rejected", "superseded"))
            ],
        ),
    )
    # reference values are read by whoever maintains or uses the catalogue
    register_options("category", "procurement_catalogue:view", _reference_options("category"))
    register_options("uom", "procurement_catalogue:view", _reference_options("unit"))
    register_options("tax_code", "procurement_catalogue:view", _reference_options("tax_code"))
    register_policy_resolver(sup.resolve)


register()


__all__ = ["SourcingService"]
