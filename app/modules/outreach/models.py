"""Outreach tables: consent per lead and channel, message templates and the messages sent.

Every table carries ``organization_id`` with row level security, and every parent link is a
composite foreign key that includes the project, so a row can never point at another project's
lead, campaign or template. Contact details and rendered messages (personal data) live only in
``outreach_messages`` and are scrubbed when the lead is anonymised (migration 0030).
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

CHANNELS = ("whatsapp", "sms", "email", "call")
TEMPLATE_CHANNELS = ("whatsapp", "sms", "email")
CONSENT_STATUSES = ("opted_in", "opted_out")
CONSENT_SOURCES = ("manual", "form", "import", "reply", "unsubscribe_link")
MESSAGE_STATUSES = ("queued", "sent", "delivered", "failed", "skipped")
# ``cancelled``: an automation's "stop messages" took it out of the queue before it went (0031).
# ``customer`` (booked) and ``recently_contacted``: a campaign's own skips (0032).
SKIP_REASONS = (
    "opted_out",
    "no_consent",
    "no_phone",
    "no_email",
    "lead_unavailable",
    "cancelled",
    "customer",
    "recently_contacted",
)
APPROVALS = ("pending", "approved", "rejected")
SCHEDULED_STATUSES = ("planned", "done", "failed", "cancelled")
ENTITY_TYPES = ("lead", "customer", "partner")
CALL_DIRECTIONS = ("outbound", "inbound")
MANUAL_CALL_STATUSES = ("initiated", "connected", "no_answer", "busy", "failed", "completed")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class LeadConsent(Base):
    """Whether a lead agreed to be contacted on one channel. No row means nobody asked yet."""

    __tablename__ = "lead_consents"
    __table_args__ = (
        CheckConstraint(f"channel IN ({_sql(CHANNELS)})", name="channel"),
        CheckConstraint(f"status IN ({_sql(CONSENT_STATUSES)})", name="status"),
        CheckConstraint(f"source IN ({_sql(CONSENT_SOURCES)})", name="source"),
        CheckConstraint("char_length(note) <= 300", name="note"),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_consents_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    channel: Mapped[str] = mapped_column(String(10), primary_key=True)
    status: Mapped[str] = mapped_column(String(10))
    source: Mapped[str] = mapped_column(String(20))
    note: Mapped[str] = mapped_column(String(300), server_default="", default="")
    changed_by: Mapped[uuid.UUID | None] = _user()
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MessageTemplate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A reusable WhatsApp, SMS or email text with placeholders. Archived, never deleted, so the
    messages sent with it keep pointing at it."""

    __tablename__ = "message_templates"
    __table_args__ = (
        CheckConstraint("char_length(name) BETWEEN 1 AND 80", name="name"),
        CheckConstraint(f"channel IN ({_sql(TEMPLATE_CHANNELS)})", name="channel"),
        CheckConstraint(
            "(channel = 'email') = (subject IS NOT NULL) "
            "AND (subject IS NULL OR char_length(subject) BETWEEN 1 AND 200)",
            name="subject",
        ),
        CheckConstraint("char_length(body) BETWEEN 1 AND 4000", name="body"),
        CheckConstraint(
            "provider_template_id IS NULL OR channel = 'whatsapp'", name="provider_template"
        ),
        CheckConstraint(f"approval IN ({_sql(APPROVALS)})", name="approval"),
        CheckConstraint("char_length(approval_note) <= 300", name="approval_note"),
        CheckConstraint("cardinality(asset_ids) <= 3", name="asset_ids"),
        UniqueConstraint("project_id", "name", name="uq_message_templates_project_id_name"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_message_templates_id_project"
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_message_templates_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    channel: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    # The name of the template WhatsApp approved, when the provider needs one.
    provider_template_id: Mapped[str | None] = mapped_column(String(200))
    archived: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    created_by: Mapped[uuid.UUID | None] = _user()
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    # Maker-checker (0032): when the project asks for approval, a new or rewritten template is
    # ``pending`` until someone other than its last writer (``changed_by``) approves it.
    approval: Mapped[str] = mapped_column(String(10), server_default="approved", default="approved")
    approval_note: Mapped[str] = mapped_column(String(300), server_default="", default="")
    approved_by: Mapped[uuid.UUID | None] = _user()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changed_by: Mapped[uuid.UUID | None] = _user()
    # Content library items sent with it as tracked links (0033), at most 3.
    asset_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'::uuid[]"), default=list
    )


class OutreachMessage(UUIDPrimaryKeyMixin, Base):
    """One message to one lead on one channel: queued, then sent (or delivered, failed), or skipped
    with the reason. A campaign reaches a lead once per channel (partial unique index)."""

    __tablename__ = "outreach_messages"
    __table_args__ = (
        CheckConstraint(f"channel IN ({_sql(CHANNELS)})", name="channel"),
        CheckConstraint(f"status IN ({_sql(MESSAGE_STATUSES)})", name="status"),
        CheckConstraint(
            f"skip_reason IS NULL OR skip_reason IN ({_sql(SKIP_REASONS)})", name="skip_reason"
        ),
        CheckConstraint("(status = 'skipped') = (skip_reason IS NOT NULL)", name="skipped"),
        # A call has no template. Campaign and outreach sends use one; a CommHub send may be free
        # text (migration 0087).
        CheckConstraint(
            "CASE WHEN channel = 'call' THEN template_id IS NULL "
            "ELSE template_id IS NOT NULL OR provider = 'commhub' END",
            name="template",
        ),
        CheckConstraint("attempts >= 0", name="attempts"),
        CheckConstraint("body IS NULL OR char_length(body) <= 5000", name="body"),
        CheckConstraint(f"entity_type IN ({_sql(ENTITY_TYPES)})", name="entity_type"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_outreach_messages_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["campaign_id", "project_id", "organization_id"],
            ["lead_campaigns.id", "lead_campaigns.project_id", "lead_campaigns.organization_id"],
            ondelete="CASCADE",
            name="fk_outreach_messages_campaign_id_lead_campaigns",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_outreach_messages_lead_id_leads",
        ),
        ForeignKeyConstraint(
            ["template_id", "project_id", "organization_id"],
            [
                "message_templates.id",
                "message_templates.project_id",
                "message_templates.organization_id",
            ],
            name="fk_outreach_messages_template_id_message_templates",
        ),
        Index(
            "uq_outreach_messages_campaign_lead_channel",
            "campaign_id",
            "lead_id",
            "channel",
            unique=True,
            postgresql_where=text("campaign_id IS NOT NULL"),
        ),
        Index(
            "ix_outreach_messages_due",
            "next_attempt_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index("ix_outreach_messages_lead_id", "lead_id"),
        Index(
            "ix_outreach_messages_template_id",
            "template_id",
            postgresql_where=text("template_id IS NOT NULL"),
        ),
        Index(
            "ix_outreach_messages_automation_id",
            "automation_id",
            postgresql_where=text("automation_id IS NOT NULL"),
        ),
        Index(
            "ix_outreach_messages_entity",
            "entity_type",
            "entity_id",
            postgresql_where=text("entity_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # The automation that queued it (migration 0031). Deleting the automation keeps the message.
    automation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("automations.id", ondelete="SET NULL")
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    entity_type: Mapped[str] = mapped_column(String(20), server_default="lead", default="lead")
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    channel: Mapped[str] = mapped_column(String(10))
    template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # Filled in when the message goes out (the lead's address at that moment).
    to_address: Mapped[str | None] = mapped_column(String(320))
    subject: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), server_default="queued", default="queued")
    skip_reason: Mapped[str | None] = mapped_column(String(20))
    provider: Mapped[str | None] = mapped_column(String(20))
    provider_message_id: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(String(300))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    queued_by: Mapped[uuid.UUID | None] = _user()
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # A failed attempt (or a call outside the calling hours) waits until then.
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The site visit an automation's message is about (0032): a soft reference, read through a
    # thin view when the message goes out (site visits are cancelled, never deleted).
    site_visit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class OutreachSettings(Base):
    """A project's sending settings: whether templates need approval, and what one message or
    call costs (for the estimate before a campaign starts). No row: no approval, no costs."""

    __tablename__ = "outreach_settings"
    __table_args__ = (
        CheckConstraint(
            "(cost_whatsapp IS NULL OR cost_whatsapp >= 0) "
            "AND (cost_sms IS NULL OR cost_sms >= 0) "
            "AND (cost_email IS NULL OR cost_email >= 0) "
            "AND (cost_call IS NULL OR cost_call >= 0)",
            name="costs",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_outreach_settings_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    approval_required: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    cost_whatsapp: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    cost_sms: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    cost_email: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    cost_call: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    updated_by: Mapped[uuid.UUID | None] = _user()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ScheduledSend(UUIDPrimaryKeyMixin, Base):
    """A campaign send planned for later ("WhatsApp with template X on 2 Dec at 10:00"). The
    ``run-campaigns`` job queues it once it is due and the campaign is running; the dispatcher
    then delivers it like any other send."""

    __tablename__ = "outreach_scheduled_sends"
    __table_args__ = (
        CheckConstraint(f"channel IN ({_sql(CHANNELS)})", name="channel"),
        CheckConstraint(f"status IN ({_sql(SCHEDULED_STATUSES)})", name="status"),
        CheckConstraint("(channel = 'call') = (template_id IS NULL)", name="template"),
        CheckConstraint("char_length(result) <= 300", name="result"),
        ForeignKeyConstraint(
            ["campaign_id", "project_id", "organization_id"],
            ["lead_campaigns.id", "lead_campaigns.project_id", "lead_campaigns.organization_id"],
            ondelete="CASCADE",
            name="fk_outreach_scheduled_sends_campaign_id_lead_campaigns",
        ),
        ForeignKeyConstraint(
            ["template_id", "project_id", "organization_id"],
            [
                "message_templates.id",
                "message_templates.project_id",
                "message_templates.organization_id",
            ],
            name="fk_outreach_scheduled_sends_template_id_message_templates",
        ),
        Index("ix_outreach_scheduled_sends_campaign_id", "campaign_id"),
        Index(
            "ix_outreach_scheduled_sends_due",
            "send_at",
            postgresql_where=text("status = 'planned'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    channel: Mapped[str] = mapped_column(String(10))
    template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    send_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10), server_default="planned", default="planned")
    result: Mapped[str] = mapped_column(String(300), server_default="", default="")
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


ASSET_KINDS = ("brochure", "floor_plan", "image", "price_list", "video", "other")
SCAN_STATUSES = ("pending", "clean", "infected")
MAX_TEMPLATE_ASSETS = 3


class CampaignAsset(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The project's content library (0033): a brochure, floor plan, image or price list stored
    as a file (PDF, PNG, JPEG through ``core.files``), or a video or page as a link. A template
    carries up to 3; each message then gets its own tracked link to each one."""

    __tablename__ = "campaign_assets"
    __table_args__ = (
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint(f"kind IN ({_sql(ASSET_KINDS)})", name="kind"),
        CheckConstraint(f"scan_status IN ({_sql(SCAN_STATUSES)})", name="scan_status"),
        CheckConstraint("(url IS NULL) <> (storage_key IS NULL)", name="file_or_link"),
        CheckConstraint(
            "url IS NULL OR (char_length(url) <= 500 AND url ~ '^https?://')", name="url"
        ),
        CheckConstraint("size_bytes IS NULL OR size_bytes > 0", name="size"),
        UniqueConstraint("project_id", "name", name="uq_campaign_assets_project_id_name"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_campaign_assets_id_project"
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_campaign_assets_project_id_projects",
        ),
        Index(
            "ix_campaign_assets_pending",
            "created_at",
            postgresql_where=text("scan_status = 'pending'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    kind: Mapped[str] = mapped_column(String(12))
    url: Mapped[str | None] = mapped_column(String(500))
    storage_key: Mapped[str | None] = mapped_column(String(80))
    file_name: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(60))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    # A file waits for the virus scan (``run-campaigns``) before anyone can open it; a link is
    # ``clean`` from the start.
    scan_status: Mapped[str] = mapped_column(String(10), server_default="clean", default="clean")
    archived: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    created_by: Mapped[uuid.UUID | None] = _user()
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class OutreachClick(UUIDPrimaryKeyMixin, Base):
    """A lead opened a tracked link in a message (0033): the first open per message and asset is
    kept, so counts are people, not reloads."""

    __tablename__ = "outreach_clicks"
    __table_args__ = (
        UniqueConstraint("message_id", "asset_id", name="uq_outreach_clicks_message_id_asset_id"),
        ForeignKeyConstraint(
            ["message_id"],
            ["outreach_messages.id"],
            ondelete="CASCADE",
            name="fk_outreach_clicks_message_id_outreach_messages",
        ),
        ForeignKeyConstraint(
            ["asset_id", "project_id", "organization_id"],
            [
                "campaign_assets.id",
                "campaign_assets.project_id",
                "campaign_assets.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_outreach_clicks_asset_id_campaign_assets",
        ),
        Index("ix_outreach_clicks_campaign_id", "campaign_id"),
        Index("ix_outreach_clicks_lead_id", "lead_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    message_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    automation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    clicked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CallLog(UUIDPrimaryKeyMixin, Base):
    """Manual WebRTC/telephony call & outcome logs recorded through the Communication Hub."""

    __tablename__ = "call_logs"
    __table_args__ = (
        CheckConstraint(f"entity_type IN ({_sql(ENTITY_TYPES)})", name="entity_type"),
        CheckConstraint(f"direction IN ({_sql(CALL_DIRECTIONS)})", name="direction"),
        CheckConstraint(f"status IN ({_sql(MANUAL_CALL_STATUSES)})", name="status"),
        CheckConstraint("duration_seconds >= 0", name="duration"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_call_logs_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_call_logs_lead_id_leads",
        ),
        Index(
            "ix_call_logs_project_called",
            "project_id",
            text("called_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_call_logs_entity",
            "entity_type",
            "entity_id",
            text("called_at DESC"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    entity_type: Mapped[str] = mapped_column(String(20), server_default="lead", default="lead")
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    direction: Mapped[str] = mapped_column(
        String(12), server_default="outbound", default="outbound"
    )
    phone_e164: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), server_default="completed", default="completed")
    outcome: Mapped[str | None] = mapped_column(String(40))
    duration_seconds: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    notes: Mapped[str] = mapped_column(String(1000), server_default="", default="")
    provider_ref: Mapped[str | None] = mapped_column(String(200))
    logged_by: Mapped[uuid.UUID | None] = _user()
    called_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
