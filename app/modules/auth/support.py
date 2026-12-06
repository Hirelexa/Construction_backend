"""Support registration (docs/AUTH_REQUIREMENTS.md section 3). There is no public sign-up.

A support operator, authenticated by an API key (not a user), creates an organization and
invites its first organization admin. The response never holds a token, link or password, so support
cannot take over the account. If the email is lost, "resend" revokes the old token and issues
a new one.
"""

import hashlib
import hmac
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.mailer import Email
from app.core.rate_limit import Rule, consume, rate_key
from app.db.tenancy import bind_login_email, bind_tenant
from app.modules.auth.catalogue import ADMIN_ROLE_KEYS, MODULE_IDS
from app.modules.auth.errors import IdempotencyKeyReusedError
from app.modules.auth.invitations import InvitationService
from app.modules.auth.models import IdempotencyKey, OrganizationModule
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
        modules: Sequence[str] = MODULE_IDS,
    ) -> tuple[int, dict[str, Any], Email | None]:
        """Create the organization with its enabled modules and invite its first admin.

        The first admin is an organization admin with the admin role of every enabled module.

        Returns the HTTP status, the response body and the email to send after the commit (None
        when this was a retry of a request that already succeeded).
        """
        admin_email = admin_email.strip().lower()
        fingerprint = request_fingerprint(
            name.strip().lower(), admin_name.strip(), admin_email, ",".join(sorted(set(modules)))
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
            name, context, modules=modules, commit=False
        )
        _, email = await self.invitations.create(
            actor=None,
            organization_id=organization.id,
            email=admin_email,
            is_org_admin=True,
            module_roles={m: ADMIN_ROLE_KEYS[m] for m in sorted(set(modules))},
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
            is_org_admin=True,
            module_roles=dict(pending.module_roles or {}),
            name=pending.name,
            context=context,
        )
        return email

    async def list_modules(self, organization_id: uuid.UUID) -> list[OrganizationModule]:
        await bind_tenant(self.session, organization_id)
        if await self.repo.get_organization(organization_id) is None:
            raise NotFoundError("Organization not found.")
        return list(await self.repo.list_organization_modules(organization_id))

    async def set_modules(
        self,
        organization_id: uuid.UUID,
        modules: Sequence[str],
        *,
        key_id: str,
        ip: str | None,
        request_id: str | None,
    ) -> list[OrganizationModule]:
        """Make exactly ``modules`` active. A removed module is suspended, not deleted, so its users
        keep their roles and get them back when the module is enabled again."""
        wanted = set(modules)
        if unknown := wanted - set(MODULE_IDS):
            raise UnprocessableError(f"Unknown module(s): {', '.join(sorted(unknown))}.")
        existing = {m.module_id: m for m in await self.list_modules(organization_id)}
        changes: list[str] = []
        for module_id in MODULE_IDS:
            row = existing.get(module_id)
            status = "active" if module_id in wanted else "suspended"
            if row is None:
                if status == "active":
                    await self.repo.add_organization_module(
                        OrganizationModule(organization_id=organization_id, module_id=module_id)
                    )
                    changes.append(f"+{module_id}")
            elif row.status != status:
                row.status = status
                changes.append(("+" if status == "active" else "-") + module_id)
        if changes:
            await self.identity.record_audit(
                AuditContext(actor_label=f"support:{key_id}", ip=ip, request_id=request_id),
                organization_id=organization_id,
                category="Organization",
                action="Changed modules",
                target_type="organization",
                target_id=organization_id,
                detail=" ".join(changes),
            )
        await self.session.commit()
        return await self.list_modules(organization_id)
