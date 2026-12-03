"""Shared by the HRMS services: the audit entry and the one place a conflict becomes a message."""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.hrms.repository import HrmsRepository


class HrmsBase:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = HrmsRepository(session)

    async def _audit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str = "",
        target: uuid.UUID | None = None,
        target_type: str | None = None,
    ) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="HRMS",
            action=action,
            detail=detail,
            target_type=target_type,
            target_id=target,
        )

    async def _commit(self) -> None:
        """Commit. A race that the database's own rules catch (two people adding the same
        department, two check-ins at once) reads as a conflict, not a server error."""
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Someone else changed this at the same moment. Reload and try again."
            ) from exc

    async def _flush(self) -> None:
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Someone else changed this at the same moment. Reload and try again."
            ) from exc
