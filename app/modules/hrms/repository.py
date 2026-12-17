"""Data access only: no business rules, no commits.

Every method takes the organization and filters on it; row level security is the second wall.
Reads are projections with the names joined in the same query, so a page is a fixed number of
queries. Projects and users belong to other modules, so they are read by table and column name.
"""

# ruff: noqa: S608, E501  (SQL text: fragments are fixed constants and every value is a bound parameter)

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.models import (
    AttendanceRecord,
    BiometricDevice,
    BiometricEnrolment,
    Candidate,
    Department,
    Employee,
    Position,
    WorkSite,
)

Row = RowMapping


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


EMPLOYEE_SELECT = """
SELECT e.id, e.employee_code, e.full_name, e.email, e.phone, e.designation,
       e.department_id, d.name AS department_name,
       e.manager_id, m.full_name AS manager_name,
       ARRAY(SELECT ep.project_id FROM employee_projects ep
               JOIN projects p ON p.id = ep.project_id AND p.organization_id = ep.organization_id
              WHERE ep.employee_id = e.id AND ep.organization_id = e.organization_id
              ORDER BY lower(p.name), p.id) AS project_ids,
       ARRAY(SELECT p.name FROM employee_projects ep
               JOIN projects p ON p.id = ep.project_id AND p.organization_id = ep.organization_id
              WHERE ep.employee_id = e.id AND ep.organization_id = e.organization_id
              ORDER BY lower(p.name), p.id) AS project_names,
       e.employment_type, e.worker_kind, e.status, e.joined_on, e.exited_on,
       (e.user_id IS NOT NULL) AS has_login,
       e.user_id, u.email AS user_email, mm.role_id AS user_role_id, mr.name AS user_role_name,
       e.address, e.emergency_contact_name,
       e.emergency_contact_phone, e.notes,
       e.date_of_birth, e.gender, e.blood_group, e.personal_email, e.alternate_phone,
       e.permanent_address, e.probation_end_date, e.grade, e.statutory_uan, e.pf_no,
       e.esic_no, e.bank_name, e.bank_ifsc, e.pan_last4, e.bank_account_last4,
       e.created_at
  FROM employees e
  LEFT JOIN departments d ON d.id = e.department_id AND d.organization_id = e.organization_id
  LEFT JOIN employees m ON m.id = e.manager_id AND m.organization_id = e.organization_id
  LEFT JOIN users u ON u.id = e.user_id AND u.organization_id = e.organization_id
  LEFT JOIN module_memberships mm ON mm.account_id = u.account_id
         AND mm.organization_id = u.organization_id AND mm.module_id = 'hrms'
  LEFT JOIN module_roles mr ON mr.id = mm.role_id AND mr.organization_id = mm.organization_id
"""

ATTENDANCE_SELECT = """
SELECT a.id, a.employee_id, e.employee_code, e.full_name AS employee_name, a.work_date,
       a.work_site_id, s.name AS work_site_name, a.check_in_at, a.check_out_at,
       CASE WHEN a.check_out_at IS NULL THEN NULL
            ELSE round((extract(epoch FROM a.check_out_at - a.check_in_at) / 3600.0)::numeric, 2)
       END AS hours,
       a.source, a.in_distance_m, a.out_distance_m, a.note,
       (a.corrected_at IS NOT NULL) AS corrected, a.corrected_reason
  FROM attendance_records a
  JOIN employees e ON e.id = a.employee_id AND e.organization_id = a.organization_id
  LEFT JOIN work_sites s ON s.id = a.work_site_id AND s.organization_id = a.organization_id
"""

POSITION_SELECT = """
SELECT x.id, x.title, x.department_id, d.name AS department_name,
       ARRAY(SELECT pp.project_id FROM position_projects pp
               JOIN projects p ON p.id = pp.project_id AND p.organization_id = pp.organization_id
              WHERE pp.position_id = x.id AND pp.organization_id = x.organization_id
              ORDER BY lower(p.name), p.id) AS project_ids,
       ARRAY(SELECT p.name FROM position_projects pp
               JOIN projects p ON p.id = pp.project_id AND p.organization_id = pp.organization_id
              WHERE pp.position_id = x.id AND pp.organization_id = x.organization_id
              ORDER BY lower(p.name), p.id) AS project_names,
       x.openings, x.employment_type, x.description, x.status,
       x.opened_on, x.closed_on, x.share_token, x.job_boards, x.board_statuses,
       x.application_questions,
       (SELECT count(*) FROM candidates c WHERE c.position_id = x.id
          AND c.organization_id = x.organization_id AND c.stage = 'hired') AS hired,
       (SELECT count(*) FROM candidates c WHERE c.position_id = x.id
          AND c.organization_id = x.organization_id
          AND c.stage NOT IN ('hired', 'rejected')) AS in_pipeline,
       (SELECT count(*) FROM candidates c WHERE c.position_id = x.id
          AND c.organization_id = x.organization_id) AS candidates
  FROM positions x
  JOIN departments d ON d.id = x.department_id AND d.organization_id = x.organization_id
"""

