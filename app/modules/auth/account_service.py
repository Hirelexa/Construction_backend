"""Password reset and change, and a person's own sessions (docs/AUTH_REQUIREMENTS.md section 4).

- Forgetting a password is guaranteed to happen, so reset is part of the first release.
- ``forgot-password`` answers 202 whatever the email, so it cannot be used to find out who has an
  account. The email is sent after the response, so timing does not give it away either.
- The reset token is single use (one UPDATE), valid 30 minutes, stored only as a hash. A weak new
  password is refused BEFORE the token is used up.
- Resetting or changing a password signs every other session out.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.errors import NotFoundError
from app.core.mailer import Email
from app.core.rate_limit import Rule, consume, rate_key
from app.core.security.passwords import check_password_policy
from app.core.security.tokens import hash_token, new_opaque_token
from app.db.tenancy import bind_account, bind_login_email, bind_tenant
from app.modules.auth.auth_service import AuthContext, AuthService, ClientInfo
from app.modules.auth.errors import InvalidResetTokenError, WrongPasswordError
from app.modules.auth.mail import password_reset_email
from app.modules.auth.models import PasswordResetToken, User
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuditContext

RESET_LIFETIME = timedelta(minutes=30)
FORGOT_IP_RULES = [Rule(limit=10, window_seconds=60), Rule(limit=60, window_seconds=3600)]
FORGOT_ACCOUNT_RULES = [Rule(limit=3, window_seconds=900), Rule(limit=10, window_seconds=86400)]
RESET_IP_RULES = [Rule(limit=10, window_seconds=60), Rule(limit=60, window_seconds=3600)]
CHANGE_RULES = [Rule(limit=5, window_seconds=300), Rule(limit=20, window_seconds=86400)]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class SessionRow:
    id: uuid.UUID
    started_at: datetime
    last_used_at: datetime
    user_agent: str | None
    ip: str | None
    current: bool


class AccountService:
    def __init__(self, auth: AuthService, app_base_url: str) -> None:
        self.auth = auth
        self.session = auth.session
        self.repo = AuthRepository(auth.session)
        self.identity = auth.identity
        self.passwords = auth.passwords
        self.base_url = app_base_url.rstrip("/")

    async def _set_password_for_account(self, user: User, new_password: str, now: datetime) -> None:
        await bind_account(self.session, user.account_id)
        account = await self.repo.get_account(user.account_id)
        if account is None:
            raise NotFoundError("Account not found.")
        password_hash = await self.passwords.hash_async(new_password)
        account.password_hash = password_hash
        account.password_changed_at = now

        user.password_hash = password_hash
        user.password_changed_at = now

        rows = await self.session.scalars(select(User).where(User.account_id == user.account_id))
        for other in rows.all():
            if other.id != user.id:
                other.password_hash = password_hash
                other.password_changed_at = now

    # --- forgot / reset ------------------------------------------------------------------------

    async def forgot_password(self, email: str, client: ClientInfo) -> Email | None:
        """Start a reset. Returns the email to send (or None); the caller answers 202 either way."""
        email = email.strip().lower()
        ip = client.ip or "unknown"
        await consume(self.session, rate_key("forgot:ip", ip), FORGOT_IP_RULES)
        await consume(self.session, rate_key("forgot:account", email, ip), FORGOT_ACCOUNT_RULES)

        await bind_login_email(self.session, email)
        user = await self.repo.find_user_for_login(email)
        if user is None:
            return None
        await bind_tenant(self.session, user.organization_id)
        await bind_account(self.session, user.account_id)
        organization = await self.repo.get_organization(user.organization_id)
        if user.status != "active" or organization is None or organization.status != "active":
            return None

        now = _now()
        await self.repo.invalidate_reset_tokens(user.id, now)  # only the newest link works
        raw, digest = new_opaque_token()
        await self.repo.add_reset_token(
            PasswordResetToken(
                id=uuid.uuid4(),
                user_id=user.id,
                account_id=user.account_id,
                organization_id=user.organization_id,
                token_hash=digest,
                expires_at=now + RESET_LIFETIME,
                created_at=now,
            )
        )
        await self.identity.record_audit(
            AuditContext(
                actor_label=user.name, actor_id=user.id, ip=client.ip, request_id=client.request_id
            ),
            organization_id=user.organization_id,
            category="Security",
            action="Requested password reset",
            target_type="user",
            target_id=user.id,
        )
        await self.session.commit()
        return password_reset_email(
            to=user.email, link=f"{self.base_url}/reset-password#token={raw}"
        )

    async def reset_password(self, raw_token: str, new_password: str, client: ClientInfo) -> None:
        await consume(self.session, rate_key("reset:ip", client.ip or "unknown"), RESET_IP_RULES)
        digest = hash_token(raw_token)
        now = _now()
        token = await self.repo.find_reset_token(digest)
        if token is None or token.used_at is not None or token.expires_at <= now:
            raise InvalidResetTokenError
        await bind_tenant(self.session, token.organization_id)
        user = await self.repo.get_user(token.organization_id, token.user_id)
        if user is None or user.status != "active":
            raise InvalidResetTokenError

        # Refused (422) before the token is used up, so the person can simply try again.
        check_password_policy(new_password, email=user.email, name=user.name)
        if not await self.repo.consume_reset_token(token.id, now):
            raise InvalidResetTokenError  # a second click, or it expired a moment ago
        await self._set_password_for_account(user, new_password, now)
        await self.repo.revoke_user_sessions(user.id, now)
        await self.identity.record_audit(
            AuditContext(
                actor_label=user.name, actor_id=user.id, ip=client.ip, request_id=client.request_id
            ),
            organization_id=user.organization_id,
            category="Security",
            action="Reset password",
            target_type="user",
            target_id=user.id,
            detail="all sessions signed out",
        )
        await self.session.commit()

    # --- change (signed in) --------------------------------------------------------------------

    async def change_password(
        self, context: AuthContext, current: str, new: str, client: ClientInfo
    ) -> None:
        user = context.user
        await consume(self.session, rate_key("pwchange:user", str(user.id)), CHANGE_RULES)
        await bind_account(self.session, user.account_id)
        account = await self.repo.get_account(user.account_id)
        if account is None:
            raise WrongPasswordError
        if not await self.passwords.verify_async(current, account.password_hash):
            raise WrongPasswordError
        check_password_policy(new, email=user.email, name=user.name)
        if new == current:
            raise WrongPasswordError("Choose a password different from the current one.")
        now = _now()
        await self._set_password_for_account(user, new, now)
        await self.repo.revoke_user_sessions(user.id, now, except_family=context.session_id)
        await self.identity.record_audit(
            context.audit(ip=client.ip, request_id=client.request_id),
            organization_id=user.organization_id,
            category="Security",
            action="Changed password",
            target_type="user",
            target_id=user.id,
            detail="other sessions signed out",
        )
        await self.session.commit()

    # --- sessions ------------------------------------------------------------------------------

    async def list_sessions(
        self, context: AuthContext, *, limit: int | None = None, offset: int = 0
    ) -> tuple[list[SessionRow], int]:
        rows, total = await self.repo.list_sessions(
            context.user.id, _now(), limit=limit, offset=offset
        )
        return (
            [
                SessionRow(
                    id=row.family_id,
                    started_at=row.started_at,
                    last_used_at=row.last_used_at,
                    user_agent=row.user_agent,
                    ip=row.ip,
                    current=row.family_id == context.session_id,
                )
                for row in rows
            ],
            total,
        )

    async def revoke_session(
        self, context: AuthContext, session_id: uuid.UUID, client: ClientInfo
    ) -> None:
        revoked = await self.repo.revoke_family(context.user.id, session_id, _now())
        if not revoked:
            raise NotFoundError("Session not found.")
        await self.identity.record_audit(
            context.audit(ip=client.ip, request_id=client.request_id),
            organization_id=context.user.organization_id,
            category="Security",
            action="Signed out a session",
            target_type="user",
            target_id=context.user.id,
        )
        await self.session.commit()
