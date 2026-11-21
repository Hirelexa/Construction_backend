"""Short-lived signed download links for documents (docs/OWNERS_REQUIREMENTS.md section 6).

A token names the organization, the document and an expiry, and carries an HMAC-SHA256 over them,
so it cannot be forged or edited. Nothing is stored: a link simply stops working when it expires.
The key is derived from the JWT secret, so rotating that secret also ends every open link.
"""

import base64
import binascii
import hashlib
import hmac
import struct
import uuid
from datetime import UTC, datetime, timedelta

from app.core.errors import NotFoundError

_LAYOUT = "!16s16sQ"  # document id, organization id, expiry (unix seconds)
_PAYLOAD = struct.calcsize(_LAYOUT)
_MAC = 32


class DocumentLinks:
    def __init__(self, secret: bytes, ttl_seconds: int) -> None:
        self._key = hashlib.sha256(b"owners-document-link\0" + secret).digest()
        self.ttl = ttl_seconds

    def _mac(self, payload: bytes) -> bytes:
        return hmac.new(self._key, payload, hashlib.sha256).digest()

    def issue(
        self, organization_id: uuid.UUID, document_id: uuid.UUID, *, now: datetime | None = None
    ) -> tuple[str, datetime]:
        expires = (now or datetime.now(UTC)) + timedelta(seconds=self.ttl)
        payload = struct.pack(
            _LAYOUT, document_id.bytes, organization_id.bytes, int(expires.timestamp())
        )
        token = base64.urlsafe_b64encode(payload + self._mac(payload)).decode().rstrip("=")
        return token, expires.replace(microsecond=0)

    def verify(self, token: str, *, now: datetime | None = None) -> tuple[uuid.UUID, uuid.UUID]:
        """(organization id, document id). Any bad, edited or expired link is a plain 404."""
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except (binascii.Error, ValueError) as exc:
            raise NotFoundError("This link is not valid.") from exc
        if len(raw) != _PAYLOAD + _MAC:
            raise NotFoundError("This link is not valid.")
        payload, mac = raw[:_PAYLOAD], raw[_PAYLOAD:]
        if not hmac.compare_digest(mac, self._mac(payload)):
            raise NotFoundError("This link is not valid.")
        document, organization, expiry = struct.unpack(_LAYOUT, payload)
        if (now or datetime.now(UTC)).timestamp() > expiry:
            raise NotFoundError("This link has expired.")
        return uuid.UUID(bytes=organization), uuid.UUID(bytes=document)
