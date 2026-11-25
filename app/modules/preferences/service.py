"""A person's own settings. The only place that commits."""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.core.rate_limit import Rule, consume, rate_key
from app.modules.preferences.repository import PreferenceRepository
from app.modules.preferences.schemas import PreferencesOut, PreferencesPatch

# A person changing a setting is a few writes a minute at most; this only stops a runaway client.
WRITE_RULES = [Rule(limit=120, window_seconds=60)]


class PreferenceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = PreferenceRepository(session)

    async def get(self, user: uuid.UUID) -> PreferencesOut:
        row = await self.repo.get(user)
        if row is None:
            return PreferencesOut(data={}, updated_at=None)
        return PreferencesOut(data=dict(row.data), updated_at=row.updated_at)

    async def patch(
        self, org: uuid.UUID, user: uuid.UUID, change: PreferencesPatch
    ) -> PreferencesOut:
        await consume(self.session, rate_key("prefs:write", str(user)), WRITE_RULES)
        try:
            data, updated_at = await self.repo.merge(org, user, change.values, change.remove)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise UnprocessableError("Too many settings are saved. Remove some first.") from exc
        return PreferencesOut(data=data, updated_at=updated_at)
