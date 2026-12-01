"""The outreach module's public interface for other modules (automations).

An automation queues one message (or one AI call) for each lead it acts on, with the same consent
rules as a campaign send: a lead who may not be messaged on the channel gets a ``skipped`` row with
the reason instead (``docs/OUTREACH.md`` section 1). The ``send-messages`` dispatcher delivers what
is queued, checks consent again just before, and paces calls as it does for campaigns. Nothing here
commits.
"""

import uuid
from collections import Counter
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.outreach.dispatcher import LABELS
from app.modules.outreach.rendering import uses_visit
from app.modules.outreach.repository import OutreachRepository
from app.modules.outreach.sending import VISIT_ONLY, delivery_for
from app.modules.outreach.templates import approval_problem

# Why a lead was not messaged, in a sentence (the codes are ``rendering.skip_reason``'s).
SKIP_TEXT = {
    "lead_unavailable": "The lead is archived, merged or anonymised.",
    "opted_out": "Opted out of {channel}.",
    "no_consent": "No {channel} consent recorded.",
    "no_phone": "No phone number.",
    "no_email": "No email address.",
    "cancelled": "Stopped before it went out.",
    "customer": "Already a customer (booked).",
    "recently_contacted": "Contacted recently by another campaign or automation.",
}


def channel_label(channel: str) -> str:
    """WhatsApp, SMS, Email or AI calling."""
    return LABELS.get(channel, channel)


def skip_text(reason: str, channel: str) -> str:
    return SKIP_TEXT.get(reason, reason).format(channel=channel_label(channel))


def channel_ready(settings: Settings, channel: str) -> bool:
    """Whether messages on ``channel`` (``call`` included) can go out from this server."""
    return delivery_for(settings, channel) is not None


async def template_problem(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    template_id: uuid.UUID,
    channel: str,
    *,
    about_visit: bool | None = None,
) -> str | None:
    """Why this template cannot be used to send on ``channel``; None when it can. It has to be
    approved; with ``about_visit`` False (a message that is not about one site visit) it may not
    use the visit placeholders."""
    template = await OutreachRepository(session).template(org, project, template_id)
    if template is None:
        return "Choose a template of this project."
    if template.channel != channel:
        return (
            f"This is a {channel_label(template.channel)} template: choose a "
            f"{channel_label(channel)} one."
        )
    if template.archived:
        return "This template is archived. Restore it or choose another."
    problem = approval_problem(template)
    if problem is not None:
        return problem
    if about_visit is False and uses_visit(template.subject, template.body):
        return VISIT_ONLY
    return None


async def queue_lead_messages(
    session: AsyncSession,
    settings: Settings,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    automation_id: uuid.UUID,
    channel: str,
    template_id: uuid.UUID | None,
    lead_ids: Sequence[uuid.UUID],
    site_visits: Mapping[uuid.UUID, uuid.UUID] | None = None,
) -> dict[uuid.UUID, str | None]:
    """Queue one message on ``channel`` (``call``: an AI call, no template) for each lead, marked
    with the automation and, from ``site_visits``, the visit it is about (the visit placeholders
    are filled from it when the message goes out). Returns, per lead, None when it was queued or
    the skip reason code. ``ValueError`` (with a sentence) when the channel is not set up on this
    server or the template cannot be used: nothing is written then."""
    if not lead_ids:
        return {}
    if not channel_ready(settings, channel):
        raise ValueError(f"{channel_label(channel)} is not set up on this server.")
    if channel == "call":
        template_id = None
    else:
        if template_id is None:
            raise ValueError("A message needs a template.")
        problem = await template_problem(
            session, org, project, template_id, channel, about_visit=bool(site_visits) or None
        )
        if problem is not None:
            raise ValueError(problem)
    written = await OutreachRepository(session).queue_for_leads(
        org, project, automation_id, channel, template_id, lead_ids, site_visits
    )
    return {i: written.get(i, "lead_unavailable") for i in lead_ids}


async def message_skip_reasons(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    channel: str,
    lead_ids: Sequence[uuid.UUID],
) -> Counter[str]:
    """How many of the leads would be skipped on ``channel`` now, by reason code (a preview: nothing
    is written)."""
    if not lead_ids:
        return Counter()
    reasons = await OutreachRepository(session).reasons_for_leads(org, project, channel, lead_ids)
    return Counter(
        reason
        for reason in (reasons.get(i, "lead_unavailable") for i in lead_ids)
        if reason is not None
    )


async def cancel_queued_messages(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID] | None = None,
    automation_id: uuid.UUID | None = None,
) -> Counter[uuid.UUID]:
    """Stop the queued (not yet sent) messages of these leads, or of this automation: they become
    ``skipped`` with the reason ``cancelled``. Returns how many were stopped per lead."""
    if lead_ids is not None and not lead_ids:
        return Counter()
    stopped = await OutreachRepository(session).cancel_queued(
        org, project, lead_ids=lead_ids, automation_id=automation_id
    )
    return Counter(stopped)


async def record_form_consents(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_id: uuid.UUID,
    channels: Sequence[str],
    note: str = "",
) -> None:
    """Record opt-in consent collected from a public capture form (keeps existing opt-outs)."""
    repo = OutreachRepository(session)
    for channel in channels:
        if channel not in ("whatsapp", "sms", "email", "call"):
            continue
        await repo.save_consents(
            org=org,
            project=project,
            lead_ids=[lead_id],
            channel=channel,
            status="opted_in",
            source="form",
            note=note[:300],
            changed_by=None,
            keep_opt_outs=True,
        )


__all__ = [
    "cancel_queued_messages",
    "channel_label",
    "channel_ready",
    "message_skip_reasons",
    "queue_lead_messages",
    "record_form_consents",
    "skip_text",
    "template_problem",
]
