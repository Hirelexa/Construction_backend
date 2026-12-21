"""Keyed writes: one answer per ``Idempotency-Key``, however many times the request is sent.

The same key with the same body returns the stored answer (also when the first response was lost);
the same key with a different body is a conflict. Concurrent requests with one key queue on a
transaction-level advisory lock, so the work runs once. The answer is stored in the same
transaction as the change it describes, so both exist or neither does.
"""

import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, UnprocessableError
from app.modules.planhub.models import PlanningIdempotency

_SAFE_KEY = re.compile(r"^[A-Za-z0-9_.:-]{8,100}$")


class IdempotencyMismatchError(ConflictError):
    code = "idempotency_mismatch"
    message = "This Idempotency-Key was already used with a different request."


@dataclass(frozen=True)
class Stored:
    status_code: int
    body: dict[str, Any]
    replayed: bool


def check_key(key: str | None) -> str:
    if key is None:
        raise UnprocessableError("Send an Idempotency-Key header (8 to 100 characters).")
    if not _SAFE_KEY.fullmatch(key):
        raise UnprocessableError("Idempotency-Key must be 8 to 100 letters, digits or - _ . :")
    return key


def fingerprint(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


class Idempotency:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def run(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        scope: str,
        key: str | None,
        payload: Any,
        work: Callable[[], Awaitable[tuple[int, BaseModel]]],
    ) -> Stored:
        """Run ``work`` once for this key. ``work`` changes the database but does not commit; the
        commit here stores the change and the answer together."""
        key = check_key(key)
        digest = fingerprint(payload)
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"{organization_id}:{project_id}:{scope}:{key}"},
        )
        found = await self.session.scalar(
            select(PlanningIdempotency).where(
                PlanningIdempotency.organization_id == organization_id,
                PlanningIdempotency.project_id == project_id,
                PlanningIdempotency.scope == scope,
                PlanningIdempotency.key == key,
            )
        )
        if found is not None:
            if found.request_hash != digest:
                raise IdempotencyMismatchError
            stored = Stored(found.status_code, dict(found.response), replayed=True)
            await self.session.rollback()  # release the lock; nothing changed
            return stored
        try:
            status_code, model = await work()
        except BaseException:
            await (
                self.session.rollback()
            )  # nothing of a failed write is kept, and the lock is freed
            raise
        body = model.model_dump(mode="json")
        self.session.add(
            PlanningIdempotency(
                organization_id=organization_id,
                project_id=project_id,
                scope=scope,
                key=key,
                request_hash=digest,
                status_code=status_code,
                response=body,
                actor_id=actor_id,
            )
        )
        await self.session.commit()
        return Stored(status_code, body, replayed=False)
