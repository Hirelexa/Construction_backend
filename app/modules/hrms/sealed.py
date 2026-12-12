"""Sealed text fields (PAN, bank account number, a worker's ID number).

Same scheme as ``owners/crypto.py``: AES-256-GCM under a key whose id is stored beside the
ciphertext, a keyed hash so the database can say "this is the same value" without holding it, and
the last four characters for display. Each kind of field has its own context (the GCM associated
data and the hash prefix), so a value sealed for one field cannot be opened as another. Nothing here
logs or returns the value.
"""

import hashlib
import hmac
import os
import re
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_BYTES = 12

PATTERNS: dict[str, tuple[re.Pattern[str], str]] = {
    "contractor.pan": (
        re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$"),
        "PAN must be 5 letters, 4 digits and 1 letter, for example ABCDE1234F.",
    ),
    "contractor.bank_account": (
        re.compile(r"^[0-9]{6,20}$"),
        "The bank account number must be 6 to 20 digits.",
    ),
    "worker.id_number": (
        re.compile(r"^[A-Z0-9]{4,24}$"),
        "The ID number must be 4 to 24 letters or digits.",
    ),
    "employee.pan": (
        re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$"),
        "PAN must be 5 letters, 4 digits and 1 letter, for example ABCDE1234F.",
    ),
    "employee.bank_account": (
        re.compile(r"^[0-9]{6,20}$"),
        "The bank account number must be 6 to 20 digits.",
    ),
}


class SealedError(Exception):
    """The value is malformed or cannot be decrypted. The message never contains the value."""


@dataclass(frozen=True)
class Sealed:
    encrypted: bytes
    key_id: int
    digest: str
    last4: str


class FieldVault:
    def __init__(self, keys: list[tuple[int, bytes]], hash_key: bytes) -> None:
        if not keys:
            raise ValueError("at least one key is required")
        self._keys = dict(keys)
        self._current_id, current = keys[0]
        self._current = AESGCM(current)
        self._hash_key = hash_key

    @staticmethod
    def normalise(kind: str, value: str) -> str:
        pattern, message = PATTERNS[kind]
        cleaned = re.sub(r"[\s-]", "", value).upper()
        if not pattern.match(cleaned):
            raise SealedError(message)
        return cleaned

    def digest(self, kind: str, value: str) -> str:
        return hmac.new(self._hash_key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()

    def seal(self, kind: str, value: str) -> Sealed:
        cleaned = self.normalise(kind, value)
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = self._current.encrypt(nonce, cleaned.encode("ascii"), kind.encode())
        return Sealed(
            encrypted=nonce + ciphertext,
            key_id=self._current_id,
            digest=self.digest(kind, cleaned),
            last4=cleaned[-4:],
        )

    def open(self, kind: str, encrypted: bytes, key_id: int) -> str:
        key = self._keys.get(key_id)
        if key is None or len(encrypted) <= _NONCE_BYTES:
            raise SealedError("The value cannot be decrypted.")
        try:
            plain = AESGCM(key).decrypt(
                encrypted[:_NONCE_BYTES], encrypted[_NONCE_BYTES:], kind.encode()
            )
        except InvalidTag as exc:
            raise SealedError("The value cannot be decrypted.") from exc
        return plain.decode("ascii")
