"""Support registration (docs/AUTH_REQUIREMENTS.md section 3). There is no public sign-up.

A support operator, authenticated by an API key (not a user), creates an organization and
invites its first Administrator. The response never holds a token, link or password, so support
cannot take over the account. If the email is lost, "resend" revokes the old token and issues
a new one.
"""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError
from app.core.mailer import Email
from app.core.rate_limit import Rule, consume, rate_key
from app.db.tenancy import bind_login_email, bind_tenant
from app.modules.auth.errors import IdempotencyKeyReusedError
from app.modules.auth.invitations import InvitationService
from app.modules.auth.models import IdempotencyKey
from app.modules.auth.modules import module_id_or_404
from app.modules.auth.permissions import ADMINISTRATOR
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuditContext

SUPPORT_RULES = [Rule(limit=10, window_seconds=60), Rule(limit=100, window_seconds=3600)]


def verify_support_key(raw_key: str | None, settings: Settings) -> str | None:
    """Return the id of the matching support key, or None.

    Every configured key is compared in constant time and none is skipped early, so the response
    time reveals neither which key matched nor how many exist. Two keys can be live at once so one
    can be rotated without downtime.
    """
    given = hashlib.sha256((raw_key or "").encode("utf-8")).hexdigest()
    matched: str | None = None
    for entry in settings.support_key_hashes:
        key_id, _, digest = entry.get_secret_value().partition(":")
        if hmac.compare_digest(given, digest) and raw_key:
            matched = key_id
    return matched


def request_fingerprint(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()


class SupportService:
    def __init__(self, invitations: InvitationService) -> None:
        self.invitations = invitations
        self.session = invitations.session
        self.repo = AuthRepository(invitations.session)
        self.identity = invitations.identity

    async def throttle(self, ip: str | None) -> None:
        await consume(self.session, rate_key("support:ip", ip or "unknown"), SUPPORT_RULES)

    async def register_organization(
        self,
        *,
        name: str,
        admin_name: str,
        admin_email: str,
        idempotency_key: str,
        key_id: str,
        ip: str | None,
        request_id: str | None,
        modules: list[str] | None = None,
    ) -> tuple[int, dict[str, Any], Email | None]:
        """Create the organization, its default roles and the first Administrator's invitation.

        Returns the HTTP status, the response body and the email to send after the commit (None
        when this was a retry of a request that already succeeded).
        """
        admin_email = admin_email.strip().lower()
        fingerprint = request_fingerprint(
            name.strip().lower(), admin_name.strip(), admin_email, *sorted(modules or [])
        )
        previous = await self.repo.get_idempotency(idempotency_key)
        if previous is not None:
            if previous.request_hash != fingerprint:
                raise IdempotencyKeyReusedError
            return previous.response_code, dict(previous.response_body), None  # a harmless retry

        context = AuditContext(actor_label=f"support:{key_id}", ip=ip, request_id=request_id)
        # The email must be new everywhere: no user and no open invitation in any organization.
        await bind_login_email(self.session, admin_email)
        if await self.repo.find_user_for_login(admin_email) is not None:
            raise ConflictError("This email address is already in use.")
        if await self.repo.open_invitation_for_email_exists(admin_email):
            raise ConflictError("This email address already has a pending invitation.")

        organization = await self.identity.create_organization(
            name, context, commit=False, modules=modules
        )
        admin_role = await self.repo.get_role_by_name(organization.id, ADMINISTRATOR)
        if admin_role is None:  # cannot happen: the defaults were just created
            raise NotFoundError("Administrator role not found.")
        _, email = await self.invitations.create(
            actor=None,
            organization_id=organization.id,
            email=admin_email,
            role_id=admin_role.id,
            name=admin_name,
            context=context,
            commit=False,
        )
        body: dict[str, Any] = {
            "organization_id": str(organization.id),
            "admin_email": admin_email,
        }
        await self.repo.add_idempotency(
            IdempotencyKey(
                key=idempotency_key,
                request_hash=fingerprint,
                response_code=201,
                response_body=body,
                created_at=datetime.now(UTC),
            )
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            # Two identical requests raced; the other one won. Return what it stored.
            await self.session.rollback()
            winner = await self.repo.get_idempotency(idempotency_key)
            if winner is None:
                raise ConflictError("This organization already exists.") from exc
            return winner.response_code, dict(winner.response_body), None
        return 201, body, email

    async def set_module_status(
        self,
        organization_id: uuid.UUID,
        module_id: str,
        *,
        enabled: bool,
        key_id: str,
        ip: str | None,
        request_id: str | None,
    ) -> list[str]:
        """Switch one of the company's modules on or off and return the modules it now has.
        Enabling twice creates the default roles once; suspending blocks everyone in the module on
        their next request but deletes nothing, so enabling it again restores access."""
        module_id_or_404(module_id)
        await bind_tenant(self.session, organization_id)
        if await self.repo.get_organization(organization_id) is None:
            raise NotFoundError("Organization not found.")
        if enabled:
            changed = await self.identity.enable_module(organization_id, module_id, None)
        else:
            changed = await self.identity.suspend_module(organization_id, module_id)
            if changed and not await self.repo.list_enabled_modules(organization_id):
                await self.session.rollback()
                raise ConflictError("A company must keep at least one module.")
        if changed:
            await self.identity.record_audit(
                AuditContext(actor_label=f"support:{key_id}", ip=ip, request_id=request_id),
                organization_id=organization_id,
                category="Security",
                action="Enabled module" if enabled else "Suspended module",
                target_type="module",
                target_id=None,
                detail=module_id,
            )
        await self.session.commit()
        return await self.repo.list_enabled_modules(organization_id)

    async def resend_admin_invite(
        self, organization_id: uuid.UUID, *, key_id: str, ip: str | None, request_id: str | None
    ) -> Email:
        """Revoke the first Administrator's open invitation and issue a fresh one."""
        await bind_tenant(self.session, organization_id)
        if await self.repo.get_organization(organization_id) is None:
            raise NotFoundError("Organization not found.")
        pending = await self.repo.get_open_admin_invitation(organization_id)
        if pending is None:
            raise ConflictError("The administrator has already accepted the invitation.")
        context = AuditContext(actor_label=f"support:{key_id}", ip=ip, request_id=request_id)
        _, email = await self.invitations.create(
            actor=None,
            organization_id=organization_id,
            email=pending.email,
            role_id=pending.role_id,
            name=pending.name,
            context=context,
        )
        return email
