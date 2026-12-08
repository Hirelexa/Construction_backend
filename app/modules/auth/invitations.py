"""Invitations (docs/AUTH_REQUIREMENTS.md section 5). Commits are made here.

- A user row is created at accept time, not at invite time, so there are no half-created accounts.
- The token is 32 random bytes, stored only as a SHA-256, single use, valid 7 days. The emailed link
  puts it in the URL fragment so it never reaches server logs or Referer headers.
- At most one open invitation per email and organization: inviting again revokes the old one.
- Roles are pre-defined (catalogue.py) or the organization's own custom roles, and must be in a
  module enabled for the organization. Only an organization admin can invite an organization admin.
- Accepting is one atomic UPDATE; two simultaneous clicks create one user, not two.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.mailer import Email
from app.core.rate_limit import Rule, consume, rate_key
from app.core.security.passwords import check_password_policy
from app.core.security.tokens import hash_token, new_opaque_token
from app.db.tenancy import bind_invite_hash, bind_login_email, bind_tenant
from app.modules.auth.auth_service import AuthContext, AuthService, ClientInfo, IssuedSession
from app.modules.auth.catalogue import get_role
from app.modules.auth.custom_roles import check_role_keys, role_labels
from app.modules.auth.errors import InvalidInvitationError
from app.modules.auth.interface import is_active_user
from app.modules.auth.mail import invitation_email
from app.modules.auth.models import Invitation
from app.modules.auth.permissions import ADMINISTRATOR, MEMBER
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuditContext
from app.modules.hrms.interface import link_invited_user
from app.modules.notifications.interface import notify

INVITE_LIFETIME = timedelta(days=7)
ACCEPT_RULES = [Rule(limit=10, window_seconds=60), Rule(limit=60, window_seconds=3600)]
CREATE_RULES = [Rule(limit=30, window_seconds=3600)]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class InviteInfo:
    """What the accept page shows before the person sets a password."""

    organization: str
    email: str
    role: str
    name: str | None


def describe_access(
    is_org_admin: bool, module_roles: dict[str, str], labels: Mapping[str, str] | None = None
) -> str:
    """A readable summary, e.g. "Organization admin, CRM: Sales Executive". ``labels`` gives
    each module's role label (custom roles need it); a pre-defined role is known here."""
    parts = ["Organization admin"] if is_org_admin else []
    for module_id, role_key in sorted(module_roles.items()):
        role = get_role(module_id, role_key)
        label = (labels or {}).get(module_id) or (role.label if role else role_key)
        parts.append(f"{module_id.upper()}: {label}")
    return ", ".join(parts) or "Member"


