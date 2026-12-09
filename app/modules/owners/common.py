"""Small helpers shared by the Owners services."""

import uuid
from typing import Annotated

from fastapi import Depends, Query
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit

CATEGORY = "Owners"
ROWS_PER_PAGE = (20, 50, 100)


def rows_per_page(rows: Annotated[int, Query()] = 20) -> int:
    """20, 50 or 100, as the screen offers. An int first: a query string is text, which a
    ``Literal[20, 50, 100]`` would refuse."""
    if rows not in ROWS_PER_PAGE:
        raise RequestValidationError(
            [
                {
                    "loc": ("query", "rows"),
                    "msg": "Input should be 20, 50 or 100",
                    "type": "literal_error",
                }
            ]
        )
    return rows


RowsDep = Annotated[int, Depends(rows_per_page)]


async def audit(
    session: AsyncSession,
    ctx: AuthContext,
    client: ClientInfo,
    action: str,
    *,
    target_type: str,
    target_id: uuid.UUID | None,
    detail: str = "",
) -> None:
    """One audit entry in the caller's transaction. ``detail`` must never hold a PAN or a file."""
    await record_audit(
        session,
        ctx,
        client,
        category=CATEGORY,
        action=action,
        detail=detail,
        target_type=target_type,
        target_id=target_id,
    )
