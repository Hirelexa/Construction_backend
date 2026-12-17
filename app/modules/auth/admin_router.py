"""Administration endpoints under /api/v1/admin. Every route declares who may call it."""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import EmailSenderDep, PasswordServiceDep, SessionDep
from app.core.errors import ErrorResponse, ForbiddenError, NotFoundError
from app.core.pagination import Page, PageQuery
from app.modules.auth.admin_service import AdminService, audit_row
from app.modules.auth.auth_service import AuthContext
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    ensure_org_or_module_head,
    require_any_permission,
    require_module_enabled,
    require_org_or_module_head,
    require_permission,
)
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.mail import send_quietly
from app.modules.auth.models import Role
from app.modules.auth.modules import MODULES, module_id_or_404
from app.modules.auth.permissions import ALL_PERMISSIONS
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas_admin import (
    AuditOut,
    InvitationCreate,
    InvitationOut,
    MemberOut,
    MemberUpdate,
    ModulePlanOut,
    ModuleRoleCreate,
    ModuleRoleUpdate,
    RoleCreate,
    RoleOut,
    RoleUpdate,
    ScopedMemberOut,
    ScopedMembershipUpdate,
    ScopedRoleAssign,
    ScopedRoleOut,
)
from app.modules.auth.service import IdentityService
from app.modules.projects.repository import ProjectRepository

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
ManageRoles: Any = require_permission("roles:manage")
ViewAudit: Any = require_permission("audit:view")
ReadRoles: Any = require_any_permission("roles:manage", "users:invite", "users:manage")
ReadUsers: Any = require_any_permission("users:manage", "users:invite")
# The same checks for the module routes, which the head of the named module may also use.
ModuleManageUsers: Any = require_org_or_module_head("users:manage")
ModuleReadUsers: Any = require_org_or_module_head("users:manage", "users:invite")
ModuleReadRoles: Any = require_org_or_module_head("roles:manage", "users:invite", "users:manage")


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
    module: Annotated[str | None, Query(max_length=40)] = None,
) -> Page[MemberOut]:
    """Users and pending invitations together (pending ones have status "invited")."""
    rows, total = await AuthRepository(session).list_members(
        context.organization.id, limit=page.limit, offset=page.offset, query=q, module=module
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


_INVITE = frozenset({"users:invite"})
_MANAGE_ROLES = frozenset({"roles:manage"})


async def _ensure_may_manage_invitation(
    session: AsyncSession, context: AuthContext, invitation_id: uuid.UUID
) -> None:
    invitation = await AuthRepository(session).get_open_invitation(
        context.organization.id, invitation_id
    )
    module_id = (
        invitation.target_module_id
        if invitation is not None and invitation.target_type == "module"
        else None
    )
    await ensure_org_or_module_head(session, context, _INVITE, module_id)


async def _ensure_may_manage_partners(session: AsyncSession, context: AuthContext) -> None:
    """Inviting a partner's own login is part of managing that partner, so it needs
    ``partners:manage`` in CRM (an Administrator always has it) rather than the Users permission."""
    if context.account is None:
        raise ForbiddenError
    await require_module_enabled(session, context.organization.id, "crm")
    held = await AuthRepository(session).module_permissions(
        context.account.id, context.organization.id, "crm"
    )
    if "partners:manage" not in held:
        raise ForbiddenError


@router.post("/invitations", response_model=InvitationOut, status_code=status.HTTP_201_CREATED)
async def create_invitation(
    data: InvitationCreate,
    context: CurrentAuth,
    session: SessionDep,
    invitations: InvitationsDep,
    background: BackgroundTasks,
    client: ClientDep,
    sender: EmailSenderDep,
) -> InvitationOut:
    """Invite someone. Inviting the same email again revokes the earlier link. The head of a module
    may invite people into that module."""
    if data.partner_id is not None:
        await _ensure_may_manage_partners(session, context)
    else:
        await ensure_org_or_module_head(
            session,
            context,
            _INVITE,
            data.target_module_id if data.target_type == "module" else None,
        )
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
        contractor_id=data.contractor_id,
        partner_id=data.partner_id,
    )
    background.add_task(send_quietly, sender, email)
    return invitation_out(invitation)


