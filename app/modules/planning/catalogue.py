"""Planning & Commercial register definitions consumed by the shared CRUD routes."""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from app.modules.inventory import models as inventory_models
from app.modules.inventory import schemas as inventory_schemas
from app.modules.inventory.planning_models import InventoryBatch, Mortgage
from app.modules.planning import models as m
from app.modules.planning import schemas as s


@dataclass(frozen=True)
class Register:
    path: str
    label: str
    model: type[Any]
    data_in: type[BaseModel]
    data_out: type[BaseModel]
    search: tuple[str, ...]
    status: str | None
    numbered: bool = False
    # List order (column names); newest first when empty.
    order: tuple[str, ...] = ()


REGISTERS = (
    Register(
        "inventory-batches",
        "inventory batch",
        InventoryBatch,
        s.InventoryBatchIn,
        s.InventoryBatchOut,
        ("scope_label", "source_baseline"),
        "status",
        True,
    ),
    Register(
        "wbs-packages",
        "work package",
        m.WbsPackage,
        s.WbsPackageIn,
        s.WbsPackageOut,
        ("wbs_code", "name", "owner"),
        "status",
        True,
        ("sort_order", "wbs_code"),
    ),
    Register(
        "schedule-activities",
        "schedule activity",
        m.ScheduleActivity,
        s.ScheduleActivityIn,
        s.ScheduleActivityOut,
        ("name", "responsible_person"),
        "status",
        True,
    ),
    Register(
        "schedule-milestones",
        "schedule milestone",
        m.ScheduleMilestone,
        s.ScheduleMilestoneIn,
        s.ScheduleMilestoneOut,
        ("name", "owner"),
        "status",
        True,
    ),
    Register(
        "budget-lines",
        "budget line",
        m.BudgetLine,
        s.BudgetLineIn,
        s.BudgetLineOut,
        ("category", "responsible_person"),
        "status",
    ),
    Register(
        "budget-versions",
        "budget version",
        m.BudgetVersion,
        s.BudgetVersionIn,
        s.BudgetVersionOut,
        ("code", "name", "purpose"),
        "status",
    ),
    Register(
        "feasibility-scenarios",
        "feasibility scenario",
        m.FeasibilityScenario,
        s.FeasibilityScenarioIn,
        s.FeasibilityScenarioOut,
        ("name",),
        None,
    ),
    Register(
        "cost-codes",
        "cost code",
        m.CostCode,
        s.CostCodeIn,
        s.CostCodeOut,
        ("code", "name", "gl_account_code"),
        None,
        order=("sort_order", "code"),
    ),
    Register(
        "finance-configurations",
        "finance configuration",
        m.FinanceConfiguration,
        s.FinanceConfigurationIn,
        s.FinanceConfigurationOut,
        ("label", "value", "owner"),
        "status",
        True,
    ),
    Register(
        "ownership-allocations",
        "ownership allocation",
        m.OwnershipAllocation,
        s.OwnershipAllocationIn,
        s.OwnershipAllocationOut,
        ("name", "agreement_reference"),
        "status",
        True,
    ),
    Register(
        "mortgages",
        "mortgage",
        Mortgage,
        s.MortgageIn,
        s.MortgageOut,
        ("purpose", "lender", "agreement_number"),
        "status",
        True,
    ),
    Register(
        "commercial-rules",
        "commercial rule",
        inventory_models.PriceConfiguration,
        inventory_schemas.CommercialRuleIn,
        inventory_schemas.CommercialRuleOut,
        (),
        None,
    ),
)
