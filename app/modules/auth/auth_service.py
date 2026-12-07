"""Login, refresh, logout and access-token authentication. Commits are made here, not in routers.

Rules implemented (docs/AUTH_REQUIREMENTS.md section 4):
- One generic ``invalid_credentials`` for every login failure; the real reason is audited.
- A dummy password check for unknown accounts, so response time does not reveal them.
- Throttling per IP and per account+IP (counters committed even when the request fails).
- Refresh tokens rotate on every use; replaying a rotated token outside a short grace window revokes
  the whole session; absolute (30 day) and idle (7 day) lifetimes.
- Roles and permissions are read from the database on every request, never from the token.
"""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import NoReturn

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnauthorizedError
from app.core.rate_limit import Rule, consume, rate_key
from app.core.security.passwords import PasswordService
from app.core.security.tokens import InvalidTokenError, TokenService, hash_token, new_opaque_token
from app.db.tenancy import bind_account, bind_login_email, bind_tenant
from app.modules.auth.catalogue import custom_role_id, custom_role_key, get_role, resolve
from app.modules.auth.models import Account, Organization, RefreshToken, User
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuditContext, IdentityService

REFRESH_ABSOLUTE_LIFETIME = timedelta(days=30)
REFRESH_IDLE_LIFETIME = timedelta(days=7)
# Two tabs refreshing at once present the same token; the loser must not be logged out.
REFRESH_GRACE = timedelta(seconds=10)

LOGIN_IP_RULES = [Rule(limit=30, window_seconds=60), Rule(limit=300, window_seconds=3600)]
LOGIN_ACCOUNT_RULES = [
    Rule(limit=5, window_seconds=60),
    Rule(limit=15, window_seconds=900),
    Rule(limit=40, window_seconds=86400),
]
REFRESH_IP_RULES = [Rule(limit=60, window_seconds=60), Rule(limit=600, window_seconds=3600)]


class InvalidCredentialsError(UnauthorizedError):
    code = "invalid_credentials"
    message = "Incorrect email or password."


class InvalidRefreshTokenError(UnauthorizedError):
    code = "invalid_refresh_token"
    message = "Your session has expired. Sign in again."


@dataclass(frozen=True)
class AuthContext:
    """The authenticated caller of a request, rebuilt from the database each time."""

    user: User
    organization: Organization
    permissions: frozenset[str]
    session_id: uuid.UUID
    account: Account | None = None
    is_org_admin: bool = False
    # Modules enabled for the organization, and the caller's role key in each module.
    enabled_modules: frozenset[str] = frozenset()
    module_roles: dict[str, str] = field(default_factory=dict)
    # The label of the caller's role in each module they can open, pre-defined or custom.
    module_role_labels: dict[str, str] = field(default_factory=dict)

    @property
    def modules(self) -> frozenset[str]:
        """Modules the caller can open: enabled and holding a role there."""
        return frozenset(m for m in self.module_roles if m in self.enabled_modules)

    def audit(self, *, ip: str | None = None, request_id: str | None = None) -> AuditContext:
        return AuditContext(
            actor_label=self.user.name, actor_id=self.user.id, ip=ip, request_id=request_id
        )


@dataclass(frozen=True)
class IssuedSession:
    token_id: uuid.UUID
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime
    persistent: bool
    context: AuthContext


@dataclass(frozen=True)
class ClientInfo:
    ip: str | None
    user_agent: str | None
    request_id: str | None


def _now() -> datetime:
    return datetime.now(UTC)