@router.post("/invitations/{invitation_id}/resend", response_model=InvitationOut)
async def resend_invitation(
    invitation_id: uuid.UUID,
    context: CurrentAuth,
    session: SessionDep,
    invitations: InvitationsDep,
    background: BackgroundTasks,
    client: ClientDep,
    sender: EmailSenderDep,
) -> InvitationOut:
    await _ensure_may_manage_invitation(session, context, invitation_id)
    invitation, email = await invitations.resend(
        context, invitation_id, context.audit(ip=client.ip, request_id=client.request_id)
    )
    background.add_task(send_quietly, sender, email)
    return invitation_out(invitation)


@router.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invitation(
    invitation_id: uuid.UUID,
    context: CurrentAuth,
    session: SessionDep,
    invitations: InvitationsDep,
    client: ClientDep,
) -> None:
    await _ensure_may_manage_invitation(session, context, invitation_id)
    await invitations.revoke(
        context, invitation_id, context.audit(ip=client.ip, request_id=client.request_id)
    )


# --- roles --------------------------------------------------------------------------------------


@router.get("/plan", response_model=list[ModulePlanOut])
async def company_plan(
    context: Annotated[AuthContext, ReadRoles], session: SessionDep
) -> list[ModulePlanOut]:
    """The modules the product has and which of them this company has. Read-only: switching a
    module on or off stays with support."""
    repo = AuthRepository(session)
    result: list[ModulePlanOut] = []
    for module in MODULES:
        row = await repo.get_organization_module(context.organization.id, module.id)
        result.append(
            ModulePlanOut(
                id=module.id,
                name=module.name,
                built=module.built,
                status=row.status if row is not None else "not_enabled",
            )
        )
    return result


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


def _module_id(module_id: str) -> str:
    return module_id_or_404(module_id)


ModuleIdDep = Annotated[str, Depends(_module_id)]


# --- module and project access -----------------------------------------------------------------


@router.get("/module-roles", response_model=list[ScopedRoleOut])
async def list_module_roles(
    context: Annotated[AuthContext, ModuleReadRoles],
    session: SessionDep,
    module_id: ModuleIdDep,
) -> list[ScopedRoleOut]:
    repo = AuthRepository(session)
    roles = await repo.list_module_roles(context.organization.id, module_id)
    result: list[ScopedRoleOut] = []
    for role in roles:
        result.append(
            ScopedRoleOut(
                id=role.id,
                name=role.name,
                description=role.description,
                permissions=sorted(await repo.module_role_permissions(role.id)),
                is_default=role.is_default,
            )
        )
    return result


def _scoped_role_out(role: Any, permissions: frozenset[str]) -> ScopedRoleOut:
    return ScopedRoleOut(
        id=role.id,
        name=role.name,
        description=role.description,
        permissions=sorted(permissions),
        is_default=role.is_default,
    )


@router.post("/module-roles", response_model=ScopedRoleOut, status_code=status.HTTP_201_CREATED)
async def create_module_role(
    data: ModuleRoleCreate,
    context: CurrentAuth,
    session: SessionDep,
    admin: AdminDep,
    client: ClientDep,
) -> ScopedRoleOut:
    """Make a custom role for a module. An Administrator, or the head of that module, may; the head
    can only use permissions they hold themselves."""
    await ensure_org_or_module_head(session, context, _MANAGE_ROLES, data.module_id)
    permissions = frozenset(data.permissions)
    role = await admin.create_module_role(
        context,
        data.module_id,
        name=data.name,
        description=data.description,
        permissions=permissions,
        client=client,
    )
    return _scoped_role_out(role, permissions)


async def _ensure_may_manage_module_role(
    session: AsyncSession, context: AuthContext, role_id: uuid.UUID
) -> None:
    role = await AuthRepository(session).get_module_role_in_org(context.organization.id, role_id)
    await ensure_org_or_module_head(
        session, context, _MANAGE_ROLES, role.module_id if role is not None else None
    )


