"""One call to write an HRMS audit entry in the caller's transaction, before the service commits."""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import ModuleCaller, record_audit


@dataclass(frozen=True)
class Audit:
    session: AsyncSession
    caller: ModuleCaller

    async def __call__(
        self,
        action: str,
        detail: str = "",
        target: uuid.UUID | None = None,
        target_type: str | None = None,
    ) -> None:
        await record_audit(
            self.session,
            self.caller.context,
            self.caller.client,
            category="HRMS",
            action=action,
            detail=detail,
            target_type=target_type,
            target_id=target,
        )
