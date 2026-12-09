"""Demo contract-workforce data for local development (``python -m app.cli seed-hrms-demo``).

Creates trades, one contractor, three verified workers and one active work order with rates, so the
HRMS screens have something to show. Safe to run twice: existing demo data is not duplicated, and
the seeded contractor keeps its intended demo name.
Local use only: it writes straight to the tables, not through the services.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.labour_safety_models import LabourContractor
from app.modules.hrms.models import Employee
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkOrder,
    Trade,
    WorkOrderRate,
)
from app.modules.hrms.workforce_repository import WorkforceRepository
from app.modules.projects.interface import first_project_id

TRADES = (
    ("MASON", "Mason", Decimal("800.00"), Decimal("120.00")),
    ("CARP", "Carpenter", Decimal("850.00"), Decimal("125.00")),
    ("HELPER", "Helper", Decimal("550.00"), Decimal("80.00")),
    ("BAR", "Bar bender", Decimal("820.00"), Decimal("120.00")),
)
WORKERS = (("Ravi Kumar", "MASON"), ("Suresh Patil", "CARP"), ("Imran Shaikh", "HELPER"))


async def seed_hrms_demo(session: AsyncSession, organization_id: uuid.UUID) -> str:
    """Add the demo data to a organization whose tenant is already bound on ``session``."""
    repo = WorkforceRepository(session)
    existing = await session.scalar(
        select(Trade.id).where(Trade.organization_id == organization_id, Trade.code == "MASON")
    )
    if existing is not None:
        contractor = await session.scalar(
            select(LabourContractor).where(
                LabourContractor.organization_id == organization_id,
                LabourContractor.contractor_code == "CT-DEMO",
            )
        )
        if contractor is not None and contractor.name == "Apex Masonry":
            contractor.name = "Anil Verma"
            contractor.contact_person = "Anil Verma"
            await session.commit()
            return (
                "Updated the demo contractor name to Anil Verma. The other demo data is unchanged."
            )
        return "The HRMS demo data is already there. Nothing to do."
    project_id = await first_project_id(session, organization_id)
    if project_id is None:
        return "Create a project first: the demo work order needs one."

    trades: dict[str, Trade] = {}
    for code, name, _, _ in TRADES:
        trades[code] = await repo.add(Trade(organization_id=organization_id, code=code, name=name))

    contractor = await repo.add(
        LabourContractor(
            organization_id=organization_id,
            name="Anil Verma",
            trade="Masonry",
            contact_person="Anil Verma",
            status="active",
            contractor_code="CT-DEMO",
        )
    )
    now = datetime.now(UTC)
    for name, code in WORKERS:
        number = await repo.next_number(organization_id, "worker")
        await repo.add(
            ContractorWorker(
                organization_id=organization_id,
                worker_code=f"W-{number:06d}",
                contractor_id=contractor.id,
                full_name=name,
                trade_id=trades[code].id,
                status="active",
                verified_at=now,
            )
        )
    start = now.date() - timedelta(days=30)
    order = await repo.add(
        ContractorWorkOrder(
            organization_id=organization_id,
            work_order_no="WO-DEMO-1",
            contractor_id=contractor.id,
            project_id=project_id,
            authorised_manpower=10,
            start_date=start,
            max_overtime_hours_per_day=Decimal("4.0"),
            status="active",
        )
    )
    for code, _, daily, overtime in TRADES:
        await repo.add(
            WorkOrderRate(
                organization_id=organization_id,
                work_order_id=order.id,
                trade_id=trades[code].id,
                skill_level="",
                daily_rate=daily,
                overtime_rate=overtime,
                effective_from=start,
            )
        )
    await session.commit()
    return "Added 4 trades, 1 contractor, 3 workers and 1 active work order with rates."


# One sign-in per HRMS role, for trying each portal locally: (email, name, HRMS role key).
DEMO_LOGINS = (
    ("hr.manager@demo.test", "Hema Rao", "hr_manager"),
    ("site.manager@demo.test", "Sanjay Menon", "site_manager"),
    ("contractor@demo.test", "Anil Verma", "contractor"),
    ("employee@demo.test", "Esha Nair", "employee"),
)


async def demo_contractor_id(session: AsyncSession, organization_id: uuid.UUID) -> uuid.UUID | None:
    """The demo contractor a contractor sign-in acts for (None before ``seed-hrms-demo``)."""
    return await session.scalar(
        select(LabourContractor.id).where(
            LabourContractor.organization_id == organization_id,
            LabourContractor.contractor_code == "CT-DEMO",
        )
    )


async def add_demo_employee(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, email: str, name: str
) -> None:
    """Give the Employee sign-in an employee record, so the self-service screens have a person."""
    taken = await session.scalar(
        select(Employee.id).where(
            Employee.organization_id == organization_id, Employee.user_id == user_id
        )
    )
    if taken is not None:
        return
    session.add(
        Employee(
            organization_id=organization_id,
            employee_code="EMP-DEMO-1",
            user_id=user_id,
            full_name=name,
            email=email,
            designation="Site clerk",
            joined_on=datetime.now(UTC).date() - timedelta(days=90),
        )
    )
    await session.flush()