@router.patch("/module-roles/{role_id}", response_model=ScopedRoleOut)
async def update_module_role(
    role_id: uuid.UUID,
    data: ModuleRoleUpdate,
    context: CurrentAuth,
    session: SessionDep,
    admin: AdminDep,
    client: ClientDep,
) -> ScopedRoleOut:
    await _ensure_may_manage_module_role(session, context, role_id)
    role, permissions = await admin.update_module_role(
        context,
        role_id,
        name=data.name,
        description=data.description,
        permissions=None if data.permissions is None else frozenset(data.permissions),
        client=client,
    )
    return _scoped_role_out(role, permissions)


@router.delete("/module-roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_module_role(
    role_id: uuid.UUID,
    context: CurrentAuth,
    session: SessionDep,
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await _ensure_may_manage_module_role(session, context, role_id)
    await admin.delete_module_role(context, role_id, client)


@router.get("/modules/{module_id}/members", response_model=Page[ScopedMemberOut])
async def list_module_members(
    module_id: ModuleIdDep,
    context: Annotated[AuthContext, ModuleReadUsers],
    session: SessionDep,
    page: PageQuery,
) -> Page[ScopedMemberOut]:
    rows, total = await AuthRepository(session).list_module_members(
        context.organization.id, module_id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[
            ScopedMemberOut(
                user_id=row[0],
                name=row[1],
                email=row[2],
                role_id=row[3],
                role_name=row[4] or "Unassigned",
                status=row[5],
            )
            for row in rows
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.put("/modules/{module_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def assign_module_role(
    module_id: ModuleIdDep,
    user_id: uuid.UUID,
    data: ScopedRoleAssign,
    context: Annotated[AuthContext, ModuleManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.set_module_member_role(context, module_id, user_id, data.role_id, client)


@router.patch("/modules/{module_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_module_membership(
    module_id: ModuleIdDep,
    user_id: uuid.UUID,
    data: ScopedMembershipUpdate,
    context: Annotated[AuthContext, ModuleManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    if data.role_id is not None:
        await admin.set_module_member_role(context, module_id, user_id, data.role_id, client)
    if data.status is not None:
        await admin.set_module_member_status(context, module_id, user_id, data.status, client)


@router.delete("/modules/{module_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_module_member(
    module_id: ModuleIdDep,
    user_id: uuid.UUID,
    context: Annotated[AuthContext, ModuleManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.remove_module_member(context, module_id, user_id, client)


@router.get("/projects/{project_id}/roles", response_model=list[ScopedRoleOut])
async def list_project_roles(
    project_id: uuid.UUID,
    context: Annotated[AuthContext, ReadRoles],
    session: SessionDep,
) -> list[ScopedRoleOut]:
    if await ProjectRepository(session).get(context.organization.id, project_id) is None:
        raise NotFoundError("Project not found.")
    repo = AuthRepository(session)
    roles = await repo.list_project_roles(context.organization.id, project_id)
    result: list[ScopedRoleOut] = []
    for role in roles:
        result.append(
            ScopedRoleOut(
                id=role.id,
                name=role.name,
                description=role.description,
                permissions=sorted(await repo.project_role_permissions(role.id)),
            )
        )
    return result


@router.get("/projects/{project_id}/members", response_model=Page[ScopedMemberOut])
async def list_project_members(
    project_id: uuid.UUID,
    context: Annotated[AuthContext, ReadUsers],
    session: SessionDep,
    page: PageQuery,
) -> Page[ScopedMemberOut]:
    if await ProjectRepository(session).get(context.organization.id, project_id) is None:
        raise NotFoundError("Project not found.")
    rows, total = await AuthRepository(session).list_project_members(
        context.organization.id, project_id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[
            ScopedMemberOut(
                user_id=row[0],
                name=row[1],
                email=row[2],
                role_id=row[3],
                role_name=row[4] or "Unassigned",
                status=row[5],
            )
            for row in rows
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.put("/projects/{project_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def assign_project_role(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    data: ScopedRoleAssign,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.set_project_member_role(context, project_id, user_id, data.role_id, client)


@router.patch("/projects/{project_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_project_membership(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    data: ScopedMembershipUpdate,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    if data.role_id is not None:
        await admin.set_project_member_role(context, project_id, user_id, data.role_id, client)
    if data.status is not None:
        await admin.set_project_member_status(context, project_id, user_id, data.status, client)


@router.delete("/projects/{project_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_project_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.remove_project_member(context, project_id, user_id, client)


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
