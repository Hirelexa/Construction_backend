"""Public helpers for other modules to connect accounts with employee records."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.models import Employee
from app.modules.hrms.repository import HrmsRepository

# Same prefix the HRMS service gives employees it creates (EMP-0001, ...).
_CODE_PREFIX = "EMP-"


async def ensure_hrms_employee(
    session: AsyncSession,
    organization_id: uuid.UUID,
    email: str,
    name: str,
    user_id: uuid.UUID,
) -> None:
    """Make someone who joined HRMS (HR, a Site Manager, an employee, ...), by invitation or by
    being given an HRMS role, one of the organization's employees: link the matching employee
    record for ``email`` if there is one, else create one for them, so HR staff are listed on the
    Employees page like everyone else. Never for a contractor's staff. Idempotent; runs in the
    caller's transaction."""
    await link_invited_user(session, organization_id, email, user_id)
    linked = await session.scalar(
        select(Employee.id).where(
            Employee.organization_id == organization_id, Employee.user_id == user_id
        )
    )
    if linked is not None:
        return
    number = await HrmsRepository(session).next_employee_number(organization_id)
    session.add(
        Employee(
            organization_id=organization_id,
            employee_code=f"{_CODE_PREFIX}{number:04d}",
            user_id=user_id,
            full_name=name.strip(),
            email=email.strip().lower() or None,
            joined_on=datetime.now(UTC).date(),
        )
    )
    await session.flush()


async def link_invited_user(
    session: AsyncSession, organization_id: uuid.UUID, email: str, user_id: uuid.UUID
) -> None:
    """Attach ``user_id`` to the matching unlinked non-exited employee for ``email`` if any."""
    normalized = email.strip().lower()
    if not normalized:
        return
    await session.execute(
        text(
            "UPDATE employees SET user_id = :uid, updated_at = now() "
            "WHERE id = ("
            "  SELECT id FROM employees "
            "  WHERE organization_id = :org AND user_id IS NULL "
            "  AND status <> 'exited' AND lower(trim(email)) = :email "
            "  ORDER BY created_at ASC LIMIT 1"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM employees WHERE organization_id = :org AND user_id = :uid"
            ")"
        ),
        {"uid": user_id, "org": organization_id, "email": normalized},
    )


async def contractor_exists(
    session: AsyncSession, organization_id: uuid.UUID, contractor_id: uuid.UUID
) -> bool:
    """Whether the organization has this labour contractor (used to validate an invitation)."""
    found = await session.scalar(
        text("SELECT 1 FROM labour_contractors WHERE id = :id AND organization_id = :org"),
        {"id": contractor_id, "org": organization_id},
    )
    return found is not None


async def link_contractor_user(
    session: AsyncSession,
    organization_id: uuid.UUID,
    account_id: uuid.UUID,
    contractor_id: uuid.UUID,
) -> None:
    """Let ``account_id`` act for the contractor. Idempotent; a revoked link is restored."""
    await session.execute(
        text(
            "INSERT INTO contractor_users "
            "(contractor_id, account_id, organization_id, role, status) "
            "VALUES (:contractor, :account, :org, 'staff', 'active') "
            "ON CONFLICT (contractor_id, account_id) DO UPDATE SET status = 'active'"
        ),
        {"contractor": contractor_id, "account": account_id, "org": organization_id},
    )
