"""Who may see and change which site data.

HR (any of ``UNRESTRICTED_PERMISSIONS``) sees every project. Everyone else sees only the
projects and sites they hold an active ``site_assignments`` row for. A null ``work_site_id`` on an
assignment means every site of that project.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.hrms.site_models import SiteAssignment
from app.modules.hrms.workforce_models import ContractorUser

UNRESTRICTED_PERMISSIONS = (
    "hrms:attendance_audit",
    "hrms:manage",
    "hrms:worker_verify",
    "hrms:muster_verify",
    "hrms:wage_manage",
    "hrms:invoice_verify_records",
)


@dataclass(frozen=True)
class SiteScope:
    """``None`` for ``grants`` means unrestricted. Otherwise (project_id, work_site_id or None)."""

    grants: frozenset[tuple[uuid.UUID, uuid.UUID | None]] | None

    @property
    def unrestricted(self) -> bool:
        return self.grants is None

    def project_ids(self) -> set[uuid.UUID] | None:
        if self.grants is None:
            return None
        return {project_id for project_id, _ in self.grants}

    def allows(self, project_id: uuid.UUID, work_site_id: uuid.UUID | None = None) -> bool:
        if self.grants is None:
            return True
        return any(
            granted_project == project_id
            and (granted_site is None or work_site_id is None or granted_site == work_site_id)
            for granted_project, granted_site in self.grants
        )

    def require(self, project_id: uuid.UUID, work_site_id: uuid.UUID | None = None) -> None:
        if not self.allows(project_id, work_site_id):
            raise ForbiddenError


async def site_scope(session: AsyncSession, caller: ModuleCaller) -> SiteScope:
    if any(caller.can(key) for key in UNRESTRICTED_PERMISSIONS):
        return SiteScope(None)
    today = datetime.now(UTC).date()
    rows = await session.execute(
        select(SiteAssignment.project_id, SiteAssignment.work_site_id).where(
            SiteAssignment.organization_id == caller.organization_id,
            SiteAssignment.account_id == caller.account_id,
            SiteAssignment.status == "active",
            SiteAssignment.valid_from <= today,
            or_(SiteAssignment.valid_to.is_(None), SiteAssignment.valid_to >= today),
        )
    )
    return SiteScope(frozenset((project_id, site_id) for project_id, site_id in rows))


HR_BILLING_PERMISSIONS = ("hrms:manage", "hrms:invoice_verify_records", "hrms:wage_manage")


async def contractor_scope(session: AsyncSession, caller: ModuleCaller) -> set[uuid.UUID] | None:
    """The contractors whose data the caller may see: ``None`` for HR (every contractor), the
    contractors they are linked to for a contractor user (possibly none), ``None`` for anyone else
    (their project scope still applies)."""
    if any(caller.can(key) for key in HR_BILLING_PERMISSIONS):
        return None
    if not any(caller.can(key) for key in ("hrms:invoice_submit", "hrms:worker_submit")):
        return None
    rows = await session.scalars(
        select(ContractorUser.contractor_id).where(
            ContractorUser.organization_id == caller.organization_id,
            ContractorUser.account_id == caller.account_id,
            ContractorUser.status == "active",
        )
    )
    return set(rows.all())
