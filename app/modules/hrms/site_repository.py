"""Tenant-scoped queries for attendance and muster rolls (never commits)."""

import uuid
from collections.abc import Sequence
from datetime import date

from sqlalchemy import RowMapping, delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.labour_safety_models import MusterRoll
from app.modules.hrms.site_models import MusterRollLine, SiteAssignment, WorkerAttendance


class SiteRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def muster(self, org: uuid.UUID, muster_id: uuid.UUID) -> MusterRoll | None:
        return await self.session.scalar(
            select(MusterRoll).where(
                MusterRoll.id == muster_id,
                MusterRoll.organization_id == org,
                MusterRoll.source == "generated",
            )
        )

    async def existing_muster(
        self, org: uuid.UUID, work_order_id: uuid.UUID, work_date: date, shift_id: uuid.UUID
    ) -> MusterRoll | None:
        return await self.session.scalar(
            select(MusterRoll).where(
                MusterRoll.organization_id == org,
                MusterRoll.source == "generated",
                MusterRoll.work_order_id == work_order_id,
                MusterRoll.work_date == work_date,
                MusterRoll.shift_id == shift_id,
            )
        )

    async def attendance_for_roll(
        self,
        org: uuid.UUID,
        work_order_id: uuid.UUID,
        work_date: date,
        shift_id: uuid.UUID,
    ) -> Sequence[WorkerAttendance]:
        rows = await self.session.scalars(
            select(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == org,
                WorkerAttendance.work_order_id == work_order_id,
                WorkerAttendance.work_date == work_date,
                WorkerAttendance.shift_id == shift_id,
                WorkerAttendance.state == "recorded",
                WorkerAttendance.muster_roll_id.is_(None),
            )
            .order_by(WorkerAttendance.attendance_code)
        )
        return rows.all()

    async def attendance_of_roll(
        self, org: uuid.UUID, muster_id: uuid.UUID
    ) -> Sequence[WorkerAttendance]:
        rows = await self.session.scalars(
            select(WorkerAttendance).where(
                WorkerAttendance.organization_id == org,
                WorkerAttendance.muster_roll_id == muster_id,
            )
        )
        return rows.all()

    async def lines(self, org: uuid.UUID, muster_id: uuid.UUID) -> Sequence[MusterRollLine]:
        rows = await self.session.scalars(
            select(MusterRollLine)
            .where(
                MusterRollLine.organization_id == org, MusterRollLine.muster_roll_id == muster_id
            )
            .order_by(MusterRollLine.worker_code)
        )
        return rows.all()

    async def drop_lines_and_unlink(self, org: uuid.UUID, muster_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(MusterRollLine).where(
                MusterRollLine.organization_id == org, MusterRollLine.muster_roll_id == muster_id
            )
        )
        await self.session.execute(
            update(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == org,
                WorkerAttendance.muster_roll_id == muster_id,
            )
            .values(muster_roll_id=None, state="recorded", verified_by=None, verified_at=None)
        )

    # ---- who works where --------------------------------------------------------------------

    async def assignments(self, org: uuid.UUID) -> Sequence[RowMapping]:
        result = await self.session.execute(
            text(
                """
                SELECT a.id, a.account_id, u.name AS person_name, u.email AS person_email,
                       a.project_id, p.name AS project_name, a.work_site_id,
                       w.name AS work_site_name, a.role, a.status, a.valid_from, a.valid_to
                  FROM site_assignments a
                  JOIN users u ON u.account_id = a.account_id
                               AND u.organization_id = a.organization_id
                  JOIN projects p ON p.id = a.project_id AND p.organization_id = a.organization_id
                  LEFT JOIN work_sites w ON w.id = a.work_site_id
                                        AND w.organization_id = a.organization_id
                 WHERE a.organization_id = :org AND a.status = 'active'
                 ORDER BY lower(u.name), lower(p.name), a.id
                """
            ),
            {"org": org},
        )
        return result.mappings().all()

    async def assignment_people(self, org: uuid.UUID) -> Sequence[RowMapping]:
        """People whose HRMS role can record attendance (so custom roles count too)."""
        result = await self.session.execute(
            text(
                """
                SELECT u.account_id, u.name, u.email
                  FROM module_memberships mm
                  JOIN users u ON u.account_id = mm.account_id
                              AND u.organization_id = mm.organization_id
                 WHERE mm.organization_id = :org AND mm.module_id = 'hrms'
                   AND mm.status = 'active' AND u.status = 'active'
                   AND EXISTS (SELECT 1 FROM module_role_permissions rp
                                WHERE rp.role_id = mm.role_id
                                  AND rp.permission = 'hrms:attendance_record')
                 ORDER BY lower(u.name), u.account_id
                """
            ),
            {"org": org},
        )
        return result.mappings().all()

    async def assignment_projects(self, org: uuid.UUID) -> Sequence[RowMapping]:
        result = await self.session.execute(
            text(
                "SELECT id, name FROM projects"
                " WHERE organization_id = :org ORDER BY lower(name), id"
            ),
            {"org": org},
        )
        return result.mappings().all()

    async def assignment_sites(self, org: uuid.UUID) -> Sequence[RowMapping]:
        result = await self.session.execute(
            text(
                "SELECT id, project_id, name FROM work_sites"
                " WHERE organization_id = :org AND is_active ORDER BY lower(name), id"
            ),
            {"org": org},
        )
        return result.mappings().all()

    async def get_assignment(
        self, org: uuid.UUID, assignment_id: uuid.UUID
    ) -> SiteAssignment | None:
        return await self.session.scalar(
            select(SiteAssignment).where(
                SiteAssignment.id == assignment_id, SiteAssignment.organization_id == org
            )
        )

    async def active_assignment_exists(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        project_id: uuid.UUID,
        work_site_id: uuid.UUID | None,
        role: str,
    ) -> bool:
        found = await self.session.scalar(
            select(SiteAssignment.id).where(
                SiteAssignment.organization_id == org,
                SiteAssignment.account_id == account_id,
                SiteAssignment.project_id == project_id,
                SiteAssignment.work_site_id.is_(None)
                if work_site_id is None
                else SiteAssignment.work_site_id == work_site_id,
                SiteAssignment.role == role,
                SiteAssignment.status == "active",
            )
        )
        return found is not None
