"""Access tokens (JWT) and opaque single-use tokens.

Access token rules (docs/AUTH_REQUIREMENTS.md section 4):
- HS256, the algorithm is pinned on decode and never read from the token header.
- Claims ``iss``, ``aud``, ``exp``, ``iat``, ``sub`` (user id), ``org`` (organization id) and
  ``sid`` (session id) are all required. Roles and permissions are NOT in the token: they are read
  from the database on each request, so a role change or suspension applies immediately.
- ``kid`` selects the signing key, so the key can be rotated without logging everyone out.

Opaque tokens (refresh, invitation, password reset) are 32 random bytes. Only their SHA-256 is
stored, so a database leak does not leak usable tokens.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from app.core.config import Settings
from app.core.errors import UnauthorizedError

ALGORITHM = "HS256"
_REQUIRED_CLAIMS = ["iss", "aud", "exp", "iat", "sub", "org", "sid"]


class InvalidTokenError(UnauthorizedError):
    """One message for every way a token can be bad, so the reason is not revealed."""

    code = "invalid_token"
    message = "The access token is missing, invalid or expired."


@dataclass(frozen=True)
class AccessClaims:
    user_id: uuid.UUID
    organization_id: uuid.UUID
    session_id: uuid.UUID
    issued_at: datetime
    expires_at: datetime
    key_id: str


class TokenService:
    """Signs and verifies access tokens. Build one per process (``from_settings``)."""

    def __init__(
        self,
        *,
        secret: str,
        key_id: str,
        previous_keys: dict[str, str],
        issuer: str,
        audience: str,
        ttl: timedelta,
    ) -> None:
        self._key_id = key_id
        # Current key first; retired keys only verify.
        self._keys = {**previous_keys, key_id: secret}
        self._issuer = issuer
        self._audience = audience
        self._ttl = ttl

    @classmethod
    def from_settings(cls, settings: Settings) -> "TokenService":
        previous: dict[str, str] = {}
        for entry in settings.jwt_previous_keys:
            kid, _, secret = entry.get_secret_value().partition(":")
            previous[kid] = secret
        return cls(
            secret=settings.jwt_secret.get_secret_value(),
            key_id=settings.jwt_kid,
            previous_keys=previous,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            ttl=timedelta(minutes=settings.access_token_ttl_minutes),
        )

    def create_access_token(
        self,
        *,
        user_id: uuid.UUID,
        organization_id: uuid.UUID,
        session_id: uuid.UUID,
        now: datetime | None = None,
    ) -> str:
        issued = now or datetime.now(UTC)
        claims = {
            "iss": self._issuer,
            "aud": self._audience,
            "iat": issued,
            "exp": issued + self._ttl,
            "sub": str(user_id),
            "org": str(organization_id),
            "sid": str(session_id),
        }
        return jwt.encode(
            claims, self._keys[self._key_id], algorithm=ALGORITHM, headers={"kid": self._key_id}
        )

    def decode_access_token(self, token: str) -> AccessClaims:
        """Verify signature, issuer, audience and expiry. Raises ``InvalidTokenError`` otherwise."""
        try:
            header = jwt.get_unverified_header(token)
            key = self._keys.get(str(header.get("kid")))
            if key is None:
                raise InvalidTokenError
            payload = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],  # pinned: the header's "alg" is never trusted
                audience=self._audience,
                issuer=self._issuer,
                options={"require": _REQUIRED_CLAIMS},
            )
            return AccessClaims(
                user_id=uuid.UUID(payload["sub"]),
                organization_id=uuid.UUID(payload["org"]),
                session_id=uuid.UUID(payload["sid"]),
                issued_at=datetime.fromtimestamp(payload["iat"], UTC),
                expires_at=datetime.fromtimestamp(payload["exp"], UTC),
                key_id=header["kid"],
            )
        except (jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
            raise InvalidTokenError from exc


def new_opaque_token() -> tuple[str, str]:
    """A fresh URL-safe token (32 random bytes) and its SHA-256. Store the hash, send the token."""
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
