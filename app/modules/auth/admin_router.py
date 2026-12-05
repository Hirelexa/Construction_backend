"""Administration endpoints under /api/v1/admin. Every route declares who may call it."""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from fastapi.responses import StreamingResponse

from app.api.deps import EmailSenderDep, PasswordServiceDep, SessionDep
from app.core.errors import ErrorResponse, NotFoundError
from app.core.pagination import Page, PageQuery
from app.modules.auth.admin_service import AdminService, audit_row
from app.modules.auth.auth_service import AuthContext
from app.modules.auth.dependencies import ClientDep, require_any_permission, require_permission
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.mail import send_quietly
from app.modules.auth.models import Role
from app.modules.auth.permissions import ALL_PERMISSIONS
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas_admin import (
    AuditOut,
    InvitationCreate,
    InvitationOut,
    MemberOut,
    MemberUpdate,
    RoleCreate,
    RoleOut,
    RoleUpdate,
)
from app.modules.auth.service import IdentityService

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)


def get_admin(session: SessionDep, passwords: PasswordServiceDep) -> AdminService:
    return AdminService(IdentityService(session, passwords))


AdminDep = Annotated[AdminService, Depends(get_admin)]

ManageUsers: Any = require_permission("users:manage")
InviteUsers: Any = require_permission("users:invite")
ManageRoles: Any = require_permission("roles:manage")
ViewAudit: Any = require_permission("audit:view")
ReadRoles: Any = require_any_permission("roles:manage", "users:invite", "users:manage")
ReadUsers: Any = require_any_permission("users:manage", "users:invite")


def role_out(role: Role, user_count: int) -> RoleOut:
    return RoleOut(
        id=role.id,
        name=role.name,
        description=role.description,
        is_system=role.is_system,
        permissions=sorted(
            ALL_PERMISSIONS if role.is_system else (p.permission for p in role.permissions)
        ),
        user_count=user_count,
    )


# --- users and invitations ----------------------------------------------------------------------


