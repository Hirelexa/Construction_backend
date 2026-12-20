"""Use cases and transactional rules for Planning & Commercial registers."""

import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.finance import models as finance_models
from app.modules.foundation import models as foundation_models
from app.modules.inventory import models as inventory_models
from app.modules.inventory import planning_models as inventory_planning
from app.modules.inventory import schemas as inventory_schemas
from app.modules.planning import models as m
from app.modules.planning import schemas as s
from app.modules.planning.catalogue import REGISTERS, Register
from app.modules.planning.repository import PlanningRepository
from app.modules.projects import models as project_models
from app.modules.projects.interface import project_exists

NUMBER_ATTEMPTS = 4


def _plain(data: Any) -> dict[str, Any]:
    return {
        key: value.value if isinstance(value, StrEnum) else value
        for key, value in data.model_dump().items()
    }


class PlanningService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = PlanningRepository(session)

    async def _check_project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        if not await project_exists(self.session, organization_id, project_id):
            raise NotFoundError("Project not found.")

    async def _row(
        self, reg: Register, organization_id: uuid.UUID, project_id: uuid.UUID, row_id: uuid.UUID
    ) -> Any:
        row = await self.repo.get(reg, organization_id, project_id, row_id)
        if row is None:
            raise NotFoundError(f"This {reg.label} was not found.")
        return row

    async def list(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        text: str | None,
        status: str | None,
        filters: dict[str, Any],
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Any], int]:
        await self._check_project(organization_id, project_id)
        return await self.repo.search(
            reg,
            organization_id,
            project_id,
            text=text.strip() if text else None,
            status=status,
            filters=filters,
            limit=limit,
            offset=offset,
        )

    async def summary(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.PlanningSummary:
        """Page status (plan rules) and KPI counts for the five Planning & Commercial pages."""
        await self._check_project(organization_id, project_id)
        unit = inventory_models.Unit
        batch = inventory_planning.InventoryBatch
        mortgage = inventory_planning.Mortgage
        mortgage_unit = inventory_planning.MortgageUnit
        config = inventory_models.PriceConfiguration
        component = inventory_models.PriceComponent

        async def count(model: type[Any], *conditions: Any) -> int:
            return int(
                await self.session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(
                        model.organization_id == organization_id,
                        model.project_id == project_id,
                        *conditions,
                    )
                )
                or 0
            )

        # Property Inventory
        units = await count(unit)
        developer_units = await count(unit, unit.allocation == "developer")
        landowner_units = await count(unit, unit.allocation == "landowner")
        other_units = await count(unit, unit.allocation == "other")
        unallocated_units = await count(unit, unit.allocation.is_(None))
        mortgaged_units = await count(unit, unit.is_mortgaged.is_(True))
        batches = await count(batch)
        open_batches = await count(batch, (batch.status != "approved") | (batch.pending_checks > 0))
        # Construction Planning & WBS
        wbs = await count(m.WbsPackage)
        activities = await count(m.ScheduleActivity)
        milestones = await count(m.ScheduleMilestone)
        baselines = await count(m.ScheduleBaseline)
        latest_baseline = await self.session.scalar(
            select(m.ScheduleBaseline.status)
            .where(
                m.ScheduleBaseline.organization_id == organization_id,
                m.ScheduleBaseline.project_id == project_id,
            )
            .order_by(m.ScheduleBaseline.created_at.desc())
            .limit(1)
        )
        # Feasibility & Budget
        versions = await count(m.BudgetVersion)
        lines = await count(m.BudgetLine)
        scenarios = await count(m.FeasibilityScenario)
        approved_baseline_versions = await count(
            m.BudgetVersion,
            m.BudgetVersion.kind == "approved_baseline",
            m.BudgetVersion.status == "approved",
        )
        primary_scenarios = await count(
            m.FeasibilityScenario, m.FeasibilityScenario.is_primary.is_(True)
        )
        # Cost Codes & Finance
        active_codes = await count(m.CostCode, m.CostCode.is_active.is_(True))
        all_codes = await count(m.CostCode)
        root_codes = await count(
            m.CostCode, m.CostCode.is_active.is_(True), m.CostCode.parent_id.is_(None)
        )
        mapped_codes = await count(
            m.CostCode, m.CostCode.is_active.is_(True), m.CostCode.gl_account_code.is_not(None)
        )
        finance_configs = await count(m.FinanceConfiguration)
        unapproved_configs = await count(
            m.FinanceConfiguration, m.FinanceConfiguration.status != "approved"
        )
        # Commercial & Mortgage
        rules = await count(config)
        components_of_active = (
            select(func.count())
            .select_from(component)
            .join(
                config,
                (config.id == component.config_id)
                & (config.organization_id == component.organization_id),
            )
            .where(
                config.organization_id == organization_id,
                config.project_id == project_id,
                config.is_active.is_(True),
            )
        )
        charge_types = int(await self.session.scalar(components_of_active) or 0)
        unapproved_charges = int(
            await self.session.scalar(components_of_active.where(component.status != "approved"))
            or 0
        )
        allocations = await count(m.OwnershipAllocation)
        approved_share = Decimal(
            await self.session.scalar(
                select(func.coalesce(func.sum(m.OwnershipAllocation.share_percent), 0)).where(
                    m.OwnershipAllocation.organization_id == organization_id,
                    m.OwnershipAllocation.project_id == project_id,
                    m.OwnershipAllocation.status == "approved",
                )
            )
            or 0
        )
        unapproved_allocations = await count(
            m.OwnershipAllocation, m.OwnershipAllocation.status != "approved"
        )
        mortgages = await count(mortgage)
        draft_mortgages = await count(mortgage, mortgage.status == "draft")
        mortgage_blocks = int(
            await self.session.scalar(
                select(func.count(func.distinct(mortgage_unit.unit_id)))
                .join(
                    mortgage,
                    (mortgage.id == mortgage_unit.mortgage_id)
                    & (mortgage.organization_id == mortgage_unit.organization_id),
                )
                .where(
                    mortgage_unit.organization_id == organization_id,
                    mortgage_unit.project_id == project_id,
                    mortgage_unit.released_at.is_(None),
                    mortgage.status.in_(("active", "release_pending")),
                )
            )
            or 0
        )

        def page(
            started: bool, records: int, complete: bool, kpis: dict[str, int]
        ) -> s.PlanningPageSummary:
            return s.PlanningPageSummary(
                status="not_started" if not started else "complete" if complete else "in_progress",
                records=records,
                kpis=kpis,
            )

        return s.PlanningSummary(
            property_inventory=page(
                units > 0,
                units + batches,
                unallocated_units == 0 and open_batches == 0,
                {
                    "units": units,
                    "developer_units": developer_units,
                    "landowner_units": landowner_units,
                    "other_units": other_units,
                    "unallocated_units": unallocated_units,
                    "mortgaged_units": mortgaged_units,
                    "batches": batches,
                    "batches_pending": open_batches,
                },
            ),
            construction_planning=page(
                wbs > 0,
                wbs + activities + milestones,
                latest_baseline == "approved",
                {
                    "wbs_packages": wbs,
                    "activities": activities,
                    "milestones": milestones,
                    "baselines": baselines,
                },
            ),
            feasibility_budget=page(
                versions + scenarios > 0,
                versions + lines + scenarios,
                approved_baseline_versions > 0 and primary_scenarios > 0,
                {
                    "budget_versions": versions,
                    "budget_lines": lines,
                    "scenarios": scenarios,
                    "approved_baseline_versions": approved_baseline_versions,
                    "primary_scenarios": primary_scenarios,
                },
            ),
            cost_codes_finance=page(
                all_codes > 0,
                all_codes + finance_configs,
                mapped_codes == active_codes and unapproved_configs == 0,
                {
                    "cost_codes": active_codes,
                    "root_categories": root_codes,
                    "mapped_codes": mapped_codes,
                    "unmapped_codes": active_codes - mapped_codes,
                    "finance_configurations": finance_configs,
                },
            ),
            commercial_mortgage=page(
                rules + allocations + mortgages > 0,
                rules + allocations + mortgages,
                approved_share == 100
                and unapproved_allocations == 0
                and unapproved_charges == 0
                and draft_mortgages == 0,
                {
                    "developer_units": developer_units,
                    "landowner_units": landowner_units,
                    "mortgage_blocks": mortgage_blocks,
                    "charge_types": charge_types,
                    "commercial_rules": rules,
                    "ownership_allocations": allocations,
                    "mortgages": mortgages,
                },
            ),
        )

    async def feasibility_defaults(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.FeasibilityDefaults:
        await self._check_project(organization_id, project_id)
        saleable_area = await self.session.scalar(
            select(func.coalesce(func.sum(inventory_models.Unit.saleable_area), 0)).where(
                inventory_models.Unit.organization_id == organization_id,
                inventory_models.Unit.project_id == project_id,
            )
        )
        versions = await self.session.scalars(
            select(m.BudgetVersion)
            .where(
                m.BudgetVersion.organization_id == organization_id,
                m.BudgetVersion.project_id == project_id,
                m.BudgetVersion.status != "superseded",
            )
            .order_by(m.BudgetVersion.effective_date.desc(), m.BudgetVersion.created_at.desc())
        )
        version = next(iter(versions), None)
        amount = Decimal(0)
        if version:
            lines_total = await self.session.scalar(
                select(func.coalesce(func.sum(m.BudgetLine.amount), 0)).where(
                    m.BudgetLine.organization_id == organization_id,
                    m.BudgetLine.project_id == project_id,
                    m.BudgetLine.budget_version_id == version.id,
                )
            )
            line_count = await self.session.scalar(
                select(func.count(m.BudgetLine.id)).where(
                    m.BudgetLine.organization_id == organization_id,
                    m.BudgetLine.project_id == project_id,
                    m.BudgetLine.budget_version_id == version.id,
                )
            )
            amount = (
                Decimal(lines_total or 0) if line_count else Decimal(version.declared_amount or 0)
            )
        rate = await self.session.scalar(
            select(inventory_models.PriceConfiguration.base_rate_per_sqft)
            .where(
                inventory_models.PriceConfiguration.organization_id == organization_id,
                inventory_models.PriceConfiguration.project_id == project_id,
                inventory_models.PriceConfiguration.is_active.is_(True),
            )
            .order_by(inventory_models.PriceConfiguration.effective_from.desc())
            .limit(1)
        )
        return s.FeasibilityDefaults(
            saleable_area_sqft=Decimal(saleable_area or 0),
            expected_rate=Decimal(rate or 0),
            estimated_cost=amount,
            budget_version_id=version.id if version else None,
        )

    async def seed_cost_codes(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.SeedResult:
        await self._check_project(organization_id, project_id)
        entries = (
            ("1000", "Land & development rights", None, "direct"),
            ("2000", "Statutory approvals", None, "direct"),
            ("3000", "Design & consultancy", None, "direct"),
            ("4000", "Civil construction", None, "direct"),
            ("4100", "Earthwork", "4000", "direct"),
            ("4200", "Foundation", "4000", "direct"),
            ("4300", "Superstructure", "4000", "direct"),
            ("4400", "Masonry", "4000", "direct"),
            ("5000", "MEP works", None, "direct"),
            ("6000", "Finishing", None, "direct"),
            ("7000", "External development", None, "direct"),
            ("8000", "Indirect & overheads", None, "indirect"),
            ("9000", "Marketing & commercial", None, "indirect"),
        )
        existing_rows = await self.session.scalars(
            select(m.CostCode).where(
                m.CostCode.organization_id == organization_id,
                m.CostCode.project_id == project_id,
            )
        )
        existing = {row.code: row for row in existing_rows}
        project_code = await self.session.scalar(
            select(project_models.Project.code).where(
                project_models.Project.id == project_id,
                project_models.Project.organization_id == organization_id,
            )
        )
        created = 0
        for index, (code, name, parent_code, cost_type) in enumerate(entries):
            if code in existing:
                continue
            row = m.CostCode(
                id=uuid.uuid4(),
                organization_id=organization_id,
                project_id=project_id,
                code=code,
                name=name,
                parent_id=existing[parent_code].id
                if parent_code and parent_code in existing
                else None,
                cost_type=cost_type,
                gl_account_code=f"GL-{code}" if index < 10 else None,
                cost_center=project_code,
            )
            self.session.add(row)
            existing[code] = row
            created += 1
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("Standard cost codes conflict with an existing record.") from exc
        return s.SeedResult(created=created, skipped=len(entries) - created)

    async def seed_budget_lines(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, version_id: uuid.UUID
    ) -> s.SeedResult:
        version = await self.session.scalar(
            select(m.BudgetVersion).where(
                m.BudgetVersion.id == version_id,
                m.BudgetVersion.organization_id == organization_id,
                m.BudgetVersion.project_id == project_id,
            )
        )
        if version is None:
            raise NotFoundError("Budget version not found.")
        if version.status in {"approved", "superseded"}:
            raise ConflictError("Lines cannot be added to an approved or superseded budget.")
        entries = (
            ("Land cost", "1000", 45),
            ("Approval cost", "2000", 5),
            ("Design & consultancy", "3000", 8),
            ("Civil construction", "4000", 82),
            ("MEP cost", "5000", 30),
            ("Finishing cost", "6000", 18),
            ("External development", "7000", 9),
            ("Amenities", "7000", 5),
            ("Equipment cost", "8000", 3),
            ("Project overheads", "8000", 5),
            ("Marketing cost", "9000", 3),
            ("Finance cost", "8000", 4),
            ("Contingency", "8000", 3),
        )
        code_rows = await self.session.scalars(
            select(m.CostCode).where(
                m.CostCode.organization_id == organization_id,
                m.CostCode.project_id == project_id,
            )
        )
        codes = {row.code: row.id for row in code_rows}
        if any(code not in codes for _, code, _ in entries):
            raise ConflictError("Seed standard cost codes before seeding budget lines.")
        existing_rows = await self.session.scalars(
            select(m.BudgetLine.category).where(
                m.BudgetLine.organization_id == organization_id,
                m.BudgetLine.project_id == project_id,
                m.BudgetLine.budget_version_id == version_id,
            )
        )
        existing = set(existing_rows.all())
        created = 0
        for index, (category, code, crore) in enumerate(entries):
            if category in existing:
                continue
            self.session.add(
                m.BudgetLine(
                    organization_id=organization_id,
                    project_id=project_id,
                    budget_version_id=version_id,
                    cost_code_id=codes[code],
                    category=category,
                    amount=Decimal(crore) * Decimal(10_000_000),
                    sort_order=index,
                    status="under_review",
                )
            )
            created += 1
        await self.session.commit()
        return s.SeedResult(created=created, skipped=len(entries) - created)

    async def _belongs(
        self, model: type[Any], organization_id: uuid.UUID, project_id: uuid.UUID, row_id: uuid.UUID
    ) -> bool:
        row = await self.session.scalar(
            select(model.id).where(
                model.id == row_id,
                model.organization_id == organization_id,
                model.project_id == project_id,
            )
        )
        return row is not None

    async def _check_parent_chain(
        self,
        model: type[Any],
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        row_id: uuid.UUID | None,
        label: str,
    ) -> None:
        visited: set[uuid.UUID] = set()
        current = parent_id
        while current is not None:
            if current == row_id or current in visited:
                raise UnprocessableError(f"{label} hierarchy cannot contain a cycle.")
            visited.add(current)
            current = await self.session.scalar(
                select(model.parent_id).where(
                    model.id == current,
                    model.organization_id == organization_id,
                    model.project_id == project_id,
                )
            )

    async def _validate_data(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: Any,
        *,
        row_id: uuid.UUID | None,
    ) -> dict[str, Any]:
        values = _plain(data)

        if isinstance(data, s.CostCodeIn):
            parent_id = data.parent_id
            if parent_id and not await self._belongs(
                m.CostCode, organization_id, project_id, parent_id
            ):
                raise UnprocessableError("That parent cost code is not part of this project.")
            if data.expense_head_id:
                exists = await self.session.scalar(
                    select(finance_models.ExpenseHead.id).where(
                        finance_models.ExpenseHead.id == data.expense_head_id,
                        finance_models.ExpenseHead.organization_id == organization_id,
                    )
                )
                if exists is None:
                    raise UnprocessableError("That expense head is not part of this organization.")
            values.pop("parent_id", None)
            if parent_id:
                values["parent_id"] = parent_id
            if parent_id is not None and parent_id == row_id:
                raise UnprocessableError("A cost code cannot be its own parent.")
            await self._check_parent_chain(
                m.CostCode, organization_id, project_id, parent_id, row_id, "Cost code"
            )
            if not data.cost_center:
                values["cost_center"] = await self.session.scalar(
                    select(project_models.Project.code).where(
                        project_models.Project.id == project_id,
                        project_models.Project.organization_id == organization_id,
                    )
                )
        elif isinstance(data, s.FinanceConfigurationIn):
            if data.key == "financial_year" and len(data.value) > 7:
                raise UnprocessableError("Financial year must fit the project's 7-character field.")
        elif isinstance(data, s.WbsPackageIn):
            if data.parent_id and not await self._belongs(
                m.WbsPackage, organization_id, project_id, data.parent_id
            ):
                raise UnprocessableError("That parent WBS package is not part of this project.")
            if data.cost_code_id and not await self._belongs(
                m.CostCode, organization_id, project_id, data.cost_code_id
            ):
                raise UnprocessableError("That cost code is not part of this project.")
            if data.parent_id is not None and data.parent_id == row_id:
                raise UnprocessableError("A WBS package cannot be its own parent.")
            await self._check_parent_chain(
                m.WbsPackage,
                organization_id,
                project_id,
                data.parent_id,
                row_id,
                "WBS package",
            )
        elif isinstance(data, s.ScheduleActivityIn):
            if not await self._belongs(
                m.WbsPackage, organization_id, project_id, data.wbs_package_id
            ):
                raise UnprocessableError("That WBS package is not part of this project.")
            for predecessor in data.predecessors:
                if not await self._belongs(
                    m.ScheduleActivity, organization_id, project_id, predecessor.activity_id
                ):
                    raise UnprocessableError(
                        "Every predecessor must be an activity in this project."
                    )
                if predecessor.activity_id == row_id:
                    raise UnprocessableError("An activity cannot depend on itself.")
            values.pop("predecessors")
        elif isinstance(data, s.ScheduleMilestoneIn):
            if data.linked_activity_id and not await self._belongs(
                m.ScheduleActivity, organization_id, project_id, data.linked_activity_id
            ):
                raise UnprocessableError("That linked activity is not part of this project.")
            if data.construction_milestone_id and not await self._belongs(
                inventory_models.ConstructionMilestone,
                organization_id,
                project_id,
                data.construction_milestone_id,
            ):
                raise UnprocessableError("That construction milestone is not part of this project.")
        elif isinstance(data, s.BudgetLineIn):
            if not await self._belongs(
                m.BudgetVersion, organization_id, project_id, data.budget_version_id
            ):
                raise UnprocessableError("That budget version is not part of this project.")
            if not await self._belongs(m.CostCode, organization_id, project_id, data.cost_code_id):
                raise UnprocessableError("That cost code is not part of this project.")
            version = await self.session.scalar(
                select(m.BudgetVersion).where(m.BudgetVersion.id == data.budget_version_id)
            )
            if version and version.status in {"approved", "superseded"}:
                raise ConflictError("Lines cannot be changed in an approved or superseded budget.")
        elif isinstance(data, s.FeasibilityScenarioIn):
            if data.budget_version_id and not await self._belongs(
                m.BudgetVersion, organization_id, project_id, data.budget_version_id
            ):
                raise UnprocessableError("That budget version is not part of this project.")
            if data.is_primary:
                await self.session.execute(
                    update(m.FeasibilityScenario)
                    .where(
                        m.FeasibilityScenario.organization_id == organization_id,
                        m.FeasibilityScenario.project_id == project_id,
                        m.FeasibilityScenario.id != (row_id or uuid.UUID(int=0)),
                    )
                    .values(is_primary=False)
                )
        elif isinstance(data, s.InventoryBatchIn):
            if data.status == "approved":
                raise UnprocessableError("Run batch validation before approving it.")
            for tower_id in data.tower_ids:
                if not await self._belongs(
                    inventory_models.Tower, organization_id, project_id, tower_id
                ):
                    raise UnprocessableError("Every building must be part of this project.")
            values["tower_ids"] = data.tower_ids
        elif isinstance(data, s.MortgageIn):
            if data.status == "released":
                raise UnprocessableError("Use the release action to release a mortgage.")
            if data.investment_id and not await self._belongs(
                finance_models.Investment, organization_id, project_id, data.investment_id
            ):
                raise UnprocessableError("That investment is not part of this project.")
            if data.legal_risk_id and not await self._belongs(
                foundation_models.LegalRisk, organization_id, project_id, data.legal_risk_id
            ):
                raise UnprocessableError("That legal risk is not part of this project.")
            for unit_id in data.unit_ids:
                if not await self._belongs(
                    inventory_models.Unit, organization_id, project_id, unit_id
                ):
                    raise UnprocessableError("Every mortgaged unit must be part of this project.")
                active_link = await self.session.scalar(
                    select(inventory_planning.MortgageUnit.id).where(
                        inventory_planning.MortgageUnit.organization_id == organization_id,
                        inventory_planning.MortgageUnit.project_id == project_id,
                        inventory_planning.MortgageUnit.unit_id == unit_id,
                        inventory_planning.MortgageUnit.released_at.is_(None),
                        inventory_planning.MortgageUnit.mortgage_id != (row_id or uuid.UUID(int=0)),
                    )
                )
                if active_link is not None:
                    raise ConflictError(
                        "A unit cannot be included in more than one active mortgage."
                    )
            values.pop("unit_ids")
        elif isinstance(data, s.OwnershipAllocationIn):
            other_shares = await self.session.scalar(
                select(func.coalesce(func.sum(m.OwnershipAllocation.share_percent), 0)).where(
                    m.OwnershipAllocation.organization_id == organization_id,
                    m.OwnershipAllocation.project_id == project_id,
                    m.OwnershipAllocation.id != (row_id or uuid.UUID(int=0)),
                )
            )
            if Decimal(other_shares or 0) + data.share_percent > 100:
                raise UnprocessableError("Ownership allocations cannot total more than 100%.")
            if data.status == "approved" and Decimal(other_shares or 0) + data.share_percent != 100:
                raise UnprocessableError(
                    "Ownership allocations must total exactly 100% to approve."
                )
        elif isinstance(data, inventory_schemas.CommercialRuleIn):
            if data.tower_id and not await self._belongs(
                inventory_models.Tower, organization_id, project_id, data.tower_id
            ):
                raise UnprocessableError("That building is not part of this project.")
            values.pop("components")
        return values

    async def create(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: Any,
    ) -> Any:
        await self._check_project(organization_id, project_id)
        values = await self._validate_data(reg, organization_id, project_id, data, row_id=None)
        for _ in range(NUMBER_ATTEMPTS):
            if reg.numbered:
                values["number"] = await self.repo.next_number(
                    reg.model, organization_id, project_id
                )
            row = reg.model(organization_id=organization_id, project_id=project_id, **values)
            self.session.add(row)
            if isinstance(data, s.ScheduleActivityIn):
                await self.session.flush()
                await self._write_dependencies(
                    organization_id, project_id, row.id, data.predecessors
                )
                await self._validate_schedule_graph(organization_id, project_id)
            elif isinstance(data, s.MortgageIn):
                await self.session.flush()
                await self._write_mortgage_units(organization_id, project_id, row.id, data.unit_ids)
            elif isinstance(data, inventory_schemas.CommercialRuleIn):
                await self.session.flush()
                await self._write_commercial_components(organization_id, row.id, data.components)
            if isinstance(data, s.FinanceConfigurationIn) and data.key == "financial_year":
                await self.session.execute(
                    update(project_models.Project)
                    .where(
                        project_models.Project.id == project_id,
                        project_models.Project.organization_id == organization_id,
                    )
                    .values(financial_year=data.value)
                )
            if isinstance(data, s.MortgageIn) and data.status in {"active", "release_pending"}:
                await self._set_mortgage_flags(
                    organization_id, project_id, data.unit_ids, mortgaged=True
                )
            try:
                await self.session.commit()
            except IntegrityError as exc:
                await self.session.rollback()
                if not reg.numbered:
                    raise ConflictError(
                        f"The {reg.label} conflicts with an existing record."
                    ) from exc
                continue
            await self.session.refresh(row)
            return row
        raise ConflictError(f"The {reg.label} could not be added. Try again.")

    async def replace(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        data: Any,
    ) -> Any:
        row = await self._row(reg, organization_id, project_id, row_id)
        if isinstance(row, m.FinanceConfiguration) and row.key != data.key:
            raise ConflictError("A finance configuration key cannot be changed after creation.")
        if (
            isinstance(row, inventory_planning.Mortgage)
            and row.status != "draft"
            and row.status != data.status
        ):
            raise ConflictError("Use the mortgage actions to change a mortgage's status.")
        values = await self._validate_data(reg, organization_id, project_id, data, row_id=row_id)
        if isinstance(data, s.MortgageIn):
            await self._write_mortgage_units(
                organization_id, project_id, row_id, data.unit_ids, replace=True
            )
        elif isinstance(data, inventory_schemas.CommercialRuleIn):
            await self._write_commercial_components(
                organization_id, row_id, data.components, replace=True
            )
        for field, value in values.items():
            setattr(row, field, value)
        if isinstance(data, s.ScheduleActivityIn):
            await self._write_dependencies(
                organization_id, project_id, row_id, data.predecessors, replace=True
            )
            await self._validate_schedule_graph(organization_id, project_id)
        if isinstance(data, s.FinanceConfigurationIn) and data.key == "financial_year":
            await self.session.execute(
                update(project_models.Project)
                .where(
                    project_models.Project.id == project_id,
                    project_models.Project.organization_id == organization_id,
                )
                .values(financial_year=data.value)
            )
        if isinstance(data, s.MortgageIn) and data.status in {"active", "release_pending"}:
            await self._set_mortgage_flags(
                organization_id, project_id, data.unit_ids, mortgaged=True
            )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(f"The {reg.label} conflicts with an existing record.") from exc
        await self.session.refresh(row)
        return row

    async def _write_dependencies(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        activity_id: uuid.UUID,
        predecessors: Sequence[Any],
        *,
        replace: bool = False,
    ) -> None:
        if replace:
            await self.session.execute(
                delete(m.ActivityDependency).where(
                    m.ActivityDependency.organization_id == organization_id,
                    m.ActivityDependency.project_id == project_id,
                    m.ActivityDependency.activity_id == activity_id,
                )
            )
        self.session.add_all(
            [
                m.ActivityDependency(
                    organization_id=organization_id,
                    project_id=project_id,
                    activity_id=activity_id,
                    predecessor_id=item.activity_id,
                    dependency_type=item.dependency_type,
                    lag_days=item.lag_days,
                )
                for item in predecessors
            ]
        )

    async def _validate_schedule_graph(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> None:
        activities = await self.session.scalars(
            select(m.ScheduleActivity).where(
                m.ScheduleActivity.organization_id == organization_id,
                m.ScheduleActivity.project_id == project_id,
            )
        )
        by_id = {activity.id: activity for activity in activities}
        dependencies = await self.session.execute(
            select(
                m.ActivityDependency.activity_id,
                m.ActivityDependency.predecessor_id,
                m.ActivityDependency.dependency_type,
            ).where(
                m.ActivityDependency.organization_id == organization_id,
                m.ActivityDependency.project_id == project_id,
            )
        )
        successors: dict[uuid.UUID, list[uuid.UUID]] = {activity_id: [] for activity_id in by_id}
        indegree = dict.fromkeys(by_id, 0)
        for activity_id, predecessor_id, dependency_type in dependencies:
            if activity_id not in by_id or predecessor_id not in by_id:
                raise UnprocessableError("Every activity dependency must stay in this project.")
            successors[predecessor_id].append(activity_id)
            indegree[activity_id] += 1
            if (
                dependency_type == "FS"
                and by_id[activity_id].planned_start <= by_id[predecessor_id].planned_finish
            ):
                raise UnprocessableError(
                    "A finish-to-start activity cannot start before its predecessor finishes."
                )
        ready = [activity_id for activity_id, degree in indegree.items() if degree == 0]
        visited = 0
        while ready:
            predecessor_id = ready.pop()
            visited += 1
            for successor_id in successors[predecessor_id]:
                indegree[successor_id] -= 1
                if indegree[successor_id] == 0:
                    ready.append(successor_id)
        if visited != len(by_id):
            raise UnprocessableError("Schedule activity dependencies cannot contain a cycle.")

    async def _write_mortgage_units(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        mortgage_id: uuid.UUID,
        unit_ids: Sequence[uuid.UUID],
        *,
        replace: bool = False,
    ) -> None:
        if replace:
            current = await self.session.scalars(
                select(inventory_planning.MortgageUnit.unit_id).where(
                    inventory_planning.MortgageUnit.organization_id == organization_id,
                    inventory_planning.MortgageUnit.project_id == project_id,
                    inventory_planning.MortgageUnit.mortgage_id == mortgage_id,
                )
            )
            if set(current.all()) != set(unit_ids):
                raise ConflictError(
                    "Mortgage unit links cannot be replaced; use the release action."
                )
            return
        self.session.add_all(
            [
                inventory_planning.MortgageUnit(
                    organization_id=organization_id,
                    project_id=project_id,
                    mortgage_id=mortgage_id,
                    unit_id=unit_id,
                )
                for unit_id in unit_ids
            ]
        )

    async def _write_commercial_components(
        self,
        organization_id: uuid.UUID,
        config_id: uuid.UUID,
        components: Sequence[inventory_schemas.CommercialRuleComponentIn],
        *,
        replace: bool = False,
    ) -> None:
        if replace:
            await self.session.execute(
                delete(inventory_models.PriceComponent).where(
                    inventory_models.PriceComponent.organization_id == organization_id,
                    inventory_models.PriceComponent.config_id == config_id,
                )
            )
        used_numbers = {
            component.number for component in components if component.number is not None
        }
        next_number = 1
        rows = []
        for component in components:
            values = component.model_dump()
            if values["number"] is None:
                while next_number in used_numbers:
                    next_number += 1
                values["number"] = next_number
                used_numbers.add(next_number)
            rows.append(
                inventory_models.PriceComponent(
                    organization_id=organization_id,
                    config_id=config_id,
                    **values,
                )
            )
        self.session.add_all(rows)

    async def _set_mortgage_flags(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        unit_ids: Sequence[uuid.UUID],
        *,
        mortgaged: bool,
    ) -> None:
        if unit_ids:
            await self.session.execute(
                update(inventory_models.Unit)
                .where(
                    inventory_models.Unit.organization_id == organization_id,
                    inventory_models.Unit.project_id == project_id,
                    inventory_models.Unit.id.in_(unit_ids),
                )
                .values(is_mortgaged=mortgaged)
            )

    async def delete(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
    ) -> None:
        row = await self._row(reg, organization_id, project_id, row_id)
        if isinstance(row, inventory_planning.Mortgage) and row.status != "draft":
            raise ConflictError("Only a draft mortgage can be deleted.")
        if isinstance(row, m.BudgetVersion) and row.status == "approved":
            raise ConflictError("An approved budget version cannot be deleted.")
        if isinstance(row, m.ScheduleActivity):
            await self.session.execute(
                delete(m.ActivityDependency).where(
                    m.ActivityDependency.organization_id == organization_id,
                    m.ActivityDependency.project_id == project_id,
                    m.ActivityDependency.activity_id == row_id,
                )
            )
        await self.session.delete(row)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                f"This {reg.label} is referenced by other records and cannot be deleted."
            ) from exc

    async def create_baseline(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, data: Any
    ) -> m.ScheduleBaseline:
        await self._check_project(organization_id, project_id)
        row = m.ScheduleBaseline(
            organization_id=organization_id,
            project_id=project_id,
            version=data.version,
            status="draft",
            notes=data.notes,
        )
        self.session.add(row)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("That schedule baseline version already exists.") from exc
        await self.session.refresh(row)
        return row

    async def list_baselines(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> Sequence[m.ScheduleBaseline]:
        await self._check_project(organization_id, project_id)
        rows = await self.session.scalars(
            select(m.ScheduleBaseline)
            .where(
                m.ScheduleBaseline.organization_id == organization_id,
                m.ScheduleBaseline.project_id == project_id,
            )
            .order_by(m.ScheduleBaseline.created_at.desc(), m.ScheduleBaseline.version)
        )
        return list(rows.all())

    async def submit_baseline(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, baseline_id: uuid.UUID
    ) -> m.ScheduleBaseline:
        row = await self.session.scalar(
            select(m.ScheduleBaseline).where(
                m.ScheduleBaseline.id == baseline_id,
                m.ScheduleBaseline.organization_id == organization_id,
                m.ScheduleBaseline.project_id == project_id,
            )
        )
        if row is None:
            raise NotFoundError("Schedule baseline not found.")
        if row.status != "draft":
            raise ConflictError("Only a draft schedule baseline can be submitted.")
        await self._validate_schedule_graph(organization_id, project_id)
        activities = await self.session.scalars(
            select(m.ScheduleActivity)
            .where(
                m.ScheduleActivity.organization_id == organization_id,
                m.ScheduleActivity.project_id == project_id,
            )
            .order_by(m.ScheduleActivity.number)
        )
        milestones = await self.session.scalars(
            select(m.ScheduleMilestone)
            .where(
                m.ScheduleMilestone.organization_id == organization_id,
                m.ScheduleMilestone.project_id == project_id,
            )
            .order_by(m.ScheduleMilestone.number)
        )
        row.snapshot = {
            "activities": [
                {
                    "id": str(item.id),
                    "number": item.number,
                    "name": item.name,
                    "wbs_package_id": str(item.wbs_package_id),
                    "planned_start": item.planned_start.isoformat(),
                    "planned_finish": item.planned_finish.isoformat(),
                    "duration_days": item.duration_days,
                    "status": item.status,
                }
                for item in activities
            ],
            "milestones": [
                {
                    "id": str(item.id),
                    "number": item.number,
                    "name": item.name,
                    "target_date": item.target_date.isoformat(),
                    "status": item.status,
                }
                for item in milestones
            ],
        }
        row.status = "awaiting_approval"
        row.submitted_at = datetime.now(UTC)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def approve_baseline(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        baseline_id: uuid.UUID,
        approver_id: uuid.UUID,
    ) -> m.ScheduleBaseline:
        row = await self.session.scalar(
            select(m.ScheduleBaseline).where(
                m.ScheduleBaseline.id == baseline_id,
                m.ScheduleBaseline.organization_id == organization_id,
                m.ScheduleBaseline.project_id == project_id,
            )
        )
        if row is None:
            raise NotFoundError("Schedule baseline not found.")
        if row.status != "awaiting_approval":
            raise ConflictError("Only a submitted schedule baseline can be approved.")
        await self.session.execute(
            update(m.ScheduleBaseline)
            .where(
                m.ScheduleBaseline.organization_id == organization_id,
                m.ScheduleBaseline.project_id == project_id,
                m.ScheduleBaseline.status == "approved",
            )
            .values(status="superseded")
        )
        row.status = "approved"
        row.approved_at = datetime.now(UTC)
        row.approved_by = approver_id
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def release_mortgage(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        mortgage_id: uuid.UUID,
        data: Any,
    ) -> inventory_planning.Mortgage:
        reg = next(item for item in REGISTERS if item.path == "mortgages")
        row = await self._row(reg, organization_id, project_id, mortgage_id)
        if row.status not in {"active", "release_pending"}:
            raise ConflictError("Only an active mortgage can be released.")
        if row.mortgage_date and data.release_date < row.mortgage_date:
            raise UnprocessableError("Release date cannot be before the mortgage date.")
        active_ids = list(
            (
                await self.session.scalars(
                    select(inventory_planning.MortgageUnit.unit_id).where(
                        inventory_planning.MortgageUnit.organization_id == organization_id,
                        inventory_planning.MortgageUnit.project_id == project_id,
                        inventory_planning.MortgageUnit.mortgage_id == mortgage_id,
                        inventory_planning.MortgageUnit.released_at.is_(None),
                    )
                )
            ).all()
        )
        unit_ids = data.unit_ids or active_ids
        if not unit_ids or not set(unit_ids) <= set(active_ids):
            raise UnprocessableError("Release units must be actively linked to this mortgage.")
        await self.session.execute(
            update(inventory_planning.MortgageUnit)
            .where(
                inventory_planning.MortgageUnit.organization_id == organization_id,
                inventory_planning.MortgageUnit.project_id == project_id,
                inventory_planning.MortgageUnit.mortgage_id == mortgage_id,
                inventory_planning.MortgageUnit.unit_id.in_(unit_ids),
                inventory_planning.MortgageUnit.released_at.is_(None),
            )
            .values(released_at=datetime.now(UTC))
        )
        await self._set_mortgage_flags(organization_id, project_id, unit_ids, mortgaged=False)
        if len(active_ids) == len(unit_ids):
            row.status = "released"
            row.release_date = data.release_date
            row.release_document = data.release_document
        else:
            row.status = "release_pending"
        await self.session.commit()
        await self.session.refresh(row)
        return cast(inventory_planning.Mortgage, row)

    async def validate_inventory_batch(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, batch_id: uuid.UUID
    ) -> inventory_planning.InventoryBatch:
        reg = next(item for item in REGISTERS if item.path == "inventory-batches")
        batch = await self._row(reg, organization_id, project_id, batch_id)
        query = select(inventory_models.Unit).where(
            inventory_models.Unit.organization_id == organization_id,
            inventory_models.Unit.project_id == project_id,
        )
        if batch.tower_ids:
            query = query.where(inventory_models.Unit.tower_id.in_(batch.tower_ids))
        if batch.floor_from is not None:
            query = query.where(inventory_models.Unit.floor >= batch.floor_from)
        if batch.floor_to is not None:
            query = query.where(inventory_models.Unit.floor <= batch.floor_to)
        unit_rows = await self.session.scalars(query)
        units = list(unit_rows.all())
        checks: list[dict[str, Any]] = []

        def add_check(check: str, passed: bool, detail: str) -> None:
            checks.append({"check": check, "passed": passed, "detail": detail})

        add_check(
            "units_present",
            bool(units),
            f"{len(units)} unit(s) are in the selected tower and floor scope.",
        )
        add_check(
            "saleable_area",
            all(unit.saleable_area >= unit.carpet_area for unit in units),
            "Every unit's saleable area must cover its carpet area.",
        )
        assigned = [
            unit for unit in units if unit.allocation in {"developer", "landowner", "other"}
        ]
        add_check(
            "ownership_assigned",
            len(assigned) == len(units) and bool(units),
            f"{len(assigned)} of {len(units)} unit(s) have an ownership allocation.",
        )

        approvals = await self.session.scalars(
            select(m.OwnershipAllocation).where(
                m.OwnershipAllocation.organization_id == organization_id,
                m.OwnershipAllocation.project_id == project_id,
                m.OwnershipAllocation.status == "approved",
            )
        )
        approved_allocations = list(approvals.all())
        developer_share = sum(
            (item.share_percent for item in approved_allocations if item.owner_type == "developer"),
            Decimal(0),
        )
        landowner_share = sum(
            (item.share_percent for item in approved_allocations if item.owner_type == "landowner"),
            Decimal(0),
        )
        expected_developer = int(
            (Decimal(len(units)) * developer_share / 100).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        expected_landowner = int(
            (Decimal(len(units)) * landowner_share / 100).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        actual_developer = sum(unit.allocation == "developer" for unit in units)
        actual_landowner = sum(unit.allocation == "landowner" for unit in units)
        split_valid = bool(approved_allocations) and (
            abs(actual_developer - expected_developer) <= 1
            and abs(actual_landowner - expected_landowner) <= 1
        )
        add_check(
            "approved_allocation_split",
            split_valid,
            f"Developer {actual_developer}/{expected_developer}; "
            f"landowner {actual_landowner}/{expected_landowner}.",
        )

        active_mortgaged = set(
            (
                await self.session.scalars(
                    select(inventory_planning.MortgageUnit.unit_id)
                    .join(
                        inventory_planning.Mortgage,
                        inventory_planning.Mortgage.id
                        == inventory_planning.MortgageUnit.mortgage_id,
                    )
                    .where(
                        inventory_planning.MortgageUnit.organization_id == organization_id,
                        inventory_planning.MortgageUnit.project_id == project_id,
                        inventory_planning.MortgageUnit.released_at.is_(None),
                        inventory_planning.Mortgage.status.in_(("active", "release_pending")),
                    )
                )
            ).all()
        )
        flagged = {unit.id for unit in units if unit.is_mortgaged}
        add_check(
            "mortgage_register",
            flagged <= active_mortgaged,
            f"{len(flagged - active_mortgaged)} mortgaged unit(s) lack an active mortgage record.",
        )

        floor_query = select(foundation_models.FloorConfiguration).where(
            foundation_models.FloorConfiguration.organization_id == organization_id,
            foundation_models.FloorConfiguration.project_id == project_id,
            foundation_models.FloorConfiguration.status == "approved",
            foundation_models.FloorConfiguration.unit_count.is_not(None),
        )
        if batch.tower_ids:
            floor_query = floor_query.where(
                foundation_models.FloorConfiguration.tower_id.in_(batch.tower_ids)
            )
        floors = await self.session.scalars(floor_query)
        expected_by_floor: dict[tuple[uuid.UUID, int], int] = {}
        for floor_config in floors:
            match = re.search(r"\d+", floor_config.name)
            if match:
                expected_by_floor[(floor_config.tower_id, int(match.group()))] = (
                    floor_config.unit_count or 0
                )
        actual_by_floor: dict[tuple[uuid.UUID, int], int] = {}
        for unit in units:
            key = (unit.tower_id, unit.floor)
            actual_by_floor[key] = actual_by_floor.get(key, 0) + 1
        floor_checks = [
            actual_by_floor.get(key, 0) == expected for key, expected in expected_by_floor.items()
        ]
        add_check(
            "floor_configuration",
            bool(floor_checks) and all(floor_checks),
            f"{sum(floor_checks)} of {len(floor_checks)} configured floor count(s) match.",
        )

        known_types = set(
            (
                await self.session.scalars(
                    select(inventory_models.UnitType.id).where(
                        inventory_models.UnitType.organization_id == organization_id,
                        inventory_models.UnitType.project_id == project_id,
                    )
                )
            ).all()
        )
        add_check(
            "unit_types",
            all(unit.unit_type_id in known_types for unit in units) and bool(units),
            "Every generated unit uses a configured unit type.",
        )
        batch.unit_count = len(units)
        batch.pending_checks = sum(not check["passed"] for check in checks)
        batch.validation_result = checks
        batch.validated_at = datetime.now(UTC)
        batch.status = "under_review" if batch.pending_checks else "approved"
        await self.session.commit()
        await self.session.refresh(batch)
        return cast(inventory_planning.InventoryBatch, batch)

    async def _out_data(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row: Any,
    ) -> Any:
        values: dict[str, Any] = {}
        if isinstance(row, m.CostCode):
            values["mapping_status"] = "mapped" if row.gl_account_code else "pending"
            if row.parent_id:
                values["parent_code"] = await self.session.scalar(
                    select(m.CostCode.code).where(m.CostCode.id == row.parent_id)
                )
        elif isinstance(row, m.FinanceConfiguration) and row.key == "financial_year":
            values["value"] = (
                await self.session.scalar(
                    select(project_models.Project.financial_year).where(
                        project_models.Project.id == project_id,
                        project_models.Project.organization_id == organization_id,
                    )
                )
                or row.value
            )
        elif isinstance(row, m.WbsPackage):
            if row.parent_id:
                values["parent_code"] = await self.session.scalar(
                    select(m.WbsPackage.wbs_code).where(m.WbsPackage.id == row.parent_id)
                )
            if row.cost_code_id:
                values["cost_code"] = await self.session.scalar(
                    select(m.CostCode.code).where(m.CostCode.id == row.cost_code_id)
                )
        elif isinstance(row, m.ScheduleActivity):
            values["predecessors"] = await self.repo.activity_predecessors(
                organization_id, project_id, row.id
            )
            values["wbs_code"] = await self.session.scalar(
                select(m.WbsPackage.wbs_code).where(m.WbsPackage.id == row.wbs_package_id)
            )
        elif isinstance(row, m.ScheduleMilestone) and row.linked_activity_id:
            number = await self.session.scalar(
                select(m.ScheduleActivity.number).where(
                    m.ScheduleActivity.id == row.linked_activity_id
                )
            )
            values["linked_activity"] = f"ACT-{number:03d}" if number else None
        elif isinstance(row, m.BudgetVersion):
            amount = await self.session.scalar(
                select(func.coalesce(func.sum(m.BudgetLine.amount), 0)).where(
                    m.BudgetLine.organization_id == organization_id,
                    m.BudgetLine.project_id == project_id,
                    m.BudgetLine.budget_version_id == row.id,
                )
            )
            count = await self.session.scalar(
                select(func.count(m.BudgetLine.id)).where(
                    m.BudgetLine.organization_id == organization_id,
                    m.BudgetLine.project_id == project_id,
                    m.BudgetLine.budget_version_id == row.id,
                )
            )
            values.update(
                amount=amount if count else row.declared_amount,
                line_count=count or 0,
            )
        elif isinstance(row, m.BudgetLine):
            values["version_code"] = await self.session.scalar(
                select(m.BudgetVersion.code).where(m.BudgetVersion.id == row.budget_version_id)
            )
            values["cost_code"] = await self.session.scalar(
                select(m.CostCode.code).where(m.CostCode.id == row.cost_code_id)
            )
        elif isinstance(row, m.OwnershipAllocation):
            unit = inventory_models.Unit
            mine = (unit.organization_id == organization_id, unit.project_id == project_id)
            linked = await self.session.scalar(
                select(func.count())
                .select_from(unit)
                .where(*mine, unit.ownership_allocation_id == row.id)
            )
            if not linked:
                same_type = select(m.OwnershipAllocation.id).where(
                    m.OwnershipAllocation.organization_id == organization_id,
                    m.OwnershipAllocation.project_id == project_id,
                    m.OwnershipAllocation.owner_type == row.owner_type,
                )
                any_linked = await self.session.scalar(
                    select(func.count())
                    .select_from(unit)
                    .where(*mine, unit.ownership_allocation_id.in_(same_type))
                )
                if not any_linked:
                    linked = await self.session.scalar(
                        select(func.count())
                        .select_from(unit)
                        .where(*mine, unit.allocation == row.owner_type)
                    )
            values["unit_count"] = int(linked or 0)
        elif isinstance(row, inventory_planning.Mortgage):
            links = await self.repo.linked_mortgage_units(organization_id, project_id, row.id)
            values["unit_ids"] = [link.unit_id for link in links]
            values["unit_count"] = len(links)
            towers = await self.session.scalars(
                select(inventory_models.Tower.name)
                .join(
                    inventory_models.Unit,
                    (inventory_models.Unit.tower_id == inventory_models.Tower.id)
                    & (
                        inventory_models.Unit.organization_id
                        == inventory_models.Tower.organization_id
                    ),
                )
                .where(
                    inventory_models.Unit.organization_id == organization_id,
                    inventory_models.Unit.project_id == project_id,
                    inventory_models.Unit.id.in_(values["unit_ids"]),
                )
                .distinct()
                .order_by(inventory_models.Tower.name)
            )
            names = ", ".join(f"Tower {name}" for name in towers.all())
            noun = "unit" if len(links) == 1 else "units"
            values["unit_scope"] = (
                f"{names} \u2022 {len(links)} {noun}" if names else f"{len(links)} {noun}"
            )
        elif isinstance(row, inventory_models.PriceConfiguration):
            components = await self.session.scalars(
                select(inventory_models.PriceComponent)
                .where(
                    inventory_models.PriceComponent.organization_id == organization_id,
                    inventory_models.PriceComponent.config_id == row.id,
                )
                .order_by(inventory_models.PriceComponent.sort_order)
            )
            values["components"] = list(components.all())
        return row, values

    async def output(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row: Any,
    ) -> dict[str, Any]:
        _, values = await self._out_data(reg, organization_id, project_id, row)
        output = {
            column.key: getattr(row, column.key)
            for column in row.__table__.columns
            if column.key not in {"organization_id", "project_id"}
        }
        output.update(values)
        return output
