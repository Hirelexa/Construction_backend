"""Stored choice values for Planning & Commercial records."""

from enum import StrEnum


class CostType(StrEnum):
    DIRECT = "direct"
    INDIRECT = "indirect"


class FinanceKey(StrEnum):
    CURRENCY = "currency"
    FINANCIAL_YEAR = "financial_year"
    PROJECT_COST_CENTER = "project_cost_center"
    ACCOUNTING_INTEGRATION = "accounting_integration"
    OTHER = "other"


class ConfigScope(StrEnum):
    PROJECT = "project"
    COMPANY = "company"


class ApprovalStatus(StrEnum):
    DRAFT = "draft"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"


class BudgetKind(StrEnum):
    CONCEPT = "concept"
    PRELIMINARY = "preliminary"
    DETAILED = "detailed"
    APPROVED_BASELINE = "approved_baseline"
    REVISED = "revised"
    FORECAST_AT_COMPLETION = "forecast_at_completion"


class BudgetStatus(StrEnum):
    NOT_STARTED = "not_started"
    DRAFT = "draft"
    PENDING = "pending"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    SUPERSEDED = "superseded"


class BaselineStatus(StrEnum):
    DRAFT = "draft"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    SUPERSEDED = "superseded"


class ActivityStatus(StrEnum):
    PLANNED = "planned"
    IN_PROGRESS = "in_progress"
    COMPLETE = "complete"
    ON_HOLD = "on_hold"


class MilestoneStatus(StrEnum):
    PLANNED = "planned"
    ACHIEVED = "achieved"
    DELAYED = "delayed"
    CANCELLED = "cancelled"


class OwnerType(StrEnum):
    DEVELOPER = "developer"
    LANDOWNER = "landowner"
    OTHER = "other"


class AllocationMethod(StrEnum):
    AREA_SHARE = "area_share"
    UNIT_COUNT = "unit_count"
    REVENUE_SHARE = "revenue_share"


DEPENDENCY_TYPES = ("FS", "SS", "FF", "SF")
