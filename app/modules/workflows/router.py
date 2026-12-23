"""HTTP only: the approval workflows of a project, and the requests put through them.

Setting up workflows and levels, and sending a request, need ``roles:manage``. Deciding a request
needs no permission of its own: it is for the people who hold the approver role of its current
level, and the service checks exactly that. Nobody decides their own request.
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, ForbiddenError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    require_module_enabled,
    require_permission,
)
from app.modules.auth.interface import module_permissions
from app.modules.workflows import choices as c
from app.modules.workflows import schemas as s
from app.modules.workflows.service import WorkflowService

router = APIRouter(
    prefix="/projects",
    tags=["workflows"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
Manager = require_permission("roles:manage")
CONFLICT: dict[int | str, dict[str, type[ErrorResponse]]] = {409: {"model": ErrorResponse}}

Search = Annotated[str | None, Query(max_length=100)]
StatusFilter = Annotated[str | None, Query(max_length=30)]


def _service(session: SessionDep) -> WorkflowService:
    return WorkflowService(session)


def _everyone(auth: CurrentAuth) -> bool:
    return "roles:manage" in auth.permissions


async def _setup_or_finance(auth: CurrentAuth, session: SessionDep) -> None:
    """The people who set workflows up, and the finance users whose submission needs one."""
    if _everyone(auth):
        return
    if auth.account is None:
        raise ForbiddenError
    org = auth.organization_id
    await require_module_enabled(session, org, "crm")
    if "finance:view" not in await module_permissions(session, org, auth.account.id, "crm"):
        raise ForbiddenError


@router.get(
    "/{project_id}/workflow-summary",
    response_model=s.WorkflowSummary,
    dependencies=[Manager],
)
async def get_workflow_summary(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> s.WorkflowSummary:
    """The figures at the top of the Workflow & Approvals page and the dot beside it."""
    return await _service(session).summary(auth.organization_id, project_id)


# --- Workflows ---------------------------------------------------------------------------


@router.get(
    "/{project_id}/approval-workflows",
    response_model=Page[s.WorkflowOut],
    dependencies=[Manager],
)
async def list_workflows(
    project_id: uuid.UUID,
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    q: Search = None,
    status: StatusFilter = None,
) -> Page[s.WorkflowOut]:
    rows, total = await _service(session).list_workflows(
        auth.organization_id,
        project_id,
        text=q,
        status=status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[s.WorkflowOut](items=rows, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/{project_id}/approval-workflows",
    response_model=s.WorkflowOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def add_workflow(
    project_id: uuid.UUID,
    data: s.WorkflowIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.WorkflowOut:
    return await _service(session).create_workflow(auth, client, project_id, data)


# The two fixed paths come before every ``/{workflow_id}`` route.
@router.post(
    "/{project_id}/approval-workflows/defaults",
    response_model=s.ReadinessOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def add_default_workflows(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth, client: ClientDep
) -> s.ReadinessOut:
    """Set up the approval of billing batches and refunds where the project has none. Calling it
    again changes nothing."""
    return await _service(session).create_defaults(auth, client, project_id)


@router.get(
    "/{project_id}/approval-workflows/readiness",
    response_model=s.ReadinessOut,
    dependencies=[Depends(_setup_or_finance)],
)
async def get_workflow_readiness(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> s.ReadinessOut:
    """Whether billing batches and refunds can be sent for approval, and what to do if not."""
    return await _service(session).readiness(auth.organization_id, project_id)


@router.put(
    "/{project_id}/approval-workflows/{workflow_id}",
    response_model=s.WorkflowOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def replace_workflow(
    project_id: uuid.UUID,
    workflow_id: uuid.UUID,
    data: s.WorkflowIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.WorkflowOut:
    return await _service(session).replace_workflow(auth, client, project_id, workflow_id, data)


@router.delete(
    "/{project_id}/approval-workflows/{workflow_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def remove_workflow(
    project_id: uuid.UUID,
    workflow_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await _service(session).delete_workflow(auth, client, project_id, workflow_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Levels ------------------------------------------------------------------------------


@router.get(
    "/{project_id}/approval-levels",
    response_model=Page[s.LevelOut],
    dependencies=[Manager],
)
async def list_levels(
    project_id: uuid.UUID,
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    q: Search = None,
) -> Page[s.LevelOut]:
    rows, total = await _service(session).list_levels(
        auth.organization_id, project_id, text=q, limit=page.limit, offset=page.offset
    )
    return Page[s.LevelOut](items=rows, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/{project_id}/approval-levels",
    response_model=s.LevelOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def add_level(
    project_id: uuid.UUID,
    data: s.LevelIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.LevelOut:
    return await _service(session).create_level(auth, client, project_id, data)


@router.put(
    "/{project_id}/approval-levels/{level_id}",
    response_model=s.LevelOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def replace_level(
    project_id: uuid.UUID,
    level_id: uuid.UUID,
    data: s.LevelIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.LevelOut:
    return await _service(session).replace_level(auth, client, project_id, level_id, data)


@router.delete(
    "/{project_id}/approval-levels/{level_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def remove_level(
    project_id: uuid.UUID,
    level_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await _service(session).delete_level(auth, client, project_id, level_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Requests ----------------------------------------------------------------------------


@router.get("/{project_id}/approval-requests", response_model=Page[s.RequestOut])
async def list_requests(
    project_id: uuid.UUID,
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    scope: Literal["mine", "all"] = "mine",
    status: StatusFilter = None,
) -> Page[s.RequestOut]:
    """``mine``: what the caller sent and what waits for their decision. ``all`` is for the people
    who manage projects."""
    if scope == "all" and not _everyone(auth):
        raise ForbiddenError
    rows, total = await _service(session).list_requests(
        auth,
        project_id,
        everyone=scope == "all",
        status=status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[s.RequestOut](items=rows, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/{project_id}/approval-requests",
    response_model=s.RequestOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def submit_request(
    project_id: uuid.UUID,
    data: s.RequestIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.RequestOut:
    return await _service(session).submit(auth, client, project_id, data, by_hand=True)


def _decision(kind: c.ActionKind, path: str) -> None:
    @router.post(
        f"/{{project_id}}/approval-requests/{{request_id}}/{path}",
        response_model=s.RequestOut,
        responses=CONFLICT,
        name=f"{path}_request",
    )
    async def decide(
        project_id: uuid.UUID,
        request_id: uuid.UUID,
        data: s.DecisionIn,
        session: SessionDep,
        auth: CurrentAuth,
        client: ClientDep,
    ) -> s.RequestOut:
        return await _service(session).decide(
            auth, client, project_id, request_id, kind, data.comment
        )


_decision(c.ActionKind.APPROVED, "approve")
_decision(c.ActionKind.RETURNED, "return")
_decision(c.ActionKind.REJECTED, "reject")


@router.post(
    "/{project_id}/approval-requests/{request_id}/resubmit",
    response_model=s.RequestOut,
    responses=CONFLICT,
)
async def resubmit_request(
    project_id: uuid.UUID,
    request_id: uuid.UUID,
    data: s.DecisionIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.RequestOut:
    return await _service(session).resubmit(auth, client, project_id, request_id, data.comment)


@router.post(
    "/{project_id}/approval-requests/{request_id}/cancel",
    response_model=s.RequestOut,
    responses=CONFLICT,
)
async def cancel_request(
    project_id: uuid.UUID,
    request_id: uuid.UUID,
    data: s.DecisionIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.RequestOut:
    return await _service(session).cancel(auth, client, project_id, request_id, data.comment)


@router.get(
    "/{project_id}/approval-requests/{request_id}/actions",
    response_model=list[s.ActionOut],
)
async def request_history(
    project_id: uuid.UUID, request_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> list[s.ActionOut]:
    return await _service(session).actions(auth, project_id, request_id, everyone=_everyone(auth))
