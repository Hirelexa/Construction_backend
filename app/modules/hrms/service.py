"""Departments, employees and recruitment: the rules, in one place.

A department sits under at most one other (never under its own sub-department) and is named once
among the active ones. An employee has a code (``EMP-0001``), may be someone's login, and leaves
through a status change that records the day. Recruitment turns a position into candidates, and a
hired candidate becomes an employee in the same step.
"""

import base64
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.mailer import Email
from app.db.tenancy import bind_position_token, bind_tenant
from app.modules.auth.dependencies import AuthContext, ClientInfo, ensure_org_or_module_head
from app.modules.auth.invitations import InvitationService
from app.modules.auth.service import AuditContext
from app.modules.hrms.base import HrmsBase
from app.modules.hrms.models import Candidate, Department, Employee, EmployeeHistory, Position
from app.modules.hrms.repository import EmployeeFilters, Row
from app.modules.hrms.schemas import (
    CandidateCreate,
    CandidateHire,
    CandidateOut,
    CandidatePage,
    CandidateStageChange,
    CandidateUpdate,
    DepartmentCreate,
    DepartmentOut,
    DepartmentUpdate,
    EmployeeCreate,
    EmployeeDetail,
    EmployeeHistoryOut,
    EmployeePage,
    EmployeeRevealResponse,
    EmployeeRow,
    EmployeeStatusChange,
    EmployeeUpdate,
    LinkableUser,
    PositionCreate,
    PositionOut,
    PositionUpdate,
    PublicApplyResponse,
    PublicCandidateApply,
    PublicPositionRead,
)
from app.modules.hrms.sealed import FieldVault, SealedError

CODE_PREFIX = "EMP-"
# Fields a person may clear with ``null``; the rest must always hold a value.
EMPLOYEE_REQUIRED = {"full_name", "employment_type", "worker_kind", "joined_on"}
TRACKED_HISTORY_FIELDS = (
    "designation",
    "department_id",
    "grade",
    "status",
    "employment_type",
    "worker_kind",
    "manager_id",
    "probation_end_date",
)


def _today() -> date:
    return datetime.now(UTC).date()


