import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.modules.auth.schemas_flows import EmailAddress, PersonName, Strict

RoleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]


class MemberOut(BaseModel):
    """A user, or a pending invitation (``kind`` says which; pending ones are "invited")."""

    kind: Literal["user", "invitation"]
    id: uuid.UUID
    name: str
    email: str
    role_id: uuid.UUID
    role_name: str
    status: str
    last_login_at: datetime | None
    expires_at: datetime | None


class MemberUpdate(Strict):
    role_id: uuid.UUID | None = None
    status: Literal["active", "suspended"] | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if (self.role_id is None) == (self.status is None):
            raise ValueError("Give exactly one role_id or status.")
        return self


class InvitationCreate(Strict):
    email: EmailAddress
    role_id: uuid.UUID | None = None
    name: PersonName | None = None
    target_type: Literal["organization", "module", "project"] = "organization"
    target_module_id: Literal["crm", "hrms"] | None = None
    target_project_id: uuid.UUID | None = None
    module_role_id: uuid.UUID | None = None
    project_role_id: uuid.UUID | None = None
    contractor_id: uuid.UUID | None = None
    # A channel partner's portal login: the invitation is for the CRM Channel Partner role and the
    # new login is linked to this partner when it is accepted.
    partner_id: uuid.UUID | None = None


class InvitationOut(BaseModel):
    id: uuid.UUID
    email: str
    name: str | None
    role_id: uuid.UUID | None
    role_name: str | None
    expires_at: datetime


class RoleOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    is_system: bool
    permissions: list[str]
    user_count: int


class RoleCreate(Strict):
    name: RoleName
    description: Description = ""
    permissions: list[str] = Field(default_factory=list)


class RoleUpdate(Strict):
    name: RoleName | None = None
    description: Description | None = None
    permissions: list[str] | None = None


class ModulePlanOut(BaseModel):
    """One product module and where the company stands with it (the read-only "Your plan" page)."""

    id: str
    name: str
    built: bool
    status: Literal["active", "suspended", "not_enabled"]


class ModuleRoleCreate(Strict):
    module_id: Literal["crm", "hrms"]
    name: RoleName
    description: Description = ""
    permissions: list[str] = Field(default_factory=list)


class ModuleRoleUpdate(Strict):
    name: RoleName | None = None
    description: Description | None = None
    permissions: list[str] | None = None


class ScopedRoleOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    permissions: list[str]
    is_default: bool = False  # one of the built-in roles of the product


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
