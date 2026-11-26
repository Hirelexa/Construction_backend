"""The voice module's public interface for other modules (outreach).

``start_lead_call`` places one AI call without a request: a scheduled job calls it for a lead whose
consent the caller has already checked (outreach keeps consent per channel). It applies the same
rules as ``POST /leads/{id}/ai-calls``: the lead must be usable and have a phone number, the
project's weekday calling window, no ``dnc`` disposition, one active call per lead, an idempotency
key, and an uncertain provider answer is held for the webhook rather than retried.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.modules.auth.dependencies import record_system_audit
from app.modules.leads.interface import get_lead
from app.modules.projects.interface import project_call_context
from app.modules.voice.models import VoiceCall
from app.modules.voice.provider import (
    SarvamClient,
    SarvamRequestError,
    SarvamUnavailableError,
    agent_variables,
    sarvam_config,
)
from app.modules.voice.repository import VoiceRepository
from app.modules.voice.service import TERMINAL_STATUSES, VoiceCallService

CallOutcome = Literal[
    "started",  # the provider accepted it (or the idempotency key already placed it)
    "uncertain",  # the provider's answer was unclear: the webhook settles it; never retried
    "failed",  # the provider refused it
    "outside_hours",  # not now: outside the project's calling window
    "busy",  # not now: another call to this lead is in progress
    "dnc",  # the lead asked for no more AI calls
    "unavailable",  # the lead is gone (archived, merged, anonymised) or not in this project
    "no_phone",
    "not_configured",  # Sarvam is not set up on this server
]


@dataclass(frozen=True)
class CallStart:
    outcome: CallOutcome
    call_id: uuid.UUID | None = None


def calling_configured(settings: Settings) -> bool:
    """True when Sarvam is fully set up, so a call can be placed at all."""
    try:
        sarvam_config(settings)
    except SarvamUnavailableError:
        return False
    return True


async def start_lead_call(
    session: AsyncSession,
    settings: Settings,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    initiated_by: uuid.UUID | None,
    actor_label: str,
    idempotency_key: str,
    on_queued: Callable[[uuid.UUID], Awaitable[None]] | None = None,
) -> CallStart:
    """Start one consent-checked AI call. Commits: the call row is committed before the provider
    is asked (so its webhook always finds it), and again with the provider's answer.

    ``on_queued`` runs in the same transaction as the new call row, before that first commit, so
    the caller can mark its own record in step with it. ``idempotency_key`` (at most 100
    characters) makes a repeat return the call already placed instead of starting another.
    """
    repo = VoiceRepository(session)
    lead = await get_lead(
        session,
        organization_id,
        project_id,
        lead_id,
        viewer_id=initiated_by or uuid.UUID(int=0),
        see_all=True,
    )
    project = await project_call_context(session, organization_id, project_id)
    if lead is None or project is None or not lead.usable:
        return CallStart("unavailable")
    if not lead.phone:
        return CallStart("no_phone")
    service = VoiceCallService(session, settings)
    request_hash = service._request_hash(organization_id, project_id, lead_id)
    existing = await repo.by_idempotency_key(organization_id, idempotency_key)
    if existing is not None:
        return CallStart("started", existing.id)
    try:
        service._check_call_window(project)
    except AppError:
        return CallStart("outside_hours")
    if await repo.has_dnc(project_id, lead_id):
        return CallStart("dnc")
    if await repo.active_for_lead(project_id, lead_id):
        return CallStart("busy")
    try:
        sarvam = SarvamClient(settings)
    except SarvamUnavailableError:
        return CallStart("not_configured")

    call = VoiceCall(
        id=uuid.uuid4(),
        organization_id=organization_id,
        project_id=project_id,
        lead_id=lead_id,
        initiated_by=initiated_by,
        status="queued",
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        consent_confirmed_at=datetime.now(UTC),
    )
    try:
        async with session.begin_nested():
            session.add(call)
            await session.flush()
    except IntegrityError:
        existing = await repo.by_idempotency_key(organization_id, idempotency_key)
        if existing is not None:
            return CallStart("started", existing.id)
        return CallStart("busy")
    await record_system_audit(
        session,
        organization_id,
        label=actor_label,
        category="Leads",
        action="AI call initiated",
        detail="Consent-recorded Sarvam AI call initiated.",
        target_type="lead",
        target_id=lead_id,
    )
    if on_queued is not None:
        await on_queued(call.id)
    await session.commit()

    try:
        attempt_id = await sarvam.create_outbound_call(
            lead_id=str(lead.id),
            organization_id=str(organization_id),
            project_id=str(project_id),
            phone_number=lead.phone,
            call_id=str(call.id),
            variables=agent_variables(
                call_id=str(call.id), lead_id=str(lead.id), lead_name=lead.name, project=project
            ),
        )
    except SarvamRequestError as exc:
        stored = await repo.by_id(organization_id, project_id, call.id, lock=True)
        if stored is not None and stored.status not in TERMINAL_STATUSES:
            stored.status = "unknown" if exc.uncertain else "failed"
            stored.error_reason = (
                "Provider response was uncertain; awaiting webhook confirmation."
                if exc.uncertain
                else "Sarvam rejected the call request."
            )
        await session.commit()
        return CallStart("uncertain" if exc.uncertain else "failed", call.id)

    stored = await repo.by_id(organization_id, project_id, call.id, lock=True)
    if stored is not None:
        if stored.provider_attempt_id in (None, attempt_id):
            stored.provider_attempt_id = attempt_id
        if stored.status not in TERMINAL_STATUSES and stored.status != "unknown":
            stored.status = "ringing"
    await session.commit()
    return CallStart("started", call.id)


__all__ = ["CallOutcome", "CallStart", "calling_configured", "start_lead_call"]
