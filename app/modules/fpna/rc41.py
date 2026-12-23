"""RC4.1: additions to the RC4 contract, published separately and never replacing a RC4 operation.

* lenders: list, create, edit (the lender master RC4 assumed but did not define);
* financial source mappings: which department, cost centre and category a kind of source record feeds;
* financial sources: what exists in this ERP, how complete it is, and what is missing and how to build it;
* basis snapshots: the dated weights behind the sales, milestone, history and seasonal allocation methods;
* debt evidence: a dedicated, scanned upload purpose with its own grant;
* cash state: the resource version of a cash entry (RC4's ``Rc4Cash`` carries none).
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select, text

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna.base import now, source
from app.modules.fpna.contract import Rc4Source
from app.modules.fpna.models import FpnaCash, FpnaFacility, FpnaLender, FpnaSourceMapping
from app.modules.fpna.svc_misc import MiscMixin
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.files import PlanningFiles
from app.modules.planhub.idempotency import Stored

Name = Annotated[str, StringConstraints(min_length=2, max_length=200, strip_whitespace=True)]
MODULES = (
    "expense",
    "marketing_plan",
    "marketing_spend",
    "contractor",
    "labour_cost",
    "payroll",
    "refund_request",
    "loan_interest",
)


class Rc41(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rc41Lender(Rc41):
    id: uuid.UUID
    version: int
    name: str
    active: bool


class Rc41LenderPage(Rc41):
    items: list[Rc41Lender]
    next_cursor: str | None


class Rc41LenderInput(Rc41):
    name: Name


class Rc41LenderPatch(Rc41):
    expected_version: int = Field(ge=1)
    name: Name | None = None
    active: bool | None = None


class Rc41MappingInput(Rc41):
    module: Literal[
        "expense",
        "marketing_plan",
        "marketing_spend",
        "contractor",
        "labour_cost",
        "payroll",
        "refund_request",
        "loan_interest",
    ]
    key_id: uuid.UUID | None = None
    department_id: uuid.UUID
    cost_center_id: uuid.UUID
    category_id: uuid.UUID
    campaign_id: uuid.UUID | None = None


class Rc41MappingChange(Rc41MappingInput):
    expected_version: int = Field(ge=1)


class Rc41Mapping(Rc41):
    id: uuid.UUID
    module: str  # what is stored is shown as it is, never refused on the way out
    key_id: uuid.UUID | None = None
    department_id: uuid.UUID
    cost_center_id: uuid.UUID
    category_id: uuid.UUID
    campaign_id: uuid.UUID | None = None
    version: int


class Rc41MappingPage(Rc41):
    items: list[Rc41Mapping]
    next_cursor: str | None


class Rc41Dependency(Rc41):
    missing_entities: list[str]
    missing_apis: list[str]
    missing_workflow: str
    recommendation: str


class Rc41FinancialSource(Rc41):
    source: str
    label: str
    status: Literal["complete", "partial", "missing", "stale", "unavailable"]
    records: int
    last_changed_at: datetime | None
    feeds: list[str]
    reason: str | None
    dependency: Rc41Dependency | None


class Rc41FinancialSourcePage(Rc41):
    items: list[Rc41FinancialSource]
    mapped_sources: int
    unmapped_modules: list[str]


class Rc41Weight(Rc41):
    month: str
    weight: str


class Rc41Basis(Rc41):
    method: Literal["seasonal", "sales", "milestone", "history"]
    source: Rc4Source
    as_of: datetime
    weights: list[Rc41Weight]
    note: str


class Rc41BasisPage(Rc41):
    items: list[Rc41Basis]


class Rc41Person(Rc41):
    id: uuid.UUID
    name: str


class Rc41PersonPage(Rc41):
    items: list[Rc41Person]


class Rc41RefreshJob(Rc41):
    id: uuid.UUID
    state: str
    attempts: int
    error: str | None


class Rc41Freshness(Rc41):
    forecast_id: uuid.UUID
    generated_at: datetime
    stale: bool
    stale_projects: list[uuid.UUID]
    reason: str | None
    refresh: Rc41RefreshJob | None
    source_versions: dict[str, Any]


class Rc41CashState(Rc41):
    id: uuid.UUID
    version: int
    stage: str
    amount: str
    matched: str
    remaining: str


def dep(entities: list[str], apis: list[str], workflow: str, advice: str) -> Rc41Dependency:
    return Rc41Dependency(
        missing_entities=entities,
        missing_apis=apis,
        missing_workflow=workflow,
        recommendation=advice,
    )


PROCUREMENT = dep(
    [
        "suppliers",
        "purchase_requisitions",
        "purchase_orders (lines, delivery dates, payment terms)",
        "goods_receipts",
        "supplier_invoices (three-way match)",
        "vendor_payments",
    ],
    [
        "GET/POST /suppliers",
        "GET/POST /purchase-orders and /{id}/actions",
        "POST /goods-receipts",
        "GET/POST /supplier-invoices and /{id}/actions",
        "POST /vendor-payments",
    ],
    "requisition, PO approval by value band, goods receipt, three-way match, invoice approval, payment (maker and checker)",
    "Build a procurement module with the cost code and department on every PO line; publish PO commitment, invoice recognition and payment events so RC4 replaces a PO's open amount as it is billed and paid.",
)
REVENUE = dep(
    [
        "revenue_recognition_policy",
        "recognition_events (percent of completion or on handover)",
        "accounting_periods",
        "journal entries or a ledger",
    ],
    ["GET/POST /revenue-recognition", "GET /recognized-revenue?month="],
    "recognition proposal, finance approval, posting, period close",
    "Add an accounting ledger or at least a recognition table fed by approved certified progress and handover; until then bookings, demands and collections must never stand in for recognized revenue.",
)


class SetupMixin(MiscMixin):
    # --- lenders ----------------------------------------------------------------------------------

    @staticmethod
    def _lender_dto(row: FpnaLender) -> Rc41Lender:
        return Rc41Lender(id=row.id, version=row.version, name=row.name, active=row.active)

    async def rc41_list_lenders(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        active: bool | None,
        cursor: str | None,
        limit: int,
    ) -> Rc41LenderPage:
        await self.project(caller, project_id)
        stmt = select(FpnaLender).where(FpnaLender.organization_id == caller.organization_id)
        if active is not None:
            stmt = stmt.where(FpnaLender.active.is_(active))
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaLender.created_at, FpnaLender.id, cursor, limit)
            )
        )
        return Rc41LenderPage(
            items=[self._lender_dto(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc41_create_lender(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc41LenderInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc41Lender]:
            clash = await self.session.scalar(
                select(FpnaLender.id).where(
                    FpnaLender.organization_id == caller.organization_id,
                    func.lower(FpnaLender.name) == body.name.lower(),
                )
            )
            if clash is not None:
                raise ConflictError("A lender with that name already exists.")
            row = FpnaLender(
                organization_id=caller.organization_id,
                name=body.name,
                updated_by=caller.context.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_lender",
                row.id,
                row.version,
                "created",
                None,
                [("name", None, row.name)],
            )
            return 201, self._lender_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="fpna.lender.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def rc41_update_lender(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc41LenderPatch,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc41Lender]:
            row = await self.session.scalar(
                select(FpnaLender)
                .where(FpnaLender.id == id, FpnaLender.organization_id == caller.organization_id)
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Lender not found.")
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.name is None and body.active is None:
                raise UnprocessableError("Send a change.")
            if body.active is False and await self.session.scalar(
                select(func.count())
                .select_from(FpnaFacility)
                .where(
                    FpnaFacility.lender_id == row.id,
                    FpnaFacility.status.in_(
                        ("draft", "submitted", "returned", "approved", "active")
                    ),
                )
            ):
                raise ConflictError("A lender with facilities in progress cannot be turned off.")
            changes: list[tuple[str, Any, Any]] = []
            if body.name is not None and body.name != row.name:
                changes.append(("name", row.name, body.name))
                row.name = body.name
            if body.active is not None and body.active != row.active:
                changes.append(("active", row.active, body.active))
                row.active = body.active
            row.version += 1
            row.updated_by = caller.context.actor_id
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_lender", row.id, row.version, "updated", None, changes
            )
            return 200, self._lender_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"fpna.lender.update.{id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    # --- source mappings --------------------------------------------------------------------------

    @staticmethod
    def _mapping(m: FpnaSourceMapping) -> Rc41Mapping:
        return Rc41Mapping(
            id=m.id,
            version=m.version,
            module=m.module,
            key_id=m.key_id,
            department_id=m.department_id,
            cost_center_id=m.cost_center_id,
            category_id=m.category_id,
            campaign_id=m.campaign_id,
        )

    async def rc41_list_mappings(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        module: str | None,
        cursor: str | None,
        limit: int,
    ) -> Rc41MappingPage:
        await self.project(caller, project_id)
        stmt = select(FpnaSourceMapping).where(FpnaSourceMapping.project_id == project_id)
        if module:
            stmt = stmt.where(FpnaSourceMapping.module == module)
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaSourceMapping.created_at, FpnaSourceMapping.id, cursor, limit)
            )
        )
        return Rc41MappingPage(
            items=[self._mapping(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def _check_mapping(
        self, caller: ModuleCaller, project_id: uuid.UUID, b: Rc41MappingInput
    ) -> None:
        org = caller.organization_id
        checks = (
            (
                b.department_id,
                "SELECT 1 FROM departments WHERE id = :i AND organization_id = :o",
                "department",
            ),
            (
                b.cost_center_id,
                "SELECT 1 FROM cost_codes WHERE id = :i AND organization_id = :o AND project_id = :p",
                "cost centre",
            ),
            (
                b.category_id,
                "SELECT 1 FROM cost_codes WHERE id = :i AND organization_id = :o AND project_id = :p",
                "category",
            ),
        )
        for ident, sql, label in checks:
            if (
                await self.session.scalar(text(sql), {"i": ident, "o": org, "p": project_id})
                is None
            ):
                raise UnprocessableError(f"The {label} is not in this project.")
        if (
            b.campaign_id is not None
            and await self.session.scalar(
                text(
                    "SELECT 1 FROM lead_campaigns WHERE id = :i AND organization_id = :o AND project_id = :p"
                ),
                {"i": b.campaign_id, "o": org, "p": project_id},
            )
            is None
        ):
            raise UnprocessableError("The campaign is not in this project.")

    async def rc41_create_mapping(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc41MappingInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc41Mapping]:
            await self._check_mapping(caller, project_id, body)
            clash = await self.session.scalar(
                select(FpnaSourceMapping.id).where(
                    FpnaSourceMapping.project_id == project_id,
                    FpnaSourceMapping.module == body.module,
                    FpnaSourceMapping.key_id.is_(None)
                    if body.key_id is None
                    else FpnaSourceMapping.key_id == body.key_id,
                )
            )
            if clash is not None:
                raise ConflictError("That source is already mapped; change the mapping instead.")
            row = FpnaSourceMapping(
                organization_id=caller.organization_id,
                project_id=project_id,
                updated_by=caller.context.actor_id,
                **body.model_dump(),
            )
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_mapping",
                row.id,
                row.version,
                "created",
                None,
                [("module", None, row.module), ("category_id", None, row.category_id)],
            )
            return 201, self._mapping(row)

        return await self.idem.run(
            organization_id=caller.organization_id,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="fpna.mapping.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _mapping_row(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> FpnaSourceMapping:
        row = await self.session.scalar(
            select(FpnaSourceMapping)
            .where(
                FpnaSourceMapping.id == id,
                FpnaSourceMapping.project_id == project_id,
                FpnaSourceMapping.organization_id == caller.organization_id,
            )
            .with_for_update()
        )
        if row is None:
            raise NotFoundError("Mapping not found.")
        return row

    async def rc41_update_mapping(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc41MappingChange,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc41Mapping]:
            row = await self._mapping_row(caller, project_id, id)
            if row.version != body.expected_version:
                raise StaleVersionError
            await self._check_mapping(caller, project_id, body)
            changes = [
                (f, getattr(row, f), getattr(body, f))
                for f in ("department_id", "cost_center_id", "category_id", "campaign_id")
                if getattr(row, f) != getattr(body, f)
            ]
            if (row.module, row.key_id) != (body.module, body.key_id):
                raise UnprocessableError("A mapping keeps its source; delete it and add another.")
            for f, _b, a in changes:
                setattr(row, f, a)
            row.version += 1
            row.updated_by = caller.context.actor_id
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_mapping", row.id, row.version, "updated", None, changes
            )
            return 200, self._mapping(row)

        return await self.idem.run(
            organization_id=caller.organization_id,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"fpna.mapping.update.{id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def rc41_delete_mapping(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        expected_version: int,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc41Mapping]:
            row = await self._mapping_row(caller, project_id, id)
            if row.version != expected_version:
                raise StaleVersionError
            dto = self._mapping(row)
            await self.session.delete(row)
            self.audit(
                caller,
                project_id,
                "fpna_mapping",
                id,
                row.version + 1,
                "deleted",
                None,
                [("module", row.module, None)],
            )
            await self.session.flush()
            return 200, dto

        return await self.idem.run(
            organization_id=caller.organization_id,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"fpna.mapping.delete.{id}",
            key=key,
            payload={"v": expected_version},
            work=work,
        )

    # --- sources ----------------------------------------------------------------------------------

    async def rc41_list_sources(
        self, caller: ModuleCaller, project_id: uuid.UUID
    ) -> Rc41FinancialSourcePage:
        await self.project(caller, project_id)
        p, o = project_id, caller.organization_id

        async def probe(sql: str) -> tuple[int, datetime | None]:
            row = (await self.session.execute(text(sql), {"p": p, "o": o})).first()
            return (int(row[0] or 0), row[1]) if row else (0, None)

        spec: list[tuple[str, str, str, list[str], str]] = [
            (
                "expenses",
                "Project expenses and vendor payments entered as expenses",
                "SELECT count(*), max(updated_at) FROM expenses WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL",
                ["expenses", "expense_heads"],
                "Vendor payments exist only as expenses: there is no vendor, purchase order or invoice behind them.",
            ),
            (
                "marketing_spend",
                "Marketing expenditure",
                "SELECT count(*), max(updated_at) FROM spend_entries WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL",
                ["spend_entries", "marketing_plans"],
                "",
            ),
            (
                "contractor_bills",
                "Contractor certified bills and payments",
                "SELECT count(*), max(i.updated_at) FROM contractor_invoices i JOIN contractor_work_orders w ON w.id = i.work_order_id WHERE w.project_id = :p AND i.organization_id = :o",
                ["contractor_invoices", "contractor_payments", "contractor_work_orders"],
                "Work orders carry no contract value, so work not yet billed cannot be committed.",
            ),
            (
                "site_labour",
                "Site labour and contractor wages",
                "SELECT count(*), max(updated_at) FROM labour_cost_entries WHERE project_id = :p AND organization_id = :o",
                ["labour_cost_entries", "wage_registers"],
                "Wage registers are the contractor's own payroll and are not counted again.",
            ),
            (
                "payroll",
                "Employee payroll",
                "SELECT count(*), max(r.updated_at) FROM hrms_pay_runs r WHERE r.organization_id = :o",
                ["hrms_pay_runs", "hrms_payslips", "hrms_salary_structures", "employee_projects"],
                "Pay runs are organization wide; they reach a project through employee assignments.",
            ),
            (
                "customer_receipts",
                "Customer demands, receipts and refunds",
                "SELECT count(*), max(updated_at) FROM invoices WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL",
                ["invoices", "payments", "payment_allocations", "refund_requests"],
                "",
            ),
            (
                "company_loans",
                "Company loans and facilities",
                "SELECT (SELECT count(*) FROM fpna_facilities WHERE project_id = :p) + (SELECT count(*) FROM investments WHERE project_id = :p AND kind = 'loan' AND voided_at IS NULL), (SELECT max(updated_at) FROM fpna_facilities WHERE project_id = :p)",
                ["fpna_facilities", "fpna_debt_events", "investments (kind loan)"],
                "Legacy loans in investments have an interest rate but no repayment schedule.",
            ),
        ]
        items: list[Rc41FinancialSource] = []
        for key_, label, sql, feeds, note in spec:
            n, changed = await probe(sql)
            items.append(
                Rc41FinancialSource(
                    source=key_,
                    label=label,
                    status="complete" if n else "partial",
                    records=n,
                    last_changed_at=changed,
                    feeds=feeds,
                    reason=note or (None if n else "No records yet."),
                    dependency=None,
                )
            )
        items.append(
            Rc41FinancialSource(
                source="procurement",
                label="Procurement, purchase orders, supplier invoices and vendor payments",
                status="unavailable",
                records=0,
                last_changed_at=None,
                feeds=[],
                reason="No procurement module exists: no supplier, purchase order, goods receipt or supplier invoice is recorded.",
                dependency=PROCUREMENT,
            )
        )
        items.append(
            Rc41FinancialSource(
                source="accounting_revenue",
                label="Accounting revenue recognition",
                status="unavailable",
                records=0,
                last_changed_at=None,
                feeds=[],
                reason="No recognition policy, ledger or journal exists. Bookings, demands and collections are different measures and are never substituted.",
                dependency=REVENUE,
            )
        )
        mapped = {
            m
            for (m,) in (
                await self.session.execute(
                    text("SELECT DISTINCT module FROM fpna_source_mappings WHERE project_id = :p"),
                    {"p": p},
                )
            )
        }
        return Rc41FinancialSourcePage(
            items=items,
            mapped_sources=len(mapped),
            unmapped_modules=[m for m in MODULES if m not in mapped],
        )

    # --- basis snapshots --------------------------------------------------------------------------

    async def rc41_list_basis(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, method: str, fiscal_start: date
    ) -> Rc41BasisPage:
        await self.project(caller, project_id)
        months = calc.fiscal_months(fiscal_start)
        p, o = project_id, caller.organization_id
        out: list[Rc41Basis] = []

        def weights(by: dict[date, Decimal]) -> list[Rc41Weight]:
            total = sum(by.values(), Decimal(0))
            return (
                [
                    Rc41Weight(
                        month=calc.month_key(m),
                        weight=format(
                            (by.get(m, Decimal(0)) / total).quantize(Decimal("0.00000001")), "f"
                        ),
                    )
                    for m in months
                ]
                if total > 0
                else []
            )

        if method == "sales":
            for r in await self.session.execute(
                text(
                    "SELECT p.id, p.name, p.version FROM sales_plans p WHERE p.project_id = :p AND p.organization_id = :o AND p.status IN ('approved', 'active') ORDER BY p.created_at DESC LIMIT 10"
                ),
                {"p": p, "o": o},
            ):
                by = {
                    m: Decimal(v)
                    for m, v in (
                        await self.session.execute(
                            text(
                                "SELECT month, sum(sales_value) FROM sales_plan_lines WHERE plan_id = :i GROUP BY month"
                            ),
                            {"i": r.id},
                        )
                    )
                }
                w = weights(by)
                if w:
                    out.append(
                        Rc41Basis(
                            method="sales",
                            source=source("sales", "sales_plan", r.id, p, r.version, r.name),
                            as_of=now(),
                            weights=w,
                            note="Sales value planned in each month of the fiscal year.",
                        )
                    )
        elif method == "milestone":
            by = {
                m: Decimal(v)
                for m, v in (
                    await self.session.execute(
                        text(
                            "SELECT date_trunc('month', due_date)::date, sum(amount) FROM booking_milestones m JOIN bookings b ON b.id = m.booking_id WHERE b.project_id = :p AND b.status <> 'cancelled' AND due_date IS NOT NULL GROUP BY 1"
                        ),
                        {"p": p},
                    )
                )
            }
            w = weights({m: by.get(m, Decimal(0)) for m in months})
            if w:
                out.append(
                    Rc41Basis(
                        method="milestone",
                        source=source(
                            "sales", "booking_milestones", p, p, 1, "Demand milestones by due month"
                        ),
                        as_of=now(),
                        weights=w,
                        note="Customer demand milestones falling due in each month.",
                    )
                )
        else:
            kind = "history" if method == "history" else "seasonal"
            start = calc.add_months(fiscal_start, -12)
            by = {
                m: Decimal(v)
                for m, v in (
                    await self.session.execute(
                        text(
                            "SELECT date_trunc('month', expense_date)::date, sum(amount) FROM expenses WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL AND expense_date >= :a AND expense_date < :z GROUP BY 1"
                        ),
                        {"p": p, "o": o, "a": start, "z": fiscal_start},
                    )
                )
            }
            aligned = {months[i]: by.get(calc.add_months(start, i), Decimal(0)) for i in range(12)}
            w = weights(aligned)
            if w:
                out.append(
                    Rc41Basis(
                        method=kind,
                        source=source(
                            "finance",
                            "expense_history",
                            p,
                            p,
                            1,
                            "Expenses of the previous 12 months",
                        ),
                        as_of=now(),
                        weights=w,
                        note="Share of the previous twelve months' recorded expenses in each month."
                        if kind == "history"
                        else "Month-of-year shape of the previous twelve months' recorded expenses.",
                    )
                )
        return Rc41BasisPage(items=out)

    # --- people -------------------------------------------------------------------------------------

    async def rc41_resolve_people(
        self, caller: ModuleCaller, project_id: uuid.UUID, ids: list[uuid.UUID]
    ) -> Rc41PersonPage:
        """Display names for people a record of this project names (its owner, maker or reviewer, an
        actor in its audit). Never a directory: an id nothing here refers to is left out, and nothing but
        the name is returned, so no user administration right is needed or implied."""
        await self.project(caller, project_id)
        rows = await self.session.execute(
            text(
                "SELECT u.id, u.name FROM users u WHERE u.organization_id = :o AND u.id = ANY(CAST(:ids AS uuid[]))"
                " AND u.id IN ("
                " SELECT owner_id FROM fpna_plans WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_plans WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_adjustments WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_revenue_plans WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_facilities WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_debt_events WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_matches WHERE project_id = :p"
                " UNION SELECT created_by FROM fpna_closures WHERE project_id = :p"
                " UNION SELECT reviewed_by FROM fpna_insights WHERE project_id = :p"
                " UNION SELECT owner_id FROM fpna_exceptions WHERE project_id = :p"
                " UNION SELECT requested_by FROM fpna_jobs WHERE project_id = :p"
                " UNION SELECT actor_id FROM planning_audit WHERE project_id = :p"
                ") ORDER BY u.name, u.id LIMIT 100"
            ),
            {"o": caller.organization_id, "p": project_id, "ids": list(dict.fromkeys(ids))[:100]},
        )
        return Rc41PersonPage(items=[Rc41Person(id=r.id, name=r.name[:160]) for r in rows])

    # --- forecast freshness ---------------------------------------------------------------------------

    async def rc41_get_forecast_freshness(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc41Freshness:
        """Whether the records a snapshot read have changed since, and the job that refreshes it."""
        from app.modules.fpna.models import FpnaForecast, FpnaJob
        from app.modules.fpna.svc_forecast import moved_projects

        await self.project(caller, project_id)
        f = await self.session.scalar(
            select(FpnaForecast).where(
                FpnaForecast.id == id,
                FpnaForecast.project_id == project_id,
                FpnaForecast.organization_id == caller.organization_id,
            )
        )
        if f is None:
            raise NotFoundError("Forecast not found.")
        moved = await moved_projects(self.session, f)
        job = None
        if moved:
            job = await self.session.scalar(
                select(FpnaJob)
                .where(FpnaJob.project_id == project_id, FpnaJob.created_at > f.generated_at)
                .order_by(FpnaJob.created_at.desc())
                .limit(1)
            )
        return Rc41Freshness(
            forecast_id=f.id,
            generated_at=f.generated_at,
            stale=bool(moved),
            stale_projects=[uuid.UUID(p) for p in moved],
            reason="Records it reads have changed since it was worked out." if moved else None,
            refresh=None
            if job is None
            else Rc41RefreshJob(id=job.id, state=job.state, attempts=job.attempts, error=job.error),
            source_versions=f.source_versions,
        )

    # --- debt evidence and cash state -------------------------------------------------------------

    async def rc41_upload_debt_evidence(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        raw: bytes,
        file_name: str | None,
        key: str | None,
        files: PlanningFiles,
    ) -> Stored:
        await self.project(caller, project_id)
        await self._facility(caller, project_id, id)
        return await files.upload(caller, project_id, raw, file_name, "debt_evidence", key)

    async def rc41_get_cash_state(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc41CashState:
        await self.project(caller, project_id)
        row = await self.session.scalar(
            select(FpnaCash).where(
                FpnaCash.id == id,
                FpnaCash.project_id == project_id,
                FpnaCash.organization_id == caller.organization_id,
            )
        )
        if row is None:
            raise NotFoundError("Cash entry not found.")
        return Rc41CashState(
            id=row.id,
            version=row.version,
            stage=row.stage,
            amount=calc.text(row.amount),
            matched=calc.text(row.matched),
            remaining=calc.text(row.remaining),
        )


__all__ = ["SetupMixin"]
