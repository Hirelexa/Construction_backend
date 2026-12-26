"""Annual budgets (S01-S06): plans, lines, the twelve monthly baselines and what has been used of each.

The annual baseline never changes after approval: movements of authority are separate signed legs
(``svc_move``), and the revised monthly authority is the baseline plus the approved legs. What was
spent comes from the records that own the money (expenses, marketing spend, contractor bills,
labour, payroll) through the forecast's outflow adapters, so no second ledger exists.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text

from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna import policy as pol
from app.modules.fpna.base import Rc4Base, Stored, register, source
from app.modules.fpna.contract import (
    Rc4Bucket,
    Rc4Create,
    Rc4Decision,
    Rc4Dims,
    Rc4Group,
    Rc4GroupPage,
    Rc4Line,
    Rc4Plan,
    Rc4PlanInput,
    Rc4PlanPage,
    Rc4Preview,
    Rc4Revise,
    Rc4Source,
    Rc4Use,
    Rc4UsePage,
)
from app.modules.fpna.errors import DuplicateSourceError, OverAllocatedError, PolicyMissingError
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaAdjustmentLeg,
    FpnaPlan,
    FpnaPlanLine,
    FpnaPlanMonth,
    FpnaSourceMapping,
)
from app.modules.planhub.actions import close_action
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.choices import SubjectType

# A contractor bill's own stage, whatever its payment date: only an approved bill is expenditure;
# one still being verified is a commitment (the same mapping as the contractor outflow adapter).
_INVOICE_BASE = {
    "approved": "approved",
    "records_verified": "certified",
    "manpower_verified": "committed",
    "submitted": "committed",
}

LIVE = ("draft", "submitted", "returned", "approved", "active")
SOURCE = "fpna_plan"


def allowed_actions(
    status: str,
    can_act: bool,
    *,
    can_submit: bool = False,
    submitted_by: uuid.UUID | None = None,
    actor: uuid.UUID | None = None,
) -> list[str]:
    """What this person may do to the record now, the same rules the action route enforces: preparing
    is not sending (``can_submit`` or ``can_act``), deciding needs ``can_act`` and never the person who
    sent it, and a sent record is withdrawn by whoever sent it or by a decider."""
    maker = can_act or can_submit
    own = submitted_by is not None and submitted_by == actor
    out: list[str] = []
    if status in ("draft", "returned"):
        out = ["submit", "cancel"] if maker else []
    elif status == "submitted":
        if can_act and not own:
            out += ["approve", "return", "reject"]
        if (maker and own) or can_act:
            out.append("cancel")
    elif status == "approved" and can_act:
        out = ["activate"]
    return out


async def fiscal_start_month(
    session: Any, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """The month a fiscal year starts: the project's financial year setting, April by default."""
    value = await session.scalar(
        text(
            "SELECT value FROM finance_configurations WHERE project_id = :p AND organization_id = :o"
            " AND key = 'financial_year' ORDER BY updated_at DESC LIMIT 1"
        ),
        {"p": project_id, "o": organization_id},
    )
    if value:
        names = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
        head = str(value).strip().lower()[:3]
        if head in names:
            return names.index(head) + 1
    return 4


