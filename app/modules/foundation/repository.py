"""Data access only: no business rules, no commits. Every read takes the organization and the
project and filters on both; row level security is a second wall behind this one."""

import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.foundation import choices as c
from app.modules.foundation import models as m
from app.modules.foundation.catalogue import Register


def _mine(model: type[m.FoundationRow], organization_id: uuid.UUID, project_id: uuid.UUID) -> Any:
    return (model.organization_id == organization_id, model.project_id == project_id)


class FoundationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- the registers ---------------------------------------------------------------------

    async def get(
        self, reg: Register, organization_id: uuid.UUID, project_id: uuid.UUID, row_id: uuid.UUID
    ) -> Any | None:
        return await self.session.scalar(
            select(reg.model).where(
                *_mine(reg.model, organization_id, project_id), reg.model.id == row_id
            )
        )

    async def search(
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
        model: Any = reg.model
        conditions: list[ColumnElement[bool]] = list(_mine(model, organization_id, project_id))
        if text:
            # Escape LIKE marks so a "%" typed in the box finds a "%" and not everything.
            pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            conditions.append(
                or_(*(getattr(model, col).ilike(pattern, escape="\\") for col in reg.search))
            )
        if status and reg.status:
            conditions.append(getattr(model, reg.status) == status)
        if parcel_id is not None and hasattr(model, "parcel_id"):
            conditions.append(model.parcel_id == parcel_id)
        total = (
            await self.session.scalar(select(func.count()).select_from(model).where(*conditions))
            or 0
        )
        order = (model.number,) if reg.numbered else (model.created_at, model.id)
        rows = await self.session.scalars(
            select(model).where(*conditions).order_by(*order).limit(limit).offset(offset)
        )
        return rows.all(), total

    async def next_number(
        self, model: type[m.NumberedRow], organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> int:
        highest = await self.session.scalar(
            select(func.max(model.number)).where(*_mine(model, organization_id, project_id))
        )
        return (highest or 0) + 1

    async def add(self, row: m.FoundationRow) -> None:
        self.session.add(row)
        await self.session.flush()

    async def delete(self, row: m.FoundationRow) -> None:
        await self.session.delete(row)
        await self.session.flush()

    # --- links -----------------------------------------------------------------------------

    async def parcel_exists(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, parcel_id: uuid.UUID
    ) -> bool:
        return (
            await self.session.scalar(
                select(m.LandParcel.id).where(
                    *_mine(m.LandParcel, organization_id, project_id), m.LandParcel.id == parcel_id
                )
            )
            is not None
        )

    async def approval_exists(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, approval_id: uuid.UUID
    ) -> bool:
        return (
            await self.session.scalar(
                select(m.Approval.id).where(
                    *_mine(m.Approval, organization_id, project_id), m.Approval.id == approval_id
                )
            )
            is not None
        )

    async def parcel_users(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, parcel_id: uuid.UUID
    ) -> int:
        """How many owners, documents and risks point at the parcel."""
        total = 0
        for model in (m.LandOwner, m.LandDocument, m.LegalRisk):
            total += (
                await self.session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(*_mine(model, organization_id, project_id), model.parcel_id == parcel_id)
                )
                or 0
            )
        return total

    async def approval_follow_ups(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, approval_id: uuid.UUID
    ) -> int:
        return (
            await self.session.scalar(
                select(func.count())
                .select_from(m.ApprovalFollowUp)
                .where(
                    *_mine(m.ApprovalFollowUp, organization_id, project_id),
                    m.ApprovalFollowUp.approval_id == approval_id,
                )
            )
            or 0
        )

    async def other_shares(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        parcel_id: uuid.UUID,
        *,
        except_id: uuid.UUID | None,
    ) -> Decimal:
        """The shares already given to the parcel's other owners."""
        query = select(func.coalesce(func.sum(m.LandOwner.share_percent), 0)).where(
            *_mine(m.LandOwner, organization_id, project_id), m.LandOwner.parcel_id == parcel_id
        )
        if except_id is not None:
            query = query.where(m.LandOwner.id != except_id)
        return Decimal(await self.session.scalar(query) or 0)

    # --- the land allocation ---------------------------------------------------------------

    async def allocation(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> m.LandAllocation | None:
        return await self.session.scalar(
            select(m.LandAllocation).where(*_mine(m.LandAllocation, organization_id, project_id))
        )

    # --- the summary -----------------------------------------------------------------------

    async def floor_name_taken(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        tower_id: uuid.UUID,
        name: str,
        *,
        except_id: uuid.UUID | None,
    ) -> bool:
        floor = m.FloorConfiguration
        found = await self.session.scalar(
            select(floor.id).where(
                *_mine(floor, organization_id, project_id),
                floor.tower_id == tower_id,
                func.lower(floor.name) == name.lower(),
                floor.id != except_id if except_id else true(),
            )
        )
        return found is not None

    async def room_name_taken(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        unit_type_id: uuid.UUID,
        name: str,
        *,
        except_id: uuid.UUID | None,
    ) -> bool:
        room = m.RoomSchedule
        found = await self.session.scalar(
            select(room.id).where(
                *_mine(room, organization_id, project_id),
                room.unit_type_id == unit_type_id,
                func.lower(room.name) == name.lower(),
                room.id != except_id if except_id else true(),
            )
        )
        return found is not None

    async def specification_exists(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, specification_id: uuid.UUID
    ) -> bool:
        item = m.SpecificationItem
        found = await self.session.scalar(
            select(item.id).where(
                *_mine(item, organization_id, project_id), item.id == specification_id
            )
        )
        return found is not None

    async def distinct_count(
        self,
        model: Any,
        column: Any,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
    ) -> int:
        """How many different values of a column the project's rows hold."""
        return (
            await self.session.scalar(
                select(func.count(func.distinct(column))).where(
                    *_mine(model, organization_id, project_id)
                )
            )
            or 0
        )

    async def approved_configuration_types(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> list[uuid.UUID]:
        config = m.UnitConfiguration
        rows = await self.session.scalars(
            select(config.unit_type_id).where(
                *_mine(config, organization_id, project_id),
                config.status == c.AreaStatus.APPROVED.value,
            )
        )
        return list(rows)

    async def configurations(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> dict[uuid.UUID, m.UnitConfiguration]:
        """The unit configurations of the project by flat type (a flat type has one)."""
        config = m.UnitConfiguration
        rows = await self.session.scalars(
            select(config).where(*_mine(config, organization_id, project_id))
        )
        return {row.unit_type_id: row for row in rows}

    async def configuration_taken(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        unit_type_id: uuid.UUID,
        *,
        except_id: uuid.UUID | None,
    ) -> bool:
        config = m.UnitConfiguration
        found = await self.session.scalar(
            select(config.id).where(
                *_mine(config, organization_id, project_id),
                config.unit_type_id == unit_type_id,
                config.id != except_id if except_id else true(),
            )
        )
        return found is not None

    async def specification_mappings(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, specification_id: uuid.UUID
    ) -> int:
        return await self.count_where(
            m.BoqMapping,
            organization_id,
            project_id,
            m.BoqMapping.specification_id == specification_id,
        )

    async def approved_freeze(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> m.DesignFreeze | None:
        """An approved design freeze baseline of the project, if there is one."""
        freeze = m.DesignFreeze
        return await self.session.scalar(
            select(freeze)
            .where(
                *_mine(freeze, organization_id, project_id),
                freeze.status == c.AreaStatus.APPROVED.value,
            )
            .order_by(freeze.number)
            .limit(1)
        )

    async def deliverable_revisions(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, deliverable_id: uuid.UUID
    ) -> list[m.DeliverableRevision]:
        rev = m.DeliverableRevision
        rows = await self.session.scalars(
            select(rev)
            .where(*_mine(rev, organization_id, project_id), rev.deliverable_id == deliverable_id)
            .order_by(rev.created_at.desc(), rev.id)
            .limit(100)
        )
        return list(rows)

    async def groups_without_items(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> list[str]:
        group, item = m.SpecificationGroup, m.SpecificationItem
        used = (
            select(item.id)
            .where(*_mine(item, organization_id, project_id), item.spec_group == group.name)
            .exists()
        )
        rows = await self.session.scalars(
            select(group.name)
            .where(*_mine(group, organization_id, project_id), ~used)
            .order_by(group.number)
        )
        return list(rows)

    async def unmapped_items(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, limit: int
    ) -> tuple[int, list[m.SpecificationItem]]:
        """The specifications no BOQ mapping points at: how many, and the first few."""
        item, mapping = m.SpecificationItem, m.BoqMapping
        mapped = (
            select(mapping.id)
            .where(
                *_mine(mapping, organization_id, project_id),
                mapping.specification_id == item.id,
            )
            .exists()
        )
        where = (*_mine(item, organization_id, project_id), ~mapped)
        total = await self.session.scalar(select(func.count()).select_from(item).where(*where))
        rows = await self.session.scalars(
            select(item).where(*where).order_by(item.number).limit(limit)
        )
        return total or 0, list(rows)

    async def mappings_without_grade(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> int:
        mapping = m.BoqMapping
        return await self.count_where(
            mapping,
            organization_id,
            project_id,
            or_(mapping.approved_grade.is_(None), mapping.approved_grade == ""),
        )

    async def room_totals(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> dict[uuid.UUID, tuple[int, Decimal]]:
        """For each flat type: its rooms and the floor area they add up to (sq m)."""
        room = m.RoomSchedule
        rows = await self.session.execute(
            select(room.unit_type_id, func.count(), func.coalesce(func.sum(room.floor_area_sqm), 0))
            .where(*_mine(room, organization_id, project_id))
            .group_by(room.unit_type_id)
        )
        return {type_id: (count, Decimal(area or 0)) for type_id, count, area in rows.all()}

    async def opening_totals(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> list[tuple[uuid.UUID | None, str, int, int]]:
        """Per flat type (none for all) and kind of opening: the openings listed and the number
        each flat has of them."""
        opening = m.OpeningSchedule
        rows = await self.session.execute(
            select(
                opening.unit_type_id,
                opening.opening_type,
                func.count(),
                func.coalesce(func.sum(opening.quantity_per_unit), 0),
            )
            .where(*_mine(opening, organization_id, project_id))
            .group_by(opening.unit_type_id, opening.opening_type)
        )
        return [(t, kind, int(n), int(per)) for t, kind, n, per in rows.all()]

    async def type_is_scheduled(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, unit_type_id: uuid.UUID
    ) -> bool:
        """Whether a flat type has at least one room and at least one opening (its own, or one
        that applies to every flat type)."""
        opening = m.OpeningSchedule
        rooms = await self.count_where(
            m.RoomSchedule,
            organization_id,
            project_id,
            m.RoomSchedule.unit_type_id == unit_type_id,
        )
        openings = await self.count_where(
            opening,
            organization_id,
            project_id,
            or_(opening.unit_type_id == unit_type_id, opening.unit_type_id.is_(None)),
        )
        return rooms > 0 and openings > 0

    async def floor_names(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID
    ) -> set[str]:
        """The names (lower case) of the floors already set up for a building."""
        floor = m.FloorConfiguration
        rows = await self.session.scalars(
            select(floor.name).where(
                *_mine(floor, organization_id, project_id), floor.tower_id == tower_id
            )
        )
        return {name.lower() for name in rows}

    async def gross_plot_sqm(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> Decimal | None:
        """The proposed area of the area-statement line called Gross plot area, if there is one."""
        line = m.AreaStatement
        return await self.session.scalar(
            select(line.proposed_sqm)
            .where(
                *_mine(line, organization_id, project_id),
                func.lower(line.name) == "gross plot area",
            )
            .order_by(line.number)
            .limit(1)
        )

    async def built_up_sqm(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> Decimal:
        floor = m.FloorConfiguration
        return await self.session.scalar(
            select(func.coalesce(func.sum(floor.area_sqm), 0)).where(
                *_mine(floor, organization_id, project_id)
            )
        ) or Decimal(0)

    async def land_figures(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> tuple[int, Decimal, Decimal, int, int, int, int]:
        """Parcels, area, developable area, owners, parcels with owners, parcels whose owners'
        shares do not add up to 100%, and parcels that are not yet verified."""
        parcel = m.LandParcel
        parcels, area, developable = (
            await self.session.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(parcel.area_sqm), 0),
                    func.coalesce(func.sum(parcel.net_developable_sqm), 0),
                ).where(*_mine(parcel, organization_id, project_id))
            )
        ).one()
        owners = (
            await self.session.scalar(
                select(func.count())
                .select_from(m.LandOwner)
                .where(*_mine(m.LandOwner, organization_id, project_id))
            )
            or 0
        )
        shares = (
            await self.session.execute(
                select(parcel.id, func.coalesce(func.sum(m.LandOwner.share_percent), 0))
                .outerjoin(m.LandOwner, m.LandOwner.parcel_id == parcel.id)
                .where(*_mine(parcel, organization_id, project_id))
                .group_by(parcel.id)
            )
        ).all()
        with_owners = sum(1 for _, total in shares if (total or 0) > 0)
        unreconciled = sum(1 for _, total in shares if Decimal(total or 0) != 100)
        unverified = (
            await self.session.scalar(
                select(func.count())
                .select_from(parcel)
                .where(
                    *_mine(parcel, organization_id, project_id),
                    parcel.title_status.not_in(
                        [c.ReviewStatus.VERIFIED.value, c.ReviewStatus.APPROVED.value]
                    ),
                )
            )
            or 0
        )
        return (
            int(parcels),
            Decimal(area or 0),
            Decimal(developable or 0),
            int(owners),
            with_owners,
            unreconciled,
            int(unverified),
        )

    async def design_setting(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> m.DesignSetting | None:
        return await self.session.scalar(
            select(m.DesignSetting).where(*_mine(m.DesignSetting, organization_id, project_id))
        )

    async def count_where(
        self,
        model: type[m.FoundationRow],
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *conditions: ColumnElement[bool],
    ) -> int:
        return (
            await self.session.scalar(
                select(func.count())
                .select_from(model)
                .where(*_mine(model, organization_id, project_id), *conditions)
            )
            or 0
        )
