"""What every planning router and service shares: the project check, the project's own calendar,
the keyed-write answer and the standard query parameters."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import Header, Query
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ErrorResponse, NotFoundError
from app.core.pagination import MAX_LIMIT
from app.modules.planhub.idempotency import Stored

Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Cursor = Annotated[str | None, Query(max_length=300)]
IdemKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=8, max_length=100)]

STANDARD_ERRORS: dict[int | str, dict[str, object]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


def respond(stored: Stored) -> JSONResponse:
    """The stored answer of a keyed write, replayed byte for byte."""
    headers = {"Idempotent-Replayed": "true"} if stored.replayed else None
    return JSONResponse(content=stored.body, status_code=stored.status_code, headers=headers)


async def require_project(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    found = await session.scalar(
        text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
        {"p": project_id, "o": organization_id},
    )
    if found is None:
        raise NotFoundError("Project not found.")


async def project_today(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> date:
    """Today on the project's own calendar (its timezone), never the server's."""
    today = await session.scalar(
        text(
            "SELECT (now() AT TIME ZONE timezone)::date FROM projects "
            "WHERE id = :p AND organization_id = :o"
        ),
        {"p": project_id, "o": organization_id},
    )
    if today is None:
        raise NotFoundError("Project not found.")
    assert isinstance(today, date)  # noqa: S101
    return today
