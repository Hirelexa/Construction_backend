"""Tenant-scoped queries for HRMS operations (never commits)."""

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.labour_safety_models import (
    ContractorDeployment,
    LabourContractor,
    MusterRoll,
    SafetyIncident,
    SafetyPermit,
    ToolboxTalk,
)


class HrmsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _list_page[T](
        self,
        model: type[T],
        *filters: ColumnElement[bool],
        order_by: tuple[Any, ...],
        limit: int,
        offset: int,
    ) -> tuple[Sequence[T], int]:
        total = (
            await self.session.scalar(select(func.count()).select_from(model).where(*filters)) or 0
        )
        rows = await self.session.scalars(
            select(model).where(*filters).order_by(*order_by).limit(limit).offset(offset)
        )
        return rows.all(), total

    async def add(self, row: Any) -> Any:
        self.session.add(row)
        await self.session.flush()
        return row

    async def get_contractor(
        self, organization_id: uuid.UUID, contractor_id: uuid.UUID
    ) -> LabourContractor | None:
        return await self.session.scalar(
            select(LabourContractor).where(
                LabourContractor.id == contractor_id,
                LabourContractor.organization_id == organization_id,
            )
        )

    async def get_contractor_by_name(
        self, organization_id: uuid.UUID, name: str
    ) -> LabourContractor | None:
        return await self.session.scalar(
            select(LabourContractor).where(
                LabourContractor.organization_id == organization_id,
                LabourContractor.name == name,
            )
        )

    async def list_contractors(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[LabourContractor], int]:
        filters: list[ColumnElement[bool]] = [LabourContractor.organization_id == organization_id]
        if status is not None:
            filters.append(LabourContractor.status == status)
        return await self._list_page(
            LabourContractor,
            *filters,
            order_by=(LabourContractor.name, LabourContractor.id),
            limit=limit,
            offset=offset,
        )

    async def get_deployment(
        self, organization_id: uuid.UUID, deployment_id: uuid.UUID
    ) -> ContractorDeployment | None:
        return await self.session.scalar(
            select(ContractorDeployment).where(
                ContractorDeployment.id == deployment_id,
                ContractorDeployment.organization_id == organization_id,
            )
        )

    async def list_deployments(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        status: str | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ContractorDeployment], int]:
        filters: list[ColumnElement[bool]] = [
            ContractorDeployment.organization_id == organization_id
        ]
        if project_id is not None:
            filters.append(ContractorDeployment.project_id == project_id)
        if status is not None:
            filters.append(ContractorDeployment.status == status)
        return await self._list_page(
            ContractorDeployment,
            *filters,
            order_by=(ContractorDeployment.created_at.desc(), ContractorDeployment.id),
            limit=limit,
            offset=offset,
        )

    async def get_muster_by_day(
        self, organization_id: uuid.UUID, deployment_id: uuid.UUID, work_date: date
    ) -> MusterRoll | None:
        return await self.session.scalar(
            select(MusterRoll).where(
                MusterRoll.organization_id == organization_id,
                MusterRoll.deployment_id == deployment_id,
                MusterRoll.work_date == work_date,
            )
        )

    async def list_muster_rolls(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        work_date: date | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[MusterRoll], int]:
        # This is the daily headcount log. Muster rolls generated from worker attendance have no
        # deployment or headcount and are listed by the site muster endpoints instead.
        filters: list[ColumnElement[bool]] = [
            MusterRoll.organization_id == organization_id,
            MusterRoll.source == "legacy_manual",
        ]
        if project_id is not None:
            filters.append(MusterRoll.project_id == project_id)
        if work_date is not None:
            filters.append(MusterRoll.work_date == work_date)
        return await self._list_page(
            MusterRoll,
            *filters,
            order_by=(MusterRoll.work_date.desc(), MusterRoll.created_at.desc(), MusterRoll.id),
            limit=limit,
            offset=offset,
        )

    async def get_permit(
        self, organization_id: uuid.UUID, permit_id: uuid.UUID
    ) -> SafetyPermit | None:
        return await self.session.scalar(
            select(SafetyPermit).where(
                SafetyPermit.id == permit_id, SafetyPermit.organization_id == organization_id
            )
        )

    async def list_permits(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        status: str | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[SafetyPermit], int]:
        filters: list[ColumnElement[bool]] = [SafetyPermit.organization_id == organization_id]
        if project_id is not None:
            filters.append(SafetyPermit.project_id == project_id)
        if status is not None:
            filters.append(SafetyPermit.status == status)
        return await self._list_page(
            SafetyPermit,
            *filters,
            order_by=(SafetyPermit.valid_from.desc(), SafetyPermit.id),
            limit=limit,
            offset=offset,
        )

    async def list_toolbox_talks(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ToolboxTalk], int]:
        filters: list[ColumnElement[bool]] = [ToolboxTalk.organization_id == organization_id]
        if project_id is not None:
            filters.append(ToolboxTalk.project_id == project_id)
        return await self._list_page(
            ToolboxTalk,
            *filters,
            order_by=(ToolboxTalk.talk_date.desc(), ToolboxTalk.created_at.desc(), ToolboxTalk.id),
            limit=limit,
            offset=offset,
        )

    async def get_incident(
        self, organization_id: uuid.UUID, incident_id: uuid.UUID
    ) -> SafetyIncident | None:
        return await self.session.scalar(
            select(SafetyIncident).where(
                SafetyIncident.id == incident_id, SafetyIncident.organization_id == organization_id
            )
        )

    async def list_incidents(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None = None,
        status: str | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[SafetyIncident], int]:
        filters: list[ColumnElement[bool]] = [SafetyIncident.organization_id == organization_id]
        if project_id is not None:
            filters.append(SafetyIncident.project_id == project_id)
        if status is not None:
            filters.append(SafetyIncident.status == status)
        return await self._list_page(
            SafetyIncident,
            *filters,
            order_by=(
                SafetyIncident.reported_date.desc(),
                SafetyIncident.created_at.desc(),
                SafetyIncident.id,
            ),
            limit=limit,
            offset=offset,
        )

    async def summary_counts(
        self, organization_id: uuid.UUID, *, today: date, project_id: uuid.UUID | None = None
    ) -> dict[str, int]:
        contractors = (
            await self.session.scalar(
                select(func.count())
                .select_from(LabourContractor)
                .where(
                    LabourContractor.organization_id == organization_id,
                    LabourContractor.status == "active",
                )
            )
            or 0
        )

        dep_filters: list[ColumnElement[bool]] = [
            ContractorDeployment.organization_id == organization_id,
            ContractorDeployment.status == "active",
        ]
        muster_filters: list[ColumnElement[bool]] = [
            MusterRoll.organization_id == organization_id,
            MusterRoll.work_date == today,
        ]
        permit_filters: list[ColumnElement[bool]] = [
            SafetyPermit.organization_id == organization_id,
            SafetyPermit.status == "active",
        ]
        talk_filters: list[ColumnElement[bool]] = [ToolboxTalk.organization_id == organization_id]
        inc_filters: list[ColumnElement[bool]] = [
            SafetyIncident.organization_id == organization_id,
            SafetyIncident.status.in_(("open", "investigating")),
        ]
        if project_id is not None:
            dep_filters.append(ContractorDeployment.project_id == project_id)
            muster_filters.append(MusterRoll.project_id == project_id)
            permit_filters.append(SafetyPermit.project_id == project_id)
            talk_filters.append(ToolboxTalk.project_id == project_id)
            inc_filters.append(SafetyIncident.project_id == project_id)

        active_deployments = (
            await self.session.scalar(
                select(func.count()).select_from(ContractorDeployment).where(*dep_filters)
            )
            or 0
        )
        muster_headcount_today = int(
            await self.session.scalar(
                select(func.coalesce(func.sum(MusterRoll.headcount), 0)).where(*muster_filters)
            )
            or 0
        )
        active_permits = (
            await self.session.scalar(
                select(func.count()).select_from(SafetyPermit).where(*permit_filters)
            )
            or 0
        )
        toolbox_talks = (
            await self.session.scalar(
                select(func.count()).select_from(ToolboxTalk).where(*talk_filters)
            )
            or 0
        )
        open_incidents = (
            await self.session.scalar(
                select(func.count()).select_from(SafetyIncident).where(*inc_filters)
            )
            or 0
        )

        return {
            "contractors": contractors,
            "active_deployments": active_deployments,
            "muster_headcount_today": muster_headcount_today,
            "active_permits": active_permits,
            "toolbox_talks": toolbox_talks,
            "open_incidents": open_incidents,
        }
