import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.modules.auth.dependencies import CurrentAuth
from app.modules.auth.interface import user_has_module_access
from app.modules.notifications.schemas import (
    ClearAllResult,
    NotificationOut,
    NotificationPage,
    ReadAllResult,
    UnreadCount,
)
from app.modules.notifications.service import NotificationService

# Any signed-in person reads and clears their own notifications: there is no permission to hold,
# and a row that belongs to someone else is simply "not found".
router = APIRouter(
    prefix="/notifications",
    tags=["notifications"],
    responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


def get_service(session: SessionDep) -> NotificationService:
    return NotificationService(session)


async def _module_scope(session: SessionDep, auth: CurrentAuth) -> dict[str, bool]:
    is_system = bool(auth.user.role and auth.user.role.is_system)
    account_id = auth.account.id if auth.account is not None else None
    return {
        "include_crm": await user_has_module_access(
            session, auth.organization.id, account_id, "crm", is_system=is_system
        ),
        "include_hrms": await user_has_module_access(
            session, auth.organization.id, account_id, "hrms", is_system=is_system
        ),
    }


ServiceDep = Annotated[NotificationService, Depends(get_service)]
ProjectFilter = Annotated[
    uuid.UUID | None,
    Query(description="Only this project's notifications and the organization-wide ones."),
]


@router.get("", response_model=NotificationPage)
async def list_notifications(
    service: ServiceDep,
    session: SessionDep,
    auth: CurrentAuth,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    unread_only: bool = False,
    project_id: ProjectFilter = None,
) -> NotificationPage:
    """Newest first, never the cleared ones. Pass ``next_cursor`` back as ``cursor``."""
    scope = await _module_scope(session, auth)
    return await service.list(
        auth.organization.id,
        auth.user.id,
        project_id=project_id,
        unread_only=unread_only,
        limit=limit,
        cursor=cursor,
        **scope,
    )


@router.get("/unread-count", response_model=UnreadCount)
async def unread_count(
    service: ServiceDep,
    session: SessionDep,
    auth: CurrentAuth,
    project_id: ProjectFilter = None,
) -> UnreadCount:
    scope = await _module_scope(session, auth)
    return await service.unread_count(auth.organization.id, auth.user.id, project_id, **scope)


@router.post("/read-all", response_model=ReadAllResult)
async def read_all(
    service: ServiceDep,
    session: SessionDep,
    auth: CurrentAuth,
    project_id: ProjectFilter = None,
) -> ReadAllResult:
    scope = await _module_scope(session, auth)
    return await service.read_all(auth.organization.id, auth.user.id, project_id, **scope)


@router.post("/clear-all", response_model=ClearAllResult)
async def clear_all(
    service: ServiceDep,
    session: SessionDep,
    auth: CurrentAuth,
    project_id: ProjectFilter = None,
) -> ClearAllResult:
    scope = await _module_scope(session, auth)
    return await service.clear_all(auth.organization.id, auth.user.id, project_id, **scope)


@router.post("/{notification_id}/read", response_model=NotificationOut, responses=NOT_FOUND)
async def mark_read(
    notification_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> NotificationOut:
    return await service.mark_read(auth.organization.id, auth.user.id, notification_id)


@router.delete(
    "/{notification_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=NOT_FOUND,
)
async def clear_notification(
    notification_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> Response:
    """Clear it from the bell. The row stays for the audit trail; clearing twice is fine."""
    await service.clear(auth.organization.id, auth.user.id, notification_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