class HrmsService(HrmsBase):
    # --- departments -----------------------------------------------------------------------

    async def list_departments(
        self, ctx: AuthContext, *, include_inactive: bool
    ) -> list[DepartmentOut]:
        rows = await self.repo.departments(ctx.organization.id, include_inactive)
        return [DepartmentOut.model_validate(dict(r)) for r in rows]

    async def _department_out(self, org: uuid.UUID, department_id: uuid.UUID) -> DepartmentOut:
        row = await self.repo.department_row(org, department_id)
        if row is None:
            raise NotFoundError("Department not found.")
        return DepartmentOut.model_validate(dict(row))

    async def _live_department(self, org: uuid.UUID, department_id: uuid.UUID) -> Department:
        department = await self.repo.department(org, department_id)
        if department is None:
            raise UnprocessableError("The department does not exist.")
        if not department.is_active:
            raise UnprocessableError("The department is no longer active.")
        return department

    async def _live_employee(self, org: uuid.UUID, employee_id: uuid.UUID, what: str) -> Employee:
        employee = await self.repo.employee(org, employee_id)
        if employee is None:
            raise UnprocessableError(f"The {what} does not exist.")
        if employee.status == "exited":
            raise UnprocessableError(f"The {what} has left the company.")
        return employee

    async def create_department(
        self, ctx: AuthContext, client: ClientInfo, data: DepartmentCreate
    ) -> DepartmentOut:
        org = ctx.organization.id
        if await self.repo.department_name_taken(org, data.name, None):
            raise ConflictError("A department with this name already exists.")
        if data.parent_id:
            await self._live_department(org, data.parent_id)
        if data.head_id:
            await self._live_employee(org, data.head_id, "head of department")
        department = Department(
            organization_id=org,
            name=data.name,
            code=data.code,
            description=data.description,
            parent_id=data.parent_id,
            head_id=data.head_id,
        )
        self.session.add(department)
        await self._flush()
        await self._audit(ctx, client, "Department added", data.name, department.id, "department")
        await self._commit()
        return await self._department_out(org, department.id)

    async def update_department(
        self, ctx: AuthContext, client: ClientInfo, department_id: uuid.UUID, data: DepartmentUpdate
    ) -> DepartmentOut:
        org = ctx.organization.id
        department = await self.repo.department(org, department_id)
        if department is None:
            raise NotFoundError("Department not found.")
        sent = data.model_fields_set
        if "name" in sent:
            if data.name is None:
                raise UnprocessableError("A department needs a name.")
            if (department.is_active or data.is_active) and await self.repo.department_name_taken(
                org, data.name, department.id
            ):
                raise ConflictError("A department with this name already exists.")
            department.name = data.name
        if "code" in sent:
            department.code = data.code
        if "description" in sent:
            department.description = data.description
        if "parent_id" in sent:
            if data.parent_id is not None:
                if data.parent_id == department.id:
                    raise UnprocessableError("A department cannot sit under itself.")
                await self._live_department(org, data.parent_id)
                if department.id in await self.repo.department_ancestors(org, data.parent_id):
                    raise UnprocessableError(
                        "A department cannot sit under one of its own sub-departments."
                    )
            department.parent_id = data.parent_id
        if "head_id" in sent:
            if data.head_id is not None:
                await self._live_employee(org, data.head_id, "head of department")
            department.head_id = data.head_id
        if "is_active" in sent:
            if data.is_active is None:
                raise UnprocessableError("Say whether the department is active.")
            if data.is_active is False and department.is_active:
                reason = await self.repo.department_in_use(org, department.id)
                if reason:
                    raise ConflictError(f"The department cannot be closed. {reason}")
            reopened = data.is_active and not department.is_active
            if reopened and await self.repo.department_name_taken(
                org, department.name, department.id
            ):
                raise ConflictError("An active department already has this name.")
            department.is_active = data.is_active
        await self._flush()
        await self._audit(
            ctx, client, "Department changed", department.name, department.id, "department"
        )
        await self._commit()
        return await self._department_out(org, department_id)

    async def delete_department(
        self, ctx: AuthContext, client: ClientInfo, department_id: uuid.UUID
    ) -> None:
        org = ctx.organization.id
        department = await self.repo.department(org, department_id)
        if department is None:
            raise NotFoundError("Department not found.")
        reason = await self.repo.department_delete_blocker(org, department.id)
        if reason:
            raise ConflictError(reason)
        name = department.name
        await self.session.delete(department)
        await self._flush()
        await self._audit(ctx, client, "Department deleted", name, department_id, "department")
        await self._commit()

    # --- employees -------------------------------------------------------------------------

    async def linkable_users(
        self, ctx: AuthContext, employee_id: uuid.UUID | None
    ) -> list[LinkableUser]:
        rows = await self.repo.linkable_users(ctx.organization.id, employee_id)
        return [LinkableUser.model_validate(dict(r)) for r in rows]

    async def list_employees(
        self, ctx: AuthContext, f: EmployeeFilters, limit: int, offset: int
    ) -> EmployeePage:
        rows, total, counts = await self.repo.employees(ctx.organization.id, f, limit, offset)
        return EmployeePage(
            items=[EmployeeRow.model_validate(dict(r)) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
            counts=counts,
        )

    async def employee_detail(self, ctx: AuthContext, employee_id: uuid.UUID) -> EmployeeDetail:
        return await self._employee_detail(ctx.organization.id, employee_id)

    async def _employee_detail(self, org: uuid.UUID, employee_id: uuid.UUID) -> EmployeeDetail:
        row = await self.repo.employee_row(org, employee_id)
        if row is None:
            raise NotFoundError("Employee not found.")
        return EmployeeDetail.model_validate(dict(row))

    async def employee_history(
        self, ctx: AuthContext, employee_id: uuid.UUID
    ) -> list[EmployeeHistoryOut]:
        org = ctx.organization.id
        if await self.repo.employee(org, employee_id) is None:
            raise NotFoundError("Employee not found.")
        rows = await self.repo.employee_history(org, employee_id)
        return [EmployeeHistoryOut.model_validate(r) for r in rows]

    @staticmethod
    def apply_sealed_fields(
        employee: Employee,
        vault: FieldVault,
        *,
        pan: str | None = None,
        pan_sent: bool = False,
        bank_account: str | None = None,
        bank_sent: bool = False,
    ) -> None:
        if pan_sent:
            if pan:
                try:
                    sealed = vault.seal("employee.pan", pan)
                except SealedError as exc:
                    raise UnprocessableError(str(exc)) from exc
                employee.pan_encrypted = sealed.encrypted
                employee.pan_key_id = sealed.key_id
                employee.pan_hash = sealed.digest
                employee.pan_last4 = sealed.last4
            else:
                employee.pan_encrypted = None
                employee.pan_key_id = None
                employee.pan_hash = None
                employee.pan_last4 = None
        if bank_sent:
            if bank_account:
                try:
                    sealed = vault.seal("employee.bank_account", bank_account)
                except SealedError as exc:
                    raise UnprocessableError(str(exc)) from exc
                employee.bank_account_encrypted = sealed.encrypted
                employee.bank_account_key_id = sealed.key_id
                employee.bank_account_hash = sealed.digest
                employee.bank_account_last4 = sealed.last4
            else:
                employee.bank_account_encrypted = None
                employee.bank_account_key_id = None
                employee.bank_account_hash = None
                employee.bank_account_last4 = None

    async def reveal_sensitive(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        employee_id: uuid.UUID,
        field: str,
        reason: str,
        vault: FieldVault,
    ) -> EmployeeRevealResponse:
        org = ctx.organization.id
        employee = await self.repo.employee(org, employee_id)
        if employee is None:
            raise NotFoundError("Employee not found.")
        if field == "pan":
            if employee.pan_encrypted is None or employee.pan_key_id is None:
                raise NotFoundError("PAN is not recorded for this employee.")
            try:
                value = vault.open("employee.pan", employee.pan_encrypted, employee.pan_key_id)
            except SealedError as exc:
                raise UnprocessableError(str(exc)) from exc
            out = EmployeeRevealResponse(field="pan", value=value)
        else:
            if employee.bank_account_encrypted is None or employee.bank_account_key_id is None:
                raise NotFoundError("Bank account is not recorded for this employee.")
            try:
                value = vault.open(
                    "employee.bank_account",
                    employee.bank_account_encrypted,
                    employee.bank_account_key_id,
                )
            except SealedError as exc:
                raise UnprocessableError(str(exc)) from exc
            out = EmployeeRevealResponse(field="bank_account", value=value)
        await self._audit(
            ctx,
            client,
            "Employee sensitive field revealed",
            f"{employee.employee_code} ({field}): {reason}",
            employee.id,
            "employee",
        )
        await self._commit()
        return out

    async def _check_links(
        self,
        org: uuid.UUID,
        *,
        department_id: uuid.UUID | None,
        manager_id: uuid.UUID | None,
        project_ids: list[uuid.UUID] | None,
        user_id: uuid.UUID | None,
        employee_id: uuid.UUID | None,
    ) -> None:
        if department_id:
            await self._live_department(org, department_id)
        if manager_id:
            if manager_id == employee_id:
                raise UnprocessableError("A person cannot report to themselves.")
            await self._live_employee(org, manager_id, "manager")
            if employee_id and employee_id in await self.repo.reports_to_chain(org, manager_id):
                raise UnprocessableError("That would make two people report to each other.")
        if project_ids and not await self.repo.projects_exist(org, project_ids):
            raise UnprocessableError("A project does not exist.")
        if user_id:
            user = await self.repo.user(org, user_id)
            if user is None or user["status"] != "active":
                raise UnprocessableError("The user does not exist or is suspended.")
            if await self.repo.employee_conflicts(org, user_id=user_id, except_id=employee_id):
                raise ConflictError("This user is already linked to another employee.")

    async def _new_employee(self, ctx: AuthContext, fields: dict[str, Any]) -> Employee:
        org = ctx.organization.id
        number = await self.repo.next_employee_number(org)
        employee = Employee(
            organization_id=org,
            employee_code=f"{CODE_PREFIX}{number:04d}",
            created_by=ctx.user.id,
            **fields,
        )
        self.session.add(employee)
        await self._flush()
        return employee

    async def _prepare_invite(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        *,
        email: str | None,
        name: str,
        user_id: uuid.UUID | None,
        invite_module_role_id: uuid.UUID | None,
        invitations: InvitationService | None,
    ) -> Email | None:
        """Invite the person to HRMS, or undo the whole request: an employee is never saved
        half-way because the invitation that came with it was refused."""
        try:
            return await self._invite_to_hrms(
                ctx,
                client,
                email=email,
                name=name,
                user_id=user_id,
                invite_module_role_id=invite_module_role_id,
                invitations=invitations,
            )
        except Exception:
            await self.session.rollback()
            raise

    async def _invite_to_hrms(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        *,
        email: str | None,
        name: str,
        user_id: uuid.UUID | None,
        invite_module_role_id: uuid.UUID | None,
        invitations: InvitationService | None,
    ) -> Email | None:
        if invite_module_role_id is None:
            return None
        # An Administrator, or the head of HRMS (the HR Manager), may invite into HRMS.
        await ensure_org_or_module_head(self.session, ctx, frozenset({"users:invite"}), "hrms")
        if user_id is not None:
            raise UnprocessableError("This employee already has a linked login.")
        clean_email = (email or "").strip()
        if not clean_email:
            raise UnprocessableError("An email address is required to send an invitation.")
        if invitations is None:
            raise RuntimeError(
                "Invitation service is required when invite_module_role_id is provided."
            )
        _, invite_mail = await invitations.create(
            actor=ctx,
            organization_id=ctx.organization.id,
            email=clean_email,
            role_id=None,  # no organization role: the person gets HRMS only
            name=name,
            target_type="module",
            target_module_id="hrms",
            module_role_id=invite_module_role_id,
            context=AuditContext(
                actor_label=ctx.user.name,
                actor_id=ctx.user.id,
                ip=client.ip,
                request_id=client.request_id,
            ),
            commit=False,
        )
        return invite_mail

    async def create_employee(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        data: EmployeeCreate,
        *,
        invitations: InvitationService | None = None,
        vault: FieldVault | None = None,
    ) -> tuple[EmployeeDetail, Email | None]:
        org = ctx.organization.id
        await self._check_links(
            org,
            department_id=data.department_id,
            manager_id=data.manager_id,
            project_ids=data.project_ids,
            user_id=data.user_id,
            employee_id=None,
        )
        if data.joined_on > _today() + timedelta(days=366):
            raise UnprocessableError("The joining date is too far ahead.")
        # Invite first: a refused invitation then leaves nothing behind.
        invite_mail = await self._prepare_invite(
            ctx,
            client,
            email=data.email,
            name=data.full_name,
            user_id=data.user_id,
            invite_module_role_id=data.invite_module_role_id,
            invitations=invitations,
        )
        employee = await self._new_employee(
            ctx,
            data.model_dump(
                exclude={"invite_module_role_id", "project_ids", "pan", "bank_account"}
            ),
        )
        if vault is not None and (data.pan is not None or data.bank_account is not None):
            self.apply_sealed_fields(
                employee,
                vault,
                pan=data.pan,
                pan_sent=data.pan is not None,
                bank_account=data.bank_account,
                bank_sent=data.bank_account is not None,
            )
        await self.repo.set_employee_projects(org, employee.id, data.project_ids)
        self.session.add(
            EmployeeHistory(
                organization_id=org,
                employee_id=employee.id,
                event_type="joined",
                field_name="status",
                previous_value=None,
                new_value=employee.status,
                effective_date=employee.joined_on,
                changed_by=ctx.user.id,
            )
        )
        await self._audit(
            ctx,
            client,
            "Employee added",
            f"{employee.employee_code} {employee.full_name}",
            employee.id,
            "employee",
        )
        await self._commit()
        return await self._employee_detail(org, employee.id), invite_mail

    async def update_employee(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        employee_id: uuid.UUID,
        data: EmployeeUpdate,
        *,
        invitations: InvitationService | None = None,
        vault: FieldVault | None = None,
    ) -> tuple[EmployeeDetail, Email | None]:
        org = ctx.organization.id
        employee = await self.repo.employee(org, employee_id)
        if employee is None:
            raise NotFoundError("Employee not found.")
        sent = data.model_fields_set - {"invite_module_role_id"}
        changes = {name: getattr(data, name) for name in sent}
        for name in EMPLOYEE_REQUIRED & sent:
            if changes[name] is None:
                raise UnprocessableError(f"{name.replace('_', ' ').capitalize()} cannot be empty.")
        await self._check_links(
            org,
            department_id=changes.get("department_id"),
            manager_id=changes.get("manager_id"),
            project_ids=changes.get("project_ids"),
            user_id=changes.get("user_id"),
            employee_id=employee.id,
        )
        joined = changes.get("joined_on", employee.joined_on)
        if employee.exited_on is not None and joined > employee.exited_on:
            raise UnprocessableError("The joining date is after the exit date.")
        for name, value in changes.items():
            if name in ("project_ids", "pan", "bank_account"):
                continue
            if name in TRACKED_HISTORY_FIELDS:
                prev = getattr(employee, name)
                if prev != value:
                    self.session.add(
                        EmployeeHistory(
                            organization_id=org,
                            employee_id=employee.id,
                            event_type="updated",
                            field_name=name,
                            previous_value=str(prev) if prev is not None else None,
                            new_value=str(value) if value is not None else None,
                            effective_date=_today(),
                            changed_by=ctx.user.id,
                        )
                    )
            setattr(employee, name, value)
        if "project_ids" in sent:
            await self.repo.set_employee_projects(org, employee.id, changes["project_ids"] or [])
        if vault is not None and ("pan" in sent or "bank_account" in sent):
            self.apply_sealed_fields(
                employee,
                vault,
                pan=changes.get("pan"),
                pan_sent="pan" in sent,
                bank_account=changes.get("bank_account"),
                bank_sent="bank_account" in sent,
            )
        await self._flush()
        if data.invite_module_role_id is not None and employee.status == "exited":
            raise UnprocessableError("An employee who has left cannot be invited.")
        invite_mail = await self._prepare_invite(
            ctx,
            client,
            email=employee.email,
            name=employee.full_name,
            user_id=employee.user_id,
            invite_module_role_id=data.invite_module_role_id,
            invitations=invitations,
        )
        await self._audit(
            ctx,
            client,
            "Employee changed",
            f"{employee.employee_code}: {', '.join(sorted(sent)) or 'nothing'}",
            employee.id,
            "employee",
        )
        await self._commit()
        return await self._employee_detail(org, employee_id), invite_mail

    async def change_status(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        employee_id: uuid.UUID,
        data: EmployeeStatusChange,
    ) -> EmployeeDetail:
        org = ctx.organization.id
        employee = await self.repo.employee(org, employee_id)
        if employee is None:
            raise NotFoundError("Employee not found.")
        if data.status == employee.status:
            raise ConflictError(f"The employee is already {employee.status.replace('_', ' ')}.")
        prev_status = employee.status
        self.session.add(
            EmployeeHistory(
                organization_id=org,
                employee_id=employee.id,
                event_type="status_change",
                field_name="status",
                previous_value=prev_status,
                new_value=data.status,
                effective_date=data.exited_on or _today(),
                changed_by=ctx.user.id,
            )
        )
        if data.status == "exited":
            left = data.exited_on or _today()
            if left < employee.joined_on:
                raise UnprocessableError("The exit date is before the joining date.")
            if await self.repo.open_record(org, employee.id):
                raise ConflictError("The employee is still checked in. Check them out first.")
            # Status and date change together: the database holds that a person who has left has
            # an exit date and nobody else does, so a flush in between would be refused.
            employee.status = data.status
            employee.exited_on = left
            await self.repo.clear_department_head(org, employee.id)
        else:
            employee.status = data.status
            employee.exited_on = None
        await self._flush()
        await self._audit(
            ctx,
            client,
            "Employee status changed",
            f"{employee.employee_code} is now {data.status.replace('_', ' ')}",
            employee.id,
            "employee",
        )
        await self._commit()
        return await self._employee_detail(org, employee_id)

    # --- recruitment -----------------------------------------------------------------------

    async def list_positions(
        self,
        ctx: AuthContext,
        *,
        status: str | None,
        department_id: uuid.UUID | None,
        q: str | None,
    ) -> list[PositionOut]:
        rows = await self.repo.positions(
            ctx.organization.id, status=status, department_id=department_id, q=q
        )
        return [PositionOut.model_validate(dict(r)) for r in rows]

    async def _position_out(self, org: uuid.UUID, position_id: uuid.UUID) -> PositionOut:
        row = await self.repo.position_row(org, position_id)
        if row is None:
            raise NotFoundError("Position not found.")
        return PositionOut.model_validate(dict(row))

    async def create_position(
        self, ctx: AuthContext, client: ClientInfo, data: PositionCreate
    ) -> PositionOut:
        org = ctx.organization.id
        await self._live_department(org, data.department_id)
        if not await self.repo.projects_exist(org, data.project_ids):
            raise UnprocessableError("A project does not exist.")
        position = Position(
            organization_id=org,
            department_id=data.department_id,
            title=data.title,
            openings=data.openings,
            employment_type=data.employment_type,
            description=data.description,
            job_boards=list(data.job_boards),
            board_statuses={b: "pending_api_config" for b in data.job_boards},
            application_questions=[q.model_dump() for q in data.application_questions],
            created_by=ctx.user.id,
            opened_on=_today(),
        )
        self.session.add(position)
        await self._flush()
        await self.repo.set_position_projects(org, position.id, data.project_ids)
        await self._audit(
            ctx,
            client,
            "Position opened",
            f"{data.title} ({data.openings})",
            position.id,
            "position",
        )
        await self._commit()
        return await self._position_out(org, position.id)

    async def update_position(
        self, ctx: AuthContext, client: ClientInfo, position_id: uuid.UUID, data: PositionUpdate
    ) -> PositionOut:
        org = ctx.organization.id
        position = await self.repo.position(org, position_id)
        if position is None:
            raise NotFoundError("Position not found.")
        sent = data.model_fields_set
        for name in ("title", "openings", "employment_type", "status"):
            if name in sent and getattr(data, name) is None:
                raise UnprocessableError(f"{name.replace('_', ' ').capitalize()} cannot be empty.")
        hired = await self.repo.hired_count(org, position.id)
        if "project_ids" in sent and not await self.repo.projects_exist(
            org, data.project_ids or []
        ):
            raise UnprocessableError("A project does not exist.")
        for name in ("title", "employment_type", "description"):
            if name in sent:
                setattr(position, name, getattr(data, name))
        if "project_ids" in sent:
            await self.repo.set_position_projects(org, position.id, data.project_ids or [])
        if "job_boards" in sent:
            boards = [str(b) for b in (data.job_boards or [])]
            position.job_boards = boards
            existing_statuses = dict(position.board_statuses or {})
            position.board_statuses = {
                b: existing_statuses.get(b, "pending_api_config") for b in boards
            }
        if "application_questions" in sent and data.application_questions is not None:
            position.application_questions = [q.model_dump() for q in data.application_questions]
        if "openings" in sent and data.openings is not None:
            if data.openings < hired:
                raise UnprocessableError(f"{hired} people are already hired for this position.")
            position.openings = data.openings
        if "status" in sent and data.status is not None:
            if data.status == "open" and hired >= position.openings:
                raise UnprocessableError(
                    "Every opening is filled. Raise the openings to reopen it."
                )
            position.status = data.status
        if position.status == "closed":
            position.closed_on = position.closed_on or _today()
        else:
            position.closed_on = None
        await self._flush()
        await self._audit(ctx, client, "Position changed", position.title, position.id, "position")
        await self._commit()
        return await self._position_out(org, position_id)

    async def list_candidates(
        self,
        ctx: AuthContext,
        *,
        position_id: uuid.UUID | None,
        stage: str | None,
        q: str | None,
        limit: int,
        offset: int,
    ) -> CandidatePage:
        rows, total, by_stage = await self.repo.candidates(
            ctx.organization.id,
            position_id=position_id,
            stage=stage,
            q=q,
            limit=limit,
            offset=offset,
        )
        return CandidatePage(
            items=[CandidateOut.model_validate(dict(r)) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
            by_stage=by_stage,
        )

    async def _candidate_out(self, org: uuid.UUID, candidate_id: uuid.UUID) -> CandidateOut:
        row: Row | None = await self.repo.candidate_row(org, candidate_id)
        if row is None:
            raise NotFoundError("Candidate not found.")
        return CandidateOut.model_validate(dict(row))

    async def publish_position(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        position_id: uuid.UUID,
        boards: list[str],
    ) -> PositionOut:
        org = ctx.organization.id
        position = await self.repo.position(org, position_id)
        if position is None:
            raise NotFoundError("Position not found.")
        merged = list(dict.fromkeys([*(position.job_boards or []), *boards]))
        statuses = dict(position.board_statuses or {})
        for b in boards:
            statuses[b] = "pending_api_config"
        position.job_boards = merged
        position.board_statuses = statuses
        await self._audit(
            ctx,
            client,
            "Position job boards queued",
            f"{position.title}: {', '.join(boards)}",
            position.id,
            "position",
        )
        await self._commit()
        return await self._position_out(org, position.id)

    async def _bind_public_position(self, share_token: str) -> dict[str, Any]:
        await bind_position_token(self.session, share_token)
        org_id = await self.repo.public_position_org_by_token(share_token)
        if org_id is None:
            raise NotFoundError("Position not found or no longer accepting applications.")
        await bind_tenant(self.session, org_id)
        row = await self.repo.public_position_by_token(share_token)
        if row is None:
            raise NotFoundError("Position not found or no longer accepting applications.")
        m = dict(row)
        if m.get("status") != "open":
            raise NotFoundError("Position not found or no longer accepting applications.")
        return m

    async def public_position(self, share_token: str) -> PublicPositionRead:
        m = await self._bind_public_position(share_token)
        return PublicPositionRead.model_validate(m)

    async def public_apply(
        self,
        share_token: str,
        data: PublicCandidateApply,
        *,
        answers: dict[str, str] | None = None,
        resume_filename: str | None = None,
        resume_content_type: str | None = None,
        resume_data: bytes | None = None,
        file_attachments: list[dict[str, Any]] | None = None,
    ) -> PublicApplyResponse:
        m = await self._bind_public_position(share_token)
        ans = dict(answers or {})
        attachments = list(file_attachments or [])
        attached_qids = {str(a.get("question_id", "")) for a in attachments}
        for q in m.get("application_questions") or []:
            qid = str(q.get("id", ""))
            if not q.get("required"):
                continue
            if q.get("type") == "file":
                if qid not in attached_qids:
                    raise UnprocessableError(f"Please upload a file for: {q.get('label', qid)}")
            elif not ans.get(qid, "").strip():
                raise UnprocessableError(f"Please answer: {q.get('label', qid)}")
        candidate = Candidate(
            organization_id=m["organization_id"],
            position_id=m["id"],
            full_name=data.full_name,
            email=data.email,
            phone=data.phone,
            source="share_link",
            stage="applied",
            notes=data.notes,
            answers=ans,
            resume_filename=resume_filename,
            resume_content_type=resume_content_type,
            resume_data=resume_data,
            file_attachments=attachments,
        )
        self.session.add(candidate)
        await self._commit()
        return PublicApplyResponse(
            candidate_id=candidate.id,
            position_title=m["title"],
            message="Application submitted successfully.",
        )

    async def candidate_resume(
        self, ctx: AuthContext, candidate_id: uuid.UUID
    ) -> tuple[str, str, bytes]:
        candidate = await self.repo.candidate(ctx.organization.id, candidate_id)
        if candidate is None or candidate.resume_data is None:
            raise NotFoundError("Resume not found.")
        return (
            candidate.resume_filename or "resume",
            candidate.resume_content_type or "application/octet-stream",
            candidate.resume_data,
        )

    async def candidate_attachment(
        self, ctx: AuthContext, candidate_id: uuid.UUID, question_id: str
    ) -> tuple[str, str, bytes]:
        candidate = await self.repo.candidate(ctx.organization.id, candidate_id)
        if candidate is None:
            raise NotFoundError("Candidate not found.")
        for item in candidate.file_attachments or []:
            if str(item.get("question_id")) == question_id and item.get("data_b64"):
                return (
                    str(item.get("filename") or "attachment"),
                    str(item.get("content_type") or "application/octet-stream"),
                    base64.b64decode(str(item["data_b64"])),
                )
        raise NotFoundError("Attachment not found.")

    async def create_candidate(
        self, ctx: AuthContext, client: ClientInfo, data: CandidateCreate
    ) -> CandidateOut:
        org = ctx.organization.id
        position = await self.repo.position(org, data.position_id)
        if position is None:
            raise UnprocessableError("The position does not exist.")
        if position.status == "closed":
            raise ConflictError("This position is closed.")
        candidate = Candidate(
            organization_id=org,
            position_id=position.id,
            full_name=data.full_name,
            email=data.email,
            phone=data.phone,
            source=data.source,
            notes=data.notes,
            created_by=ctx.user.id,
        )
        self.session.add(candidate)
        await self._flush()
        await self._audit(
            ctx,
            client,
            "Candidate added",
            f"{data.full_name} for {position.title}",
            candidate.id,
            "candidate",
        )
        await self._commit()
        return await self._candidate_out(org, candidate.id)

    async def update_candidate(
        self, ctx: AuthContext, client: ClientInfo, candidate_id: uuid.UUID, data: CandidateUpdate
    ) -> CandidateOut:
        org = ctx.organization.id
        candidate = await self.repo.candidate(org, candidate_id)
        if candidate is None:
            raise NotFoundError("Candidate not found.")
        sent = data.model_fields_set
        if "full_name" in sent and data.full_name is None:
            raise UnprocessableError("A candidate needs a name.")
        for name in sent:
            setattr(candidate, name, getattr(data, name))
        await self._flush()
        await self._audit(
            ctx, client, "Candidate changed", candidate.full_name, candidate.id, "candidate"
        )
        await self._commit()
        return await self._candidate_out(org, candidate_id)

    async def move_candidate(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        candidate_id: uuid.UUID,
        data: CandidateStageChange,
    ) -> CandidateOut:
        org = ctx.organization.id
        candidate = await self.repo.candidate(org, candidate_id)
        if candidate is None:
            raise NotFoundError("Candidate not found.")
        if candidate.stage == "hired":
            raise ConflictError("This candidate is already hired.")
        if candidate.stage == data.stage:
            raise ConflictError(f"The candidate is already at {data.stage}.")
        candidate.stage = data.stage
        candidate.rejected_reason = data.rejected_reason if data.stage == "rejected" else None
        candidate.stage_changed_at = datetime.now(UTC)
        await self._flush()
        await self._audit(
            ctx,
            client,
            "Candidate moved",
            f"{candidate.full_name} to {data.stage}",
            candidate.id,
            "candidate",
        )
        await self._commit()
        return await self._candidate_out(org, candidate_id)

    async def hire_candidate(
        self, ctx: AuthContext, client: ClientInfo, candidate_id: uuid.UUID, data: CandidateHire
    ) -> CandidateOut:
        """The candidate becomes an employee, and the position closes when its last opening is
        filled. Only a candidate who has been made an offer can be hired."""
        org = ctx.organization.id
        candidate = await self.repo.candidate(org, candidate_id)
        if candidate is None:
            raise NotFoundError("Candidate not found.")
        if candidate.stage == "hired":
            raise ConflictError("This candidate is already hired.")
        if candidate.stage != "offer":
            raise UnprocessableError("Make the candidate an offer before hiring.")
        position = await self.repo.position(org, candidate.position_id)
        if position is None:  # cannot happen: the foreign key forbids it
            raise NotFoundError("Position not found.")
        hired = await self.repo.hired_count(org, position.id)
        if position.status == "closed" or hired >= position.openings:
            raise ConflictError("Every opening of this position is filled.")
        project_ids = await self.repo.position_project_ids(org, position.id)
        await self._check_links(
            org,
            department_id=position.department_id,
            manager_id=data.manager_id,
            project_ids=project_ids,
            user_id=None,
            employee_id=None,
        )
        employee = await self._new_employee(
            ctx,
            {
                "full_name": candidate.full_name,
                "email": candidate.email,
                "phone": candidate.phone,
                "designation": data.designation or position.title,
                "department_id": position.department_id,
                "manager_id": data.manager_id,
                "employment_type": position.employment_type,
                "worker_kind": data.worker_kind,
                "joined_on": data.joined_on,
            },
        )
        await self.repo.set_employee_projects(org, employee.id, project_ids)
        candidate.stage = "hired"
        candidate.employee_id = employee.id
        candidate.rejected_reason = None
        candidate.stage_changed_at = datetime.now(UTC)
        if hired + 1 >= position.openings:
            position.status = "closed"
            position.closed_on = _today()
        await self._flush()
        await self._audit(
            ctx,
            client,
            "Candidate hired",
            f"{candidate.full_name} is {employee.employee_code}",
            candidate.id,
            "candidate",
        )
        await self._commit()
        return await self._candidate_out(org, candidate_id)
