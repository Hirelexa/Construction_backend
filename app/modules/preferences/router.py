from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.modules.auth.dependencies import CurrentAuth
from app.modules.preferences.schemas import PreferencesOut, PreferencesPatch
from app.modules.preferences.service import PreferenceService

# Any signed-in person reads and changes their own settings: there is no permission to hold.
router = APIRouter(
    prefix="/me/preferences",
    tags=["preferences"],
    responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)


def get_service(session: SessionDep) -> PreferenceService:
    return PreferenceService(session)


ServiceDep = Annotated[PreferenceService, Depends(get_service)]


@router.get("", response_model=PreferencesOut)
async def get_preferences(service: ServiceDep, auth: CurrentAuth) -> PreferencesOut:
    """The person's saved settings; an empty object until they save one."""
    return await service.get(auth.user.id)


@router.patch("", response_model=PreferencesOut)
async def change_preferences(
    data: PreferencesPatch, service: ServiceDep, auth: CurrentAuth
) -> PreferencesOut:
    """Set and remove keys. Anything not named is left as it is. Returns the whole document."""
    return await service.patch(auth.organization.id, auth.user.id, data)