class AuthService:
    def __init__(
        self,
        session: AsyncSession,
        passwords: PasswordService,
        tokens: TokenService,
        *,
        access_ttl_seconds: int,
    ) -> None:
        self.session = session
        self.repo = AuthRepository(session)
        self.passwords = passwords
        self.tokens = tokens
        self.identity = IdentityService(session, passwords)
        self.access_ttl_seconds = access_ttl_seconds

    # --- login ---------------------------------------------------------------------------------

    async def login(
        self,
        email: str,
        password: str,
        client: ClientInfo,
        *,
        remember: bool = False,
        organization_id: uuid.UUID | None = None,
    ) -> IssuedSession:
        email = email.strip().lower()
        ip = client.ip or "unknown"
        await consume(self.session, rate_key("login:ip", ip), LOGIN_IP_RULES)
        await consume(self.session, rate_key("login:account", email, ip), LOGIN_ACCOUNT_RULES)

        await bind_login_email(self.session, email)
        account = await self.repo.find_account_for_login(email)
        if account is None:
            await self.passwords.verify_missing_account_async(password)
            await self._fail(None, "anonymous", client, "unknown account")

        await bind_account(self.session, account.id)
        if organization_id is not None:
            user = await self.repo.get_user_by_account(organization_id, account.id)
        else:
            user = await self.repo.find_user_for_login(email)
        if user is None:
            await self.passwords.verify_async(password, account.password_hash)
            await self._fail(None, "anonymous", client, "unknown organization user")
        await bind_tenant(self.session, user.organization_id)
        await self.repo.load_role(user)
        organization = await self.repo.get_organization(user.organization_id)
        # Always verify first, so a suspended account costs the same time as a wrong password.
        password_ok = await self.passwords.verify_async(password, account.password_hash)
        if not password_ok:
            await self._fail(user, user.name, client, "wrong password")
        if account.status != "active":
            await self._fail(user, user.name, client, "account suspended")
        if user.status != "active":
            await self._fail(user, user.name, client, "user suspended")
        if organization is None or organization.status != "active":
            await self._fail(user, user.name, client, "organization suspended")
        membership = await self.repo.get_organization_membership(account.id, organization.id)
        if membership is None or membership.status != "active":
            await self._fail(user, user.name, client, "organization membership inactive")

        if self.passwords.needs_rehash(account.password_hash):
            account.password_hash = await self.passwords.hash_async(password)
        user.password_hash = account.password_hash
        user.last_login_at = _now()
        issued = await self._issue(
            user,
            organization,
            family_id=uuid.uuid4(),
            expires_at=None,
            persistent=remember,
            client=client,
        )
        await self.identity.record_audit(
            issued.context.audit(ip=client.ip, request_id=client.request_id),
            organization_id=user.organization_id,
            category="Security",
            action="Signed in",
            target_type="user",
            target_id=user.id,
        )
        await self.session.commit()
        return issued

    async def _fail(
        self, user: User | None, actor: str, client: ClientInfo, reason: str
    ) -> NoReturn:
        """Audit the failure, commit it (the request is about to fail), then raise the 401."""
        await self.identity.record_audit(
            AuditContext(
                actor_label=actor,
                actor_id=user.id if user else None,
                ip=client.ip,
                request_id=client.request_id,
            ),
            organization_id=user.organization_id if user else None,
            category="Security",
            action="Failed sign-in",
            target_type="user" if user else None,
            target_id=user.id if user else None,
            detail=reason,
        )
        await self.session.commit()
        raise InvalidCredentialsError

    async def issue_session(
        self, user: User, organization: Organization, client: ClientInfo, *, remember: bool = False
    ) -> IssuedSession:
        """Start a new login session for a user who has just proved who they are another way
        (accepting an invitation). Does not commit: the caller's transaction does."""
        return await self._issue(
            user,
            organization,
            family_id=uuid.uuid4(),
            expires_at=None,
            persistent=remember,
            client=client,
        )

    # --- refresh and logout --------------------------------------------------------------------

    async def refresh(self, raw_token: str | None, client: ClientInfo) -> IssuedSession:
        await consume(
            self.session, rate_key("refresh:ip", client.ip or "unknown"), REFRESH_IP_RULES
        )
        if not raw_token:
            raise InvalidRefreshTokenError
        now = _now()
        row = await self._lock_token(raw_token)
        if row is None or row.revoked_at is not None:
            raise InvalidRefreshTokenError
        if row.expires_at <= now or row.last_used_at + REFRESH_IDLE_LIFETIME <= now:
            raise InvalidRefreshTokenError

        await bind_tenant(self.session, row.organization_id)
        if row.account_id is not None:
            await bind_account(self.session, row.account_id)
        context = AuditContext(actor_label="session", actor_id=row.user_id, ip=client.ip)
        if row.replaced_by is not None:
            successor = await self.session.get(RefreshToken, row.replaced_by)
            if successor is None or now - successor.created_at > REFRESH_GRACE:
                # A rotated token came back after the grace window: a replay, or a stolen copy.
                await self._revoke_family(row.family_id, now)
                await self.identity.record_audit(
                    context,
                    organization_id=row.organization_id,
                    category="Security",
                    action="Refresh token reuse detected",
                    target_type="user",
                    target_id=row.user_id,
                    detail="session revoked",
                )
                await self.session.commit()
                raise InvalidRefreshTokenError

        user = await self.repo.get_user(row.organization_id, row.user_id)
        organization = await self.repo.get_organization(row.organization_id)
        account = (
            await self.repo.get_account(row.account_id) if row.account_id is not None else None
        )
        membership = (
            await self.repo.get_organization_membership(account.id, organization.id)
            if account is not None and organization is not None
            else None
        )
        if (
            user is None
            or account is None
            or account.status != "active"
            or user.status != "active"
            or organization is None
            or organization.status != "active"
            or membership is None
            or membership.status != "active"
        ):
            await self._revoke_family(row.family_id, now)
            await self.session.commit()
            raise InvalidRefreshTokenError

        row.last_used_at = now
        issued = await self._issue(
            user,
            organization,
            family_id=row.family_id,
            expires_at=row.expires_at,
            persistent=row.persistent,
            client=client,
        )
        if row.replaced_by is None:
            row.replaced_by = issued.token_id
        await self.session.commit()
        return issued

    async def logout(self, raw_token: str | None, client: ClientInfo) -> None:
        """Revoke the whole session. Idempotent: an unknown or expired token is simply ignored."""
        if not raw_token:
            return
        row = await self._lock_token(raw_token)
        if row is None:
            return
        await bind_tenant(self.session, row.organization_id)
        await self._revoke_family(row.family_id, _now())
        user = await self.repo.get_user(row.organization_id, row.user_id)
        await self.identity.record_audit(
            AuditContext(
                actor_label=user.name if user else "session",
                actor_id=row.user_id,
                ip=client.ip,
                request_id=client.request_id,
            ),
            organization_id=row.organization_id,
            category="Security",
            action="Signed out",
            target_type="user",
            target_id=row.user_id,
        )
        await self.session.commit()

    # --- access tokens -------------------------------------------------------------------------

    async def authenticate(self, access_token: str) -> AuthContext:
        """Turn a bearer token into the caller, from current database state.

        Rejects a suspended user or organization and a revoked session immediately, not when the
        15 minute token happens to expire.
        """
        claims = self.tokens.decode_access_token(access_token)
        await bind_tenant(self.session, claims.organization_id)
        user = await self.repo.get_user(claims.organization_id, claims.user_id)
        organization = await self.repo.get_organization(claims.organization_id)
        if user is not None:
            await bind_account(self.session, user.account_id)
        account = await self.repo.get_account(user.account_id) if user is not None else None
        if (
            user is None
            or account is None
            or account.status != "active"
            or user.status != "active"
            or organization is None
            or organization.status != "active"
        ):
            raise InvalidTokenError
        membership = await self.repo.get_organization_membership(account.id, organization.id)
        if membership is None or membership.status != "active":
            raise InvalidTokenError
        live = await self.session.scalar(
            select(RefreshToken.id)
            .where(
                RefreshToken.family_id == claims.session_id,
                RefreshToken.user_id == user.id,
                RefreshToken.revoked_at.is_(None),
                RefreshToken.expires_at > _now(),
            )
            .limit(1)
        )
        if live is None:
            raise InvalidTokenError
        return await self.build_context(user, organization, claims.session_id, account)

    async def build_context(
        self,
        user: User,
        organization: Organization,
        session_id: uuid.UUID,
        account: Account | None,
    ) -> AuthContext:
        """Resolve what the caller may do from the current database state."""
        is_org_admin = user.role is not None and user.role.is_system
        enabled = await self.repo.enabled_modules(organization.id)
        module_roles = (
            await self.repo.module_roles_of(account.id, organization.id)
            if account is not None
            else {}
        )
        # Custom roles are read on every request, so an edit reaches their holders at once.
        held_custom = [i for key in module_roles.values() if (i := custom_role_id(key)) is not None]
        custom_rows = [
            r
            for r in await self.repo.custom_roles_by_id(organization.id, held_custom)
            if module_roles.get(r.module_id) == custom_role_key(r.id)
        ]
        custom = {custom_role_key(r.id): frozenset(r.permissions) for r in custom_rows}
        custom_labels = {custom_role_key(r.id): r.label for r in custom_rows}
        labels: dict[str, str] = {}
        for module_id, key in module_roles.items():
            role = get_role(module_id, key)
            label = role.label if role else custom_labels.get(key)
            if module_id in enabled and label is not None:
                labels[module_id] = label
        return AuthContext(
            user=user,
            organization=organization,
            permissions=resolve(module_roles, enabled, is_org_admin=is_org_admin, custom=custom),
            session_id=session_id,
            account=account,
            is_org_admin=is_org_admin,
            enabled_modules=enabled,
            module_roles=module_roles,
            module_role_labels=labels,
        )

    # --- internals -----------------------------------------------------------------------------

    async def _lock_token(self, raw_token: str) -> RefreshToken | None:
        """Fetch a refresh token by hash and lock it, so concurrent refreshes take turns."""
        result = await self.session.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == hash_token(raw_token))
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def _revoke_family(self, family_id: uuid.UUID, now: datetime) -> None:
        await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )

    async def _issue(
        self,
        user: User,
        organization: Organization,
        *,
        family_id: uuid.UUID,
        expires_at: datetime | None,
        persistent: bool,
        client: ClientInfo,
    ) -> IssuedSession:
        now = _now()
        raw, digest = new_opaque_token()
        expires = expires_at or now + REFRESH_ABSOLUTE_LIFETIME
        token_id = uuid.uuid4()
        self.session.add(
            RefreshToken(
                id=token_id,
                user_id=user.id,
                account_id=user.account_id,
                organization_id=user.organization_id,
                family_id=family_id,
                token_hash=digest,
                persistent=persistent,
                user_agent=(client.user_agent or None) and client.user_agent[:300],
                ip=client.ip,
                expires_at=expires,
                last_used_at=now,
                created_at=now,
            )
        )
        await self.session.flush()
        access = self.tokens.create_access_token(
            user_id=user.id, organization_id=user.organization_id, session_id=family_id
        )
        account = await self.repo.get_account(user.account_id)
        return IssuedSession(
            token_id=token_id,
            access_token=access,
            expires_in=self.access_ttl_seconds,
            refresh_token=raw,
            refresh_expires_at=expires,
            persistent=persistent,
            context=await self.build_context(user, organization, family_id, account),
        )
