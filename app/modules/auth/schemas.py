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


class SignatureOut(BaseModel):
    """The authorised signatory's signature, ready to put in a document."""

    model_config = ConfigDict(from_attributes=True)

    data_url: str
    width: int
    height: int
    name: str
    title: str | None


class UserOut(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    status: str
    role: RoleOut
    organization: OrganizationOut
    permissions: list[str]
    modules: list[Literal["crm", "hrms"]]
    module_permissions: dict[Literal["crm", "hrms"], list[str]]
    # The name of the person's role in each module ("HR Manager" in hrms), for the account menu.
    module_roles: dict[Literal["crm", "hrms"], str] = {}
    last_login_at: datetime | None


class SessionOut(BaseModel):
    """What login and refresh return. The refresh token is NOT here: it only travels in a cookie."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105  (an OAuth token type, not a secret)
    expires_in: int
    user: UserOut
