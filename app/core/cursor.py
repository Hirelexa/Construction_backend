"""Opaque keyset cursors for the planning lists (``cursor`` and ``limit`` 1..100).

A cursor is the sort values of the last row shown, so the next page starts after it even when rows
are added in between. It is signed with nothing: it only carries values the caller could already
see, and a tampered cursor is rejected as invalid input rather than trusted.
"""

import base64
import binascii
import json
import uuid
from typing import Any

from app.core.errors import UnprocessableError


def encode_cursor(*values: Any) -> str:
    raw = json.dumps([str(v) for v in values], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str | None, parts: int) -> list[str] | None:
    """The sort values in a cursor, or None for the first page."""
    if cursor is None:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc
    if (
        not isinstance(data, list)
        or len(data) != parts
        or not all(isinstance(v, str) for v in data)
    ):
        raise UnprocessableError("The cursor is not valid.")
    return [str(v) for v in data]


def decode_uuid_cursor(cursor: str | None) -> uuid.UUID | None:
    """For lists ordered by id alone."""
    parts = decode_cursor(cursor, 1)
    if parts is None:
        return None
    try:
        return uuid.UUID(parts[0])
    except ValueError as exc:
        raise UnprocessableError("The cursor is not valid.") from exc
