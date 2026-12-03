"""Business logic and transaction boundaries for HRMS labour and safety."""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.hrms.labour_safety_models import (
    ContractorDeployment,
    LabourContractor,
    MusterRoll,
    SafetyIncident,
    SafetyPermit,
    ToolboxTalk,
)
from app.modules.hrms.labour_safety_repository import HrmsRepository
from app.modules.hrms.labour_safety_schemas import (
    ContractorCreate,
    ContractorUpdate,
    DeploymentCreate,
    DeploymentUpdate,
    HrmsSummary,
    MusterRollCreate,
    PermitCreate,
    PermitUpdate,
    SafetyIncidentCreate,
    SafetyIncidentUpdate,
    ToolboxTalkCreate,
)
from app.modules.hrms.ops_repository import HrmsOpsRepository
from app.modules.projects.interface import project_exists


class HrmsService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = HrmsRepository(session)

    async def _require_project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        if not await project_exists(self.session, organization_id, project_id):
            raise NotFoundError("Project not found.")

    async def create_contractor(
        self, organization_id: uuid.UUID, data: ContractorCreate
    ) -> LabourContractor:
        if await self.repo.get_contractor_by_name(organization_id, data.name):
            raise ConflictError("A contractor with this name already exists.")
        row = LabourContractor(organization_id=organization_id, **data.model_dump())
        try:
            await self.repo.add(row)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A contractor with this name already exists.") from exc
        return row

    async def list_contractors(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[LabourContractor], int]:
        return await self.repo.list_contractors(
            organization_id, status=status, limit=limit, offset=offset
        )

    async def update_contractor(
        self, organization_id: uuid.UUID, contractor_id: uuid.UUID, data: ContractorUpdate
    ) -> LabourContractor:
        row = await self.repo.get_contractor(organization_id, contractor_id)
        if row is None:
            raise NotFoundError("Contractor not found.")
        changes = data.model_dump(exclude_unset=True)
        if (
            "name" in changes
            and changes["name"] != row.name
            and await self.repo.get_contractor_by_name(organization_id, changes["name"])
        ):
            raise ConflictError("A contractor with this name already exists.")
        for field, value in changes.items():
            setattr(row, field, value)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A contractor with this name already exists.") from exc
        return row

    async def create_deployment(
        self, organization_id: uuid.UUID, data: DeploymentCreate
    ) -> ContractorDeployment:
        await self._require_project(organization_id, data.project_id)
        contractor = await self.repo.get_contractor(organization_id, data.contractor_id)
        if contractor is None:
            raise NotFoundError("Contractor not found.")
        if contractor.status != "active":
            raise UnprocessableError("Cannot deploy an inactive contractor.")
        row = ContractorDeployment(organization_id=organization_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_deployments(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ContractorDeployment], int]:
        return await self.repo.list_deployments(
            organization_id, project_id=project_id, status=status, limit=limit, offset=offset
        )

    async def update_deployment(
        self, organization_id: uuid.UUID, deployment_id: uuid.UUID, data: DeploymentUpdate
    ) -> ContractorDeployment:
        row = await self.repo.get_deployment(organization_id, deployment_id)
        if row is None:
            raise NotFoundError("Deployment not found.")
        changes = data.model_dump(exclude_unset=True)
        next_end = changes.get("end_date", row.end_date)
        if next_end is not None and next_end < row.start_date:
            raise UnprocessableError("end_date must be on or after start_date.")
        for field, value in changes.items():
            setattr(row, field, value)
        await self.session.commit()
        return row

    async def create_muster_roll(
        self, organization_id: uuid.UUID, user_id: uuid.UUID, data: MusterRollCreate
    ) -> MusterRoll:
        deployment = await self.repo.get_deployment(organization_id, data.deployment_id)
        if deployment is None:
            raise NotFoundError("Deployment not found.")
        if deployment.status != "active":
            raise UnprocessableError("Cannot record muster roll on a completed deployment.")
        if await self.repo.get_muster_by_day(organization_id, deployment.id, data.work_date):
            raise ConflictError("Muster roll for this deployment and date already exists.")

        total_wage = (
            Decimal(data.headcount) * deployment.daily_wage_rate
            + data.overtime_hours * deployment.overtime_hourly_rate
        ).quantize(Decimal("0.01"))
        row = MusterRoll(
            organization_id=organization_id,
            project_id=deployment.project_id,
            deployment_id=deployment.id,
            work_date=data.work_date,
            headcount=data.headcount,
            overtime_hours=data.overtime_hours,
            total_wage=total_wage,
            notes=data.notes,
            recorded_by=user_id,
        )
        try:
            await self.repo.add(row)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("Muster roll for this deployment and date already exists.") from exc
        return row

    async def list_muster_rolls(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        work_date: date | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[MusterRoll], int]:
        return await self.repo.list_muster_rolls(
            organization_id, project_id=project_id, work_date=work_date, limit=limit, offset=offset
        )

    async def create_permit(
        self, organization_id: uuid.UUID, user_id: uuid.UUID, data: PermitCreate
    ) -> SafetyPermit:
        await self._require_project(organization_id, data.project_id)
        row = SafetyPermit(organization_id=organization_id, created_by=user_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_permits(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[SafetyPermit], int]:
        return await self.repo.list_permits(
            organization_id, project_id=project_id, status=status, limit=limit, offset=offset
        )

    async def update_permit(
        self, organization_id: uuid.UUID, permit_id: uuid.UUID, data: PermitUpdate
    ) -> SafetyPermit:
        row = await self.repo.get_permit(organization_id, permit_id)
        if row is None:
            raise NotFoundError("Safety permit not found.")
        changes = data.model_dump(exclude_unset=True)
        if row.status in ("closed", "revoked") and changes.get("status") == "active":
            raise UnprocessableError("Closed or revoked permits cannot be re-activated.")
        for field, value in changes.items():
            setattr(row, field, value)
        await self.session.commit()
        return row

    async def create_toolbox_talk(
        self, organization_id: uuid.UUID, data: ToolboxTalkCreate
    ) -> ToolboxTalk:
        await self._require_project(organization_id, data.project_id)
        row = ToolboxTalk(organization_id=organization_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_toolbox_talks(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ToolboxTalk], int]:
        return await self.repo.list_toolbox_talks(
            organization_id, project_id=project_id, limit=limit, offset=offset
        )

    async def create_incident(
        self, organization_id: uuid.UUID, data: SafetyIncidentCreate
    ) -> SafetyIncident:
        await self._require_project(organization_id, data.project_id)
        row = SafetyIncident(organization_id=organization_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_incidents(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[SafetyIncident], int]:
        return await self.repo.list_incidents(
            organization_id, project_id=project_id, status=status, limit=limit, offset=offset
        )

    async def update_incident(
        self, organization_id: uuid.UUID, incident_id: uuid.UUID, data: SafetyIncidentUpdate
    ) -> SafetyIncident:
        row = await self.repo.get_incident(organization_id, incident_id)
        if row is None:
            raise NotFoundError("Safety record not found.")
        changes = data.model_dump(exclude_unset=True)
        for field, value in changes.items():
            setattr(row, field, value)
        if changes.get("status") == "resolved":
            row.resolved_at = datetime.now(UTC)
        elif "status" in changes:
            row.resolved_at = None
        await self.session.commit()
        return row

    async def summary(
        self, organization_id: uuid.UUID, *, project_id: uuid.UUID | None = None
    ) -> HrmsSummary:
        counts = await self.repo.summary_counts(
            organization_id, today=datetime.now(UTC).date(), project_id=project_id
        )
        ops_counts = await HrmsOpsRepository(self.session).ops_summary_counts(
            organization_id, project_id=project_id
        )
        return HrmsSummary(**counts, **ops_counts)
