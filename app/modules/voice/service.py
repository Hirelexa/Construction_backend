"""Consent-gated, tenant-scoped Sarvam calls for project leads."""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.db.tenancy import bind_tenant
from app.modules.auth.auth_service import AuthContext, ClientInfo
from app.modules.auth.dependencies import record_audit
from app.modules.leads.interface import (
    LeadSummary,
    get_lead,
    record_ai_call_result,
)
from app.modules.projects.interface import ProjectCallContext, project_call_context
from app.modules.voice.models import VoiceCall
from app.modules.voice.provider import (
    SarvamClient,
    SarvamRequestError,
    SarvamUnavailableError,
    SarvamUpstreamError,
    agent_variables,
    sarvam_config,
    webhook_signature,
)
from app.modules.voice.repository import VoiceRepository
from app.modules.voice.schemas import AgentVariables, SarvamWebhook, StartAiCall

logger = logging.getLogger(__name__)
TERMINAL_STATUSES = ("completed", "failed")
AGENT_NAME = "Sarvam AI"


class VoiceCallService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.repo = VoiceRepository(session)

    @staticmethod
    def _viewer_can_see(ctx: AuthContext) -> bool:
        return "sales:view_all" in ctx.permissions

    async def _lead(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> tuple[LeadSummary, ProjectCallContext]:
        lead = await get_lead(
            self.session,
            ctx.organization.id,
            project_id,
            lead_id,
            viewer_id=ctx.user.id,
            see_all=self._viewer_can_see(ctx),
        )
        project = await project_call_context(self.session, ctx.organization.id, project_id)
        if lead is None or project is None:
            raise NotFoundError("Lead not found.")
        return lead, project

    def _check_call_window(self, project: ProjectCallContext) -> None:
        try:
            zone = ZoneInfo(project.timezone)
        except ZoneInfoNotFoundError as exc:
            raise UnprocessableError("The project's timezone is invalid.") from exc
        local_now = datetime.now(UTC).astimezone(zone)
        if local_now.weekday() >= 5 or not (
            self.settings.sarvam_call_window_start_hour
            <= local_now.hour
            < self.settings.sarvam_call_window_end_hour
        ):
            raise ConflictError(
                "AI calls are limited to weekdays during the configured local call window."
            )

    @staticmethod
    def _request_hash(organization_id: uuid.UUID, project_id: uuid.UUID, lead_id: uuid.UUID) -> str:
        contents = f"{organization_id}:{project_id}:{lead_id}:consent-confirmed"
        return hashlib.sha256(contents.encode("utf-8")).hexdigest()

    async def start(
        self,
        ctx: AuthContext,
        client_info: ClientInfo,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        request: StartAiCall,
        idempotency_key: str,
    ) -> tuple[VoiceCall, bool]:
        lead, project = await self._lead(ctx, project_id, lead_id)
        if not lead.usable:
            raise ConflictError("This lead is not available for calling.")
        if not lead.phone:
            raise UnprocessableError("This lead does not have a callable phone number.")
        request_hash = self._request_hash(ctx.organization.id, project_id, lead_id)
        existing = await self.repo.by_idempotency_key(ctx.organization.id, idempotency_key)
        if existing is not None:
            if existing.request_hash != request_hash:
                raise ConflictError("The idempotency key was already used for a different request.")
            return existing, True
        self._check_call_window(project)
        if await self.repo.has_dnc(project_id, lead_id):
            raise ConflictError("This lead has asked not to receive further AI calls.")
        if await self.repo.active_for_lead(project_id, lead_id):
            raise ConflictError("An AI call for this lead is already in progress.")
        sarvam = SarvamClient(self.settings)

        call = VoiceCall(
            id=uuid.uuid4(),
            organization_id=ctx.organization.id,
            project_id=project_id,
            lead_id=lead_id,
            initiated_by=ctx.user.id,
            status="queued",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            consent_confirmed_at=datetime.now(UTC),
        )
        try:
            async with self.session.begin_nested():
                self.session.add(call)
                await self.session.flush()
        except IntegrityError as exc:
            existing = await self.repo.by_idempotency_key(ctx.organization.id, idempotency_key)
            if existing is not None and existing.request_hash == request_hash:
                return existing, True
            raise ConflictError("An AI call for this lead is already in progress.") from exc

        await record_audit(
            self.session,
            ctx,
            client_info,
            category="Leads",
            action="AI call initiated",
            detail="Consent-confirmed Sarvam AI call initiated.",
            target_type="lead",
            target_id=lead_id,
        )
        await self.session.commit()

        try:
            attempt_id = await sarvam.create_outbound_call(
                lead_id=str(lead.id),
                organization_id=str(ctx.organization.id),
                project_id=str(project_id),
                phone_number=lead.phone,
                call_id=str(call.id),
                variables=agent_variables(
                    call_id=str(call.id),
                    lead_id=str(lead.id),
                    lead_name=lead.name,
                    project=project,
                ),
            )
        except SarvamRequestError as exc:
            stored = await self.repo.by_id(ctx.organization.id, project_id, call.id, lock=True)
            if stored is None:
                raise NotFoundError("AI call was not found.") from exc
            if stored.status not in TERMINAL_STATUSES:
                stored.status = "unknown" if exc.uncertain else "failed"
                stored.error_reason = (
                    "Provider response was uncertain; awaiting webhook confirmation."
                    if exc.uncertain
                    else "Sarvam rejected the call request."
                )
                await self.session.commit()
            raise SarvamUpstreamError from exc

        stored = await self.repo.by_id(ctx.organization.id, project_id, call.id, lock=True)
        if stored is None:
            raise NotFoundError("AI call was not found.")
        if stored.provider_attempt_id not in (None, attempt_id):
            raise ConflictError("Sarvam returned a conflicting call attempt.")
        stored.provider_attempt_id = attempt_id
        if stored.status not in TERMINAL_STATUSES and stored.status != "unknown":
            stored.status = "ringing"
        await self.session.commit()
        return stored, False

    async def list_calls(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> list[VoiceCall]:
        lead, _project = await self._lead(ctx, project_id, lead_id)
        if not lead.usable:
            raise NotFoundError("Lead not found.")
        return await self.repo.list_for_lead(ctx.organization.id, project_id, lead_id)

    async def get_call(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        call_id: uuid.UUID,
    ) -> VoiceCall:
        lead, _project = await self._lead(ctx, project_id, lead_id)
        if not lead.usable:
            raise NotFoundError("Lead not found.")
        call = await self.repo.by_id(ctx.organization.id, project_id, call_id)
        if call is None or call.lead_id != lead_id:
            raise NotFoundError("AI call not found.")
        return call

    @staticmethod
    def _transcript(value: Any) -> str | None:
        def truncate(text: str) -> str:
            return text.encode("utf-8")[:50_000].decode("utf-8", errors="ignore")

        if isinstance(value, dict):
            value = (
                value.get("interaction_transcript")
                or value.get("transcript")
                or value.get("turns")
                or value.get("messages")
                or value
            )
        if isinstance(value, str):
            return truncate(value.strip()) or None
        if not isinstance(value, list):
            return None
        lines: list[str] = []
        for turn in value:
            if hasattr(turn, "model_dump"):
                turn = turn.model_dump()
            if not isinstance(turn, dict):
                continue
            text = turn.get("en_text") or turn.get("content")
            if isinstance(text, str) and text.strip():
                speaker = "Agent" if turn.get("role") in ("agent", "assistant") else "Caller"
                lines.append(f"{speaker}: {text.strip()}")
        return truncate("\n".join(lines)) or None

    @staticmethod
    def _scheduled_at(day: str | None, clock: str | None, timezone: str) -> datetime | None:
        if day is None or clock is None:
            return None
        try:
            parsed_day = date.fromisoformat(day)
            if parsed_day.isoformat() != day:
                return None
            zone = ZoneInfo(timezone)
            parsed_time = time.fromisoformat(clock)
        except (ValueError, ZoneInfoNotFoundError):
            return None
        scheduled = datetime.combine(parsed_day, parsed_time, tzinfo=zone)
        return scheduled if scheduled > datetime.now(UTC) else None

    async def process_webhook(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        call_id: uuid.UUID,
        signature: str,
        payload: SarvamWebhook,
    ) -> dict[str, bool | str]:
        config = sarvam_config(self.settings)
        expected_signature = webhook_signature(
            config.webhook_secret, str(call_id), str(organization_id), str(project_id)
        )
        if not hmac.compare_digest(signature, expected_signature):
            raise ForbiddenError("Invalid Sarvam webhook signature.")
        metadata = payload.webhook_config.get("metadata") if payload.webhook_config else None
        if isinstance(metadata, dict):
            expected = {
                "call_id": str(call_id),
                "organization_id": str(organization_id),
                "project_id": str(project_id),
            }
            if any(metadata.get(key) != value for key, value in expected.items()):
                raise ForbiddenError("Sarvam webhook metadata does not match its callback URL.")

        await bind_tenant(self.session, organization_id)
        project = await project_call_context(self.session, organization_id, project_id)
        call = await self.repo.by_id_for_attempt(organization_id, project_id, call_id)
        if project is None or call is None:
            return {"matched": False, "duplicate": False}
        if call.provider_attempt_id not in (None, payload.attempt_id):
            raise ConflictError("Sarvam webhook attempt does not match the stored call.")
        encoded = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        webhook_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if call.webhook_processed_at is not None:
            if call.webhook_hash != webhook_hash:
                raise ConflictError("A conflicting webhook was received for this call.")
            return {"matched": True, "duplicate": True, "call_id": str(call.id)}

        variables: AgentVariables
        try:
            variables = AgentVariables.model_validate(payload.final_agent_variables or {})
        except ValidationError:
            variables = AgentVariables()
        transcript = self._transcript(payload.interaction_transcript)
        if transcript is None and payload.interaction_id:
            try:
                transcript = self._transcript(
                    await SarvamClient(self.settings).transcript(payload.interaction_id)
                )
            except (httpx.HTTPError, ValueError, SarvamUnavailableError):
                logger.warning("Sarvam transcript lookup failed for call %s", call.id)

        callback_at = (
            None
            if variables.lead_disposition == "dnc"
            else self._scheduled_at(
                variables.callback_date, variables.callback_time, project.timezone
            )
        )
        site_visit_at = (
            None
            if variables.lead_disposition == "dnc"
            else self._scheduled_at(
                variables.site_visit_date, variables.site_visit_time, project.timezone
            )
        )
        call.provider_attempt_id = payload.attempt_id
        call.provider_interaction_id = payload.interaction_id
        call.status = "completed" if payload.status == "connected" else "failed"
        call.outcome = payload.status
        call.duration_seconds = round(payload.duration) if payload.duration is not None else None
        call.disposition = variables.lead_disposition
        call.summary = (variables.call_summary or "").strip()[:2000] or None
        call.transcript = transcript
        call.callback_at = callback_at
        call.site_visit_at = site_visit_at
        call.webhook_hash = webhook_hash
        call.webhook_processed_at = datetime.now(UTC)
        call.error_reason = "Sarvam call failed." if payload.status == "failed" else None
        qualification = variables.model_dump(mode="json", exclude_none=True)
        if variables.lead_disposition == "dnc":
            qualification.pop("callback_date", None)
            qualification.pop("callback_time", None)
            qualification.pop("site_visit_date", None)
            qualification.pop("site_visit_time", None)
            qualification.pop("site_visit_status", None)
        call.qualification = qualification

        rating = (
            {
                "hot_lead": "Hot",
                "warm_lead": "Warm",
                "cold_lead": "Cold",
            }.get(variables.lead_disposition)
            if variables.lead_disposition is not None
            else None
        )
        status_text = {
            "connected": "connected",
            "no_answer": "not answered",
            "busy": "busy",
            "failed": "failed",
        }[payload.status]
        activity_detail = f"AI call {status_text}."
        if variables.lead_disposition:
            activity_detail += f" Disposition: {variables.lead_disposition.replace('_', ' ')}."
        if site_visit_at and variables.site_visit_status in ("requested", "booked"):
            activity_detail += f" Site visit time requested: {site_visit_at.isoformat()}."
        if variables.human_agent_requested:
            activity_detail += " Salesperson follow-up requested."
        await record_ai_call_result(
            self.session,
            org=organization_id,
            project=project_id,
            lead_id=call.lead_id,
            actor_label=AGENT_NAME,
            detail=activity_detail,
            rating=rating,
            callback_at=callback_at,
        )
        await self.session.commit()
        return {"matched": True, "duplicate": False, "call_id": str(call.id)}
