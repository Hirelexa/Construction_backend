"""Request and response models for access requests (a company asking to use Construction OS)."""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, StringConstraints

from app.modules.auth.schemas_flows import EmailAddress, PersonName, Strict

CompanyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]
Phone = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=5, max_length=40, pattern=r"^[0-9+()\-. ]+$"
    ),
]
Message = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class AccessRequestCreate(Strict):
    company_name: CompanyName
    contact_name: PersonName
    email: EmailAddress
    phone: Phone | None = None
    message: Message | None = None


class AccessRequestOut(BaseModel):
    id: uuid.UUID
    company_name: str
    contact_name: str
    email: str
    phone: str | None
    message: str | None
    status: str
    created_at: datetime
    reviewed_by: str | None
    reviewed_at: datetime | None
    reject_reason: str | None
    organization_id: uuid.UUID | None


class AccessRequestReject(Strict):
    reason: Reason | None = None
