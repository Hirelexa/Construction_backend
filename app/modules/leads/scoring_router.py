"""HTTP only for lead scoring, under ``/api/v1/projects/{project_id}`` (docs/LEAD_SCORING.md).

Seeing the scoring model and previewing a change need ``marketing:view``; saving or resetting it
needs ``marketing:campaign``. Each lead's score is part of the leads endpoints themselves.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    require_module_permission,
)
from app.modules.leads.schemas import ScoreDistribution, ScoringModelIn, ScoringOut, ScoringPut
from app.modules.leads.scoring import ScoringService

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

Viewer = require_module_permission("crm", "marketing:view")
Manager = require_module_permission("crm", "marketing:campaign")


def get_service(session: SessionDep) -> ScoringService:
    return ScoringService(session)


ServiceDep = Annotated[ScoringService, Depends(get_service)]

router = APIRouter(prefix="/projects/{project_id}", tags=["lead scoring"], responses=ERRORS)


@router.get("/lead-scoring", response_model=ScoringOut, dependencies=[Viewer])
async def get_scoring(project_id: UUID, service: ServiceDep, auth: CurrentAuth) -> ScoringOut:
    """The project's scoring model (the defaults until one is saved) and how its current leads
    fall into the bands."""
    return await service.get(auth, project_id)


@router.put("/lead-scoring", response_model=ScoringOut, dependencies=[Manager], responses=CONFLICT)
async def put_scoring(
    project_id: UUID, data: ScoringPut, service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> ScoringOut:
    """Saves the whole model. Send the ``version`` that was read (0 for the defaults); 409 when
    someone changed the scoring since."""
    return await service.put(auth, client, project_id, data)


@router.post("/lead-scoring/preview", response_model=ScoreDistribution, dependencies=[Viewer])
async def preview_scoring(
    project_id: UUID, data: ScoringModelIn, service: ServiceDep, auth: CurrentAuth
) -> ScoreDistribution:
    """How many leads would be High, Medium and Low with this model. Nothing is saved."""
    return await service.preview(auth, project_id, data)


@router.delete("/lead-scoring", response_model=ScoringOut, dependencies=[Manager])
async def reset_scoring(
    project_id: UUID, service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> ScoringOut:
    """Back to the defaults. Answers with the scoring now in use."""
    return await service.reset(auth, client, project_id)
