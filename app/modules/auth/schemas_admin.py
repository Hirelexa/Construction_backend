import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.modules.auth.schemas_flows import EmailAddress, PersonName, Strict

ModuleId = Literal["crm", "hrms"]
RoleKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


RoleLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
RoleDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
PermissionKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
]


class CatalogueRoleOut(BaseModel):
    key: str
    label: str
    description: str
    permissions: list[str]
    # Pre-defined roles are locked (custom false, id null); custom ones carry their id.
    custom: bool
    id: uuid.UUID | None
    # Active users holding the role in the organization.
    user_count: int


class CatalogueModuleOut(BaseModel):
    id: str
    label: str
    # Every permission key of the module, sorted: what a custom role may be made of.
    permissions: list[str]
    roles: list[CatalogueRoleOut]


class AccessCatalogueOut(BaseModel):
    """The organization's enabled modules and their roles (pre-defined first, then custom ones by
    label), for the dropdowns and the roles screen."""

    modules: list[CatalogueModuleOut]


class CustomRoleCreate(Strict):
    module_id: ModuleId
    label: RoleLabel
    description: RoleDescription = ""
    permissions: list[PermissionKey] = Field(max_length=100)


class CustomRoleUpdate(Strict):
    """Only the fields sent change."""

    label: RoleLabel | None = None
    description: RoleDescription | None = None
    permissions: list[PermissionKey] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if self.label is None and self.description is None and self.permissions is None:
            raise ValueError("Nothing to change.")
        return self


class CustomRoleOut(BaseModel):
    id: uuid.UUID
    key: str
    module_id: str
    label: str
    description: str
    permissions: list[str]
    user_count: int


class MemberOut(BaseModel):
    """A user, or a pending invitation (``kind`` says which; pending ones are "invited")."""

    kind: Literal["user", "invitation"]
    id: uuid.UUID
    name: str
    email: str
    status: str
    is_org_admin: bool
    module_roles: dict[str, str]
    last_login_at: datetime | None
    expires_at: datetime | None
    # For an invitation to one module or one project: what it is for ("module" or "project", and
    # the module). None for users and for organization invitations.
    target_type: str | None = None
    target_module_id: str | None = None


class MemberUpdate(Strict):
    """A role key sets the module's role; null removes the module; a missing module is unchanged."""

    status: Literal["active", "suspended"] | None = None
    is_org_admin: bool | None = None
    module_roles: dict[ModuleId, RoleKey | None] | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if self.status is None and self.is_org_admin is None and not self.module_roles:
            raise ValueError("Nothing to change.")
        return self


class InvitationCreate(Strict):
    email: EmailAddress
    name: PersonName | None = None
    is_org_admin: bool = False
    module_roles: dict[ModuleId, RoleKey] = Field(default_factory=dict)
    # Scoped invitations (the module access and project members screens): to one module with a
    # role key there, or to one project with one of its roles. "organization" is the usual invite.
    target_type: Literal["organization", "module", "project"] = "organization"
    target_module_id: ModuleId | None = None
    module_role_id: RoleKey | None = None
    target_project_id: uuid.UUID | None = None
    project_role_id: uuid.UUID | None = None
    # An organization role by id (the Administrator role makes an organization admin): another way
    # to say ``is_org_admin``.
    role_id: uuid.UUID | None = None


class InvitationOut(BaseModel):
    id: uuid.UUID
    email: str
    name: str | None
    is_org_admin: bool
    module_roles: dict[str, str]
    expires_at: datetime


class ScopedRoleOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    permissions: list[str]


class ScopedMemberOut(BaseModel):
    user_id: uuid.UUID
    name: str
    email: str
    role_id: uuid.UUID | None
    role_name: str
    status: Literal["active", "suspended"]


class ScopedRoleAssign(Strict):
    role_id: uuid.UUID


class ModuleRoleOut(BaseModel):
    """A role a module membership can hold; ``id`` is the role key (pre-defined or ``custom:``)."""

    id: str
    name: str
    description: str
    permissions: list[str]


class ModuleMemberOut(BaseModel):
    user_id: uuid.UUID
    name: str
    email: str
    role_id: str | None
    role_name: str
    status: Literal["active", "suspended"]


class ModuleRoleAssign(Strict):
    role_id: RoleKey


class ModuleMembershipUpdate(Strict):
    role_id: RoleKey | None = None
    status: Literal["active", "suspended"] | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if (self.role_id is None) == (self.status is None):
            raise ValueError("Give exactly one role_id or status.")
        return self


class ScopedMembershipUpdate(Strict):
    role_id: uuid.UUID | None = None
    status: Literal["active", "suspended"] | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if (self.role_id is None) == (self.status is None):
            raise ValueError("Give exactly one role_id or status.")
        return self


class AuditOut(BaseModel):
    id: uuid.UUID
    created_at: datetime
    actor_label: str
    category: str
    action: str
    target_type: str | None
    target_id: uuid.UUID | None
    detail: str
    ip: str | None