class InvitationService:
    def __init__(self, auth: AuthService, app_base_url: str) -> None:
        self.session = auth.session
        self.repo = AuthRepository(auth.session)
        self.identity = auth.identity
        self.auth = auth
        self.base_url = app_base_url.rstrip("/")

    def link(self, raw_token: str) -> str:
        return f"{self.base_url}/accept-invite#token={raw_token}"

    async def check_module_roles(
        self, organization_id: uuid.UUID, module_roles: dict[str, str]
    ) -> None:
        """Every role must exist (pre-defined, or the organization's custom role for that module)
        and be in a module enabled for the organization."""
        await check_role_keys(self.repo, organization_id, module_roles)

    async def create(
        self,
        *,
        actor: AuthContext | None,
        organization_id: uuid.UUID,
        email: str,
        is_org_admin: bool,
        module_roles: dict[str, str],
        name: str | None,
        context: AuditContext,
        commit: bool = True,
        target_type: str = "organization",
        target_module_id: str | None = None,
        module_role_key: str | None = None,
        target_project_id: uuid.UUID | None = None,
        project_role_id: uuid.UUID | None = None,
        organization_role_id: uuid.UUID | None = None,
    ) -> tuple[Invitation, Email]:
        """Invite ``email`` with module roles, revoking an earlier open invitation ("resend" too).

        ``actor`` is None for support. The returned email is for the caller to send AFTER the
        commit; the token is only ever inside that email.

        A scoped invitation names one target: a module and a role key there (added to the module
        roles), or a project and one of its roles (the person gets that role on the project when
        they accept; it needs no module role).
        """
        email = email.strip().lower()
        if actor is not None:
            await consume(self.session, rate_key("invite:create", str(actor.user.id)), CREATE_RULES)
            if is_org_admin and not actor.is_org_admin:
                raise ForbiddenError("Only an organization admin can invite an organization admin.")
        await bind_tenant(self.session, organization_id)
        if organization_role_id is not None:
            # An organization role by id: the Administrator role means an organization admin.
            org_role = await self.repo.get_role(organization_id, organization_role_id)
            if org_role is None:
                raise NotFoundError("Role not found.")
            if org_role.is_system:
                if actor is not None and not actor.is_org_admin:
                    raise ForbiddenError(
                        "Only an organization admin can invite an organization admin."
                    )
                is_org_admin = True
        if target_type not in {"organization", "module", "project"}:
            raise UnprocessableError("Unknown invitation target type.")
        if target_type == "module":
            if target_module_id is None or module_role_key is None:
                raise UnprocessableError(
                    "A module invitation requires target_module_id and module_role_id."
                )
            module_roles = {**module_roles, target_module_id: module_role_key}
        elif target_type == "project":
            if target_project_id is None or project_role_id is None:
                raise UnprocessableError(
                    "A project invitation requires target_project_id and project_role_id."
                )
            project_role = await self.repo.get_project_role(
                organization_id, target_project_id, project_role_id
            )
            if project_role is None:
                raise NotFoundError("Project role not found.")
        if not module_roles and not is_org_admin and target_type != "project":
            raise UnprocessableError(
                "Give at least one module role.",
                details=[{"field": "module_roles", "message": "Give at least one module role."}],
            )
        await self.check_module_roles(organization_id, module_roles)
        role = await self.repo.get_role_by_name(
            organization_id, ADMINISTRATOR if is_org_admin else MEMBER
        )
        if role is None:
            raise NotFoundError("Role not found.")

        # An email belongs to one user in one organization. Looking across organizations needs the
        # login-email binding (the database policy lets exactly that one row through).
        await bind_login_email(self.session, email)
        existing = await self.repo.find_user_for_login(email)
        if existing is not None and existing.status != "removed":
            raise ConflictError("A user with this email already exists.")

        now = _now()
        await self.repo.revoke_open_invitations(organization_id, email, now)
        raw, digest = new_opaque_token()
        invitation = Invitation(
            id=uuid.uuid4(),
            organization_id=organization_id,
            role_id=role.id,
            email=email,
            name=(name or "").strip() or None,
            token_hash=digest,
            invited_by=actor.user.id if actor else None,
            expires_at=now + INVITE_LIFETIME,
            created_at=now,
            module_roles=dict(module_roles),
            target_type=target_type,
            target_module_id=target_module_id if target_type == "module" else None,
            target_project_id=target_project_id if target_type == "project" else None,
            project_role_id=project_role_id if target_type == "project" else None,
        )
        invitation.role = role
        await self.repo.add_invitation(invitation)
        summary = describe_access(
            is_org_admin, module_roles, await role_labels(self.repo, organization_id, module_roles)
        )
        await self.identity.record_audit(
            context,
            organization_id=organization_id,
            category="Users",
            action="Invited user",
            target_type="invitation",
            target_id=invitation.id,
            detail=f"{email} as {summary}",
        )
        organization = await self.repo.get_organization(organization_id)
        message = invitation_email(
            to=email,
            organization=organization.name if organization else "your organization",
            role=summary,
            inviter=actor.user.name if actor else None,
            link=self.link(raw),
        )
        if commit:
            await self.session.commit()
        return invitation, message

    async def resend(
        self, actor: AuthContext, invitation_id: uuid.UUID, context: AuditContext
    ) -> tuple[Invitation, Email]:
        existing = await self.repo.get_open_invitation(actor.organization.id, invitation_id)
        if existing is None:
            raise NotFoundError("Invitation not found.")
        return await self.create(
            actor=actor,
            organization_id=actor.organization.id,
            email=existing.email,
            is_org_admin=existing.role is not None and existing.role.is_system,
            module_roles=dict(existing.module_roles or {}),
            name=existing.name,
            context=context,
            target_type=existing.target_type or "organization",
            target_module_id=existing.target_module_id,
            module_role_key=(
                (existing.module_roles or {}).get(existing.target_module_id)
                if existing.target_module_id
                else None
            ),
            target_project_id=existing.target_project_id,
            project_role_id=existing.project_role_id,
        )

    async def revoke(
        self, actor: AuthContext, invitation_id: uuid.UUID, context: AuditContext
    ) -> None:
        invitation = await self.repo.get_open_invitation(actor.organization.id, invitation_id)
        if invitation is None:
            raise NotFoundError("Invitation not found.")
        invitation.revoked_at = _now()
        await self.identity.record_audit(
            context,
            organization_id=actor.organization.id,
            category="Users",
            action="Revoked invitation",
            target_type="invitation",
            target_id=invitation.id,
            detail=invitation.email,
        )
        await self.session.commit()

    # --- the person being invited (anonymous) --------------------------------------------------

    async def lookup(self, raw_token: str, client: ClientInfo) -> InviteInfo:
        """Show who the invitation is for, without using it up."""
        await consume(self.session, rate_key("invite:ip", client.ip or "unknown"), ACCEPT_RULES)
        digest = hash_token(raw_token)
        await bind_invite_hash(self.session, digest)
        invitation = await self.repo.find_open_invitation_by_hash(digest, _now())
        if invitation is None:
            raise InvalidInvitationError
        await bind_tenant(self.session, invitation.organization_id)
        organization = await self.repo.get_organization(invitation.organization_id)
        role = (
            await self.repo.get_role(invitation.organization_id, invitation.role_id)
            if invitation.role_id is not None
            else None
        )
        if organization is None or role is None or organization.status != "active":
            raise InvalidInvitationError
        return InviteInfo(
            organization=organization.name,
            email=invitation.email,
            role=describe_access(
                role.is_system,
                dict(invitation.module_roles or {}),
                await role_labels(
                    self.repo, invitation.organization_id, dict(invitation.module_roles or {})
                ),
            ),
            name=invitation.name,
        )

    async def accept(
        self, raw_token: str, name: str | None, password: str, client: ClientInfo
    ) -> IssuedSession:
        """Create the user, mark the invitation used, audit it and sign them in: ONE transaction."""
        await consume(self.session, rate_key("invite:ip", client.ip or "unknown"), ACCEPT_RULES)
        digest = hash_token(raw_token)
        now = _now()
        await bind_invite_hash(self.session, digest)
        invitation = await self.repo.find_open_invitation_by_hash(digest, now)
        if invitation is None:
            raise InvalidInvitationError
        organization_id, role_id, email, invited_by = (
            invitation.organization_id,
            invitation.role_id,
            invitation.email,
            invitation.invited_by,
        )
        module_roles = dict(invitation.module_roles or {})
        project_target = (
            (invitation.target_project_id, invitation.project_role_id)
            if invitation.target_type == "project"
            and invitation.target_project_id is not None
            and invitation.project_role_id is not None
            else None
        )
        await bind_tenant(self.session, organization_id)
        organization = await self.repo.get_organization(organization_id)
        if organization is None or organization.status != "active":
            raise InvalidInvitationError

        display = (name or invitation.name or "").strip()
        if not display:
            raise UnprocessableError(
                "Enter your name.", details=[{"field": "name", "message": "Enter your name."}]
            )
        # A weak password is rejected BEFORE the invitation is used up, so they can try again.
        check_password_policy(password, email=email, name=display)

        if not await self.repo.consume_invitation(digest, now):
            raise InvalidInvitationError  # someone else (or a second click) got there first
        context = AuditContext(actor_label=display, ip=client.ip, request_id=client.request_id)
        try:
            user = await self.identity.create_user(
                organization_id,
                role_id=role_id,
                module_roles=module_roles,
                email=email,
                name=display,
                password=password,
                context=context,
                commit=False,
            )
        except ConflictError as exc:  # the email became a user another way; nothing was used up
            raise InvalidInvitationError from exc
        user.last_login_at = now
        if project_target is not None and user.account_id is not None:
            await self.repo.set_project_role(user.account_id, organization_id, *project_target)
        await link_invited_user(self.session, organization_id, email, user.id)
        await self.identity.record_audit(
            AuditContext(
                actor_label=user.name, actor_id=user.id, ip=client.ip, request_id=client.request_id
            ),
            organization_id=organization_id,
            category="Users",
            action="Accepted invitation",
            target_type="user",
            target_id=user.id,
            detail=email,
        )
        issued = await self.auth.issue_session(user, organization, client)
        if invited_by is not None and await is_active_user(
            self.session, organization_id, invited_by
        ):
            await notify(
                self.session,
                organization_id=organization_id,
                user_id=invited_by,
                kind="invitation_accepted",
                title=f"{user.name} joined",
                body=email,
                link="/admin/users",
                dedupe_key=f"invitation-accepted:{user.id}",
                actor_id=user.id,
            )
        await self.session.commit()
        return issued
