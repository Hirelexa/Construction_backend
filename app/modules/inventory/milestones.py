"""Construction milestones: the steps of a tower's construction, in order, and how far it has got.

A step opens once the one before it is completed. The progress (how many are completed, in
progress or yet to start, the last one completed and the one up next) is worked out from the
statuses when read; nothing is stored as a total. Only this module commits.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.errors import ConflictError, ErrorResponse, NotFoundError
from app.modules.auth.dependencies import (
    AuthContext,
    ClientDep,
    ClientInfo,
    CurrentAuth,
    record_audit,
    require_permission,
)
from app.modules.inventory.models import ConstructionMilestone

MilestoneStatus = Literal["yet_to_start", "in_progress", "completed"]
MAX_PER_TOWER = 60


class MilestoneCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tower_id: uuid.UUID
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class MilestoneUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: MilestoneStatus


class MilestoneOut(BaseModel):
    id: uuid.UUID
    tower_id: uuid.UUID
    seq: int
    name: str
    status: MilestoneStatus
    completed_at: datetime | None
    # True while the step before it is not completed: it cannot be started yet.
    locked: bool
    # The name of the step it waits for, when it is locked.
    opens_after: str | None


class MilestoneProgress(BaseModel):
    total: int
    completed: int
    in_progress: int
    yet_to_start: int
    percent: int
    last_completed: str | None
    in_progress_name: str | None
    up_next: str | None


class MilestoneReport(BaseModel):
    progress: MilestoneProgress
    items: list[MilestoneOut]


def _report(rows: list[ConstructionMilestone]) -> MilestoneReport:
    items: list[MilestoneOut] = []
    for i, m in enumerate(rows):
        before = rows[i - 1] if i else None
        locked = before is not None and before.status != "completed"
        items.append(
            MilestoneOut(
                id=m.id,
                tower_id=m.tower_id,
                seq=m.seq,
                name=m.name,
                status=m.status,
                completed_at=m.completed_at,
                locked=locked,
                opens_after=before.name if locked and before is not None else None,
            )
        )
    done = [m for m in rows if m.status == "completed"]
    running = next((m for m in rows if m.status == "in_progress"), None)
    waiting = next(
        (o for o in items if o.status == "yet_to_start" and not o.locked),
        None,
    )
    total = len(rows)
    return MilestoneReport(
        progress=MilestoneProgress(
            total=total,
            completed=len(done),
            in_progress=sum(1 for m in rows if m.status == "in_progress"),
            yet_to_start=sum(1 for m in rows if m.status == "yet_to_start"),
            percent=round(len(done) * 100 / total) if total else 0,
            last_completed=max(done, key=lambda m: m.seq).name if done else None,
            in_progress_name=running.name if running else None,
            up_next=waiting.name if waiting else None,
        ),
        items=items,
    )


class MilestoneService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _tower(self, ctx: AuthContext, project_id: uuid.UUID, tower_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM towers WHERE id = :t AND project_id = :p AND organization_id = :o"),
            {"t": tower_id, "p": project_id, "o": ctx.organization.id},
        )
        if found is None:
            raise NotFoundError("Tower not found.")

    async def _rows(
        self, org: uuid.UUID, tower_id: uuid.UUID, *, lock: bool = False
    ) -> list[ConstructionMilestone]:
        statement = (
            select(ConstructionMilestone)
            .where(
                ConstructionMilestone.organization_id == org,
                ConstructionMilestone.tower_id == tower_id,
            )
            .order_by(ConstructionMilestone.seq)
        )
        if lock:
            statement = statement.with_for_update()
        return list(await self.session.scalars(statement))

    async def report(
        self, ctx: AuthContext, project_id: uuid.UUID, tower_id: uuid.UUID
    ) -> MilestoneReport:
        await self._tower(ctx, project_id, tower_id)
        return _report(await self._rows(ctx.organization.id, tower_id))

    async def add(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: MilestoneCreate
    ) -> MilestoneReport:
        await self._tower(ctx, project_id, data.tower_id)
        org = ctx.organization.id
        rows = await self._rows(org, data.tower_id, lock=True)
        if len(rows) >= MAX_PER_TOWER:
            raise ConflictError(f"A tower can have at most {MAX_PER_TOWER} milestones.")
        seq = (max((m.seq for m in rows), default=0)) + 1
        self.session.add(
            ConstructionMilestone(
                organization_id=org,
                project_id=project_id,
                tower_id=data.tower_id,
                seq=seq,
                name=data.name,
            )
        )
        await self.session.flush()
        await self._audit(ctx, client, "Added construction milestone", data.name)
        await self.session.commit()
        return _report(await self._rows(org, data.tower_id))

    async def move(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneUpdate,
    ) -> MilestoneReport:
        """Start, complete, or take a step back. A step cannot start before the one ahead of it is
        completed, and a completed step can only reopen while nothing after it has started."""
        org = ctx.organization.id
        tower_id = await self.session.scalar(
            select(ConstructionMilestone.tower_id).where(
                ConstructionMilestone.id == milestone_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.organization_id == org,
            )
        )
        if tower_id is None:
            raise NotFoundError("Milestone not found.")
        rows = await self._rows(org, tower_id, lock=True)
        index = next(i for i, m in enumerate(rows) if m.id == milestone_id)
        m = rows[index]
        before = rows[index - 1] if index else None
        after = rows[index + 1] if index + 1 < len(rows) else None
        target = data.status
        if target == m.status:
            raise ConflictError(f"This milestone is already {target.replace('_', ' ')}.")
        if target == "in_progress" and m.status == "yet_to_start":
            if before is not None and before.status != "completed":
                raise ConflictError(f'It opens once "{before.name}" is completed.')
        elif target == "completed" and m.status == "in_progress":
            m.completed_at = datetime.now(UTC)
        elif target == "yet_to_start" and m.status == "in_progress":
            pass
        elif target == "in_progress" and m.status == "completed":
            if after is not None and after.status != "yet_to_start":
                raise ConflictError(f'"{after.name}" has already started.')
            m.completed_at = None
        else:
            raise ConflictError(
                f"A milestone that is {m.status.replace('_', ' ')} cannot become "
                f"{target.replace('_', ' ')}."
            )
        m.status = target
        m.updated_at = func.now()
        await self.session.flush()
        await self._audit(ctx, client, f"Milestone {target.replace('_', ' ')}", f"{m.name}")
        await self.session.commit()
        return _report(await self._rows(org, tower_id))

    async def _audit(self, ctx: AuthContext, client: ClientInfo, action: str, detail: str) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="Inventory",
            action=action,
            detail=detail,
            target_type=None,
            target_id=None,
        )


# --- routes ---------------------------------------------------------------------------------

router = APIRouter(
    tags=["inventory"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
Reader = require_permission("inventory:view")
Manager = require_permission("inventory:manage")


def _service(session: SessionDep) -> MilestoneService:
    return MilestoneService(session)


ServiceDep = Annotated[MilestoneService, Depends(_service)]


@router.get("/milestones", response_model=MilestoneReport, dependencies=[Reader])
async def list_milestones(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    tower_id: Annotated[uuid.UUID, Query()],
) -> MilestoneReport:
    """One tower's construction milestones in order, with the progress worked out from them."""
    return await service.report(auth, project_id, tower_id)


@router.post(
    "/milestones",
    response_model=MilestoneReport,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
)
async def add_milestone(
    project_id: uuid.UUID,
    data: MilestoneCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    """Add a milestone at the end of the tower's list."""
    return await service.add(auth, client, project_id, data)


@router.patch("/milestones/{milestone_id}", response_model=MilestoneReport, dependencies=[Manager])
async def move_milestone(
    project_id: uuid.UUID,
    milestone_id: uuid.UUID,
    data: MilestoneUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MilestoneReport:
    """Start, complete or take a step back. Steps open in order."""
    return await service.move(auth, client, project_id, milestone_id, data)
