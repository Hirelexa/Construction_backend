"""The public intake endpoint's logic: the one door for outside systems (Instagram, Google Ads,
WhatsApp, the website chatbot).

- Authentication is an ``X-Intake-Key``. The key is bound to one source in one project, so the
  caller cannot choose the source, the project or the organization. Only its SHA-256 hash is stored.
- It never loses a lead: it rejects only when there is no usable phone or email at all, and every
  call that reaches a key, rejected ones included, is written to ``lead_intake_events`` with the
  payload so an admin can recover failures.
- A repeated ``external_id`` from the same source into the same project is accepted once (a
  database unique index), so a retried webhook does nothing twice.
- Responses carry an outcome and an opaque reference, never the lead's name, phone or email.
- No outbound call and no heavy work: one insert and a counter update per lead.
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import NotFoundError, UnauthorizedError, UnprocessableError
from app.core.rate_limit import Rule, consume, rate_key
from app.db.tenancy import bind_form_token, bind_intake_hash, bind_tenant
from app.modules.automations.runner import AutomationRunner
from app.modules.leads.capture import CaptureCommand, capture_lead
from app.modules.leads.models import IntakeKey, LeadIntakeEvent
from app.modules.leads.repository import LeadRepository
from app.modules.leads.schemas import (
    IntakePayload,
    IntakeResult,
    PublicFormOut,
    PublicFormSubmit,
    PublicFormSubmitResult,
)
from app.modules.outreach.interface import record_form_consents

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 32 * 1024
MAX_AGE = timedelta(days=30)
CLOCK_SKEW = timedelta(minutes=5)
BAD_KEY_PER_MINUTE = 20
PAYLOAD_STORE_LIMIT = 30_000  # characters; the column check is on the jsonb text


class InvalidIntakeKeyError(UnauthorizedError):
    """One generic body for a missing, unknown, revoked or wrong-source key."""

    message = "Invalid intake key."


class IntakeService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        default_region: str,
        rate_per_minute: int,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.repo = LeadRepository(session)
        self.region = default_region
        self.rate_per_minute = rate_per_minute
        self.settings = settings

    async def receive(
        self, raw_key: str | None, body: bytes, client_ip: str | None
    ) -> tuple[int, IntakeResult]:
        key = await self._authenticate(raw_key, client_ip)
        await consume(
            self.session,
            rate_key("intake", str(key.id)),
            [Rule(self.rate_per_minute, 60)],
        )
        await self.session.execute(
            update(IntakeKey).where(IntakeKey.id == key.id).values(last_used_at=datetime.now(UTC))
        )

        decoded: Any = None
        try:
            decoded = json.loads(body)
        except (ValueError, RecursionError):
            await self._reject(key, None, None, "The body is not valid JSON.")
        if not isinstance(decoded, dict):
            await self._reject(key, None, None, "The body must be a JSON object.")
        external_id = decoded.get("external_id")
        external = (
            external_id if isinstance(external_id, str) and 0 < len(external_id) <= 200 else None
        )
        try:
            payload = IntakePayload.model_validate(decoded)
        except ValidationError as exc:
            fields = sorted({".".join(str(p) for p in e["loc"]) or "body" for e in exc.errors()})
            await self._reject(key, decoded, external, f"Invalid fields: {', '.join(fields)}"[:300])

        source = await self.repo.source(key.organization_id, key.source_id)
        if source is None or not source.is_active:
            await self._reject(key, decoded, external, "This source is not accepting leads.")
        if payload.received_at is not None:
            received = payload.received_at
            if received.tzinfo is None:
                received = received.replace(tzinfo=UTC)
            now = datetime.now(UTC)
            if received > now + CLOCK_SKEW or received < now - MAX_AGE:
                await self._reject(key, decoded, external, "received_at is out of range.")
        if len(json.dumps(payload.ad)) > 8000:
            await self._reject(key, decoded, external, "The ad block is too large.")

        if payload.external_id:
            seen = await self.repo.event_by_external(
                key.project_id, key.source_id, payload.external_id
            )
            if seen is not None:
                return 200, IntakeResult(outcome="duplicate", reference=str(seen.id))

        first, last = payload.first_name or "", payload.last_name or ""
        if not first and not last and payload.name:
            first, _, last = payload.name.strip().partition(" ")
        sub_id = None
        note = None
        if payload.sub_source:
            sub = await self.repo.sub_source_by_name(
                key.organization_id, key.source_id, payload.sub_source
            )
            if sub is not None and sub.is_active:
                sub_id = sub.id
            else:
                note = "Unknown sub_source ignored."
        command = CaptureCommand(
            organization_id=key.organization_id,
            project_id=key.project_id,
            via="intake",
            source_id=key.source_id,
            sub_source_id=sub_id,
            campaign=(payload.campaign or "").strip()[:200] or None,
            first_name=first.strip()[:100],
            last_name=last.strip()[:100],
            email=payload.email,
            phone=payload.phone,
            actor_label=f"intake:{source.name}"[:150],
            default_region=self.region,
            extras={"description": payload.message or "", "ad_info": payload.ad},
        )
        event_id = uuid.uuid4()
        try:
            async with self.session.begin_nested():
                result = await capture_lead(self.repo, command)
                self.session.add(
                    LeadIntakeEvent(
                        id=event_id,
                        organization_id=key.organization_id,
                        project_id=key.project_id,
                        source_id=key.source_id,
                        intake_key_id=key.id,
                        external_id=payload.external_id,
                        outcome=result.outcome,
                        lead_id=result.lead_id,
                        error=note,
                        payload=self._storable(decoded),
                    )
                )
                await self.session.flush()
        except UnprocessableError as exc:
            await self._reject(key, decoded, external, exc.message)
        except IntegrityError as exc:
            if "uq_lead_intake_external" not in str(exc.orig) or not payload.external_id:
                raise
            seen = await self.repo.event_by_external(
                key.project_id, key.source_id, payload.external_id
            )
            if seen is None:  # pragma: no cover - the other transaction rolled back
                raise
            return 200, IntakeResult(outcome="duplicate", reference=str(seen.id))
        await self.session.commit()
        if result.outcome == "created" and self.settings is not None:
            await _trigger_lead_created(
                self.session, self.settings, key.organization_id, key.project_id
            )
        return (201 if result.outcome == "created" else 200), IntakeResult(
            outcome=result.outcome, reference=str(event_id)
        )

    async def _authenticate(self, raw_key: str | None, client_ip: str | None) -> IntakeKey:
        key_hash = hashlib.sha256((raw_key or "").encode()).hexdigest()
        if raw_key:
            await bind_intake_hash(self.session, key_hash)
            key = await self.repo.key_by_hash(key_hash)
            if key and key.revoked_at is None and hmac.compare_digest(key.key_hash, key_hash):
                await bind_tenant(self.session, key.organization_id)
                return key
        # A wrong key counts against the caller's address, so keys cannot be guessed at speed.
        await consume(
            self.session,
            rate_key("intake-bad-key", client_ip or "-"),
            [Rule(BAD_KEY_PER_MINUTE, 60)],
        )
        raise InvalidIntakeKeyError

    @staticmethod
    def _storable(decoded: Any) -> dict[str, Any] | None:
        if isinstance(decoded, dict) and len(json.dumps(decoded)) <= PAYLOAD_STORE_LIMIT:
            return decoded
        return None

    async def _reject(
        self, key: IntakeKey, decoded: Any, external_id: str | None, message: str
    ) -> NoReturn:
        """Keep the rejected call for an admin to recover, then tell the caller why."""
        self.session.add(
            LeadIntakeEvent(
                organization_id=key.organization_id,
                project_id=key.project_id,
                source_id=key.source_id,
                intake_key_id=key.id,
                external_id=None,  # a rejected call must not block a corrected retry
                outcome="rejected",
                error=message[:300],
                payload=self._storable(decoded),
            )
        )
        await self.session.commit()
        raise UnprocessableError(message)


async def _trigger_lead_created(
    session: AsyncSession,
    settings: Settings,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Run active ``lead_created`` automations for a newly captured lead without failing intake."""
    try:
        await AutomationRunner(session, settings).run_for_event(
            organization_id, project_id, "lead_created"
        )
    except Exception:
        logger.exception("Failed running lead_created automations for project %s", project_id)
        await session.rollback()