class BudgetMixin(Rc4Base):
    # --- reading a plan ---------------------------------------------------------------------------

    async def _plan(
        self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID, *, lock: bool = False
    ) -> FpnaPlan:
        stmt = select(FpnaPlan).where(
            FpnaPlan.id == plan_id,
            FpnaPlan.project_id == project_id,
            FpnaPlan.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Budget not found.")
        allowed = await self.dept_scope(caller, project_id)
        if allowed is not None and await self.session.scalar(
            select(func.count())
            .select_from(FpnaPlanLine)
            .where(FpnaPlanLine.plan_id == row.id, FpnaPlanLine.department_id.notin_(allowed))
        ):
            raise NotFoundError("Budget not found.")  # a budget with another department's lines
        return row

    async def plan_lines(
        self, plan_id: uuid.UUID
    ) -> tuple[list[FpnaPlanLine], dict[uuid.UUID, list[FpnaPlanMonth]]]:
        lines = list(
            await self.session.scalars(
                select(FpnaPlanLine)
                .where(FpnaPlanLine.plan_id == plan_id)
                .order_by(FpnaPlanLine.position)
            )
        )
        months: dict[uuid.UUID, list[FpnaPlanMonth]] = {}
        for m in await self.session.scalars(
            select(FpnaPlanMonth)
            .where(FpnaPlanMonth.plan_id == plan_id)
            .order_by(FpnaPlanMonth.month)
        ):
            months.setdefault(m.line_id, []).append(m)
        return lines, months

    async def plan_dto(self, caller: ModuleCaller, row: FpnaPlan) -> Rc4Plan:
        lines, months = await self.plan_lines(row.id)
        dto_lines = [
            Rc4Line(
                key=ln.key,
                dimensions=Rc4Dims(
                    department_id=ln.department_id,
                    cost_center_id=ln.cost_center_id,
                    category_id=ln.category_id,
                    campaign_id=ln.campaign_id,
                ),
                annual=calc.text(ln.annual),
                method=ln.method,
                months=[
                    Rc4Bucket(
                        month=calc.month_key(m.month),
                        amount=calc.text(m.baseline),
                        weight=None if m.weight is None else format(m.weight, "f"),
                    )
                    for m in months.get(ln.id, [])
                ],
                basis=Rc4Source.model_validate(ln.basis) if ln.basis else None,
            )
            for ln in lines
        ]
        return Rc4Plan(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            approval_id=row.approval_id,
            data=Rc4PlanInput(
                name=row.name,
                fiscal_start=row.fiscal_start,
                owner_id=row.owner_id,
                currency="INR",
                policy=row.policy,
                lines=dto_lines,
            ),  # fmt: skip
            total=calc.text(row.total),
            previous_id=row.previous_id,
            revision_reason=row.revision_reason,
            actions=allowed_actions(
                row.status,
                caller.can("fpna_budget:act"),
                can_submit=caller.can("fpna_budget:submit"),
                submitted_by=row.submitted_by,
                actor=caller.context.actor_id,
            ),
        )

    # --- validation -------------------------------------------------------------------------------

    async def _check_dimensions(
        self, caller: ModuleCaller, project_id: uuid.UUID, lines: list[Rc4Line]
    ) -> None:
        org = caller.organization_id
        wanted = {
            "departments": ({x.dimensions.department_id for x in lines}, "SELECT id FROM departments WHERE organization_id = :o AND id = ANY(:i)"),
            "cost centres": ({x.dimensions.cost_center_id for x in lines}, "SELECT id FROM cost_codes WHERE project_id = :p AND organization_id = :o AND id = ANY(:i)"),
            "categories": ({x.dimensions.category_id for x in lines}, "SELECT id FROM cost_codes WHERE project_id = :p AND organization_id = :o AND id = ANY(:i)"),
            "campaigns": ({x.dimensions.campaign_id for x in lines if x.dimensions.campaign_id}, "SELECT id FROM lead_campaigns WHERE project_id = :p AND organization_id = :o AND id = ANY(:i)"),
        }  # fmt: skip
        for label, (ids, sql) in wanted.items():
            if not ids:
                continue
            found = {
                r.id
                for r in await self.session.execute(
                    text(sql), {"o": org, "p": project_id, "i": list(ids)}
                )
            }
            if missing := ids - found:
                raise UnprocessableError(f"Unknown {label}: {sorted(str(m) for m in missing)[0]}.")
        owner = (
            await self.session.scalar(
                text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
                {"u": lines and None, "o": org},
            )
            if False
            else None
        )
        _ = owner

    async def _check_basis(
        self, project_id: uuid.UUID, line: Rc4Line, own_plan: uuid.UUID | None
    ) -> None:
        """A source-backed line must point at a real record of this project, once only."""
        b = line.basis
        if b is None:
            return
        if b.project_id != project_id:
            raise UnprocessableError("A basis must be a record of this project.")
        table = {
            "budget_version": "budget_versions",
            "marketing_plan": "marketing_plans",
            "sales_plan": "sales_plans",
        }.get(b.entity_type)
        if table is not None:
            found = await self.session.scalar(
                text(f"SELECT 1 FROM {table} WHERE id = :i AND project_id = :p"),
                {"i": b.entity_id, "p": project_id},
            )
            if found is None:
                raise UnprocessableError(
                    f"The {b.entity_type.replace('_', ' ')} named as the basis does not exist."
                )
        if b.entity_type in ("budget_version", "marketing_plan"):
            used = await self.session.scalar(
                select(func.count())
                .select_from(FpnaPlanLine)
                .join(FpnaPlan, FpnaPlan.id == FpnaPlanLine.plan_id)
                .where(
                    FpnaPlan.project_id == project_id,
                    FpnaPlan.status.in_(LIVE),
                    FpnaPlan.id != (own_plan or uuid.UUID(int=0)),
                    FpnaPlanLine.basis["entity_id"].astext == str(b.entity_id),
                )
            )
            if used:
                raise DuplicateSourceError(
                    "That approved budget already funds a line; one approval makes one line."
                )

    async def normalize(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        data: Rc4PlanInput,
        *,
        own_plan: uuid.UUID | None = None,
    ) -> tuple[Rc4PlanInput, list[str], list[list[calc.Slot]]]:
        org = caller.organization_id
        warnings: list[str] = []
        fs = data.fiscal_start
        if fs.day != 1 or fs.month != await fiscal_start_month(self.session, org, project_id):
            raise UnprocessableError(
                "The fiscal year must start on the first of the organization's fiscal start month."
            )
        if not data.lines:
            raise UnprocessableError("A budget needs at least one line.")
        keys = [x.key for x in data.lines]
        if len(set(keys)) != len(keys):
            raise UnprocessableError("Line keys must be unique.")
        dims = [
            (
                x.dimensions.department_id,
                x.dimensions.cost_center_id,
                x.dimensions.category_id,
                x.dimensions.campaign_id,
            )
            for x in data.lines
        ]
        if len(set(dims)) != len(dims):
            raise DuplicateSourceError(
                "Two lines have the same department, cost centre, category and campaign."
            )
        if (
            await self.session.scalar(
                text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
                {"u": data.owner_id, "o": org},
            )
            is None
        ):
            raise UnprocessableError("The owner is not in this organization.")
        await self._check_dimensions(caller, project_id, data.lines)
        months = calc.fiscal_months(fs)
        slots_all: list[list[calc.Slot]] = []
        lines_out: list[Rc4Line] = []
        for line in data.lines:
            await self._check_basis(project_id, line, own_plan)
            annual = calc.dec(line.annual)
            given: list[tuple[Decimal | None, Decimal | None]] = [
                (
                    calc.dec(b.amount) if line.method == "manual" else None,
                    None if b.weight is None else calc.dec(b.weight),
                )
                for b in line.months
            ] or [(None, None)] * 12
            if line.months and [b.month for b in line.months] != [
                calc.month_key(m) for m in months
            ]:
                raise UnprocessableError("The twelve months must be the fiscal year in order.")
            try:
                slots = calc.allocate(
                    annual, line.method, months, given, has_basis=line.basis is not None
                )
            except calc.AllocationError as exc:
                raise PolicyMissingError(str(exc)) from exc
            slots_all.append(slots)
            lines_out.append(
                line.model_copy(
                    update={
                        "annual": calc.text(annual),
                        "months": [
                            Rc4Bucket(
                                month=calc.month_key(s.month),
                                amount=calc.text(s.amount),
                                weight=None if s.weight is None else format(s.weight, "f"),
                            )
                            for s in slots
                        ],
                    }
                )
            )
        if any(s.amount == 0 for slots in slots_all for s in slots) and data.policy == "approval":
            warnings.append("Some months have no allocation.")
        return data.model_copy(update={"lines": lines_out}), warnings, slots_all

    # --- operations -------------------------------------------------------------------------------

    async def rc4_preview_budget(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4PlanInput, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Preview]:
            await self.guard_departments(
                caller, project_id, [ln.dimensions.department_id for ln in body.lines]
            )
            normalized, warnings, _ = await self.normalize(caller, project_id, body)
            total = sum((calc.dec(x.annual) for x in normalized.lines), Decimal(0))
            payload = normalized.model_dump(mode="json")
            digest, expires = await self.new_preview(caller, project_id, "plan", payload)
            return 200, Rc4Preview(
                normalized=normalized,
                total=calc.text(total),
                warnings=warnings,
                digest=digest,
                expires_at=expires,
            )

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.plan.preview", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _store_lines(
        self,
        caller: ModuleCaller,
        plan: FpnaPlan,
        data: Rc4PlanInput,
        slots_all: list[list[calc.Slot]],
    ) -> None:
        for pos, (line, slots) in enumerate(zip(data.lines, slots_all, strict=True)):
            row = FpnaPlanLine(
                organization_id=plan.organization_id, project_id=plan.project_id, plan_id=plan.id, key=line.key,
                position=pos, department_id=line.dimensions.department_id, cost_center_id=line.dimensions.cost_center_id,
                category_id=line.dimensions.category_id, campaign_id=line.dimensions.campaign_id,
                annual=calc.dec(line.annual), method=line.method,
                basis=line.basis.model_dump(mode="json") if line.basis else None,
            )  # fmt: skip
            self.session.add(row)
            await self.session.flush()
            for s in slots:
                self.session.add(
                    FpnaPlanMonth(
                        organization_id=plan.organization_id,
                        project_id=plan.project_id,
                        plan_id=plan.id,
                        line_id=row.id,
                        month=s.month,
                        baseline=s.amount,
                        weight=s.weight,
                    )  # fmt: skip
                )
        await self.session.flush()

    async def rc4_create_budget(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4Create, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Plan]:
            await self.guard_departments(
                caller, project_id, [ln.dimensions.department_id for ln in body.data.lines]
            )
            normalized, _, slots_all = await self.normalize(caller, project_id, body.data)
            # The digest binds this exact normalized input, so a changed body is refused, not saved.
            await self.use_preview(
                caller, project_id, "plan", normalized.model_dump(mode="json"), body.digest
            )
            await self.assert_open(project_id, calc.fiscal_months(normalized.fiscal_start))
            clash = await self.session.scalar(
                select(FpnaPlan.id).where(
                    FpnaPlan.project_id == project_id, FpnaPlan.fiscal_start == normalized.fiscal_start,
                    FpnaPlan.status.in_(LIVE),
                ).limit(1)
            )  # fmt: skip
            if clash is not None:
                raise DuplicateSourceError(
                    "This fiscal year already has a budget in progress; revise it instead."
                )
            total = sum((calc.dec(x.annual) for x in normalized.lines), Decimal(0))
            plan = FpnaPlan(
                organization_id=caller.organization_id, project_id=project_id, root_id=uuid.uuid4(),
                name=normalized.name, fiscal_start=normalized.fiscal_start, owner_id=normalized.owner_id,
                policy=normalized.policy, total=total, digest=body.digest, created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(plan)
            await self.session.flush()
            plan.root_id = plan.id
            await self._store_lines(caller, plan, normalized, slots_all)
            self.audit(
                caller,
                project_id,
                SOURCE,
                plan.id,
                plan.version,
                "created",
                None,
                [("total", None, calc.text(total))],
            )
            return 201, await self.plan_dto(caller, plan)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.plan.create", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_get_budget(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Plan:
        await self.project(caller, project_id)
        return await self.plan_dto(caller, await self._plan(caller, project_id, id))

    async def rc4_list_budgets(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        fiscal_start: date,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4PlanPage:
        await self.project(caller, project_id)
        stmt = select(FpnaPlan).where(
            FpnaPlan.project_id == project_id,
            FpnaPlan.organization_id == caller.organization_id,
            FpnaPlan.fiscal_start == fiscal_start,
        )
        if status:
            stmt = stmt.where(FpnaPlan.status == status)
        allowed = await self.dept_scope(caller, project_id)
        if allowed is not None:
            stmt = stmt.where(
                ~select(FpnaPlanLine.id)
                .where(
                    FpnaPlanLine.plan_id == FpnaPlan.id,
                    FpnaPlanLine.department_id.notin_(allowed),
                )
                .exists()
            )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaPlan.created_at, FpnaPlan.id, cursor, limit)
            )
        )
        return Rc4PlanPage(
            items=[await self.plan_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_list_versions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4PlanPage:
        await self.project(caller, project_id)
        plan = await self._plan(caller, project_id, id)
        stmt = select(FpnaPlan).where(
            FpnaPlan.project_id == project_id, FpnaPlan.root_id == plan.root_id
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaPlan.created_at, FpnaPlan.id, cursor, limit)
            )
        )
        return Rc4PlanPage(
            items=[await self.plan_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_revise_budget(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Revise,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Plan]:
            prior = await self._plan(caller, project_id, id, lock=True)
            if prior.version != body.expected_version:
                from app.modules.planhub.errors import StaleVersionError

                raise StaleVersionError
            if prior.status not in ("approved", "active"):
                from app.modules.fpna.errors import InvalidTransitionError

                raise InvalidTransitionError(
                    "Only an approved or active budget is revised; edit a draft by replacing it."
                )
            if body.data.fiscal_start != prior.fiscal_start:
                raise UnprocessableError("A revision stays in the same fiscal year.")
            await self.guard_departments(
                caller, project_id, [ln.dimensions.department_id for ln in body.data.lines]
            )
            normalized, _, slots_all = await self.normalize(
                caller, project_id, body.data, own_plan=prior.id
            )
            await self.use_preview(
                caller, project_id, "plan", normalized.model_dump(mode="json"), body.digest
            )
            open_revision = await self.session.scalar(
                select(FpnaPlan.id).where(FpnaPlan.project_id == project_id, FpnaPlan.root_id == prior.root_id, FpnaPlan.status.in_(("draft", "submitted", "returned", "approved")), FpnaPlan.id != prior.id).limit(1)
            )  # fmt: skip
            if open_revision is not None:
                raise DuplicateSourceError("A revision of this budget is already in progress.")
            await self.assert_open(project_id, calc.fiscal_months(prior.fiscal_start))
            total = sum((calc.dec(x.annual) for x in normalized.lines), Decimal(0))
            plan = FpnaPlan(
                organization_id=caller.organization_id, project_id=project_id, root_id=prior.root_id,
                previous_id=prior.id, revision=prior.revision + 1, name=normalized.name,
                fiscal_start=prior.fiscal_start, owner_id=normalized.owner_id, policy=normalized.policy,
                total=total, revision_reason=body.reason, digest=body.digest, created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(plan)
            await self.session.flush()
            await self._store_lines(caller, plan, normalized, slots_all)
            self.audit(
                caller,
                project_id,
                SOURCE,
                plan.id,
                plan.version,
                "revised",
                body.reason,
                [
                    ("total", calc.text(prior.total), calc.text(total)),
                    ("previous_id", None, prior.id),
                ],
            )
            return 201, await self.plan_dto(caller, plan)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.plan.revise.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_act_budget(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Plan]:
            row = await self._plan(caller, project_id, id, lock=True)
            if (
                body.action == "activate"
                and row.status == "approved"
                and row.version == body.expected_version
            ):
                await self._ready_to_activate(row)
            await self.act(
                caller, project_id, row, body, source_type=SOURCE, subject=SubjectType.FPNA_BUDGET,
                action_kind="fpna_budget_review", reference=f"Budget {row.name} {row.fiscal_start:%Y}"[:160],
                needs_activation=True, locked_months=self._plan_months,
                submit_keys=("fpna_budget:submit", "fpna_budget:act"), decide_key="fpna_budget:act",
                policy=await pol.for_plan(self.session, row) if body.action == "submit" else None,
            )  # fmt: skip
            return 200, await self.plan_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.plan.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _plan_months(self, row: FpnaPlan) -> list[date]:
        return calc.fiscal_months(row.fiscal_start)

    async def _ready_to_activate(self, row: FpnaPlan) -> None:
        """Activation replaces the plan that is active for the year (once) and keeps its movements."""
        lines, _ = await self.plan_lines(row.id)
        keys = {ln.key for ln in lines}
        moved = {
            r.line_key
            for r in await self.session.execute(
                select(FpnaAdjustmentLeg.line_key)
                .join(FpnaAdjustment, FpnaAdjustment.id == FpnaAdjustmentLeg.adjustment_id)
                .join(FpnaPlan, FpnaPlan.id == FpnaAdjustmentLeg.plan_id)
                .where(FpnaPlan.root_id == row.root_id, FpnaAdjustment.status == "approved")
                .distinct()
            )
        }
        if lost := moved - keys:
            raise OverAllocatedError(
                f"{len(lost)} line(s) with approved movements are missing from this revision; keep them or move the authority first."
            )
        others = await self.session.scalars(
            select(FpnaPlan)
            .where(
                FpnaPlan.project_id == row.project_id,
                FpnaPlan.fiscal_start == row.fiscal_start,
                FpnaPlan.status == "active",
                FpnaPlan.id != row.id,
            )
            .with_for_update()
        )
        for old in list(others):
            old.status, old.version = "superseded", old.version + 1
        await self.session.flush()

    # --- what has been used -----------------------------------------------------------------------

    async def _mappings(
        self, project_id: uuid.UUID
    ) -> dict[tuple[str, uuid.UUID | None], FpnaSourceMapping]:
        return {
            (m.module, m.key_id): m
            for m in await self.session.scalars(
                select(FpnaSourceMapping).where(FpnaSourceMapping.project_id == project_id)
            )
        }

    @staticmethod
    def _module_of(source_type: str) -> str:
        if source_type.startswith("contractor"):
            return "contractor"
        if source_type in ("payroll_run", "salary_structure"):
            return "payroll"
        return source_type

    async def _incurred(
        self, organization_id: uuid.UUID, obligations: list[Any]
    ) -> dict[tuple[str, uuid.UUID], tuple[date, str | None]]:
        """The month an unpaid obligation belongs to, and its own category, read from its record.

        The outflow adapters date an unpaid amount by when the *cash* is expected: an overdue one is
        moved to the cutoff, and its category becomes ``overdue``. A budget is used when the cost is
        incurred, so utilization must not move with the cutoff of the query (an April bill is April's,
        asked in April, May or December), and an overdue commitment is still a commitment, never
        consumption. Bounded: only the ids the adapters returned for this project, in four queries.
        """
        wanted: dict[str, set[uuid.UUID]] = {}
        for ob in obligations:
            if ob.direction == "out" and not ob.is_cash and ob.category != "actual":
                wanted.setdefault(ob.source_type, set()).add(ob.source_id)
        found: dict[tuple[str, uuid.UUID], tuple[date, str | None]] = {}
        invoices = wanted.get("contractor_invoice", set()) | wanted.get(
            "contractor_retention", set()
        )
        if invoices:
            for r in await self.session.execute(
                text(
                    "SELECT id, period_end, status FROM contractor_invoices WHERE organization_id = :o AND id = ANY(:i)"
                ),
                {"o": organization_id, "i": list(invoices)},
            ):
                base = _INVOICE_BASE.get(r.status)
                found[("contractor_invoice", r.id)] = (r.period_end, base)
                found[("contractor_retention", r.id)] = (r.period_end, "committed")
        if wanted.get("contractor_payment"):
            for r in await self.session.execute(
                text(
                    "SELECT x.id, i.period_end FROM contractor_payments x JOIN contractor_invoices i ON i.id = x.invoice_id AND i.organization_id = x.organization_id WHERE x.organization_id = :o AND x.id = ANY(:i)"
                ),
                {"o": organization_id, "i": list(wanted["contractor_payment"])},
            ):
                found[("contractor_payment", r.id)] = (r.period_end, None)
        if wanted.get("labour_cost"):
            for r in await self.session.execute(
                text(
                    "SELECT id, period FROM labour_cost_entries WHERE organization_id = :o AND id = ANY(:i)"
                ),
                {"o": organization_id, "i": list(wanted["labour_cost"])},
            ):
                found[("labour_cost", r.id)] = (r.period, "committed")
        if wanted.get("payroll_run"):
            for r in await self.session.execute(
                text(
                    "SELECT id, pay_month FROM hrms_pay_runs WHERE organization_id = :o AND id = ANY(:i)"
                ),
                {"o": organization_id, "i": list(wanted["payroll_run"])},
            ):
                found[("payroll_run", r.id)] = (r.pay_month, None)
        return found

    async def used(
        self, project_id: uuid.UUID, organization_id: uuid.UUID, start: date, as_of: date
    ) -> tuple[dict[tuple[tuple[Any, ...], date], calc.Use], int]:
        """Consumed, committed and cleared by (department, cost centre, category, campaign) and month,
        from the outflow adapters. Returns also how many source records no mapping covers.

        Cash counts in the month it moved; an unpaid amount in the month its cost was incurred (see
        ``_incurred``), so the figures of a month do not depend on the date they are asked on."""
        from app.modules.forecast import outflows as fo
        from app.modules.forecast import sources as fs

        out = fs.Loaded()
        await fo.load_outflows(
            self.session,
            organization_id,
            project_id,
            as_of=as_of,
            date_from=start,
            date_to=calc.add_months(as_of, 12),
            since=start,
            out=out,
        )
        await fs._actual_outflows(
            self.session, organization_id, project_id, start, as_of, out, skip=None
        )
        maps = await self._mappings(project_id)
        incurred = await self._incurred(organization_id, out.obligations)
        table: dict[tuple[tuple[Any, ...], date], calc.Use] = {}
        unmapped = 0
        for ob in out.obligations:
            if ob.direction != "out":
                continue
            module = self._module_of(ob.source_type)
            m = maps.get((module, ob.source_id)) or maps.get((module, None))
            if ob.category in ("planned", None) and not ob.is_cash:
                continue  # a budget or an estimate alone is neither spend nor commitment
            category = ob.category
            if ob.is_cash or ob.category == "actual":
                when = ob.actual_on or ob.expected_on or ob.contract_due_on or as_of
            else:
                day, base = incurred.get((ob.source_type, ob.source_id), (None, None))
                when = day or ob.expected_on or ob.contract_due_on or as_of
                category = base or ob.category
            if ob.dims is not None:
                # A procurement line names its own budget line and month: no mapping, and the month
                # is the budget month it was charged to, whatever the cash dates say.
                when = ob.budget_month or when
                key = (ob.dims, date(when.year, when.month, 1))
            elif m is None:
                unmapped += 1
                continue
            else:
                key = (
                    (m.department_id, m.cost_center_id, m.category_id, m.campaign_id),
                    date(when.year, when.month, 1),
                )
            use = table.setdefault(key, calc.Use())
            amount = ob.amount
            if ob.is_cash or category == "actual":
                use.consumed += amount
                use.cleared_cash += amount
            elif category in ("approved", "scheduled", "overdue"):
                use.consumed += amount
                use.unpaid_in_consumed += amount
            elif category in ("committed", "certified"):
                use.open_commitments += amount
            use.sources.append(
                source(
                    module,
                    ob.source_type,
                    ob.source_id,
                    project_id,
                    ob.source_version,
                    ob.explanation or ob.source_type,
                )
            )
        return table, unmapped

    async def applied_legs(
        self, root_ids: set[uuid.UUID]
    ) -> dict[tuple[uuid.UUID, uuid.UUID, date], Decimal]:
        """Approved movements by (plan family, line key, month): they follow the line across revisions."""
        rows = await self.session.execute(
            select(
                FpnaPlan.root_id,
                FpnaAdjustmentLeg.line_key,
                FpnaAdjustmentLeg.month,
                func.sum(FpnaAdjustmentLeg.delta),
            )
            .join(FpnaAdjustment, FpnaAdjustment.id == FpnaAdjustmentLeg.adjustment_id)
            .join(FpnaPlan, FpnaPlan.id == FpnaAdjustmentLeg.plan_id)
            .where(FpnaPlan.root_id.in_(root_ids), FpnaAdjustment.status == "approved")
            .group_by(FpnaPlan.root_id, FpnaAdjustmentLeg.line_key, FpnaAdjustmentLeg.month)
        )
        return {(r[0], r[1], r[2]): r[3] for r in rows}

    async def held_legs(
        self, root_ids: set[uuid.UUID], exclude: uuid.UUID | None = None
    ) -> dict[tuple[uuid.UUID, uuid.UUID, date], Decimal]:
        """Authority a submitted movement would take away: not transferable twice."""
        rows = await self.session.execute(
            select(
                FpnaPlan.root_id,
                FpnaAdjustmentLeg.line_key,
                FpnaAdjustmentLeg.month,
                func.sum(-FpnaAdjustmentLeg.delta),
            )
            .join(FpnaAdjustment, FpnaAdjustment.id == FpnaAdjustmentLeg.adjustment_id)
            .join(FpnaPlan, FpnaPlan.id == FpnaAdjustmentLeg.plan_id)
            .where(
                FpnaPlan.root_id.in_(root_ids),
                FpnaAdjustment.status.in_(("draft", "submitted")),
                FpnaAdjustment.id != (exclude or uuid.UUID(int=0)),
                FpnaAdjustmentLeg.delta < 0,
            )
            .group_by(FpnaPlan.root_id, FpnaAdjustmentLeg.line_key, FpnaAdjustmentLeg.month)
        )
        held = {(r[0], r[1], r[2]): r[3] for r in rows}
        # Expired carried authority is frozen: held back from every movement except a surrender or lapse.
        from app.modules.fpna.models import FpnaCarryBalance

        for b in await self.session.scalars(
            select(FpnaCarryBalance).where(
                FpnaCarryBalance.root_id.in_(root_ids), FpnaCarryBalance.status == "expired"
            )
        ):
            key = (b.root_id, b.line_key, b.destination_month)
            held[key] = held.get(key, Decimal(0)) + b.frozen_amount
        return held

    async def use_rows(
        self,
        project_id: uuid.UUID,
        organization_id: uuid.UUID,
        plans: list[FpnaPlan],
        months: set[date] | None,
        as_of: date,
        exclude_leg_adjustment: uuid.UUID | None = None,
    ) -> list[tuple[FpnaPlan, FpnaPlanLine, date, calc.Use]]:
        """One row per plan line and month: baseline, approved movements and what was used."""
        if not plans:
            return []
        start = min(p.fiscal_start for p in plans)
        spent, _ = await self.used(project_id, organization_id, start, as_of)
        roots = {p.root_id for p in plans}
        legs = await self.applied_legs(roots)
        holds = await self.held_legs(roots, exclude_leg_adjustment)
        out: list[tuple[FpnaPlan, FpnaPlanLine, date, calc.Use]] = []
        for plan in plans:
            lines, by_line = await self.plan_lines(plan.id)
            for ln in lines:
                dims = (ln.department_id, ln.cost_center_id, ln.category_id, ln.campaign_id)
                for m in by_line.get(ln.id, []):
                    if months is not None and m.month not in months:
                        continue
                    s = (
                        spent.get((dims, m.month))
                        or spent.get(((dims[0], dims[1], dims[2], None), m.month))
                        or calc.Use()
                    )
                    use = calc.Use(
                        baseline=m.baseline,
                        adjustment=legs.get((plan.root_id, ln.key, m.month), Decimal(0)),
                        consumed=s.consumed, open_commitments=s.open_commitments,
                        unpaid_in_consumed=s.unpaid_in_consumed, cleared_cash=s.cleared_cash,
                        holds=holds.get((plan.root_id, ln.key, m.month), Decimal(0)), sources=s.sources,
                    )  # fmt: skip
                    out.append((plan, ln, m.month, use))
        return out

    def use_dto(self, plan: FpnaPlan, ln: FpnaPlanLine, month: date, u: calc.Use) -> Rc4Use:
        return Rc4Use(
            plan_id=plan.id, line_key=ln.key,
            dimensions=Rc4Dims(department_id=ln.department_id, cost_center_id=ln.cost_center_id, category_id=ln.category_id, campaign_id=ln.campaign_id),
            month=calc.month_key(month), baseline=calc.text(u.baseline), adjustment=calc.text(u.adjustment),
            revised=calc.text(u.revised), consumed=calc.text(u.consumed), open_commitments=calc.text(u.open_commitments),
            unpaid_in_consumed=calc.text(u.unpaid_in_consumed), cleared_cash=calc.text(u.cleared_cash),
            available=calc.text(u.available), transferable=calc.text(u.transferable), sources=u.sources[:50],
        )  # fmt: skip

    async def _plans_for(
        self,
        caller: ModuleCaller,
        project_ids: list[uuid.UUID],
        plan_id: uuid.UUID | None,
        start: date,
        end: date,
    ) -> list[FpnaPlan]:
        stmt = select(FpnaPlan).where(
            FpnaPlan.project_id.in_(project_ids), FpnaPlan.organization_id == caller.organization_id
        )
        if plan_id is not None:
            stmt = stmt.where(
                FpnaPlan.id == plan_id,
                FpnaPlan.status.in_(
                    ("draft", "submitted", "returned", "approved", "active", "superseded", "closed")
                ),
            )
        else:
            stmt = stmt.where(FpnaPlan.status == "active")
        rows = [
            p
            for p in await self.session.scalars(stmt.order_by(FpnaPlan.fiscal_start, FpnaPlan.id))
            if calc.add_months(p.fiscal_start, 12) > start and p.fiscal_start <= end
        ]
        allowed = await self.dept_scope(caller, project_ids[0])
        if allowed is not None and rows:
            # The same rule as the budget register: a budget with another department's lines is not
            # theirs, so the dashboard and the use of budget never count it either.
            foreign = set(
                await self.session.scalars(
                    select(FpnaPlanLine.plan_id)
                    .where(
                        FpnaPlanLine.plan_id.in_([p.id for p in rows]),
                        FpnaPlanLine.department_id.notin_(allowed),
                    )
                    .distinct()
                )
            )
            rows = [p for p in rows if p.id not in foreign]
        if plan_id is not None and not rows:
            raise NotFoundError("Budget not found.")
        return rows

    async def rc4_list_utilization(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, start: date, end: date, scope: str, plan_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None, cost_center_id: uuid.UUID | None = None, category_id: uuid.UUID | None = None,
        campaign_id: uuid.UUID | None = None, cursor: str | None = None, limit: int = 50,
    ) -> Rc4UsePage:  # fmt: skip
        projects = await self.scope_projects(caller, project_id, scope)
        months = {
            m
            for m in (calc.add_months(date(start.year, start.month, 1), i) for i in range(0, 60))
            if m <= end
        }
        today = await self.today(caller.organization_id, project_id)
        as_of = max(end, today) if end < today else end
        rows: list[tuple[FpnaPlan, FpnaPlanLine, date, calc.Use]] = []
        for pid in projects:
            plans = await self._plans_for(
                caller, [pid], plan_id if pid == project_id else None, start, end
            )
            rows += await self.use_rows(
                pid,
                caller.organization_id,
                plans,
                months,
                min(as_of, today) if end > today else end,
            )
        limit_to = await self.dept_scope(caller, project_id)
        keep = [
            r for r in rows
            if (limit_to is None or r[1].department_id in limit_to)
            and (department_id is None or r[1].department_id == department_id)
            and (cost_center_id is None or r[1].cost_center_id == cost_center_id)
            and (category_id is None or r[1].category_id == category_id)
            and (campaign_id is None or r[1].campaign_id == campaign_id)
        ]  # fmt: skip
        keep.sort(key=lambda r: (r[2], str(r[0].id), str(r[1].key)))
        from app.core.cursor import decode_cursor, encode_cursor

        after = decode_cursor(cursor, 3)
        if after:
            keep = [
                r for r in keep if (r[2].isoformat(), str(r[0].id), str(r[1].key)) > tuple(after)
            ]
        page = keep[:limit]
        nxt = (
            encode_cursor(page[-1][2].isoformat(), page[-1][0].id, page[-1][1].key)
            if len(keep) > limit
            else None
        )
        return Rc4UsePage(items=[self.use_dto(*r) for r in page], next_cursor=nxt)

    async def rc4_list_allocations(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        scope: str,
        fiscal_start: date,
        group: str,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Rc4GroupPage:
        limit = limit or 50
        projects = await self.scope_projects(caller, project_id, scope)
        totals: dict[tuple[uuid.UUID, uuid.UUID | None], dict[str, Decimal]] = {}
        end = calc.add_months(fiscal_start, 11)
        for pid in projects:
            plans = [
                p
                for p in await self._plans_for(caller, [pid], None, fiscal_start, end)
                if p.fiscal_start == fiscal_start
            ]
            for _plan, ln, _m, u in await self.use_rows(
                pid,
                caller.organization_id,
                plans,
                None,
                min(await self.today(caller.organization_id, pid), end),
            ):
                key = (pid, ln.department_id if group == "department" else None)
                t = totals.setdefault(
                    key,
                    {
                        "baseline": Decimal(0),
                        "revised": Decimal(0),
                        "used": Decimal(0),
                        "committed": Decimal(0),
                        "available": Decimal(0),
                    },
                )
                t["baseline"] += u.baseline
                t["revised"] += u.revised
                t["used"] += u.consumed
                t["committed"] += u.open_commitments
                t["available"] += u.available
        items = sorted(totals.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1])))
        from app.core.cursor import decode_cursor, encode_cursor

        after = decode_cursor(cursor, 2)
        if after:
            items = [i for i in items if (str(i[0][0]), str(i[0][1])) > tuple(after)]
        page = items[:limit]
        return Rc4GroupPage(
            items=[
                Rc4Group(
                    project_id=k[0],
                    department_id=k[1],
                    baseline=calc.text(t["baseline"]),
                    revised=calc.text(t["revised"]),
                    used=calc.text(t["used"]),
                    committed=calc.text(t["committed"]),
                    available=calc.text(t["available"]),
                )
                for k, t in page
            ],
            next_cursor=encode_cursor(str(page[-1][0][0]), str(page[-1][0][1]))
            if len(items) > limit
            else None,
        )


# --- what an approval does to a budget -------------------------------------------------------------


async def _apply(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    plan = await session.get(FpnaPlan, binding.source_id, with_for_update=True)
    if plan is None or plan.version != binding.source_version:
        return
    before = plan.status
    plan.status = {"approved": "approved", "returned": "returned", "rejected": "rejected"}[outcome]
    plan.version += 1
    await session.flush()
    base = Rc4Base(session)
    base.write_audit(
        auth,
        client,
        plan.project_id,
        SOURCE,
        plan.id,
        plan.version,
        outcome,
        comment,
        [("status", before, plan.status)],
    )
    await close_action(
        session,
        organization_id=plan.organization_id,
        project_id=plan.project_id,
        kind="fpna_budget_review",
        source_id=plan.id,
        actor_id=auth.actor_id,
    )


register(SOURCE, _apply)
