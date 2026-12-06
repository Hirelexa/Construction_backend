import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.modules.auth.schemas_flows import EmailAddress, PersonName, Strict

ModuleId = Literal["crm", "hrms"]
RoleKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


class CatalogueRoleOut(BaseModel):
    key: str
    label: str
    description: str
    permissions: list[str]


class CatalogueModuleOut(BaseModel):
    id: str
    label: str
    roles: list[CatalogueRoleOut]


class AccessCatalogueOut(BaseModel):
    """The organization's enabled modules and the pre-defined roles in each, for the dropdowns."""

    modules: list[CatalogueModuleOut]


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
