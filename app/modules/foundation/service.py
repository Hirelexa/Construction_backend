"""Business rules and transaction boundaries (commit happens here, once per use case)."""

import uuid
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.foundation import choices as c
from app.modules.foundation import models as m
from app.modules.foundation import schemas as s
from app.modules.foundation.catalogue import (
    TEAM_MEMBERS,
    TEAM_RESPONSIBILITIES,
    TEAM_ROLES,
    Register,
)
from app.modules.foundation.repository import FoundationRepository
from app.modules.hrms.interface import employee_briefs
from app.modules.inventory.interface import count_units, tower_exists, tower_facts
from app.modules.projects.interface import general_missing, project_exists

NUMBER_ATTEMPTS = 4

# Called before a change is committed: (what happened, which record, its id).
AuditHook = Callable[[str, str, uuid.UUID], Awaitable[None]]
_DONE = (c.ReviewStatus.VERIFIED.value, c.ReviewStatus.APPROVED.value)


def _describe(row: Any) -> str:
    """What a record is called in the audit log."""
    if isinstance(row, m.TeamRole):
        return str(row.name)
    if isinstance(row, m.TeamResponsibility):
        return str(row.process)
    if isinstance(row, m.TeamMember):
        return f"TM-{row.number:03d}"
    return ""


def _plain(data: s.RegisterIn) -> dict[str, Any]:
    """The fields of an input as database values (a choice becomes its text)."""
    return {
        field: value.value if isinstance(value, StrEnum) else value
        for field, value in data.model_dump().items()
    }


class FoundationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = FoundationRepository(session)

    async def _check_project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        if not await project_exists(self.session, organization_id, project_id):
            raise NotFoundError("Project not found.")

    async def _row(
        self, reg: Register, organization_id: uuid.UUID, project_id: uuid.UUID, row_id: uuid.UUID
    ) -> Any:
        row = await self.repo.get(reg, organization_id, project_id, row_id)
        if row is None:
            raise NotFoundError(f"This {reg.label} was not found.")
        return row

    # --- the registers ---------------------------------------------------------------------

    async def list(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        text: str | None,
        status: str | None,
        parcel_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Any], int]:
        await self._check_project(organization_id, project_id)
        return await self.repo.search(
            reg,
            organization_id,
            project_id,
            text=text.strip() if text else None,
            status=status,
            parcel_id=parcel_id,
            limit=limit,
            offset=offset,
        )

    async def _check_links(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.RegisterIn,
        *,
        row_id: uuid.UUID | None,
    ) -> None:
        """A parcel or an approval a record points at must belong to the same project, and the
        owners of a parcel cannot hold more than 100% between them."""
        parcel_id = getattr(data, "parcel_id", None)
        if parcel_id is not None and not await self.repo.parcel_exists(
            organization_id, project_id, parcel_id
        ):
            raise UnprocessableError("That land parcel is not part of this project.")
        tower_id = getattr(data, "tower_id", None)
        if tower_id is not None and not await tower_exists(
            self.session, organization_id, project_id, tower_id
        ):
            raise UnprocessableError("That building is not part of this project.")
        if isinstance(data, s.FloorConfigurationIn) and await self.repo.floor_name_taken(
            organization_id, project_id, data.tower_id, data.name, except_id=row_id
        ):
            raise UnprocessableError(f"That building already has a floor called {data.name}.")
        approval_id = getattr(data, "approval_id", None)
        if approval_id is not None and not await self.repo.approval_exists(
            organization_id, project_id, approval_id
        ):
            raise UnprocessableError("That approval is not part of this project.")
        if isinstance(data, s.TeamRoleIn) and await self.repo.value_taken(
            m.TeamRole, organization_id, project_id, "name", data.name, except_id=row_id
        ):
            raise UnprocessableError(f"The project already has a role called {data.name}.")
        if isinstance(data, s.TeamMemberIn):
            await self._check_member(organization_id, project_id, data, row_id)
        if isinstance(data, s.TeamResponsibilityIn):
            await self._check_responsibility(organization_id, project_id, data, row_id)
        if isinstance(data, s.LandOwnerIn):
            others = await self.repo.other_shares(
                organization_id, project_id, data.parcel_id, except_id=row_id
            )
            if others + data.share_percent > 100:
                left = max(Decimal(0), 100 - others)
                raise UnprocessableError(
                    f"The owners of a parcel cannot hold more than 100% in all: "
                    f"{left.normalize():f}% is left on this parcel."
                )

    async def _check_member(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.TeamMemberIn,
        row_id: uuid.UUID | None,
    ) -> None:
        if not await self.repo.role_exists(organization_id, project_id, data.role_id):
            raise UnprocessableError("That role is not part of this project.")
        found = await employee_briefs(self.session, organization_id, {data.employee_id})
        employee = found.get(data.employee_id)
        if employee is None:
            raise UnprocessableError("That employee was not found.")
        if not employee.active and data.status == c.TeamMemberStatus.ACTIVE:
            raise UnprocessableError(
                f"{employee.name} has left, so cannot hold an active role on the project."
            )
        if await self.repo.member_taken(
            organization_id, project_id, data.employee_id, data.role_id, except_id=row_id
        ):
            raise UnprocessableError(f"{employee.name} already holds that role on this project.")
        if data.reports_to_id is None:
            return
        if data.reports_to_id == row_id:
            raise UnprocessableError("Nobody can report to themselves.")
        manager = await self.repo.team_member(organization_id, project_id, data.reports_to_id)
        if manager is None:
            raise UnprocessableError("The person they report to is not on this project's team.")
        for _ in range(50):  # walk up the line: it must not lead back to this person
            if manager.reports_to_id is None:
                return
            if manager.reports_to_id == row_id:
                raise UnprocessableError("That would make people report to each other in a loop.")
            up = await self.repo.team_member(organization_id, project_id, manager.reports_to_id)
            if up is None:
                return
            manager = up

    async def _check_responsibility(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.TeamResponsibilityIn,
        row_id: uuid.UUID | None,
    ) -> None:
        for role_id in (
            data.responsible_id,
            data.accountable_id,
            data.consulted_id,
            data.informed_id,
        ):
            if role_id is not None and not await self.repo.role_exists(
                organization_id, project_id, role_id
            ):
                raise UnprocessableError("A role you chose is not part of this project.")
        if await self.repo.value_taken(
            m.TeamResponsibility,
            organization_id,
            project_id,
            "process",
            data.process,
            except_id=row_id,
        ):
            raise UnprocessableError(f"The matrix already has a line for {data.process}.")

    async def create(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.RegisterIn,
        audit: AuditHook | None = None,
    ) -> Any:
        await self._check_project(organization_id, project_id)
        await self._check_links(organization_id, project_id, data, row_id=None)
        for _ in range(NUMBER_ATTEMPTS):
            values = _plain(data)
            if reg.numbered:
                values["number"] = await self.repo.next_number(
                    reg.model,  # type: ignore[arg-type]
                    organization_id,
                    project_id,
                )
            row = reg.model(organization_id=organization_id, project_id=project_id, **values)
            try:
                await self.repo.add(row)
                if audit is not None:
                    await audit(f"Added {reg.label}", _describe(row), row.id)
                await self.session.commit()
            except IntegrityError:
                # Two records added at once can pick the same number: the loser asks again.
                await self.session.rollback()
                if not reg.numbered:
                    raise
                continue
            await self.session.refresh(row)
            return row
        raise ConflictError(f"The {reg.label} could not be added. Try again.")

    async def replace(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        data: s.RegisterIn,
        audit: AuditHook | None = None,
    ) -> Any:
        row = await self._row(reg, organization_id, project_id, row_id)
        await self._check_links(organization_id, project_id, data, row_id=row_id)
        for field, value in _plain(data).items():
            setattr(row, field, value)
        if audit is not None:
            await audit(f"Changed {reg.label}", _describe(row), row.id)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        audit: AuditHook | None = None,
    ) -> None:
        row = await self._row(reg, organization_id, project_id, row_id)
        if isinstance(row, m.LandParcel):
            used = await self.repo.parcel_users(organization_id, project_id, row_id)
            if used:
                raise ConflictError(
                    "This parcel still has owners, documents or cases. Remove or move them first."
                )
        if isinstance(row, m.Approval):
            used = await self.repo.approval_follow_ups(organization_id, project_id, row_id)
            if used:
                raise ConflictError("This approval still has follow-ups. Remove them first.")
        if isinstance(row, m.TeamRole) and await self.repo.role_users(
            organization_id, project_id, row_id
        ):
            raise ConflictError(
                "This role still has people or responsibilities. Remove or move them first."
            )
        if isinstance(row, m.TeamMember) and await self.repo.reporters(
            organization_id, project_id, row_id
        ):
            raise ConflictError("Some people report to this person. Change that first.")
        if audit is not None:
            await audit(f"Removed {reg.label}", _describe(row), row.id)
        await self.repo.delete(row)
        await self.session.commit()

    # --- the land allocation ---------------------------------------------------------------

    async def allocation(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> m.LandAllocation | None:
        await self._check_project(organization_id, project_id)
        return await self.repo.allocation(organization_id, project_id)

    async def set_allocation(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, data: s.LandAllocationIn
    ) -> m.LandAllocation:
        await self._check_project(organization_id, project_id)
        row = await self.repo.allocation(organization_id, project_id)
        if row is None:
            row = m.LandAllocation(
                organization_id=organization_id,
                project_id=project_id,
                landowner_share_percent=data.landowner_share_percent,
            )
            try:
                await self.repo.add(row)
            except IntegrityError:  # another request set it first
                await self.session.rollback()
                raise ConflictError("The land allocation was just set. Try again.") from None
        else:
            row.landowner_share_percent = data.landowner_share_percent
        await self.session.commit()
        await self.session.refresh(row)
        return row

    # --- the project team: names the pages show beside the stored ids ------------------------

    async def decorate(
        self, reg: Register, organization_id: uuid.UUID, project_id: uuid.UUID, items: Sequence[Any]
    ) -> None:
        """Fill in what a record shows but does not store: role names, the employee's name and
        department (the HRMS keeps those), and how covered each line of the matrix is."""
        if not items or reg not in (TEAM_ROLES, TEAM_MEMBERS, TEAM_RESPONSIBILITIES):
            return
        roles = {r.id: r for r in await self.repo.team_roles(organization_id, project_id)}
        active = await self.repo.active_by_role(organization_id, project_id)
        if reg is TEAM_ROLES:
            for item in items:
                item.active_members = active.get(item.id, 0)
        elif reg is TEAM_RESPONSIBILITIES:

            def name(role_id: uuid.UUID | None) -> str | None:
                return roles[role_id].name if role_id in roles else None

            for item in items:
                item.responsible_name = name(item.responsible_id)
                item.accountable_name = name(item.accountable_id)
                item.consulted_name = name(item.consulted_id)
                item.informed_name = name(item.informed_id)
                covered = active.get(item.responsible_id, 0) and active.get(item.accountable_id, 0)
                item.status = "assigned" if covered else "pending"
        else:
            managers = await self.repo.members_by_id(
                organization_id,
                project_id,
                {i.reports_to_id for i in items if i.reports_to_id is not None},
            )
            who = {i.employee_id for i in items} | {mgr.employee_id for mgr in managers.values()}
            briefs = await employee_briefs(self.session, organization_id, who)
            totals = await self.repo.allocation_totals(
                organization_id, {i.employee_id for i in items}
            )
            for item in items:
                brief = briefs.get(item.employee_id)
                item.role_name = roles[item.role_id].name if item.role_id in roles else None
                if brief is not None:
                    item.employee_code = brief.code
                    item.employee_name = brief.name
                    item.department = brief.department
                manager = managers.get(item.reports_to_id) if item.reports_to_id else None
                if manager is not None and manager.employee_id in briefs:
                    item.reports_to_name = briefs[manager.employee_id].name
                item.total_allocation_percent = totals.get(item.employee_id)

    async def _team(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.TeamSummary:
        count = self.repo.count_where
        roles = await self.repo.team_roles(organization_id, project_id)
        active = await self.repo.active_by_role(organization_id, project_id)
        required = [r for r in roles if r.required]
        vacant = sorted(r.name for r in required if not active.get(r.id))
        members = await count(m.TeamMember, organization_id, project_id)
        active_members = await count(
            m.TeamMember,
            organization_id,
            project_id,
            m.TeamMember.status == c.TeamMemberStatus.ACTIVE.value,
        )
        lines = await self.repo.responsibility_pairs(organization_id, project_id)
        pending = sum(
            1 for responsible, accountable in lines
            if not active.get(responsible) or not active.get(accountable)
        )  # fmt: skip
        status: s.PageStatus = (
            "not_started"
            if not roles and not members and not lines
            else "complete"
            if required and not vacant and lines and pending == 0
            else "in_progress"
        )
        return s.TeamSummary(
            status=status,
            roles=len(roles),
            required_roles=len(required),
            filled_roles=len(required) - len(vacant),
            vacant_roles=vacant,
            members=members,
            active_members=active_members,
            responsibilities=len(lines),
            pending_responsibilities=pending,
            over_allocated=await self.repo.over_allocated(organization_id, project_id),
        )

    # --- the summary -----------------------------------------------------------------------

    async def summary(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.FoundationSummary:
        found = await general_missing(self.session, organization_id, project_id)
        if found is None:
            raise NotFoundError("Project not found.")
        missing, needed = found
        general_status: s.PageStatus = (
            "complete"
            if not missing
            else "not_started"
            if len(missing) >= needed - 1
            else "in_progress"
        )
        return s.FoundationSummary(
            general=s.GeneralSummary(status=general_status, missing=missing),
            land=await self._land(organization_id, project_id),
            legal=await self._legal(organization_id, project_id),
            approvals=await self._approvals(organization_id, project_id),
            area=await self._area(organization_id, project_id),
            team=await self._team(organization_id, project_id),
        )

    async def _area(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.AreaSummary:
        towers = await tower_facts(self.session, organization_id, project_id)
        flats = await count_units(self.session, organization_id, project_id)
        land_area = (await self.repo.land_figures(organization_id, project_id))[1]
        count, model = self.repo.count_where, m.AreaStatement
        rows = await count(model, organization_id, project_id)
        approved_rows = await count(
            model, organization_id, project_id, model.status == c.AreaStatus.APPROVED.value
        )
        floors = m.FloorConfiguration
        floor_rows = await count(floors, organization_id, project_id)
        approved_floor_rows = await count(
            floors, organization_id, project_id, floors.status == c.AreaStatus.APPROVED.value
        )
        approval = m.Approval
        needed = (
            approval.category == c.ApprovalCategory.BUILDING.value,
            approval.applicability == c.Applicability.REQUIRED.value,
        )
        building_approvals = await count(approval, organization_id, project_id, *needed)
        building_approved = await count(
            approval,
            organization_id,
            project_id,
            *needed,
            approval.status == c.ApprovalStatus.APPROVED.value,
        )
        status: s.PageStatus = (
            "not_started"
            if towers.towers == 0 and rows == 0 and floor_rows == 0
            else "complete"
            if towers.towers > 0
            and towers.approved == towers.towers
            and rows > 0
            and approved_rows == rows
            and floor_rows > 0
            and approved_floor_rows == floor_rows
            else "in_progress"
        )
        return s.AreaSummary(
            status=status,
            towers=towers.towers,
            approved_towers=towers.approved,
            floors=towers.floors,
            flats=flats,
            land_area_sqm=land_area,
            statement_rows=rows,
            approved_rows=approved_rows,
            residential_floors=towers.residential_floors,
            built_up_sqm=await self.repo.built_up_sqm(organization_id, project_id),
            floor_rows=floor_rows,
            approved_floor_rows=approved_floor_rows,
            gross_plot_sqm=await self.repo.gross_plot_sqm(organization_id, project_id),
            building_approvals=building_approvals,
            building_approvals_approved=building_approved,
        )

    async def _land(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.LandSummary:
        (
            parcels,
            area,
            developable,
            owners,
            with_owners,
            unreconciled,
            unverified,
        ) = await self.repo.land_figures(organization_id, project_id)
        allocation = await self.repo.allocation(organization_id, project_id)
        share = allocation.landowner_share_percent if allocation else None
        units = await count_units(self.session, organization_id, project_id)
        landowner_units = round(units * share / 100) if share is not None and units else None
        status: s.PageStatus = (
            "not_started"
            if parcels == 0
            else "complete"
            if unverified == 0 and unreconciled == 0
            else "in_progress"
        )
        return s.LandSummary(
            status=status,
            parcels=parcels,
            total_area_sqm=area,
            developable_sqm=developable,
            owners=owners,
            ownership_groups=with_owners,
            landowner_share_percent=share,
            total_units=units,
            landowner_units=landowner_units,
            developer_units=units - landowner_units if landowner_units is not None else None,
            unreconciled_parcels=unreconciled,
        )

    async def _legal(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.LegalSummary:
        count, record = self.repo.count_where, m.LegalRecord
        records = await count(record, organization_id, project_id)
        verified = await count(record, organization_id, project_id, record.status.in_(_DONE))
        under_review = await count(
            record, organization_id, project_id, record.status == c.ReviewStatus.UNDER_REVIEW.value
        )
        observations = await count(
            record,
            organization_id,
            project_id,
            record.status == c.ReviewStatus.CORRECTION_REQUIRED.value,
        )
        open_risks = await count(
            m.LegalRisk,
            organization_id,
            project_id,
            m.LegalRisk.status.in_([c.RiskStatus.OPEN.value, c.RiskStatus.UNDER_REVIEW.value]),
        )
        status: s.PageStatus = (
            "not_started"
            if records == 0
            else "complete"
            if verified == records and open_risks == 0
            else "in_progress"
        )
        return s.LegalSummary(
            status=status,
            records=records,
            verified=verified,
            under_review=under_review,
            open_observations=observations,
            open_risks=open_risks,
        )

    async def _approvals(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.ApprovalsSummary:
        count, model = self.repo.count_where, m.Approval
        required = model.applicability == c.Applicability.REQUIRED.value
        applicable = await count(model, organization_id, project_id, required)

        async def by_status(*statuses: c.ApprovalStatus) -> int:
            return await count(
                model,
                organization_id,
                project_id,
                required,
                model.status.in_([status.value for status in statuses]),
            )

        approved = await by_status(c.ApprovalStatus.APPROVED)
        under_review = await by_status(c.ApprovalStatus.UNDER_REVIEW)
        pending = await by_status(
            c.ApprovalStatus.PENDING,
            c.ApprovalStatus.NOT_STARTED,
            c.ApprovalStatus.CORRECTION_REQUIRED,
        )
        status: s.PageStatus = (
            "not_started"
            if applicable == 0
            else "complete"
            if approved == applicable
            else "in_progress"
        )
        return s.ApprovalsSummary(
            status=status,
            applicable=applicable,
            approved=approved,
            under_review=under_review,
            pending=pending,
            percent_complete=approved * 100 // applicable if applicable else 0,
        )
