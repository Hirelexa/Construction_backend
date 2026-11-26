"""Pure helpers: template placeholders, who may be messaged, and the signed unsubscribe link.

Nothing here touches the database.
"""

import base64
import binascii
import hashlib
import hmac
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PLACEHOLDERS = (
    "first_name",
    "last_name",
    "project_name",
    "owner_name",
    "project_city",
    "project_address",
    "visit_date",
    "visit_time",
    "visit_host",
)
# Only in a message about one site visit: an automation on "site visit scheduled" or "site visit
# coming up". The visit is read when the message goes out, so a moved visit shows its new time.
VISIT_PLACEHOLDERS = ("visit_date", "visit_time", "visit_host")
_BRACES = re.compile(r"\{([^{}\n]{0,60})\}")
# What a placeholder becomes when the lead has no value for it.
FALLBACKS = {
    "first_name": "there",
    "last_name": "",
    "owner_name": "our team",
    "visit_host": "our team",
}
# A rendered message is never longer than this (the template is at most 4,000 characters; names
# are at most 120). The table allows 5,000.
MAX_RENDERED = 5000


def unknown_placeholders(*texts: str | None) -> list[str]:
    """The ``{...}`` groups in the texts that are not a known placeholder, each once, in order."""
    found: dict[str, None] = {}
    for text in texts:
        for match in _BRACES.finditer(text or ""):
            if match.group(1) not in PLACEHOLDERS:
                found[match.group(0)] = None
    return list(found)


def uses_visit(*texts: str | None) -> bool:
    """Whether the texts use a site visit placeholder."""
    return any(
        match.group(1) in VISIT_PLACEHOLDERS
        for text in texts
        for match in _BRACES.finditer(text or "")
    )


def unknown_message(unknown: Iterable[str]) -> str:
    names = ", ".join(unknown)
    allowed = ", ".join(f"{{{p}}}" for p in PLACEHOLDERS)
    return f"Unknown placeholder {names}. Use only {allowed}."


@dataclass(frozen=True)
class Visit:
    """The site visit a message is about, as the lead should read it (project's local time)."""

    date: str  # "Sat 5 Dec 2026"
    time: str  # "10:30 AM"
    host: str | None


