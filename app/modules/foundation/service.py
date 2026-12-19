"""Business rules and transaction boundaries (commit happens here, once per use case)."""

import uuid
from collections.abc import Sequence
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.foundation import choices as c
from app.modules.foundation import models as m
from app.modules.foundation import schemas as s
from app.modules.foundation.catalogue import Register
from app.modules.foundation.repository import FoundationRepository
from app.modules.inventory.interface import (
    TowerLayout,
    count_unit_types,
    count_units,
    count_units_of_types,
    tower_exists,
    tower_facts,
    tower_layout,
    unit_type_exists,
)
from app.modules.projects.interface import general_missing, project_exists

NUMBER_ATTEMPTS = 4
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
        approval_id = getattr(data, "approval_id", None)
        if approval_id is not None and not await self.repo.approval_exists(
            organization_id, project_id, approval_id
        ):
            raise UnprocessableError("That approval is not part of this project.")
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

    async def create(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.RegisterIn,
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
    ) -> Any:
        row = await self._row(reg, organization_id, project_id, row_id)
        await self._check_links(organization_id, project_id, data, row_id=row_id)
        for field, value in _plain(data).items():
            setattr(row, field, value)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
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
        if isinstance(row, m.SpecificationItem):
            used = await self.repo.specification_mappings(organization_id, project_id, row_id)
            if used:
                raise ConflictError("This specification still has BOQ mappings. Remove them first.")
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