CANDIDATE_SELECT = """
SELECT c.id, c.position_id, x.title AS position_title, d.name AS department_name,
       c.full_name, c.email, c.phone, c.source, c.stage, c.notes, c.answers,
       c.resume_filename,
       (SELECT COALESCE(
            jsonb_agg(
                jsonb_build_object(
                    'question_id', f->>'question_id',
                    'filename', f->>'filename'
                )
            ),
            '[]'::jsonb
        ) FROM jsonb_array_elements(c.file_attachments) f) AS attachment_files,
       c.rejected_reason,
       c.employee_id, c.stage_changed_at, c.created_at
  FROM candidates c
  JOIN positions x ON x.id = c.position_id AND x.organization_id = c.organization_id
  JOIN departments d ON d.id = x.department_id AND d.organization_id = x.organization_id
"""

SITE_SELECT = """
SELECT s.id, s.project_id, p.name AS project_name, s.name, s.latitude, s.longitude,
       s.radius_m, s.is_active, s.qr_token,
       (SELECT count(*) FROM attendance_records a WHERE a.work_site_id = s.id
          AND a.organization_id = s.organization_id AND a.check_out_at IS NULL) AS checked_in_now
  FROM work_sites s
  JOIN projects p ON p.id = s.project_id AND p.organization_id = s.organization_id
"""

DEVICE_SELECT = """
SELECT v.id, v.work_site_id, s.name AS work_site_name, v.name, v.vendor, v.serial_number,
       v.status, v.key_last4, v.last_seen_at,
       (v.last_seen_at IS NOT NULL AND v.last_seen_at > now() - interval '24 hours') AS online,
       (SELECT count(*) FROM biometric_enrolments n WHERE n.device_id = v.id
          AND n.organization_id = v.organization_id) AS enrolled
  FROM biometric_devices v
  JOIN work_sites s ON s.id = v.work_site_id AND s.organization_id = v.organization_id
"""


@dataclass(frozen=True)
class EmployeeFilters:
    q: str | None = None
    status: str | None = None
    department_id: uuid.UUID | None = None
    worker_kind: str | None = None
    project_id: uuid.UUID | None = None
    manager_id: uuid.UUID | None = None


class HrmsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _all(self, sql: str, params: dict[str, Any]) -> list[Row]:
        return list((await self.session.execute(text(sql), params)).mappings().all())

    async def _one(self, sql: str, params: dict[str, Any]) -> Row | None:
        return (await self.session.execute(text(sql), params)).mappings().first()

    async def _scalar(self, sql: str, params: dict[str, Any]) -> Any:
        return await self.session.scalar(text(sql), params)

    # --- other modules' rows ---------------------------------------------------------------

    async def project_exists(self, org: uuid.UUID, project_id: uuid.UUID) -> bool:
        return bool(
            await self._scalar(
                "SELECT 1 FROM projects WHERE id = :id AND organization_id = :org",
                {"id": project_id, "org": org},
            )
        )

    async def projects_exist(self, org: uuid.UUID, project_ids: list[uuid.UUID]) -> bool:
        """True when every id is a project of the organization (an empty list is fine)."""
        if not project_ids:
            return True
        found = await self._scalar(
            "SELECT count(*) FROM projects WHERE organization_id = :org "
            "AND id = ANY(CAST(:ids AS uuid[]))",
            {"org": org, "ids": project_ids},
        )
        return int(found or 0) == len(set(project_ids))

    # --- the projects an employee or a position belongs to ---------------------------------

    async def set_employee_projects(
        self, org: uuid.UUID, employee_id: uuid.UUID, project_ids: list[uuid.UUID]
    ) -> None:
        await self._replace_projects(
            "employee_projects", "employee_id", org, employee_id, project_ids
        )

    async def set_position_projects(
        self, org: uuid.UUID, position_id: uuid.UUID, project_ids: list[uuid.UUID]
    ) -> None:
        await self._replace_projects(
            "position_projects", "position_id", org, position_id, project_ids
        )

    async def position_project_ids(self, org: uuid.UUID, position_id: uuid.UUID) -> list[uuid.UUID]:
        rows = await self._all(
            "SELECT project_id FROM position_projects "
            "WHERE organization_id = :org AND position_id = :id",
            {"org": org, "id": position_id},
        )
        return [r["project_id"] for r in rows]

    async def _replace_projects(
        self,
        table: str,
        column: str,
        org: uuid.UUID,
        owner_id: uuid.UUID,
        project_ids: list[uuid.UUID],
    ) -> None:
        # ``table`` and ``column`` are constants from this class, never from a request.
        params = {"org": org, "owner": owner_id, "ids": list(dict.fromkeys(project_ids))}
        await self.session.execute(
            text(f"DELETE FROM {table} WHERE organization_id = :org AND {column} = :owner"),
            params,
        )
        if params["ids"]:
            await self.session.execute(
                text(
                    f"INSERT INTO {table} (organization_id, {column}, project_id) "
                    "SELECT CAST(:org AS uuid), CAST(:owner AS uuid), unnest(CAST(:ids AS uuid[]))"
                ),
                params,
            )

    async def user(self, org: uuid.UUID, user_id: uuid.UUID) -> Row | None:
        return await self._one(
            "SELECT id, name, email, status FROM users WHERE id = :id AND organization_id = :org",
            {"id": user_id, "org": org},
        )

    async def linkable_users(self, org: uuid.UUID, keep: uuid.UUID | None) -> list[Row]:
        """Active users who are not yet someone's login (``keep`` is the one being edited)."""
        return await self._all(
            "SELECT u.id, u.name, u.email, u.role_id, r.name AS role_name "
            "FROM users u LEFT JOIN roles r ON r.id = u.role_id AND r.organization_id = u.organization_id "
            "WHERE u.organization_id = :org "
            "AND u.status = 'active' AND NOT EXISTS (SELECT 1 FROM employees e "
            "WHERE e.user_id = u.id AND e.organization_id = u.organization_id "
            "AND e.id IS DISTINCT FROM CAST(:keep AS uuid)) ORDER BY u.name",
            {"org": org, "keep": keep},
        )

    # --- departments -----------------------------------------------------------------------

    async def department(self, org: uuid.UUID, department_id: uuid.UUID) -> Department | None:
        return await self.session.scalar(
            select(Department).where(
                Department.id == department_id, Department.organization_id == org
            )
        )

    _DEPARTMENT_SQL = """
        SELECT d.id, d.name, d.code, d.description, d.parent_id, p.name AS parent_name,
               d.head_id, h.full_name AS head_name, d.is_active,
               (SELECT count(*) FROM employees e WHERE e.department_id = d.id
                  AND e.organization_id = d.organization_id AND e.status <> 'exited') AS headcount,
               (SELECT count(*) FROM positions x WHERE x.department_id = d.id
                  AND x.organization_id = d.organization_id AND x.status = 'open') AS open_positions
          FROM departments d
          LEFT JOIN departments p ON p.id = d.parent_id AND p.organization_id = d.organization_id
          LEFT JOIN employees h ON h.id = d.head_id AND h.organization_id = d.organization_id
         WHERE d.organization_id = :org
    """

    async def departments(self, org: uuid.UUID, include_inactive: bool) -> list[Row]:
        extra = "" if include_inactive else " AND d.is_active"
        return await self._all(self._DEPARTMENT_SQL + extra + " ORDER BY d.name", {"org": org})

    async def department_row(self, org: uuid.UUID, department_id: uuid.UUID) -> Row | None:
        return await self._one(
            self._DEPARTMENT_SQL + " AND d.id = :id", {"org": org, "id": department_id}
        )

    async def department_name_taken(
        self, org: uuid.UUID, name: str, except_id: uuid.UUID | None
    ) -> bool:
        return bool(
            await self._scalar(
                "SELECT 1 FROM departments WHERE organization_id = :org AND is_active "
                "AND lower(name) = lower(:name) AND id IS DISTINCT FROM CAST(:id AS uuid)",
                {"org": org, "name": name, "id": except_id},
            )
        )

    async def department_ancestors(
        self, org: uuid.UUID, department_id: uuid.UUID
    ) -> list[uuid.UUID]:
        """The department and every department above it, nearest first (to stop a loop)."""
        rows = await self._all(
            "WITH RECURSIVE up AS (SELECT id, parent_id, 1 AS depth FROM departments "
            "WHERE id = :id AND organization_id = :org "
            "UNION ALL SELECT d.id, d.parent_id, up.depth + 1 FROM departments d "
            "JOIN up ON d.id = up.parent_id WHERE d.organization_id = :org AND up.depth < 50) "
            "SELECT id FROM up",
            {"id": department_id, "org": org},
        )
        return [r["id"] for r in rows]

    async def department_in_use(self, org: uuid.UUID, department_id: uuid.UUID) -> str | None:
        if await self._scalar(
            "SELECT 1 FROM employees WHERE organization_id = :org AND department_id = :id "
            "AND status <> 'exited' LIMIT 1",
            {"org": org, "id": department_id},
        ):
            return "It still has people in it. Move them first."
        if await self._scalar(
            "SELECT 1 FROM departments WHERE organization_id = :org AND parent_id = :id "
            "AND is_active LIMIT 1",
            {"org": org, "id": department_id},
        ):
            return "It still has departments under it."
        if await self._scalar(
            "SELECT 1 FROM positions WHERE organization_id = :org AND department_id = :id "
            "AND status <> 'closed' LIMIT 1",
            {"org": org, "id": department_id},
        ):
            return "It still has open positions. Close them first."
        return None

    async def department_delete_blocker(
        self, org: uuid.UUID, department_id: uuid.UUID
    ) -> str | None:
        if await self._scalar(
            "SELECT 1 FROM employees WHERE organization_id = :org AND department_id = :id LIMIT 1",
            {"org": org, "id": department_id},
        ):
            return (
                "Cannot delete this department because employees are still mapped to it. "
                "Reassign or unassign them first."
            )
        if await self._scalar(
            "SELECT 1 FROM departments WHERE organization_id = :org AND parent_id = :id LIMIT 1",
            {"org": org, "id": department_id},
        ):
            return "Cannot delete this department because sub-departments still point to it."
        if await self._scalar(
            "SELECT 1 FROM positions WHERE organization_id = :org AND department_id = :id LIMIT 1",
            {"org": org, "id": department_id},
        ):
            return "Cannot delete this department because recruitment positions still reference it."
        return None

    # --- employees -------------------------------------------------------------------------

    async def employee(self, org: uuid.UUID, employee_id: uuid.UUID) -> Employee | None:
        return await self.session.scalar(
            select(Employee).where(Employee.id == employee_id, Employee.organization_id == org)
        )

    async def next_employee_number(self, org: uuid.UUID) -> int:
        number = await self._scalar(
            "INSERT INTO employee_counters (organization_id, last_number) VALUES (:org, 1) "
            "ON CONFLICT (organization_id) DO UPDATE "
            "SET last_number = employee_counters.last_number + 1 RETURNING last_number",
            {"org": org},
        )
        return int(number)

    @staticmethod
    def _employee_where(f: EmployeeFilters, *, with_status: bool) -> tuple[str, dict[str, Any]]:
        parts = ["e.organization_id = :org"]
        params: dict[str, Any] = {}
        if f.q:
            parts.append(
                "(e.full_name ILIKE :q OR e.employee_code ILIKE :q OR e.email ILIKE :q "
                "OR e.phone ILIKE :q OR e.designation ILIKE :q)"
            )
            params["q"] = f"%{escape_like(f.q)}%"
        if with_status and f.status:
            parts.append("e.status = :status")
            params["status"] = f.status
        if f.department_id:
            parts.append("e.department_id = :department_id")
            params["department_id"] = f.department_id
        if f.worker_kind:
            parts.append("e.worker_kind = :worker_kind")
            params["worker_kind"] = f.worker_kind
        if f.project_id:
            parts.append(
                "EXISTS (SELECT 1 FROM employee_projects ep WHERE ep.employee_id = e.id "
                "AND ep.organization_id = e.organization_id AND ep.project_id = :project_id)"
            )
            params["project_id"] = f.project_id
        if f.manager_id:
            parts.append("e.manager_id = :manager_id")
            params["manager_id"] = f.manager_id
        return " AND ".join(parts), params

    async def employees(
        self, org: uuid.UUID, f: EmployeeFilters, limit: int, offset: int
    ) -> tuple[list[Row], int, dict[str, int]]:
        where, params = self._employee_where(f, with_status=True)
        params["org"] = org
        rows = await self._all(
            f"{EMPLOYEE_SELECT} WHERE {where} ORDER BY lower(e.full_name), e.employee_code "
            "LIMIT :limit OFFSET :offset",
            {**params, "limit": limit, "offset": offset},
        )
        total = await self._scalar(f"SELECT count(*) FROM employees e WHERE {where}", params)
        where_all, params_all = self._employee_where(f, with_status=False)
        params_all["org"] = org
        counted = await self._all(
            f"SELECT e.status, count(*) AS n FROM employees e WHERE {where_all} GROUP BY e.status",
            params_all,
        )
        counts = {"active": 0, "on_notice": 0, "exited": 0}
        counts.update({str(r["status"]): int(r["n"]) for r in counted})
        return rows, int(total or 0), counts

    async def employee_row(self, org: uuid.UUID, employee_id: uuid.UUID) -> Row | None:
        return await self._one(
            f"{EMPLOYEE_SELECT} WHERE e.organization_id = :org AND e.id = :id",
            {"org": org, "id": employee_id},
        )

    async def employee_for_user(self, org: uuid.UUID, user_id: uuid.UUID) -> Employee | None:
        return await self.session.scalar(
            select(Employee).where(Employee.organization_id == org, Employee.user_id == user_id)
        )

    async def employee_history(
        self, org: uuid.UUID, employee_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        rows = await self._all(
            "SELECT h.id, h.employee_id, h.event_type, h.field_name, h.previous_value, "
            "h.new_value, h.effective_date, h.changed_by, u.name AS changed_by_name, h.created_at "
            "FROM employee_history h "
            "LEFT JOIN users u ON u.id = h.changed_by "
            "WHERE h.organization_id = :org AND h.employee_id = :id "
            "ORDER BY h.created_at DESC",
            {"org": org, "id": employee_id},
        )
        return [dict(r) for r in rows]

    async def reports_to_chain(self, org: uuid.UUID, employee_id: uuid.UUID) -> list[uuid.UUID]:
        """The person and everyone above them, nearest first (to stop a reporting loop)."""
        rows = await self._all(
            "WITH RECURSIVE up AS (SELECT id, manager_id, 1 AS depth FROM employees "
            "WHERE id = :id AND organization_id = :org "
            "UNION ALL SELECT e.id, e.manager_id, up.depth + 1 FROM employees e "
            "JOIN up ON e.id = up.manager_id WHERE e.organization_id = :org AND up.depth < 50) "
            "SELECT id FROM up",
            {"id": employee_id, "org": org},
        )
        return [r["id"] for r in rows]

    async def clear_department_head(self, org: uuid.UUID, employee_id: uuid.UUID) -> None:
        await self.session.execute(
            text(
                "UPDATE departments SET head_id = NULL, updated_at = now() "
                "WHERE organization_id = :org AND head_id = :e"
            ),
            {"org": org, "e": employee_id},
        )

    async def employee_conflicts(
        self, org: uuid.UUID, *, user_id: uuid.UUID | None, except_id: uuid.UUID | None
    ) -> bool:
        if user_id is None:
            return False
        return bool(
            await self._scalar(
                "SELECT 1 FROM employees WHERE organization_id = :org AND user_id = :u "
                "AND id IS DISTINCT FROM CAST(:id AS uuid)",
                {"org": org, "u": user_id, "id": except_id},
            )
        )

    # --- positions and candidates ----------------------------------------------------------

    async def position(self, org: uuid.UUID, position_id: uuid.UUID) -> Position | None:
        return await self.session.scalar(
            select(Position).where(Position.id == position_id, Position.organization_id == org)
        )

    async def positions(
        self, org: uuid.UUID, *, status: str | None, department_id: uuid.UUID | None, q: str | None
    ) -> list[Row]:
        parts = ["x.organization_id = :org"]
        params: dict[str, Any] = {"org": org}
        if status:
            parts.append("x.status = :status")
            params["status"] = status
        if department_id:
            parts.append("x.department_id = :department_id")
            params["department_id"] = department_id
        if q:
            parts.append("x.title ILIKE :q")
            params["q"] = f"%{escape_like(q)}%"
        return await self._all(
            f"{POSITION_SELECT} WHERE {' AND '.join(parts)} "
            "ORDER BY CASE x.status WHEN 'open' THEN 0 WHEN 'on_hold' THEN 1 ELSE 2 END, "
            "x.opened_on DESC, x.title",
            params,
        )

    async def position_row(self, org: uuid.UUID, position_id: uuid.UUID) -> Row | None:
        return await self._one(
            f"{POSITION_SELECT} WHERE x.organization_id = :org AND x.id = :id",
            {"org": org, "id": position_id},
        )

    async def public_position_org_by_token(self, share_token: str) -> uuid.UUID | None:
        raw = await self._scalar(
            "SELECT organization_id FROM positions WHERE share_token = :token",
            {"token": share_token},
        )
        return raw if isinstance(raw, uuid.UUID) else (uuid.UUID(str(raw)) if raw else None)

    async def public_position_by_token(self, share_token: str) -> Row | None:
        return await self._one(
            """
            SELECT x.id, x.organization_id, o.name AS organization_name,
                   x.title, d.name AS department_name,
                   ARRAY(SELECT pp.project_id FROM position_projects pp
                           JOIN projects p ON p.id = pp.project_id
                            AND p.organization_id = pp.organization_id
                          WHERE pp.position_id = x.id AND pp.organization_id = x.organization_id
                          ORDER BY lower(p.name), p.id) AS project_ids,
                   ARRAY(SELECT p.name FROM position_projects pp
                           JOIN projects p ON p.id = pp.project_id
                            AND p.organization_id = pp.organization_id
                          WHERE pp.position_id = x.id AND pp.organization_id = x.organization_id
                          ORDER BY lower(p.name), p.id) AS project_names,
                   x.openings, x.employment_type, x.description, x.status, x.opened_on,
                   x.application_questions
              FROM positions x
              JOIN departments d ON d.id = x.department_id
               AND d.organization_id = x.organization_id
              JOIN organizations o ON o.id = x.organization_id
             WHERE x.share_token = :token
            """,
            {"token": share_token},
        )

    async def hired_count(self, org: uuid.UUID, position_id: uuid.UUID) -> int:
        return int(
            await self._scalar(
                "SELECT count(*) FROM candidates WHERE organization_id = :org "
                "AND position_id = :id AND stage = 'hired'",
                {"org": org, "id": position_id},
            )
            or 0
        )

    async def candidate(self, org: uuid.UUID, candidate_id: uuid.UUID) -> Candidate | None:
        return await self.session.scalar(
            select(Candidate).where(Candidate.id == candidate_id, Candidate.organization_id == org)
        )

    async def candidates(
        self,
        org: uuid.UUID,
        *,
        position_id: uuid.UUID | None,
        stage: str | None,
        q: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Row], int, dict[str, int]]:
        parts = ["c.organization_id = :org"]
        params: dict[str, Any] = {"org": org}
        if position_id:
            parts.append("c.position_id = :position_id")
            params["position_id"] = position_id
        if q:
            parts.append("(c.full_name ILIKE :q OR c.email ILIKE :q OR c.phone ILIKE :q)")
            params["q"] = f"%{escape_like(q)}%"
        where_all = " AND ".join(parts)
        where = where_all
        if stage:
            where += " AND c.stage = :stage"
            params["stage"] = stage
        rows = await self._all(
            f"{CANDIDATE_SELECT} WHERE {where} ORDER BY c.stage_changed_at DESC, c.full_name "
            "LIMIT :limit OFFSET :offset",
            {**params, "limit": limit, "offset": offset},
        )
        total = await self._scalar(f"SELECT count(*) FROM candidates c WHERE {where}", params)
        by_stage_params = {k: v for k, v in params.items() if k != "stage"}
        counted = await self._all(
            f"SELECT c.stage, count(*) AS n FROM candidates c WHERE {where_all} GROUP BY c.stage",
            by_stage_params,
        )
        by_stage = {
            s: 0 for s in ("applied", "screening", "interview", "offer", "hired", "rejected")
        }
        by_stage.update({str(r["stage"]): int(r["n"]) for r in counted})
        return rows, int(total or 0), by_stage

    async def candidate_row(self, org: uuid.UUID, candidate_id: uuid.UUID) -> Row | None:
        return await self._one(
            f"{CANDIDATE_SELECT} WHERE c.organization_id = :org AND c.id = :id",
            {"org": org, "id": candidate_id},
        )

    # --- work sites ------------------------------------------------------------------------

    async def site(self, org: uuid.UUID, site_id: uuid.UUID) -> WorkSite | None:
        return await self.session.scalar(
            select(WorkSite).where(WorkSite.id == site_id, WorkSite.organization_id == org)
        )

    async def site_by_token(self, org: uuid.UUID, token: str) -> WorkSite | None:
        return await self.session.scalar(
            select(WorkSite).where(WorkSite.qr_token == token, WorkSite.organization_id == org)
        )

    async def sites(self, org: uuid.UUID, *, project_id: uuid.UUID | None) -> list[Row]:
        extra = " AND s.project_id = :project_id" if project_id else ""
        return await self._all(
            f"{SITE_SELECT} WHERE s.organization_id = :org{extra} ORDER BY p.name, s.name",
            {"org": org, "project_id": project_id},
        )

    async def site_row(self, org: uuid.UUID, site_id: uuid.UUID) -> Row | None:
        return await self._one(
            f"{SITE_SELECT} WHERE s.organization_id = :org AND s.id = :id",
            {"org": org, "id": site_id},
        )

    async def site_name_taken(
        self, org: uuid.UUID, project_id: uuid.UUID, name: str, except_id: uuid.UUID | None
    ) -> bool:
        return bool(
            await self._scalar(
                "SELECT 1 FROM work_sites WHERE organization_id = :org AND project_id = :p "
                "AND lower(name) = lower(:name) AND id IS DISTINCT FROM CAST(:id AS uuid)",
                {"org": org, "p": project_id, "name": name, "id": except_id},
            )
        )

    # --- attendance ------------------------------------------------------------------------

    async def record(self, org: uuid.UUID, record_id: uuid.UUID) -> AttendanceRecord | None:
        return await self.session.scalar(
            select(AttendanceRecord).where(
                AttendanceRecord.id == record_id, AttendanceRecord.organization_id == org
            )
        )

    async def open_record(self, org: uuid.UUID, employee_id: uuid.UUID) -> AttendanceRecord | None:
        return await self.session.scalar(
            select(AttendanceRecord)
            .where(
                AttendanceRecord.organization_id == org,
                AttendanceRecord.employee_id == employee_id,
                AttendanceRecord.check_out_at.is_(None),
            )
            .with_for_update()
        )

    async def last_touch(self, org: uuid.UUID, employee_id: uuid.UUID) -> datetime | None:
        """The latest time this person checked in or out."""
        value = await self._scalar(
            "SELECT max(greatest(check_in_at, coalesce(check_out_at, check_in_at))) "
            "FROM attendance_records WHERE organization_id = :org AND employee_id = :e",
            {"org": org, "e": employee_id},
        )
        return value  # type: ignore[no-any-return]

    async def overlaps(
        self,
        org: uuid.UUID,
        employee_id: uuid.UUID,
        start: datetime,
        end: datetime | None,
        except_id: uuid.UUID | None,
    ) -> bool:
        """Another record of this person covers part of ``start``..``end`` (``end`` open = now on)."""
        return bool(
            await self._scalar(
                "SELECT 1 FROM attendance_records WHERE organization_id = :org AND employee_id = :e "
                "AND id IS DISTINCT FROM CAST(:x AS uuid) "
                "AND check_in_at < coalesce(CAST(:end AS timestamptz), 'infinity'::timestamptz) "
                "AND coalesce(check_out_at, 'infinity'::timestamptz) > :start LIMIT 1",
                {"org": org, "e": employee_id, "x": except_id, "start": start, "end": end},
            )
        )

    async def record_row(self, org: uuid.UUID, record_id: uuid.UUID) -> Row | None:
        return await self._one(
            f"{ATTENDANCE_SELECT} WHERE a.organization_id = :org AND a.id = :id",
            {"org": org, "id": record_id},
        )

    async def records_for_employee(
        self, org: uuid.UUID, employee_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[Row], int]:
        rows = await self._all(
            f"{ATTENDANCE_SELECT} WHERE a.organization_id = :org AND a.employee_id = :e "
            "ORDER BY a.check_in_at DESC LIMIT :limit OFFSET :offset",
            {"org": org, "e": employee_id, "limit": limit, "offset": offset},
        )
        total = await self._scalar(
            "SELECT count(*) FROM attendance_records a WHERE a.organization_id = :org AND a.employee_id = :e",
            {"org": org, "e": employee_id},
        )
        return rows, int(total or 0)

    async def records_between(
        self,
        org: uuid.UUID,
        start: date,
        end: date,
        *,
        employee_id: uuid.UUID | None,
        site_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Row], int]:
        parts = ["a.organization_id = :org", "a.work_date BETWEEN :start AND :end"]
        params: dict[str, Any] = {"org": org, "start": start, "end": end}
        if employee_id:
            parts.append("a.employee_id = :employee_id")
            params["employee_id"] = employee_id
        if site_id:
            parts.append("a.work_site_id = :site_id")
            params["site_id"] = site_id
        where = " AND ".join(parts)
        rows = await self._all(
            f"{ATTENDANCE_SELECT} WHERE {where} ORDER BY a.check_in_at DESC, e.full_name "
            "LIMIT :limit OFFSET :offset",
            {**params, "limit": limit, "offset": offset},
        )
        total = await self._scalar(
            f"SELECT count(*) FROM attendance_records a WHERE {where}", params
        )
        return rows, int(total or 0)

    async def daily(
        self, org: uuid.UUID, day: date, *, department_id: uuid.UUID | None, q: str | None
    ) -> list[Row]:
        parts = [
            "e.organization_id = :org",
            "e.joined_on <= :day",
            "(e.exited_on IS NULL OR e.exited_on >= :day)",
        ]
        params: dict[str, Any] = {"org": org, "day": day}
        if department_id:
            parts.append("e.department_id = :department_id")
            params["department_id"] = department_id
        if q:
            parts.append("(e.full_name ILIKE :q OR e.employee_code ILIKE :q)")
            params["q"] = f"%{escape_like(q)}%"
        return await self._all(
            f"""
            SELECT e.id AS employee_id, e.employee_code, e.full_name, e.designation,
                   d.name AS department_name, r.record_id, r.work_site_name, r.check_in_at,
                   r.check_out_at, r.hours, r.source, coalesce(r.corrected, false) AS corrected,
                   coalesce(r.is_open, false) AS is_open
              FROM employees e
              LEFT JOIN departments d ON d.id = e.department_id AND d.organization_id = e.organization_id
              LEFT JOIN LATERAL (
                SELECT (array_agg(a.id ORDER BY a.check_in_at))[1] AS record_id,
                       (array_agg(s.name ORDER BY a.check_in_at))[1] AS work_site_name,
                       min(a.check_in_at) AS check_in_at,
                       CASE WHEN bool_or(a.check_out_at IS NULL) THEN NULL
                            ELSE max(a.check_out_at) END AS check_out_at,
                       round((coalesce(sum(extract(epoch FROM a.check_out_at - a.check_in_at))
                              FILTER (WHERE a.check_out_at IS NOT NULL), 0) / 3600.0)::numeric, 2) AS hours,
                       (array_agg(a.source ORDER BY a.check_in_at))[1] AS source,
                       bool_or(a.corrected_at IS NOT NULL) AS corrected,
                       bool_or(a.check_out_at IS NULL) AS is_open
                  FROM attendance_records a
                  LEFT JOIN work_sites s ON s.id = a.work_site_id AND s.organization_id = a.organization_id
                 WHERE a.employee_id = e.id AND a.organization_id = e.organization_id
                   AND a.work_date = :day
              ) r ON true
             WHERE {" AND ".join(parts)}
             ORDER BY lower(e.full_name)
            """,
            params,
        )

    # --- biometrics ------------------------------------------------------------------------

    async def device(self, org: uuid.UUID, device_id: uuid.UUID) -> BiometricDevice | None:
        return await self.session.scalar(
            select(BiometricDevice).where(
                BiometricDevice.id == device_id, BiometricDevice.organization_id == org
            )
        )

    async def device_by_key_hash(self, key_hash: str) -> BiometricDevice | None:
        """Visible only after ``bind_device_hash``: the policy lets a device read just its row."""
        return await self.session.scalar(
            select(BiometricDevice).where(BiometricDevice.key_hash == key_hash)
        )

    async def devices(self, org: uuid.UUID) -> list[Row]:
        return await self._all(
            f"{DEVICE_SELECT} WHERE v.organization_id = :org ORDER BY s.name, v.name", {"org": org}
        )

    async def device_row(self, org: uuid.UUID, device_id: uuid.UUID) -> Row | None:
        return await self._one(
            f"{DEVICE_SELECT} WHERE v.organization_id = :org AND v.id = :id",
            {"org": org, "id": device_id},
        )

    async def serial_taken(self, org: uuid.UUID, serial: str) -> bool:
        return bool(
            await self._scalar(
                "SELECT 1 FROM biometric_devices WHERE organization_id = :org "
                "AND lower(serial_number) = lower(:s)",
                {"org": org, "s": serial},
            )
        )

    async def enrolment(self, org: uuid.UUID, enrolment_id: uuid.UUID) -> BiometricEnrolment | None:
        return await self.session.scalar(
            select(BiometricEnrolment).where(
                BiometricEnrolment.id == enrolment_id, BiometricEnrolment.organization_id == org
            )
        )

    async def enrolment_for_code(
        self, org: uuid.UUID, device_id: uuid.UUID, code: str
    ) -> BiometricEnrolment | None:
        return await self.session.scalar(
            select(BiometricEnrolment).where(
                BiometricEnrolment.organization_id == org,
                BiometricEnrolment.device_id == device_id,
                BiometricEnrolment.device_user_code == code,
            )
        )

    async def enrolments(self, org: uuid.UUID, device_id: uuid.UUID) -> list[Row]:
        return await self._all(
            "SELECT n.id, n.device_id, n.employee_id, e.employee_code, "
            "e.full_name AS employee_name, n.device_user_code, n.enrolled_at "
            "FROM biometric_enrolments n JOIN employees e ON e.id = n.employee_id "
            "AND e.organization_id = n.organization_id "
            "WHERE n.organization_id = :org AND n.device_id = :d ORDER BY e.full_name",
            {"org": org, "d": device_id},
        )

    async def enrolment_row(self, org: uuid.UUID, enrolment_id: uuid.UUID) -> Row | None:
        return await self._one(
            "SELECT n.id, n.device_id, n.employee_id, e.employee_code, "
            "e.full_name AS employee_name, n.device_user_code, n.enrolled_at "
            "FROM biometric_enrolments n JOIN employees e ON e.id = n.employee_id "
            "AND e.organization_id = n.organization_id "
            "WHERE n.organization_id = :org AND n.id = :id",
            {"org": org, "id": enrolment_id},
        )

    async def enrolled_employee(
        self, org: uuid.UUID, device_id: uuid.UUID, employee_id: uuid.UUID
    ) -> bool:
        return bool(
            await self._scalar(
                "SELECT 1 FROM biometric_enrolments WHERE organization_id = :org "
                "AND device_id = :d AND employee_id = :e",
                {"org": org, "d": device_id, "e": employee_id},
            )
        )

    async def punch_exists_near(
        self, org: uuid.UUID, employee_id: uuid.UUID, moment: datetime, seconds: int
    ) -> bool:
        """The device resends: a record already has this moment (within ``seconds``)."""
        return bool(
            await self._scalar(
                "SELECT 1 FROM attendance_records WHERE organization_id = :org AND employee_id = :e "
                "AND (abs(extract(epoch FROM check_in_at - :t)) < CAST(:s AS integer) "
                "OR (check_out_at IS NOT NULL AND abs(extract(epoch FROM check_out_at - :t)) < CAST(:s AS integer))) "
                "LIMIT 1",
                {"org": org, "e": employee_id, "t": moment, "s": seconds},
            )
        )

    # --- dashboard -------------------------------------------------------------------------

    async def count_by(self, sql: str, params: Mapping[str, Any]) -> list[tuple[str, int]]:
        rows = await self._all(sql, dict(params))
        return [(str(r["label"]), int(r["n"])) for r in rows]

    async def scalar_int(self, sql: str, params: Mapping[str, Any]) -> int:
        return int(await self._scalar(sql, dict(params)) or 0)

    async def present_by_day(self, org: uuid.UUID, start: date, end: date) -> Sequence[Row]:
        return await self._all(
            "SELECT work_date AS day, count(DISTINCT employee_id) AS n FROM attendance_records "
            "WHERE organization_id = :org AND work_date BETWEEN :s AND :e GROUP BY work_date",
            {"org": org, "s": start, "e": end},
        )

    async def recent_hires(self, org: uuid.UUID, limit: int) -> list[Row]:
        return await self._all(
            "SELECT e.id, e.employee_code, e.full_name, e.designation, d.name AS department_name, "
            "e.joined_on FROM employees e LEFT JOIN departments d ON d.id = e.department_id "
            "AND d.organization_id = e.organization_id WHERE e.organization_id = :org "
            "AND e.status <> 'exited' ORDER BY e.joined_on DESC, e.created_at DESC LIMIT :limit",
            {"org": org, "limit": limit},
        )
