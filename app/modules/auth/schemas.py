import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

Email = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254)]
OrganizationName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
# Longer than any valid password so a too-long one is a normal "wrong password", not a 422 that
# would reveal the limit to someone probing; hashing is bounded separately (see passwords.py).
LoginPassword = Annotated[str, StringConstraints(min_length=1, max_length=1024)]


class LoginRequest(BaseModel):
    """Unknown fields (``role``, ``organization_id``, ...) are errors, never mass-assigned."""

    model_config = ConfigDict(extra="forbid")

    email: Email
    password: LoginPassword
    # Keep the sign-in across browser restarts (persistent cookie) instead of for this session only.
    remember_me: bool = False
    organization_id: uuid.UUID | None = None


class RoleOut(BaseModel):
    id: uuid.UUID
    name: str
    is_system: bool


class OrganizationOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    # The version of the company logo, or null when there is none. Fetch GET /organization/logo
    # and cache the image by this number.
    logo_version: int | None


class OrganizationUpdate(BaseModel):
    """Fields an organization administrator can update on their own organization."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName


class LogoVersionOut(BaseModel):
    logo_version: int


class UserOut(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    status: str
    role: RoleOut
    organization: OrganizationOut
    permissions: list[str]
    is_org_admin: bool
    # Modules enabled for the organization, those this user can open, and their role in each.
    enabled_modules: list[Literal["crm", "hrms"]]
    modules: list[Literal["crm", "hrms"]]
    module_roles: dict[Literal["crm", "hrms"], str]
    # The label of that role in each module they can open, pre-defined or custom.
    module_role_labels: dict[Literal["crm", "hrms"], str]
    last_login_at: datetime | None


class SessionOut(BaseModel):
    """What login and refresh return. The refresh token is NOT here: it only travels in a cookie."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105  (an OAuth token type, not a secret)
    expires_in: int
    user: UserOut
