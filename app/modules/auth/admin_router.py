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
from app.modules.auth.custom_roles import CustomRoleService
from app.modules.auth.dependencies import ClientDep, require_any_permission, require_permission
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.mail import send_quietly
from app.modules.auth.models import User
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas_admin import (
    AccessCatalogueOut,
    AuditOut,
    CustomRoleCreate,
    CustomRoleOut,
    CustomRoleUpdate,
    InvitationCreate,
    InvitationOut,
    MemberOut,
    MemberUpdate,
    ModuleId,
    ModuleMemberOut,
    ModuleMembershipUpdate,
    ModuleRoleAssign,
    ModuleRoleOut,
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


def get_custom_roles(session: SessionDep, passwords: PasswordServiceDep) -> CustomRoleService:
    return CustomRoleService(IdentityService(session, passwords))


CustomRolesDep = Annotated[CustomRoleService, Depends(get_custom_roles)]

ManageUsers: Any = require_permission("users:manage")
InviteUsers: Any = require_permission("users:invite")
ViewAudit: Any = require_permission("audit:view")
ReadRoles: Any = require_any_permission("roles:manage", "users:invite", "users:manage")
ReadUsers: Any = require_any_permission("users:manage", "users:invite")
ManageRoles: Any = require_permission("roles:manage")


async def member_out(user: User, session: Any) -> MemberOut:
    roles = await AuthRepository(session).module_roles_for_accounts(
        user.organization_id, [user.account_id]
    )
    return MemberOut(
        kind="user",
        id=user.id,
        name=user.name,
        email=user.email,
        status=user.status,
        is_org_admin=user.role is not None and user.role.is_system,
        module_roles=roles.get(user.account_id, {}),
        last_login_at=user.last_login_at,
        expires_at=None,
    )


@router.get("/access/catalogue", response_model=AccessCatalogueOut)
async def access_catalogue(
    context: Annotated[AuthContext, ReadUsers], service: CustomRolesDep
) -> AccessCatalogueOut:
    """The enabled modules, every permission key in each, and their roles (pre-defined first, then
    the organization's custom ones by label): what the invite and edit dropdowns offer."""
    return await service.catalogue(context)


# --- custom roles -------------------------------------------------------------------------------


@router.post(
    "/custom-roles",
    response_model=CustomRoleOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
async def create_custom_role(
    data: CustomRoleCreate,
    context: Annotated[AuthContext, ManageRoles],
    service: CustomRolesDep,
    client: ClientDep,
) -> CustomRoleOut:
    """A new role for one module, made of that module's permission keys."""
    return await service.create(context, data, client)


@router.patch(
    "/custom-roles/{role_id}",
    response_model=CustomRoleOut,
    responses={409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
async def update_custom_role(
    role_id: uuid.UUID,
    data: CustomRoleUpdate,
    context: Annotated[AuthContext, ManageRoles],
    service: CustomRolesDep,
    client: ClientDep,
) -> CustomRoleOut:
    """Applies to everyone holding the role from their next request."""
    return await service.update(context, role_id, data, client)


@router.delete(
    "/custom-roles/{role_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={409: {"model": ErrorResponse}},
)
async def delete_custom_role(
    role_id: uuid.UUID,
    context: Annotated[AuthContext, ManageRoles],
    service: CustomRolesDep,
    client: ClientDep,
) -> None:
    """Refused (409 ``role_in_use``) while anyone holds it or an open invitation gives it."""
    await service.delete(context, role_id, client)


# --- users and invitations ----------------------------------------------------------------------


@router.get("/users", response_model=Page[MemberOut])
async def list_users(
    context: Annotated[AuthContext, ReadUsers],
    session: SessionDep,
    page: PageQuery,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> Page[MemberOut]:
    """Users and pending invitations together (pending ones have status "invited")."""
    repo = AuthRepository(session)
    rows, total = await repo.list_members(
        context.organization.id, limit=page.limit, offset=page.offset, query=q
    )
    roles = await repo.module_roles_for_accounts(
        context.organization.id, [r.account_id for r in rows if r.account_id is not None]
    )
    items = []
    for r in rows:
        data = dict(r._mapping)
        account_id = data.pop("account_id")
        if data["kind"] == "user":
            data["module_roles"] = roles.get(account_id, {})
        data["module_roles"] = dict(data["module_roles"] or {})
        data.pop("created_at", None)
        items.append(MemberOut.model_validate(data))
    return Page(
        items=items,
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
    session: SessionDep,
) -> MemberOut:
    user = await admin.update_member(
        context,
        user_id,
        status=data.status,
        is_org_admin=data.is_org_admin,
        module_roles={str(k): v for k, v in data.module_roles.items()}
        if data.module_roles
        else None,
        client=client,
    )
    return await member_out(user, session)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: uuid.UUID,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.delete_member(context, user_id, client)


def invitation_out(invitation: Any) -> InvitationOut:
    return InvitationOut(
        id=invitation.id,
        email=invitation.email,
        name=invitation.name,
        is_org_admin=invitation.role is not None and invitation.role.is_system,
        module_roles=dict(invitation.module_roles or {}),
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
        is_org_admin=data.is_org_admin,
        module_roles={str(k): v for k, v in data.module_roles.items()},
        name=data.name,
        context=context.audit(ip=client.ip, request_id=client.request_id),
        target_type=data.target_type,
        target_module_id=data.target_module_id,
        module_role_key=data.module_role_id,
        target_project_id=data.target_project_id,
        project_role_id=data.project_role_id,
        organization_role_id=data.role_id,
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


# --- project access ------------------------------------------------------------------------


# --- module access (one module's members) -------------------------------------------------------


@router.get("/module-roles", response_model=list[ModuleRoleOut])
async def list_module_roles(
    module_id: ModuleId,
    context: Annotated[AuthContext, ReadRoles],
    service: CustomRolesDep,
) -> list[ModuleRoleOut]:
    """The roles a member of the module can hold (pre-defined, then custom); ``id`` is the key."""
    catalogue = await service.catalogue(context)
    module = next((m for m in catalogue.modules if m.id == module_id), None)
    if module is None:
        raise NotFoundError("Module not found.")
    return [
        ModuleRoleOut(id=r.key, name=r.label, description=r.description, permissions=r.permissions)
        for r in module.roles
    ]


@router.get("/modules/{module_id}/members", response_model=Page[ModuleMemberOut])
async def list_module_members(
    module_id: ModuleId,
    context: Annotated[AuthContext, ReadUsers],
    session: SessionDep,
    service: CustomRolesDep,
    page: PageQuery,
) -> Page[ModuleMemberOut]:
    catalogue = await service.catalogue(context)
    labels = {r.key: r.label for m in catalogue.modules if m.id == module_id for r in m.roles}
    rows, total = await AuthRepository(session).list_module_members(
        context.organization.id, module_id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[
            ModuleMemberOut(
                user_id=row[0],
                name=row[1],
                email=row[2],
                role_id=row[3],
                role_name=labels.get(row[3], row[3]) if row[3] else "Unassigned",
                status=row[4],
            )
            for row in rows
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.put("/modules/{module_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def assign_module_role(
    module_id: ModuleId,
    user_id: uuid.UUID,
    data: ModuleRoleAssign,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.set_module_member_role(context, module_id, user_id, data.role_id, client)


@router.patch("/modules/{module_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_module_membership(
    module_id: ModuleId,
    user_id: uuid.UUID,
    data: ModuleMembershipUpdate,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    if data.role_id is not None:
        await admin.set_module_member_role(context, module_id, user_id, data.role_id, client)
    if data.status is not None:
        await admin.set_module_member_status(context, module_id, user_id, data.status, client)


@router.delete("/modules/{module_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_module_member(
    module_id: ModuleId,
    user_id: uuid.UUID,
    context: Annotated[AuthContext, ManageUsers],
    admin: AdminDep,
    client: ClientDep,
) -> None:
    await admin.remove_module_member(context, module_id, user_id, client)


# --- project access ------------------------------------------------------------------------------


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
