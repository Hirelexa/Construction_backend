"""Data access only. Every query takes the person; row level security is a second wall."""

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.preferences.models import UserPreference

_MERGE = text("""
    INSERT INTO user_preferences (user_id, organization_id, data, updated_at)
    VALUES (:user, :org, CAST(:values AS jsonb) - CAST(:remove AS text[]), now())
    ON CONFLICT (user_id) DO UPDATE
    SET data = (user_preferences.data || CAST(:values AS jsonb)) - CAST(:remove AS text[]),
        updated_at = now()
    RETURNING data, updated_at
""")


class PreferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, user: uuid.UUID) -> UserPreference | None:
        return await self.session.scalar(
            select(UserPreference).where(UserPreference.user_id == user)
        )

    async def merge(
        self, org: uuid.UUID, user: uuid.UUID, values: dict[str, Any], remove: list[str]
    ) -> tuple[dict[str, Any], datetime]:
        row = (
            await self.session.execute(
                _MERGE,
                {"user": user, "org": org, "values": json.dumps(values), "remove": remove},
            )
        ).one()
        return dict(row.data), row.updated_at
