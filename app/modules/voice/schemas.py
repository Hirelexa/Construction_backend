"""Request and response shapes for AI calls."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.voice.models import CALL_OUTCOMES, CALL_STATUSES, LEAD_DISPOSITIONS


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class StartAiCall(Strict):
    consent_confirmed: bool

    @model_validator(mode="after")
    def _consent(self) -> "StartAiCall":
        if not self.consent_confirmed:
            raise ValueError("Confirm the lead has consented to an AI voice call.")
        return self


class VoiceCallOut(BaseModel):
    id: uuid.UUID
    status: Literal["queued", "ringing", "completed", "failed", "unknown"]
    outcome: Literal["connected", "no_answer", "busy", "failed"] | None
    disposition: (
        Literal[
            "hot_lead",
            "warm_lead",
            "cold_lead",
            "not_interested",
            "callback_requested",
            "wrong_person",
            "dnc",
        ]
        | None
    )
    duration_seconds: int | None
    summary: str | None
    callback_at: datetime | None
    site_visit_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class VoiceCallDetail(VoiceCallOut):
    transcript: str | None
    qualification: dict[str, Any]


class VoiceCallPage(BaseModel):
    items: list[VoiceCallOut]


class TranscriptTurn(BaseModel):
    role: Literal["agent", "assistant", "user"]
    en_text: str | None = None
    content: str | None = None


class SarvamWebhook(Strict):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    attempt_id: Annotated[str, Field(min_length=1, max_length=200)]
    status: Literal["connected", "no_answer", "busy", "failed"]
    duration: Annotated[float, Field(ge=0, le=86400)] | None = None
    interaction_id: Annotated[str, Field(max_length=200)] | None = None
    failure_reason: Annotated[str, Field(max_length=300)] | None = None
    final_agent_variables: dict[str, Any] | None = Field(default_factory=dict)
    interaction_transcript: (
        Annotated[str, StringConstraints(max_length=50_000)] | list[TranscriptTurn] | None
    ) = None
    webhook_config: dict[str, Any] | None = None


class AgentVariables(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    bhk_preference: Annotated[str, Field(max_length=100)] | None = None
    budget: Annotated[str, Field(max_length=200)] | None = None
    call_summary: Annotated[str, Field(max_length=2000)] | None = None
    lead_disposition: (
        Literal[
            "hot_lead",
            "warm_lead",
            "cold_lead",
            "not_interested",
            "callback_requested",
            "wrong_person",
            "dnc",
        ]
        | None
    ) = None
    location_preference: Annotated[str, Field(max_length=200)] | None = None
    purchase_timeline: Annotated[str, Field(max_length=200)] | None = None
    site_visit_status: Literal["requested", "booked", "declined", "not_offered"] | None = None
    site_visit_date: Annotated[str, Field(max_length=10)] | None = None
    site_visit_time: Annotated[str, Field(pattern=r"^\d{2}:\d{2}$")] | None = None
    callback_date: Annotated[str, Field(max_length=10)] | None = None
    callback_time: Annotated[str, Field(pattern=r"^\d{2}:\d{2}$")] | None = None
    human_agent_requested: bool = False
    whatsapp_details_requested: bool = False


__all__ = [
    "CALL_OUTCOMES",
    "CALL_STATUSES",
    "LEAD_DISPOSITIONS",
    "AgentVariables",
    "SarvamWebhook",
    "StartAiCall",
    "VoiceCallDetail",
    "VoiceCallOut",
    "VoiceCallPage",
]
