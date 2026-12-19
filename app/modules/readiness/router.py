"""HTTP only: the readiness gates of a project and its activation.

Everything here needs ``roles:manage``. Activating a project also needs the activation workflow
approved by the people it names, which the service checks.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Path, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.modules.auth.dependencies import ClientDep, CurrentAuth, require_permission
from app.modules.readiness import schemas as s
from app.modules.readiness.service import ReadinessService

router = APIRouter(
    prefix="/projects",
    tags=["readiness"],
    dependencies=[require_permission("roles:manage")],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
GateKey = Annotated[str, Path(max_length=30)]


def _service(session: SessionDep) -> ReadinessService:
    return ReadinessService(session)


@router.get("/{project_id}/readiness", response_model=s.ReadinessOut)
async def get_readiness(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> s.ReadinessOut:
    return await _service(session).readiness(auth.organization_id, project_id)


@router.get("/{project_id}/readiness-summary", response_model=s.ReadinessSummary)
async def get_readiness_summary(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> s.ReadinessSummary:
    """The figures at the top of the Readiness & Activation page and the dot beside it."""
    return await _service(session).summary(auth.organization_id, project_id)


@router.put("/{project_id}/readiness-gates/{key}", response_model=s.GateOut)
async def put_gate(
    project_id: uuid.UUID,
    key: GateKey,
    data: s.GateStateIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.GateOut:
    return await _service(session).set_gate(auth, client, project_id, key, data)


@router.get("/{project_id}/readiness-history", response_model=list[s.EventOut])
async def get_history(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> list[s.EventOut]:
    return await _service(session).history(auth.organization_id, project_id)


@router.post(
    "/{project_id}/activation-request",
    response_model=s.ReadinessOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": ErrorResponse}},
)
async def request_activation(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth, client: ClientDep
) -> s.ReadinessOut:
    """Put the activation through its workflow. Only when every mandatory gate passes."""
    return await _service(session).request_activation(auth, client, project_id)


@router.post("/{project_id}/activate", response_model=s.ReadinessOut)
async def activate(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth, client: ClientDep
) -> s.ReadinessOut:
    """Activate the project: every mandatory gate passes and the activation was approved."""
    return await _service(session).activate(auth, client, project_id)
