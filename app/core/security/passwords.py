"""Password policy and argon2id hashing.

Policy (docs/AUTH_REQUIREMENTS.md section 4): 12 to 128 characters, Unicode NFKC normalised, no
composition rules, nothing on the common-password list, and nothing built from the user's own
email or name. A password is normalised the same way when it is hashed and when it is verified.
"""

import asyncio
import re
import unicodedata

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings
from app.core.errors import UnprocessableError
from app.core.security.common_passwords import COMMON_PASSWORDS, SEQUENCES

MIN_LENGTH = 12
MAX_LENGTH = 128  # bounds hashing cost, so a huge password cannot be used to burn CPU

_TRAILING_NOISE = re.compile(r"[\d\W_]+$")


class PasswordPolicyError(UnprocessableError):
    code = "weak_password"
    message = "The password does not meet the password policy."


def normalize(password: str) -> str:
    return unicodedata.normalize("NFKC", password)


def _is_sequence(candidate: str) -> bool:
    return len(candidate) >= 4 and any(candidate in run for run in SEQUENCES)


def _personal_words(email: str | None, name: str | None) -> list[str]:
    words: list[str] = []
    if email:
        local = email.split("@", 1)[0].lower()
        # "praveena.k" contributes "praveena.k" and "praveena"; very short pieces are ignored.
        words.extend(part for part in {local, *re.split(r"[^a-z0-9]+", local)} if len(part) >= 4)
    if name:
        words.extend(part for part in re.split(r"\s+", name.lower()) if len(part) >= 4)
    return words


def check_password_policy(
    password: str, *, email: str | None = None, name: str | None = None
) -> None:
    """Raise ``PasswordPolicyError`` listing every rule the password breaks. Never echoes it."""
    problems: list[str] = []
    normalized = normalize(password)
    lowered = normalized.lower()

    if len(normalized) < MIN_LENGTH:
        problems.append(f"Use at least {MIN_LENGTH} characters.")
    if len(password) > MAX_LENGTH:
        problems.append(f"Use at most {MAX_LENGTH} characters.")
    if len(password) <= MAX_LENGTH:
        stripped = _TRAILING_NOISE.sub("", lowered)
        if lowered in COMMON_PASSWORDS or stripped in COMMON_PASSWORDS:
            problems.append("This password is too common.")
        elif _is_sequence(lowered) or len(set(lowered)) < 4:
            problems.append("This password is too easy to guess.")
        elif any(word in lowered for word in _personal_words(email, name)):
            problems.append("The password must not contain your name or email address.")

    if problems:
        raise PasswordPolicyError(details=[{"field": "password", "message": p} for p in problems])


class PasswordService:
    """Hashes and verifies passwords with argon2id. Build one per process (``from_settings``)."""

    def __init__(self, *, time_cost: int, memory_kib: int, parallelism: int) -> None:
        self._hasher = PasswordHasher(
            time_cost=time_cost, memory_cost=memory_kib, parallelism=parallelism, type=Type.ID
        )
        # Verified against when the account does not exist, so response time does not reveal it.
        self._dummy_hash = self._hasher.hash("dummy password used only to equalise timing")

    @classmethod
    def from_settings(cls, settings: Settings) -> "PasswordService":
        return cls(
            time_cost=settings.argon2_time_cost,
            memory_kib=settings.argon2_memory_kib,
            parallelism=settings.argon2_parallelism,
        )

    def hash(self, password: str) -> str:
        if len(password) > MAX_LENGTH:
            raise ValueError("password is longer than the maximum length")
        return self._hasher.hash(normalize(password))

    def verify(self, password: str, password_hash: str) -> bool:
        """True only for a match. Malformed hashes and over-long input are simply a mismatch."""
        if len(password) > MAX_LENGTH:
            return False
        try:
            return self._hasher.verify(password_hash, normalize(password))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, password_hash: str) -> bool:
        """True when the stored hash uses weaker parameters than the current settings."""
        return self._hasher.check_needs_rehash(password_hash)

    def verify_missing_account(self, password: str) -> None:
        """Spend the same time as a real verification, for logins to unknown accounts."""
        self.verify(password, self._dummy_hash)

    # Hashing takes tens of milliseconds of CPU; run it off the event loop.
    async def hash_async(self, password: str) -> str:
        return await asyncio.to_thread(self.hash, password)

    async def verify_async(self, password: str, password_hash: str) -> bool:
        return await asyncio.to_thread(self.verify, password, password_hash)

    async def verify_missing_account_async(self, password: str) -> None:
        await asyncio.to_thread(self.verify_missing_account, password)