@router.get("/users", response_model=Page[MemberOut])
async def list_users(
    context: Annotated[AuthContext, ReadUsers],
    session: SessionDep,
    page: PageQuery,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> Page[MemberOut]:
    """Users and pending invitations together (pending ones have status "invited")."""
    rows, total = await AuthRepository(session).list_members(
        context.organization.id, limit=page.limit, offset=page.offset, query=q
    )
    return Page(
        items=[MemberOut.model_validate(dict(r._mapping)) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.patch("/users/{user_id}", response_model=MemberOut)
async def update_user(
    user_id: uuid.UUID,
    data: MemberUpdate,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> MemberOut:
    user = await admin.update_member(
        context, user_id, role_id=data.role_id, status=data.status, client=client
    )
    if user.role is None:
        raise NotFoundError("Role not found.")
    return MemberOut(
        kind="user",
        id=user.id,
        name=user.name,
        email=user.email,
        role_id=user.role_id,
        role_name=user.role.name,
        status=user.status,
        last_login_at=user.last_login_at,
        expires_at=None,
    )


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: uuid.UUID,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.delete_member(context, user_id, client)


def invitation_out(invitation: Any) -> InvitationOut:
    role_name = (
        invitation.role.name
        if invitation.role is not None
        else (invitation.target_module_id or invitation.target_type)
    )
    return InvitationOut(
        id=invitation.id,
        email=invitation.email,
        name=invitation.name,
        role_id=invitation.role_id,
        role_name=role_name,
        expires_at=invitation.expires_at,
    )


@router.post("/invitations", response_model=InvitationOut, status_code=status.HTTP_201_CREATED)
async def create_invitation(
    data: InvitationCreate,
    context: Annotated[AuthContext, InviteUsers],
    invitations: InvitationsDep,
    background: BackgroundTasks,
    client: ClientDep,
    sender: EmailSenderDep,
) -> InvitationOut:
    """Invite someone. Inviting the same email again revokes the earlier link."""
    invitation, email = await invitations.create(
        actor=context,
        organization_id=context.organization.id,
        email=data.email,
        role_id=data.role_id,
        name=data.name,
        context=context.audit(ip=client.ip, request_id=client.request_id),
        target_type=data.target_type,
        target_module_id=data.target_module_id,
        target_project_id=data.target_project_id,
        module_role_id=data.module_role_id,
        project_role_id=data.project_role_id,
    )
    background.add_task(send_quietly, sender, email)
    return invitation_out(invitation)


@router.post("/invitations/{invitation_id}/resend", response_model=InvitationOut)
async def resend_invitation(
    invitation_id: uuid.UUID,
    context: Annotated[AuthContext, InviteUsers],
    invitations: InvitationsDep,
    background: BackgroundTasks,
    client: ClientDep,
    sender: EmailSenderDep,
) -> InvitationOut:
    invitation, email = await invitations.resend(
        context, invitation_id, context.audit(ip=client.ip, request_id=client.request_id)
    )
    background.add_task(send_quietly, sender, email)
    return invitation_out(invitation)


@router.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invitation(
    invitation_id: uuid.UUID,
    context: Annotated[AuthContext, InviteUsers],
    invitations: InvitationsDep,
    client: ClientDep,
) -> None:
    await invitations.revoke(
        context, invitation_id, context.audit(ip=client.ip, request_id=client.request_id)
    )


# --- roles --------------------------------------------------------------------------------------


@router.get("/permissions", response_model=list[str])
async def list_permissions(_: Annotated[AuthContext, ReadRoles]) -> list[str]:
    """The catalogue of permission keys a role can hold."""
    return sorted(ALL_PERMISSIONS)


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(
    context: Annotated[AuthContext, ReadRoles], session: SessionDep
) -> list[RoleOut]:
    repo = AuthRepository(session)
    counts = await repo.user_counts_by_role(context.organization.id)
    return [
        role_out(r, counts.get(r.id, 0)) for r in await repo.list_roles(context.organization.id)
    ]


@router.post("/roles", response_model=RoleOut, status_code=status.HTTP_201_CREATED)
async def create_role(
    data: RoleCreate,
    context: Annotated[AuthContext, ManageRoles],
    admin: AdminDep,
    client: ClientDep,
) -> RoleOut:
    role = await admin.create_role(
        context,
        name=data.name,
        description=data.description,
        permissions=set(data.permissions),
        client=client,
    )
    return role_out(role, 0)


@router.patch("/roles/{role_id}", response_model=RoleOut)
async def update_role(
    role_id: uuid.UUID,
    data: RoleUpdate,
    context: Annotated[AuthContext, ManageRoles],
    admin: AdminDep,
    session: SessionDep,
    client: ClientDep,
) -> RoleOut:
    role = await admin.update_role(
        context,
        role_id,
        name=data.name,
        description=data.description,
        permissions=None if data.permissions is None else set(data.permissions),
        client=client,
    )
    counts = await AuthRepository(session).user_counts_by_role(context.organization.id)
    return role_out(role, counts.get(role.id, 0))


@router.delete("/roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_role(
    role_id: uuid.UUID,
    context: Annotated[AuthContext, ManageRoles],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.delete_role(context, role_id, client)


# --- audit log ----------------------------------------------------------------------------------

Category = Literal[
    "Roles",
    "Users",
    "Security",
    "Inventory",
    "Marketing",
    "Partners",
    "Owners",
    "Leads",
    "Sales",
    "Finance",
    "Organization",
]


@router.get("/audit-log", response_model=Page[AuditOut])
async def audit_log(
    context: Annotated[AuthContext, ViewAudit],
    session: SessionDep,
    page: PageQuery,
    category: Category | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> Page[AuditOut]:
    """This organization's audit log, newest first. Never another organization's."""
    rows, total = await AuthRepository(session).list_audit(
        context.organization.id, limit=page.limit, offset=page.offset, category=category, query=q
    )
    return Page(
        items=[AuditOut(**audit_row(r)) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/audit-log/export")
async def export_audit_log(
    context: Annotated[AuthContext, ViewAudit],
    admin: AdminDep,
    category: Category | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> StreamingResponse:
    """The audit log as a CSV download (streamed, capped at 10,000 rows)."""
    return StreamingResponse(
        admin.export_audit_csv(context, category=category, query=q),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="audit-log.csv"'},
    )
