"""Business rules and transaction boundaries (commit happens here, once per use case)."""

import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.auth.interface import accounts_of_users
from app.modules.foundation import choices as c
from app.modules.foundation import models as m
from app.modules.foundation import schemas as s
from app.modules.foundation.catalogue import (
    DESIGN_DELIVERABLES,
    TEAM_MEMBERS,
    TEAM_RESPONSIBILITIES,
    TEAM_ROLES,
    Register,
)
from app.modules.foundation.repository import FoundationRepository
from app.modules.hrms.interface import employee_briefs, employee_user_ids
from app.modules.inventory.interface import (
    TowerLayout,
    count_unit_types,
    count_units,
    count_units_of_types,
    tower_exists,
    tower_facts,
    tower_layout,
    unit_type_exists,
    unit_type_stats,
)
from app.modules.projects.interface import accounts_with_access, general_missing, project_exists

type Actor = tuple[uuid.UUID, str]  # who is making a change: their id and name
NUMBER_ATTEMPTS = 4
SQFT_PER_SQM = Decimal("10.7639")
_DONE = (c.ReviewStatus.VERIFIED.value, c.ReviewStatus.APPROVED.value)


def floor_types(layout: TowerLayout) -> list[c.FloorType]:
    """The use of each floor of a building, from the lowest up, as its design counts them: podium
    and commercial floors at the base, service floors at the top, refuge floors spread evenly
    through what is left, the rest residential. A clubhouse or other building is all amenity."""
    n = layout.floors
    if layout.kind != "tower":
        return [c.FloorType.AMENITY] * n
    kinds = [c.FloorType.RESIDENTIAL] * n
    bottom = 0
    for count, kind in (
        (layout.podium_levels, c.FloorType.PODIUM),
        (layout.commercial_floors, c.FloorType.COMMERCIAL),
    ):
        for _ in range(count):
            if bottom < n:
                kinds[bottom] = kind
                bottom += 1
    top = n - 1
    for _ in range(layout.service_floors):
        if top >= bottom:
            kinds[top] = c.FloorType.SERVICE
            top -= 1
    free = list(range(bottom, top + 1))
    if layout.refuge_floors >= len(free):
        for i in free:
            kinds[i] = c.FloorType.REFUGE
    else:
        for k in range(1, layout.refuge_floors + 1):
            kinds[free[(k * len(free)) // (layout.refuge_floors + 1)]] = c.FloorType.REFUGE
    return kinds


# Called before a change is committed: (what happened, which record, its id).
AuditHook = Callable[[str, str, uuid.UUID], Awaitable[None]]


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
        unit_type_id = getattr(data, "unit_type_id", None)
        if unit_type_id is not None and not await unit_type_exists(
            self.session, organization_id, project_id, unit_type_id
        ):
            raise UnprocessableError("That flat type is not part of this project.")
        if isinstance(data, s.RoomScheduleIn) and await self.repo.room_name_taken(
            organization_id, project_id, data.unit_type_id, data.name, except_id=row_id
        ):
            raise UnprocessableError(f"That flat type already has a room called {data.name}.")
        if isinstance(data, s.BoqMappingIn) and not await self.repo.specification_exists(
            organization_id, project_id, data.specification_id
        ):
            raise UnprocessableError("That specification is not part of this project.")
        if isinstance(data, s.UnitConfigurationIn) and await self.repo.configuration_taken(
            organization_id, project_id, data.unit_type_id, except_id=row_id
        ):
            raise UnprocessableError("That flat type already has a configuration.")
        if (
            isinstance(data, s.UnitConfigurationIn)
            and data.status is c.AreaStatus.APPROVED
            and not await self.repo.type_is_scheduled(
                organization_id, project_id, data.unit_type_id
            )
        ):
            raise UnprocessableError(
                "Add the rooms and the openings of this flat type before approving its "
                "configuration."
            )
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
        if data.status == c.TeamMemberStatus.ACTIVE:
            # One active role per person on a project: the pick-list only offers people with none.
            held = await self.repo.active_role_name(
                organization_id, project_id, data.employee_id, except_id=row_id
            )
            if held is not None:
                raise UnprocessableError(
                    f"{employee.name} already holds the {held} role on this project. "
                    "End that role first, or choose someone who has none."
                )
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
        actor: Actor | None = None,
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
                if isinstance(row, m.DesignDeliverable):
                    await self.session.flush()
                    await self._note_revision(row, actor)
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

    async def _check_frozen(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row: m.FoundationRow,
        data: s.RegisterIn | None,
    ) -> None:
        """Once a design freeze baseline is approved, an approved design deliverable cannot be
        changed or removed, and the plan of an approved unit configuration cannot be changed.
        Setting the freeze back to draft or under review opens the design again."""
        locked = (
            isinstance(row, m.DesignDeliverable) and row.status == c.AreaStatus.APPROVED.value
        ) or (
            isinstance(row, m.UnitConfiguration)
            and row.status == c.AreaStatus.APPROVED.value
            and (
                data is None
                or not isinstance(data, s.UnitConfigurationIn)
                or (data.planned_units, data.planned_saleable_sqft)
                != (row.planned_units, row.planned_saleable_sqft)
            )
        )
        if not locked:
            return
        freeze = await self.repo.approved_freeze(organization_id, project_id)
        if freeze is not None:
            code = f"{s.DesignFreezeOut.PREFIX}-{freeze.number:03d}"
            raise ConflictError(
                f"The design is frozen ({code} {freeze.name}). Reopen the freeze baseline "
                "before changing what has been approved."
            )

    async def _note_revision(self, row: m.DesignDeliverable, actor: Actor | None) -> None:
        await self.repo.add(
            m.DeliverableRevision(
                organization_id=row.organization_id,
                project_id=row.project_id,
                deliverable_id=row.id,
                revision=row.revision,
                status=row.status,
                changed_by=actor[0] if actor else None,
                changed_by_name=actor[1] if actor else None,
                # The clock of the server, not of the transaction, so changes made in one
                # transaction still come out in the order they were made.
                created_at=datetime.now(UTC),
            )
        )

    async def deliverable_revisions(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, deliverable_id: uuid.UUID
    ) -> Sequence[m.DeliverableRevision]:
        await self._check_project(organization_id, project_id)
        await self._row(DESIGN_DELIVERABLES, organization_id, project_id, deliverable_id)
        return await self.repo.deliverable_revisions(organization_id, project_id, deliverable_id)

    async def sales_readiness(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.SalesReadinessOut:
        """Whether the plan and the design are settled enough to release the flats for sale: what
        passes and what is still open. Where the project holds the release back, the flats cannot
        be opened for sale until every check passes."""
        await self._check_project(organization_id, project_id)
        mix = await self.product_mix(organization_id, project_id)
        count, approved = self.repo.count_where, c.AreaStatus.APPROVED.value
        deliverable, freeze, item = m.DesignDeliverable, m.DesignFreeze, m.SpecificationItem
        deliverables = await count(deliverable, organization_id, project_id)
        approved_deliverables = await count(
            deliverable, organization_id, project_id, deliverable.status == approved
        )
        freezes = await count(freeze, organization_id, project_id)
        approved_freezes = await count(
            freeze, organization_id, project_id, freeze.status == approved
        )
        items = await count(item, organization_id, project_id)
        approved_items = await count(item, organization_id, project_id, item.status == approved)
        unplanned = [r.name for r in mix.rows if r.planned_units is None]
        unapproved = [r.name for r in mix.rows if r.configuration_status != c.AreaStatus.APPROVED]
        off_plan = [r.name for r in mix.rows if r.variance_units not in (None, 0)]

        def check(key: str, label: str, passed: bool, ok: str, open_: str) -> s.ReadinessCheck:
            return s.ReadinessCheck(
                key=key, label=label, passed=passed, detail=ok if passed else open_
            )

        def names(values: list[str]) -> str:
            return ", ".join(values)

        checks = [
            check(
                "flats", "Flats are set up", mix.total_flats > 0,
                f"{mix.total_flats} flats.", "No flats are set up yet.",
            ),
            check(
                "plan", "Every flat type has a planned number of flats",
                not unplanned and bool(mix.rows),
                "All flat types are planned.", f"No plan for {names(unplanned)}.",
            ),
            check(
                "plan_matches", "The flats set up match the plan", not off_plan and bool(mix.rows),
                "The flats match the plan.", f"Different from the plan: {names(off_plan)}.",
            ),
            check(
                "configurations", "Every flat type has an approved configuration",
                not unapproved and bool(mix.rows),
                "All configurations are approved.", f"Not approved: {names(unapproved)}.",
            ),
            check(
                "deliverables", "Every design deliverable is approved",
                deliverables > 0 and approved_deliverables == deliverables,
                f"{approved_deliverables} of {deliverables} approved.",
                f"{approved_deliverables} of {deliverables} approved."
                if deliverables
                else "No deliverables have been added.",
            ),
            check(
                "freeze", "The design freeze is approved",
                freezes > 0 and approved_freezes == freezes,
                "The design is frozen.",
                "No design freeze baseline has been added."
                if freezes == 0
                else f"{approved_freezes} of {freezes} baselines approved.",
            ),
            check(
                "specifications", "Every specification is approved",
                items > 0 and approved_items == items,
                f"{approved_items} of {items} approved.",
                f"{approved_items} of {items} approved." if items else "No specifications added.",
            ),
        ]  # fmt: skip
        setting = await self.repo.design_setting(organization_id, project_id)
        return s.SalesReadinessOut(
            ready=all(x.passed for x in checks),
            checks=checks,
            block_release=bool(setting and setting.block_release),
        )

    async def set_design_settings(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        data: s.DesignSettingsIn,
        client: ClientInfo,
    ) -> s.SalesReadinessOut:
        """Turn on or off the holding back of the flats until the design is ready."""
        org = ctx.organization.id
        await self._check_project(org, project_id)
        setting = await self.repo.design_setting(org, project_id)
        if setting is None:
            await self.repo.add(
                m.DesignSetting(
                    organization_id=org, project_id=project_id, block_release=data.block_release
                )
            )
        else:
            setting.block_release = data.block_release
        await record_audit(
            self.session,
            ctx,
            client,
            category="Inventory",
            action="Held back the sale of flats until the design is ready"
            if data.block_release
            else "Stopped holding back the sale of flats",
            detail="",
        )
        await self.session.commit()
        return await self.sales_readiness(org, project_id)

    async def release_blocker(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> str | None:
        """Why flats cannot be released for sale now, or None when they can."""
        readiness = await self.sales_readiness(organization_id, project_id)
        if not readiness.block_release or readiness.ready:
            return None
        open_ = "; ".join(x.label for x in readiness.checks if not x.passed)
        return (
            "This project holds the sale of flats back until the design is ready. Still open: "
            f"{open_}. See Design & Product Planning."
        )

    async def generate_floors(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, data: s.FloorGenerateIn
    ) -> s.FloorGenerateOut:
        """Give a building a record for each of its floors from its design: the use, the height and
        the flats on it. A floor that already has a record (by name) is left exactly as it is."""
        await self._check_project(organization_id, project_id)
        layout = await tower_layout(self.session, organization_id, project_id, data.tower_id)
        if layout is None:
            raise UnprocessableError("That building is not part of this project.")
        height = layout.floor_height_m
        if height is None and layout.building_height_m is not None and layout.floors > 0:
            height = (layout.building_height_m / layout.floors).quantize(Decimal("0.01"))
        if height is not None and not (Decimal(0) < height <= Decimal(30)):
            height = None
        taken = await self.repo.floor_names(organization_id, project_id, data.tower_id)
        rows: list[m.FloorConfiguration] = []
        skipped = 0
        for floor, kind in enumerate(floor_types(layout), start=1):
            name = f"Floor {floor}"
            if name.lower() in taken:
                skipped += 1
                continue
            rows.append(
                m.FloorConfiguration(
                    organization_id=organization_id,
                    project_id=project_id,
                    number=await self.repo.next_number(
                        m.FloorConfiguration, organization_id, project_id
                    ),
                    tower_id=data.tower_id,
                    name=name,
                    floor_type=kind.value,
                    height_m=height,
                    # Flats are only counted once some are set up; before that it is not known.
                    unit_count=(
                        layout.flats_by_floor.get(floor, 0) if layout.flats_by_floor else None
                    ),
                    status=c.AreaStatus.DRAFT.value,
                )
            )
            await self.repo.add(rows[-1])
        try:
            await self.session.commit()
        except IntegrityError as error:
            await self.session.rollback()
            raise ConflictError("The floors could not be created. Try again.") from error
        for row in rows:
            await self.session.refresh(row)
        return s.FloorGenerateOut(
            created=len(rows),
            skipped=skipped,
            rows=[s.FloorConfigurationOut.model_validate(row) for row in rows],
        )

    async def replace(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        data: s.RegisterIn,
        audit: AuditHook | None = None,
        actor: Actor | None = None,
    ) -> Any:
        row = await self._row(reg, organization_id, project_id, row_id)
        await self._check_links(organization_id, project_id, data, row_id=row_id)
        await self._check_frozen(organization_id, project_id, row, data)
        before = (row.revision, row.status) if isinstance(row, m.DesignDeliverable) else None
        for field, value in _plain(data).items():
            setattr(row, field, value)
        if isinstance(row, m.DesignDeliverable) and before != (row.revision, row.status):
            await self._note_revision(row, actor)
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
        await self._check_frozen(organization_id, project_id, row, None)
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
        if isinstance(row, m.SpecificationItem):
            used = await self.repo.specification_mappings(organization_id, project_id, row_id)
            if used:
                raise ConflictError("This specification still has BOQ mappings. Remove them first.")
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
            logins = await employee_user_ids(
                self.session, organization_id, {i.employee_id for i in items}
            )
            accounts = await accounts_of_users(self.session, organization_id, set(logins.values()))
            allowed = await accounts_with_access(
                self.session, organization_id, project_id, set(accounts.values())
            )
            for item in items:
                user = logins.get(item.employee_id)
                account = accounts.get(user) if user is not None else None
                item.approval_access = (
                    "no_login"
                    if account is None
                    else "ready"
                    if account in allowed
                    else "no_project_access"
                )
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
            design=await self._design(organization_id, project_id),
            specifications=await self._specifications(organization_id, project_id),
            schedules=await self._schedules(organization_id, project_id),
            team=await self._team(organization_id, project_id),
        )

    async def product_mix(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.ProductMixOut:
        """Each flat type with the flats it holds, set against what the design planned for it."""
        await self._check_project(organization_id, project_id)
        stats = await unit_type_stats(self.session, organization_id, project_id)
        configs = await self.repo.configurations(organization_id, project_id)
        rows: list[s.ProductMixRow] = []
        for t in stats:
            plan = configs.get(t.unit_type_id)
            planned = plan.planned_units if plan else None
            rows.append(
                s.ProductMixRow(
                    unit_type_id=t.unit_type_id,
                    name=t.name,
                    bedrooms=t.bedrooms,
                    flats=t.flats,
                    open_flats=t.open_flats,
                    min_saleable_sqft=t.min_saleable,
                    max_saleable_sqft=t.max_saleable,
                    avg_saleable_sqft=t.avg_saleable,
                    total_saleable_sqft=t.total_saleable,
                    avg_carpet_sqft=t.avg_carpet,
                    avg_balcony_sqft=t.avg_balcony,
                    avg_common_sqft=t.avg_common,
                    corner_flats=t.corner,
                    ready_flats=t.ready,
                    mortgaged_flats=t.mortgaged,
                    landowner_flats=t.landowner,
                    developer_flats=t.developer,
                    planned_units=planned,
                    planned_saleable_sqft=plan.planned_saleable_sqft if plan else None,
                    variance_units=None if planned is None else t.flats - planned,
                    configuration_id=plan.id if plan else None,
                    configuration_code=(
                        f"{s.UnitConfigurationOut.PREFIX}-{plan.number:03d}" if plan else None
                    ),
                    configuration_status=c.AreaStatus(plan.status) if plan else None,
                    target_segment=plan.target_segment if plan else None,
                    specification_package=plan.specification_package if plan else None,
                )
            )
        plans = [r.planned_units for r in rows if r.planned_units is not None]
        return s.ProductMixOut(
            rows=rows,
            total_flats=sum(r.flats for r in rows),
            total_open_flats=sum(r.open_flats for r in rows),
            total_saleable_sqft=sum((r.total_saleable_sqft for r in rows), Decimal(0)),
            total_planned_units=sum(plans) if plans else None,
        )

    async def specification_coverage(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.SpecificationCoverageOut:
        """What is missing from the specifications: groups with nothing in them, specifications no
        BOQ line points at, BOQ lines with no approved grade, and the package of each flat type."""
        await self._check_project(organization_id, project_id)
        count = self.repo.count_where
        unmapped, first = await self.repo.unmapped_items(organization_id, project_id, 20)
        stats = await unit_type_stats(self.session, organization_id, project_id)
        configs = await self.repo.configurations(organization_id, project_id)
        packages: list[s.SpecPackageRow] = []
        for t in stats:
            plan = configs.get(t.unit_type_id)
            packages.append(
                s.SpecPackageRow(
                    unit_type_id=t.unit_type_id,
                    name=t.name,
                    flats=t.flats,
                    specification_package=plan.specification_package if plan else None,
                    configuration_status=c.AreaStatus(plan.status) if plan else None,
                )
            )
        return s.SpecificationCoverageOut(
            groups=await count(m.SpecificationGroup, organization_id, project_id),
            groups_without_items=await self.repo.groups_without_items(organization_id, project_id),
            items=await count(m.SpecificationItem, organization_id, project_id),
            items_without_mapping=unmapped,
            unmapped_items=[
                s.SpecGap(
                    code=f"{s.SpecificationItemOut.PREFIX}-{row.number:03d}",
                    name=row.name,
                    spec_group=row.spec_group,
                )
                for row in first
            ],
            mappings_without_grade=await self.repo.mappings_without_grade(
                organization_id, project_id
            ),
            packages=packages,
            flats_without_package=sum(p.flats for p in packages if not p.specification_package),
        )

    async def schedule_check(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.ScheduleCheckOut:
        """Each flat type with its rooms set against its carpet area and its openings, and the
        doors, windows and ventilators the project needs in all (the number in a flat times the
        flats of its type)."""
        await self._check_project(organization_id, project_id)
        stats = await unit_type_stats(self.session, organization_id, project_id)
        configs = await self.repo.configurations(organization_id, project_id)
        rooms = await self.repo.room_totals(organization_id, project_id)
        opening_rows = await self.repo.opening_totals(organization_id, project_id)
        flats_of = {t.unit_type_id: t.flats for t in stats}
        all_flats = sum(flats_of.values())
        rows: list[s.ScheduleTypeRow] = []
        for t in stats:
            plan = configs.get(t.unit_type_id)
            count, area_sqm = rooms.get(t.unit_type_id, (0, Decimal(0)))
            rooms_sqft = (area_sqm * SQFT_PER_SQM).quantize(Decimal("0.01")) if area_sqm else None
            check: Literal["no_rooms", "no_carpet", "ok", "over", "short"]
            if count == 0:
                check = "no_rooms"
            elif t.avg_carpet is None or rooms_sqft is None:
                check = "no_carpet"
            elif rooms_sqft > t.avg_carpet * Decimal("1.05"):
                check = "over"
            elif rooms_sqft < t.avg_carpet * Decimal("0.7"):
                check = "short"
            else:
                check = "ok"
            openings = sum(
                n for type_id, _, n, _ in opening_rows if type_id in (t.unit_type_id, None)
            )
            rows.append(
                s.ScheduleTypeRow(
                    unit_type_id=t.unit_type_id,
                    name=t.name,
                    flats=t.flats,
                    planned_units=plan.planned_units if plan else None,
                    configuration_status=c.AreaStatus(plan.status) if plan else None,
                    rooms=count,
                    rooms_sqft=rooms_sqft,
                    avg_carpet_sqft=t.avg_carpet,
                    room_check=check,
                    openings=openings,
                    ready=count > 0 and openings > 0,
                )
            )
        totals: dict[str, list[int]] = {}
        for type_id, kind, n, per in opening_rows:
            flats = all_flats if type_id is None else flats_of.get(type_id, 0)
            kinds_and_quantity = totals.setdefault(kind, [0, 0])
            kinds_and_quantity[0] += n
            kinds_and_quantity[1] += per * flats
        openings_out = [
            s.OpeningTotal(opening_type=c.OpeningType(kind), kinds=v[0], quantity=v[1])
            for kind, v in sorted(totals.items())
        ]
        return s.ScheduleCheckOut(
            rows=rows,
            openings=openings_out,
            total_openings=sum(o.quantity for o in openings_out),
            flats_without_configuration=sum(
                r.flats for r in rows if r.configuration_status is None
            ),
        )

    @staticmethod
    def _page_status(rows: int, approved: int) -> s.PageStatus:
        """Nothing entered yet, everything approved, or somewhere in between."""
        return "not_started" if rows == 0 else "complete" if approved == rows else "in_progress"

    async def _design(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.DesignSummary:
        count, approved = self.repo.count_where, c.AreaStatus.APPROVED.value
        deliverable, freeze = m.DesignDeliverable, m.DesignFreeze
        deliverables = await count(deliverable, organization_id, project_id)
        approved_deliverables = await count(
            deliverable, organization_id, project_id, deliverable.status == approved
        )
        freezes = await count(freeze, organization_id, project_id)
        approved_freezes = await count(
            freeze, organization_id, project_id, freeze.status == approved
        )
        return s.DesignSummary(
            status=self._page_status(
                deliverables + freezes, approved_deliverables + approved_freezes
            ),
            deliverables=deliverables,
            approved_deliverables=approved_deliverables,
            open_deliverables=deliverables - approved_deliverables,
            streams=await self.repo.distinct_count(
                deliverable, deliverable.discipline, organization_id, project_id
            ),
            freezes=freezes,
            approved_freezes=approved_freezes,
            unit_types=await count_unit_types(self.session, organization_id, project_id),
            flats=await count_units(self.session, organization_id, project_id),
        )

    async def _specifications(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.SpecificationsSummary:
        count, approved = self.repo.count_where, c.AreaStatus.APPROVED.value
        item, mapping = m.SpecificationItem, m.BoqMapping
        items = await count(item, organization_id, project_id)
        approved_items = await count(item, organization_id, project_id, item.status == approved)
        in_review = await count(
            item,
            organization_id,
            project_id,
            item.status == c.AreaStatus.UNDER_REVIEW.value,
        )
        return s.SpecificationsSummary(
            status=self._page_status(items, approved_items),
            groups=await count(m.SpecificationGroup, organization_id, project_id),
            items=items,
            approved_items=approved_items,
            items_for_review=in_review,
            mappings=await count(mapping, organization_id, project_id),
            linked_mappings=await count(
                mapping,
                organization_id,
                project_id,
                mapping.status == c.BoqLinkStatus.LINKED.value,
            ),
        )

    async def _schedules(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.SchedulesSummary:
        count, approved = self.repo.count_where, c.AreaStatus.APPROVED.value
        room, opening, config = m.RoomSchedule, m.OpeningSchedule, m.UnitConfiguration
        rooms = await count(room, organization_id, project_id)
        approved_rooms = await count(room, organization_id, project_id, room.status == approved)
        openings = await count(opening, organization_id, project_id)
        approved_openings = await count(
            opening, organization_id, project_id, opening.status == approved
        )
        configurations = await count(config, organization_id, project_id)
        approved_configurations = await count(
            config, organization_id, project_id, config.status == approved
        )
        approved_types = await self.repo.approved_configuration_types(organization_id, project_id)
        return s.SchedulesSummary(
            status=self._page_status(
                rooms + openings + configurations,
                approved_rooms + approved_openings + approved_configurations,
            ),
            unit_types=await count_unit_types(self.session, organization_id, project_id),
            unit_types_with_rooms=await self.repo.distinct_count(
                room, room.unit_type_id, organization_id, project_id
            ),
            configurations=configurations,
            approved_configurations=approved_configurations,
            mapped_flats=await count_units_of_types(
                self.session, organization_id, project_id, approved_types
            ),
            rooms=rooms,
            approved_rooms=approved_rooms,
            openings=openings,
            approved_openings=approved_openings,
            flats=await count_units(self.session, organization_id, project_id),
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
