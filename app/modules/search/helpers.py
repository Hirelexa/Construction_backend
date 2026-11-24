"""Small pure helpers the modules' search functions share: LIKE escaping, the prefix-first ranking
and the masking of contact details. Imports no other business module."""

from typing import Any

from sqlalchemy import case

BULLET = "•"
SEPARATOR = " · "


def escape_like(value: str) -> str:
    """``value`` with backslash, percent and underscore made literal, for a LIKE that escapes
    with a backslash."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def prefix_rank(column: Any, text: str) -> Any:
    """0 when the column starts with ``text`` (any case), else 1. Sort on it ascending."""
    return case((column.ilike(f"{escape_like(text)}%", escape="\\"), 0), else_=1)


def mask_phone(value: str | None) -> str | None:
    """``+919876543210`` becomes ``91•••••••210``: the first two and last
    three digits only. A number too short to hide anything shows nothing but bullets."""
    if not value:
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) < 8:
        return BULLET * max(len(digits), 1)
    return digits[:2] + BULLET * (len(digits) - 5) + digits[-3:]


def mask_email(value: str | None) -> str | None:
    """``priya@example.com`` becomes ``p•••@example.com``."""
    if not value:
        return None
    local, at, domain = value.partition("@")
    if not at or not local:
        return BULLET * 3
    return f"{local[0]}{BULLET * 3}@{domain}"


def words(value: str) -> str:
    """``partly_paid`` as ``Partly paid``."""
    return value.replace("_", " ").capitalize()


def join_detail(*parts: str | None) -> str | None:
    """The non-empty parts as one short line, or None when there is nothing to say."""
    line = SEPARATOR.join(p for p in parts if p)
    return line or None
