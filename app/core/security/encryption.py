"""Field encryption for personal and bank data (PAN, bank account numbers).

- AES-256-GCM with a random 96-bit nonce. The stored value is ``nonce || ciphertext+tag``, and the
  key id is stored next to it so keys can be rotated: new values use the current key, old values
  still decrypt with the key they were written with.
- The caller passes ``context`` (e.g. ``"partners.pan:<row id>"``) as associated data, so a value
  copied into another row or another column fails to decrypt instead of revealing someone else's.
- ``fingerprint`` is a keyed HMAC-SHA256 of the normalised value, for uniqueness checks without
  storing the value in the clear. It uses its own key, not an encryption key.

Pure building block: no HTTP, no database. Build one per process (``from_settings``).
"""

import base64
import hashlib
import hmac
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:  # config imports parse_key_entry from here
    from app.core.config import Settings

KEY_BYTES = 32
NONCE_BYTES = 12


class DecryptionError(Exception):
    """The value cannot be decrypted: unknown key id, wrong context or tampered data."""


@dataclass(frozen=True)
class Sealed:
    key_id: int
    data: bytes


def parse_key_entry(entry: str) -> tuple[int, bytes]:
    """``"<key id>:<base64 of 32 bytes>"`` -> (key id, key). Raises ValueError when malformed."""
    raw_id, sep, raw_key = entry.partition(":")
    if not sep or not raw_id.isdigit() or not 1 <= int(raw_id) <= 32767:
        raise ValueError("a key entry must look like '<id 1-32767>:<base64 key>'")
    try:
        key = base64.b64decode(raw_key, validate=True)
    except ValueError as exc:
        raise ValueError("the key must be base64") from exc
    if len(key) != KEY_BYTES:
        raise ValueError(f"the key must decode to {KEY_BYTES} bytes")
    return int(raw_id), key


class FieldCipher:
    def __init__(self, keys: list[tuple[int, bytes]], fingerprint_key: bytes) -> None:
        if not keys:
            raise ValueError("at least one encryption key is required")
        self._keys = {key_id: AESGCM(key) for key_id, key in keys}
        if len(self._keys) != len(keys):
            raise ValueError("encryption key ids must be unique")
        self._current = keys[0][0]
        self._fingerprint_key = fingerprint_key

    @classmethod
    def from_settings(cls, settings: "Settings") -> "FieldCipher":
        keys = [parse_key_entry(k.get_secret_value()) for k in settings.field_encryption_keys]
        return cls(keys, settings.field_fingerprint_key.get_secret_value().encode())

    def encrypt(self, plaintext: str, context: str) -> Sealed:
        nonce = os.urandom(NONCE_BYTES)
        data = self._keys[self._current].encrypt(nonce, plaintext.encode(), context.encode())
        return Sealed(key_id=self._current, data=nonce + data)

    def decrypt(self, sealed: Sealed, context: str) -> str:
        aead = self._keys.get(sealed.key_id)
        if aead is None or len(sealed.data) <= NONCE_BYTES:
            raise DecryptionError
        nonce, data = sealed.data[:NONCE_BYTES], sealed.data[NONCE_BYTES:]
        try:
            return aead.decrypt(nonce, data, context.encode()).decode()
        except InvalidTag as exc:
            raise DecryptionError from exc

    def fingerprint(self, value: str, purpose: str) -> str:
        """64 hex characters. ``purpose`` separates domains (a PAN never matches an account)."""
        message = f"{purpose}\x00{value}".encode()
        return hmac.new(self._fingerprint_key, message, hashlib.sha256).hexdigest()
