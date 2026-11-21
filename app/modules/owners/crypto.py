"""PAN protection: authenticated encryption, a keyed hash for duplicates, and the last four.

The PAN is encrypted with AES-256-GCM under a key whose id is stored next to the ciphertext, so keys
can be rotated (the first configured key encrypts, every configured key can decrypt). A separate
HMAC-SHA256 under its own secret lets the database enforce "the same PAN is one customer" without
holding the PAN in a readable form. Nothing here logs or returns the PAN; callers must not either.
"""

import hashlib
import hmac
import os
import re
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_NONCE_BYTES = 12
_AAD = b"owners.pan.v1"


class PanError(Exception):
    """The PAN is malformed or cannot be decrypted. The message never contains the PAN."""


@dataclass(frozen=True)
class SealedPan:
    encrypted: bytes
    key_id: int
    digest: str  # 64 hex characters
    last4: str


def normalize_pan(value: str) -> str:
    pan = value.strip().upper()
    if not PAN_PATTERN.match(pan):
        raise PanError("PAN must be 5 letters, 4 digits and 1 letter, for example ABCDE1234F.")
    return pan


def pan_digest(pan: str, hash_key: bytes) -> str:
    return hmac.new(hash_key, pan.encode("ascii"), hashlib.sha256).hexdigest()


class PanVault:
    def __init__(self, keys: list[tuple[int, bytes]], hash_key: bytes) -> None:
        if not keys:
            raise ValueError("at least one PAN key is required")
        self._keys = dict(keys)
        self._current_id, current = keys[0]
        self._current = AESGCM(current)
        self._hash_key = hash_key

    def seal(self, value: str) -> SealedPan:
        pan = normalize_pan(value)
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = self._current.encrypt(nonce, pan.encode("ascii"), _AAD)
        return SealedPan(
            encrypted=nonce + ciphertext,
            key_id=self._current_id,
            digest=pan_digest(pan, self._hash_key),
            last4=pan[-4:],
        )

    def open(self, encrypted: bytes, key_id: int) -> str:
        key = self._keys.get(key_id)
        if key is None or len(encrypted) <= _NONCE_BYTES:
            raise PanError("The PAN cannot be decrypted.")
        try:
            plain = AESGCM(key).decrypt(encrypted[:_NONCE_BYTES], encrypted[_NONCE_BYTES:], _AAD)
        except InvalidTag as exc:
            raise PanError("The PAN cannot be decrypted.") from exc
        return plain.decode("ascii")
