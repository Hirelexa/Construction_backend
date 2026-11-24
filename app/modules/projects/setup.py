"""How far a new project is set up: what exists, read from the other modules' public interfaces.

Read-only: nothing here writes or commits. Each step is "done" when at least one of its things
exists; the project is complete when every required step is done.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finance import interface as finance
from app.modules.inventory import interface as inventory
from app.modules.projects.schemas import SetupStatus, SetupStep
from app.modules.projects.service import ProjectService


def _count(n: int, one: str, many: str, none: str) -> str:
    if n == 0:
        return none
    return f"{n} {one if n == 1 else many}"


class ProjectSetupService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.projects = ProjectService(session)

    async def status(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> SetupStatus:
        # Raises NotFoundError for a missing project and for another organization's.
        await self.projects.get(organization_id, project_id)
        towers = await inventory.count_towers(self.session, organization_id, project_id)
        flats = await inventory.count_units(self.session, organization_id, project_id)
        bays = await inventory.count_parking_slots(self.session, organization_id, project_id)
        accounts = await finance.count_bank_accounts(self.session, organization_id, project_id)
        plans = await finance.count_payment_plans(self.session, organization_id, project_id)

        def step(
            step_id: str, label: str, required: bool, n: int, one: str, many: str, none: str
        ) -> SetupStep:
            return SetupStep(
                id=step_id,
                label=label,
                required=required,
                done=n > 0,
                detail=_count(n, one, many, none),
            )

        steps = [
            SetupStep(id="project", label="Project details", required=True, done=True, detail=None),
            step("structure", "Towers", True, towers, "tower", "towers", "No towers yet"),
            step("units", "Flats", True, flats, "flat", "flats", "No flats yet"),
            step("parking", "Parking", False, bays, "bay", "bays", "No parking bays yet"),
            step(
                "bank_account",
                "Escrow bank account",
                False,
                accounts,
                "account",
                "accounts",
                "No bank account yet",
            ),
            step(
                "payment_plan", "Payment plan", False, plans, "plan", "plans", "No payment plan yet"
            ),
        ]
        return SetupStatus(
            project_id=project_id,
            complete=all(s.done for s in steps if s.required),
            steps=steps,
        )
