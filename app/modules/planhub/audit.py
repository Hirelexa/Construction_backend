"""The planning audit trail: actor, reason, source version and request id.

It never holds proof files or bank details."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.planhub.events import INVALIDATING
from app.modules.planhub.models import PlanningAudit

_FORBIDDEN = ("account", "ifsc", "iban", "pan", "proof", "storage", "token", "password")


def _safe(detail: dict[str, Any] | None) -> dict[str, Any]:
    """Keep small, non-sensitive facts only."""
    out: dict[str, Any] = {}
    for key, value in (detail or {}).items():
        if any(bad in key.lower() for bad in _FORBIDDEN):
            continue
        if isinstance(value, str | int | float | bool) or value is None:
            out[key] = value if not isinstance(value, str) else value[:200]
    return out


def add_audit(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo | None,
    *,
    project_id: uuid.UUID,
    source_type: str,
    source_id: uuid.UUID,
    source_version: int,
    action: str,
    reason: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    session.add(
        PlanningAudit(
            organization_id=auth.organization_id,
            project_id=project_id,
            actor_id=auth.actor_id,
            source_type=source_type,
            source_id=source_id,
            source_version=max(1, source_version),
            action=action,
            reason=reason,
            request_id=client.request_id if client else None,
            detail=_safe(detail),
        )
    )
    if source_type in INVALIDATING:
        # The fact and the event that reports it are saved in the same transaction.
        session.add(
            CRMDomainEventOutbox(
                organization_id=auth.organization_id,
                project_id=project_id,
                event_type="planning.changed",
                entity_type=source_type[:40],
                entity_id=source_id,
                payload={
                    "version": max(1, source_version),
                    "action": action,
                    "actor_id": str(auth.actor_id),
                    "correlation_id": (client.request_id if client else None) or "",
                },
                status="pending",
                next_attempt_at=datetime.now(UTC),
            )
        )
