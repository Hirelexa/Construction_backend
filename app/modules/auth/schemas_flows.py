"""Request and response models for invitations, password flows, sessions and support."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

EmailAddress = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$"
    ),
]
Token = Annotated[str, StringConstraints(min_length=20, max_length=200)]
NewPassword = Annotated[str, StringConstraints(min_length=1, max_length=1024)]
PersonName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]


class Strict(BaseModel):
    """Unknown fields are errors, so ``role`` or ``organization_id`` cannot be injected."""

    model_config = ConfigDict(extra="forbid")


class InviteInfoRequest(Strict):
    token: Token


class InviteInfoOut(BaseModel):
    organization: str
    email: str
    role: str
    name: str | None


class AcceptInvite(Strict):
    token: Token
    name: PersonName | None = None
    password: NewPassword


class ForgotPassword(Strict):
    email: EmailAddress


class ResetPassword(Strict):
    token: Token
    password: NewPassword


class ChangePassword(Strict):
    current_password: NewPassword
    new_password: NewPassword


class SessionInfo(BaseModel):
    id: uuid.UUID
    started_at: datetime
    last_used_at: datetime
    user_agent: str | None
    ip: str | None
    current: bool


class OrganizationRegistration(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]
    admin_name: PersonName
    admin_email: EmailAddress
    # The modules enabled for the company.
    modules: list[Literal["crm", "hrms"]] = Field(default=["crm", "hrms"], min_length=1)


class OrganizationModulesUpdate(Strict):
    modules: list[Literal["crm", "hrms"]] = Field(min_length=1)


class OrganizationModuleOut(BaseModel):
    module_id: str
    status: str


class OrganizationRegistered(BaseModel):
    """Never holds a token, link or password."""

    organization_id: uuid.UUID
    admin_email: str
