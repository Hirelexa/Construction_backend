import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Channel = Literal["whatsapp", "sms", "email", "call"]
TemplateChannel = Literal["whatsapp", "sms", "email"]
ConsentStatus = Literal["opted_in", "opted_out"]
ConsentSource = Literal["manual", "form", "import", "reply", "unsubscribe_link"]
# What a person may record by hand: the unsubscribe link is the person themselves.
ManualSource = Literal["manual", "form", "import", "reply"]
MessageStatus = Literal["queued", "sent", "delivered", "failed", "skipped"]
# ``cancelled``: an automation stopped it before it went out (docs/AUTOMATIONS.md).
SkipReason = Literal[
    "opted_out", "no_consent", "no_phone", "no_email", "lead_unavailable", "cancelled"
]
CHANNEL_ORDER: tuple[Channel, ...] = ("whatsapp", "sms", "email", "call")


def _blank_is_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Subject = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None,
    BeforeValidator(_blank_is_none),
]
Body = Annotated[str, StringConstraints(min_length=1, max_length=4000)]
ProviderTemplateId = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None,
    BeforeValidator(_blank_is_none),
]


# --- consents ------------------------------------------------------------------------------------


class ConsentUpdate(BaseModel):
    """One channel at a time. ``status`` null clears it (back to "not asked")."""

    model_config = ConfigDict(extra="forbid")

    channel: Channel
    status: ConsentStatus | None
    source: ManualSource = "manual"
    note: Note = ""


class ConsentOut(BaseModel):
    channel: Channel
    status: ConsentStatus | None
    source: ConsentSource | None
    note: str
    changed_at: datetime | None
    changed_by_name: str | None


class ConsentsOut(BaseModel):
    lead_id: uuid.UUID
    channels: list[ConsentOut]


# --- templates -----------------------------------------------------------------------------------


class TemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    channel: TemplateChannel
    subject: Subject = None
    body: Body
    provider_template_id: ProviderTemplateId = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.channel == "email" and self.subject is None:
            raise ValueError("An email template needs a subject.")
        if self.channel != "email" and self.subject is not None:
            raise ValueError("Only an email template has a subject.")
        if self.channel != "whatsapp" and self.provider_template_id is not None:
            raise ValueError("Only a WhatsApp template has an approved template name.")
        if not self.body.strip():
            raise ValueError("Write the message.")
        return self


class TemplateUpdate(BaseModel):
    """Partial update with the ``version`` it was based on. The channel cannot change."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    name: Name | None = None
    subject: Subject = None
    body: Body | None = None
    provider_template_id: ProviderTemplateId = None
    archived: bool | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.model_fields_set - {"version"}:
            raise ValueError("Provide at least one field to change.")
        for name in ("name", "body", "archived"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be empty.")
        if self.body is not None and not self.body.strip():
            raise ValueError("Write the message.")
        return self


class TemplateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    channel: TemplateChannel
    subject: str | None
    body: str
    provider_template_id: str | None
    archived: bool
    created_by_name: str | None = None
    created_at: datetime
    updated_at: datetime
    version: int


class PreviewRequest(BaseModel):
    """Either a saved template (``template_id``) or text being written (``channel`` and ``body``,
    with ``subject`` for email). With ``lead_id`` the placeholders take that lead's values."""

    model_config = ConfigDict(extra="forbid")

    template_id: uuid.UUID | None = None
    channel: TemplateChannel | None = None
    subject: Annotated[str, StringConstraints(max_length=200)] | None = None
    body: Annotated[str, StringConstraints(max_length=4000)] | None = None
    lead_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.template_id is None and (self.channel is None or self.body is None):
            raise ValueError("Send a template_id, or a channel and a body.")
        if self.template_id is not None and (self.body is not None or self.subject is not None):
            raise ValueError("Send a template_id or the text, not both.")
        return self


class PreviewOut(BaseModel):
    channel: TemplateChannel
    subject: str | None
    body: str
    # Whose values filled the placeholders: a lead's, or the sample ones.
    sample: bool


# --- sending -------------------------------------------------------------------------------------


class SendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Channel
    template_id: uuid.UUID | None = None
    dry_run: bool = False

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.channel == "call" and self.template_id is not None:
            raise ValueError("A call has no template.")
        if self.channel != "call" and self.template_id is None:
            raise ValueError("Choose a template.")
        return self


Delivery = Literal["log", "console", "smtp", "sarvam"]


class SendResult(BaseModel):
    """``will_send``: members who get the message now. ``skipped``: members who cannot, by reason.
    ``already_sent``: members this campaign already reached (or tried to) on this channel. After a
    real send, ``sent_now`` went out during the request and ``still_queued`` waits for the
    dispatcher (``app.cli send-messages``)."""

    dry_run: bool
    channel: Channel
    will_send: int
    skipped: dict[SkipReason, int]
    already_sent: int
    sent_now: int = 0
    still_queued: int = 0
    # Where the messages go: "log" (written to the server log, nothing leaves), "console" (email
    # printed to the server log), "smtp" (the mail server), "sarvam" (AI calls). Null: not set up.
    delivery: Delivery | None


class MessageRow(BaseModel):
    id: uuid.UUID
    lead_id: uuid.UUID
    lead_number: str
    # Only when the viewer may see the lead (the leads visibility rules); otherwise null.
    lead_name: str | None
    channel: Channel
    status: MessageStatus
    skip_reason: SkipReason | None
    error: str | None
    template_name: str | None
    attempts: int
    queued_at: datetime
    sent_at: datetime | None
    delivered_at: datetime | None


class ChannelSummary(BaseModel):
    channel: Channel
    queued: int
    sent: int
    delivered: int
    failed: int
    skipped: int


class SentFromApp(BaseModel):
    """The numbers to show next to the hand-recorded ones: messages that left the app (sent or
    delivered) and those confirmed delivered, across channels."""

    sent: int
    delivered: int


class MessagesPage(BaseModel):
    summary: list[ChannelSummary]
    sent_from_app: SentFromApp
    items: list[MessageRow]
    next_cursor: str | None


# --- unsubscribe (public) ------------------------------------------------------------------------


class UnsubscribeOut(BaseModel):
    """Only the project's name: the page shows whose emails stop, nothing about the person."""

    project_name: str
    unsubscribed: bool