class PublicFormService:
    """Public QR and web lead capture forms (`/intake/forms/{token}`)."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.repo = LeadRepository(session)

    async def get_form(self, token: str, client_ip: str | None) -> PublicFormOut:
        await consume(self.session, rate_key("form-read", client_ip or "-"), [Rule(60, 60)])
        await bind_form_token(self.session, token)
        form = await self.repo.form_by_token(token)
        if form is None:
            raise NotFoundError("This enquiry form was not found.")
        await bind_tenant(self.session, form.organization_id)
        (
            org_name,
            project_name,
            project_city,
            source_name,
            source_active,
        ) = await self.repo.public_form_labels(
            form.organization_id, form.project_id, form.source_id
        )
        return PublicFormOut(
            token=form.token,
            organization_name=org_name,
            project_name=project_name,
            project_city=project_city,
            source_name=source_name,
            campaign=form.campaign,
            name=form.name,
            headline=form.headline,
            subtitle=form.subtitle,
            is_active=bool(form.is_active and source_active),
        )

    async def submit(
        self, token: str, body: bytes, client_ip: str | None
    ) -> tuple[int, PublicFormSubmitResult]:
        await consume(self.session, rate_key("form-submit", client_ip or "-"), [Rule(20, 60)])
        await bind_form_token(self.session, token)
        form = await self.repo.form_by_token(token)
        if form is None:
            raise NotFoundError("This enquiry form was not found.")
        await bind_tenant(self.session, form.organization_id)

        source = await self.repo.source(form.organization_id, form.source_id)
        if not form.is_active or source is None or not source.is_active:
            raise UnprocessableError("This enquiry form is currently closed.")

        try:
            decoded = json.loads(body)
        except (ValueError, RecursionError):
            raise UnprocessableError("Invalid submission data.") from None
        if not isinstance(decoded, dict):
            raise UnprocessableError("Invalid submission data.")
        try:
            payload = PublicFormSubmit.model_validate(decoded)
        except ValidationError as exc:
            first_msg = exc.errors()[0].get("msg", "Check the form fields.")
            raise UnprocessableError(str(first_msg)) from None

        first, _, last = payload.name.strip().partition(" ")
        command = CaptureCommand(
            organization_id=form.organization_id,
            project_id=form.project_id,
            via="intake",
            source_id=form.source_id,
            campaign=(form.campaign or "").strip()[:200] or None,
            first_name=first.strip()[:100],
            last_name=last.strip()[:100],
            email=payload.email,
            phone=payload.phone,
            actor_label=f"form:{form.name}"[:150],
            default_region=self.settings.default_phone_region,
            extras={"description": payload.message or ""},
        )
        event_id = uuid.uuid4()
        async with self.session.begin_nested():
            result = await capture_lead(self.repo, command)
            self.session.add(
                LeadIntakeEvent(
                    id=event_id,
                    organization_id=form.organization_id,
                    project_id=form.project_id,
                    source_id=form.source_id,
                    intake_key_id=None,
                    external_id=None,
                    outcome=result.outcome,
                    lead_id=result.lead_id,
                    error=None,
                    payload=IntakeService._storable(
                        {
                            "form_id": str(form.id),
                            "form_name": form.name,
                            "campaign": form.campaign,
                            **decoded,
                        }
                    ),
                )
            )
            await self.repo.record_form_submission(form.id)
            channels: list[str] = []
            if payload.consent_whatsapp:
                channels.append("whatsapp")
            if payload.consent_call:
                channels.append("call")
            if channels:
                await record_form_consents(
                    self.session,
                    org=form.organization_id,
                    project=form.project_id,
                    lead_id=result.lead_id,
                    channels=channels,
                    note=f"Submitted via {form.name}",
                )
            await self.session.flush()

        await self.session.commit()
        if result.outcome == "created":
            await _trigger_lead_created(
                self.session, self.settings, form.organization_id, form.project_id
            )
        msg = (
            "Thank you! Your enquiry has been received and our team will reach out shortly."
            if result.outcome == "created"
            else "Thank you! We already have your contact details and have updated your enquiry."
        )
        return (201 if result.outcome == "created" else 200), PublicFormSubmitResult(
            outcome=result.outcome,
            reference=str(event_id),
            message=msg,
        )


async def purge_intake_payloads(session: AsyncSession, *, days: int, batch: int = 1000) -> int:
    """Set payloads older than the retention period to NULL (the event row stays), in bounded
    batches. For a scheduled job, run with a role that can see every organization."""
    repo = LeadRepository(session)
    total = 0
    while True:
        done = await repo.purge_intake_payloads(days=days, batch=batch)
        await session.commit()
        total += done
        if done < batch:
            return total
