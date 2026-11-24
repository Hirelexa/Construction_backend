import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.exceptions import RequestValidationError

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.modules.auth.dependencies import CurrentAuth
from app.modules.search.schemas import SearchResponse
from app.modules.search.service import MAX_QUERY, MIN_QUERY, SearchService

# Any signed-in member may call it; each group inside needs the permission of its own list endpoint
# and is left out of the answer without it (docs/SEARCH.md).
router = APIRouter(
    prefix="/search",
    tags=["search"],
    responses={
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
)


def search_text(q: Annotated[str, Query(max_length=1000)]) -> str:
    """The text, trimmed, 2 to 100 characters. Checked after trimming, so spaces do not count."""
    text = q.strip()
    if not MIN_QUERY <= len(text) <= MAX_QUERY:
        raise RequestValidationError(
            [
                {
                    "loc": ("query", "q"),
                    "msg": f"Enter {MIN_QUERY} to {MAX_QUERY} characters.",
                    "type": "string_length",
                }
            ]
        )
    return text


def get_service(session: SessionDep) -> SearchService:
    return SearchService(session)


ServiceDep = Annotated[SearchService, Depends(get_service)]


@router.get("", response_model=SearchResponse)
async def search(
    auth: CurrentAuth,  # first, so a signed-out caller gets 401 before any 422
    text: Annotated[str, Depends(search_text)],
    service: ServiceDep,
    project_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=10)] = 5,
) -> Any:
    """Matches across leads, opportunities, buyers, bookings, units, partners and invoices, a few
    per group, best match first. Without ``project_id`` every project of the organization is
    searched; partners are always organization-wide."""
    return await service.search(auth, text=text, project_id=project_id, limit=limit)
