"""A project's planning settings, with the defaults used until someone saves them."""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.planhub.models import PlanningConfiguration


@dataclass(frozen=True)
class PlanningSettings:
    version: int
    currency: str
    reserve: Decimal
    default_plan_id: uuid.UUID | None
    due_days: int
    grace_days: int
    reminder_rules: list[dict[str, object]]
    saved: bool


DEFAULT_REMINDERS: list[dict[str, object]] = [
    {"offset_days": days, "channel": "in_app", "enabled": True}
    for days in (-7, -3, 0, 3, 7, 15, 30)
]


async def load_settings(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> PlanningSettings:
    row = await session.scalar(
        select(PlanningConfiguration).where(
            PlanningConfiguration.organization_id == organization_id,
            PlanningConfiguration.project_id == project_id,
        )
    )
    if row is None:
        return PlanningSettings(
            version=1,
            currency="INR",
            reserve=Decimal("0.00"),
            default_plan_id=None,
            due_days=7,
            grace_days=0,
            reminder_rules=list(DEFAULT_REMINDERS),
            saved=False,
        )
    return PlanningSettings(
        version=row.version,
        currency=row.currency,
        reserve=row.reserve,
        default_plan_id=row.default_plan_id,
        due_days=row.due_days,
        grace_days=row.grace_days,
        reminder_rules=list(row.reminder_rules),
        saved=True,
    )