def visit_text(moment: datetime, timezone: str, host: str | None) -> Visit:
    """A visit's moment in the project's timezone, written for a person."""
    try:
        local = moment.astimezone(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        local = moment
    hour = local.hour % 12 or 12
    return Visit(
        date=f"{local:%a} {local.day} {local:%b %Y}",
        time=f"{hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'}",
        host=host,
    )


@dataclass(frozen=True)
class Values:
    first_name: str
    last_name: str
    project_name: str
    owner_name: str
    project_city: str = ""
    project_address: str = ""
    visit_date: str = ""
    visit_time: str = ""
    visit_host: str = ""

    @classmethod
    def of(
        cls,
        *,
        first_name: str,
        last_name: str,
        project_name: str,
        owner_name: str | None,
        project_city: str | None = None,
        project_address: str | None = None,
        visit: Visit | None = None,
    ) -> "Values":
        return cls(
            first_name=first_name.strip() or FALLBACKS["first_name"],
            last_name=last_name.strip() or FALLBACKS["last_name"],
            project_name=project_name,
            owner_name=(owner_name or "").strip() or FALLBACKS["owner_name"],
            project_city=(project_city or "").strip(),
            project_address=(project_address or "").strip(),
            visit_date=visit.date if visit else "",
            visit_time=visit.time if visit else "",
            visit_host=((visit.host or "").strip() if visit else "") or FALLBACKS["visit_host"],
        )


def render(text: str, values: Values) -> str:
    """Replace the known placeholders. Anything else in braces is left as written (templates with
    unknown placeholders are refused when saved, so this only matters for old text)."""

    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        return str(getattr(values, name)) if name in PLACEHOLDERS else match.group(0)

    return _BRACES.sub(swap, text)[:MAX_RENDERED]


def render_subject(text: str, values: Values) -> str:
    """A subject is one line (an email header): line breaks become spaces."""
    return " ".join(render(text, values).split())[:200]


# --- who may be messaged -------------------------------------------------------------------------

# WhatsApp and calls need a recorded "yes"; SMS and email need only the absence of a "no".
NEEDS_OPT_IN = frozenset({"whatsapp", "call"})


def skip_reason(
    channel: str,
    *,
    usable: bool,
    consent: str | None,
    phone: str | None,
    email: str | None,
) -> str | None:
    """Why this lead cannot get a message on this channel now, or None when it can."""
    if not usable:
        return "lead_unavailable"
    if consent == "opted_out":
        return "opted_out"
    if channel in NEEDS_OPT_IN and consent != "opted_in":
        return "no_consent"
    if channel == "email":
        return None if email else "no_email"
    return None if phone else "no_phone"


# --- the unsubscribe link ------------------------------------------------------------------------

_TOKEN_VERSION = b"\x01"
_TAG_BYTES = 16  # 128-bit tag: forging one is out of reach, and the link stays short
_PAYLOAD_BYTES = 1 + 16 * 3
LINK_PATTERN = r"^[A-Za-z0-9_-]{40,120}$"  # the token in the link: base64url


def _key(secret: str) -> bytes:
    # A key of its own, derived from the app secret, so an unsubscribe tag is never a valid
    # signature for anything else.
    return hashlib.sha256(b"outreach-unsubscribe:" + secret.encode()).digest()


@dataclass(frozen=True)
class UnsubscribeTarget:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    lead_id: uuid.UUID


def unsubscribe_token(secret: str, target: UnsubscribeTarget) -> str:
    """A link token naming the lead, project and organization (ids only, no personal data). It does
    not expire: an unsubscribe link must keep working."""
    payload = (
        _TOKEN_VERSION
        + target.organization_id.bytes
        + target.project_id.bytes
        + target.lead_id.bytes
    )
    tag = hmac.new(_key(secret), payload, hashlib.sha256).digest()[:_TAG_BYTES]
    return base64.urlsafe_b64encode(payload + tag).decode().rstrip("=")


def read_unsubscribe_token(secrets: Iterable[str], token: str) -> UnsubscribeTarget | None:
    """The target when the token was signed with one of ``secrets`` (current first), else None."""
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(raw) != _PAYLOAD_BYTES + _TAG_BYTES or raw[:1] != _TOKEN_VERSION:
        return None
    payload, tag = raw[:_PAYLOAD_BYTES], raw[_PAYLOAD_BYTES:]
    for secret in secrets:
        expected = hmac.new(_key(secret), payload, hashlib.sha256).digest()[:_TAG_BYTES]
        if hmac.compare_digest(expected, tag):
            return UnsubscribeTarget(
                organization_id=uuid.UUID(bytes=payload[1:17]),
                project_id=uuid.UUID(bytes=payload[17:33]),
                lead_id=uuid.UUID(bytes=payload[33:49]),
            )
    return None


def email_footer(project_name: str, link: str) -> str:
    return (
        "\n\n--\n"
        f"You are getting this email because you enquired about {project_name}.\n"
        f"To stop these emails, open: {link}"
    )


# --- tracked links to the content library (0033) ------------------------------------------------

_LINK_VERSION = b"\x02"


def _link_key(secret: str) -> bytes:
    return hashlib.sha256(b"outreach-link:" + secret.encode()).digest()


@dataclass(frozen=True)
class LinkTarget:
    organization_id: uuid.UUID
    message_id: uuid.UUID
    asset_id: uuid.UUID


def link_token(secret: str, target: LinkTarget) -> str:
    """A link token naming the message and the asset (ids only). It does not expire: a brochure
    link in an old message keeps working while the asset is not archived."""
    payload = (
        _LINK_VERSION
        + target.organization_id.bytes
        + target.message_id.bytes
        + target.asset_id.bytes
    )
    tag = hmac.new(_link_key(secret), payload, hashlib.sha256).digest()[:_TAG_BYTES]
    return base64.urlsafe_b64encode(payload + tag).decode().rstrip("=")


def read_link_token(secrets: Iterable[str], token: str) -> LinkTarget | None:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(raw) != _PAYLOAD_BYTES + _TAG_BYTES or raw[:1] != _LINK_VERSION:
        return None
    payload, tag = raw[:_PAYLOAD_BYTES], raw[_PAYLOAD_BYTES:]
    for secret in secrets:
        expected = hmac.new(_link_key(secret), payload, hashlib.sha256).digest()[:_TAG_BYTES]
        if hmac.compare_digest(expected, tag):
            return LinkTarget(
                organization_id=uuid.UUID(bytes=payload[1:17]),
                message_id=uuid.UUID(bytes=payload[17:33]),
                asset_id=uuid.UUID(bytes=payload[33:49]),
            )
    return None


def with_links(body: str, links: list[tuple[str, str]]) -> str:
    """The message text followed by one line per content link ("Brochure: https://...")."""
    if not links:
        return body
    lines = "\n".join(f"{name}: {url}" for name, url in links)
    return (body.rstrip() + "\n\n" + lines)[:MAX_RENDERED]
