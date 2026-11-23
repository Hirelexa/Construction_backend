"""What every finance service shares: the project lookup, audit, the commit, and idempotency.

The commit is where the database's deferred rules (the plan and milestone totals, the refund total)
are checked, so it is also where their refusals are turned into the one error envelope.
"""

import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.finance.common import IdempotencyKeyReusedError, translate_db_error
from app.modules.finance.repository import FinanceRepository

_SAFE_KEY = re.compile(r"^[A-Za-z0-9_-]{8,100}$")
T = TypeVar("T")


def request_hash(*parts: object) -> str:
    """A stable fingerprint of a request, so the same key with a different body is refused."""
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def check_key(key: str) -> None:
    if not _SAFE_KEY.fullmatch(key):
        raise UnprocessableError("Idempotency-Key must be 8 to 100 letters, digits, '-' or '_'.")


class FinanceBase:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = FinanceRepository(session)

    async def project(self, auth: AuthContext, project_id: uuid.UUID) -> Any:
        row = await self.repo.project(auth.organization.id, project_id)
        if row is None:
            raise NotFoundError("Project not found.")
        return row

    async def audit(
        self,
        auth: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str,
        *,
        target_type: str,
        target_id: uuid.UUID | None = None,
    ) -> None:
        await record_audit(
            self.session,
            auth,
            client,
            category="Finance",
            action=action,
            detail=detail,
            target_type=target_type,
            target_id=target_id,
        )

    async def commit(self) -> None:
        """Commit, turning a refusal by a deferred database rule into a plain error."""
        try:
            await self.session.commit()
        except DBAPIError as exc:
            await self.session.rollback()
            raise translate_db_error(exc) from exc

    async def guarded(self, work: Callable[..., Awaitable[T]]) -> T:
        """Run a write inside a savepoint, so a refused row leaves the transaction usable."""
        try:
            async with self.session.begin_nested():
                return await work()
        except DBAPIError as exc:
            raise translate_db_error(exc) from exc

    async def replay(
        self,
        lookup: Callable[[uuid.UUID, str], Awaitable[Any]],
        auth: AuthContext,
        key: str,
        fingerprint: str,
    ) -> Any | None:
        """The entry a repeated Idempotency-Key already made, or None. A different request under the
        same key is refused."""
        check_key(key)
        earlier = await lookup(auth.organization.id, key)
        if earlier is None:
            return None
        if earlier.request_hash != fingerprint:
            raise IdempotencyKeyReusedError
        return earlier

    async def winner(
        self,
        lookup: Callable[[uuid.UUID, str], Awaitable[Any]],
        auth: AuthContext,
        key: str,
        fingerprint: str,
        exc: IntegrityError,
    ) -> Any:
        """Two identical requests at once: the database let one in. Return that one."""
        earlier = await lookup(auth.organization.id, key)
        if earlier is None:
            raise translate_db_error(exc) from exc
        if earlier.request_hash != fingerprint:
            raise IdempotencyKeyReusedError from exc
        return earlier

    async def insert_idempotent(
        self,
        entity: Any,
        lookup: Callable[[uuid.UUID, str], Awaitable[Any]],
        auth: AuthContext,
        key: str,
        fingerprint: str,
    ) -> tuple[Any, bool]:
        """Insert in a savepoint. A unique-key clash on the idempotency key returns the first
        entry (and False); any other refusal becomes a plain error."""
        try:
            async with self.session.begin_nested():
                await self.repo.add(entity)
        except IntegrityError as exc:
            if "idempotency" in str(exc.orig):
                return await self.winner(lookup, auth, key, fingerprint, exc), False
            raise translate_db_error(exc) from exc
        except DBAPIError as exc:
            raise translate_db_error(exc) from exc
        return entity, True
