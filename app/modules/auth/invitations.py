"""Invitations (docs/AUTH_REQUIREMENTS.md section 5). Commits are made here.

- A user row is created at accept time, not at invite time, so there are no half-created accounts.
- The token is 32 random bytes, stored only as a SHA-256, single use, valid 7 days. The emailed link
  puts it in the URL fragment so it never reaches server logs or Referer headers.
- At most one open invitation per email and organization: inviting again revokes the old one.
- Nobody can invite into a role holding permissions they do not hold, and only an Administrator can
  invite an Administrator (no privilege escalation).
- Accepting is one atomic UPDATE; two simultaneous clicks create one user, not two.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.mailer import Email
from app.core.rate_limit import Rule, consume, rate_key
from app.core.security.passwords import check_password_policy
from app.core.security.tokens import hash_token, new_opaque_token
from app.db.tenancy import bind_invite_hash, bind_login_email, bind_tenant
from app.modules.auth.auth_service import (
    AuthContext,
    AuthService,
    ClientInfo,
    IssuedSession,
    resolve_permissions,
)
from app.modules.auth.errors import InvalidInvitationError, ModuleNotEnabledError
from app.modules.auth.interface import is_active_user
from app.modules.auth.mail import invitation_email, partner_invitation_email
from app.modules.auth.models import (
    Invitation,
    ModuleMembership,
    ModuleRole,
    ModuleRolePermission,
    Role,
)
from app.modules.auth.module_access import ensure_may_grant_module_role
from app.modules.auth.modules import MODULES
from app.modules.auth.permissions import DEFAULT_ROLES, MEMBER
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuditContext
from app.modules.hrms.interface import (
    contractor_exists,
    ensure_hrms_employee,
    link_contractor_user,
    link_invited_user,
)
from app.modules.notifications.interface import notify
from app.modules.partners.interface import link_portal_login, partner_for_invitation
from app.modules.projects.models import ProjectMembership

PARTNER_ROLE = "Channel Partner"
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


def _module_name(module_id: str) -> str:
    return next((m.name for m in MODULES if m.id == module_id), module_id)


class InvitationService:
    def __init__(self, auth: AuthService, app_base_url: str) -> None:
        self.session = auth.session
        self.repo = AuthRepository(auth.session)
        self.identity = auth.identity
        self.auth = auth
        self.base_url = app_base_url.rstrip("/")

    def link(self, raw_token: str) -> str:
        return f"{self.base_url}/accept-invite#token={raw_token}"

    @staticmethod
    def _check_may_invite(actor: AuthContext, role: Role) -> None:
        actor_role = actor.user.role
        if actor_role is None:
            raise ForbiddenError
        if role.is_system and not actor_role.is_system:
            raise ForbiddenError("Only an Administrator can invite an Administrator.")
        if not resolve_permissions(role) <= actor.permissions:
            raise ForbiddenError(
                "You cannot invite someone into a role with permissions you do not hold."
            )

    async def _add_partner_role(self, organization_id: uuid.UUID) -> ModuleRole:
        """Give the organization its Channel Partner role in CRM, as a new organization gets it."""
        default = next(d for d in DEFAULT_ROLES if d.name == PARTNER_ROLE)
        role = await self.repo.add_module_role(
            ModuleRole(
                organization_id=organization_id,
                module_id="crm",
                name=default.name,
                description=default.description,
            )
        )
        for permission in sorted(default.permissions):
            await self.repo.add_module_role_permission(
                ModuleRolePermission(role_id=role.id, permission=permission)
            )
        return role

    async def create(
        self,
        *,
        actor: AuthContext | None,
        organization_id: uuid.UUID,
        email: str,
        role_id: uuid.UUID | None,
        name: str | None,
        context: AuditContext,
        commit: bool = True,
        target_type: str = "organization",
        target_module_id: str | None = None,
        target_project_id: uuid.UUID | None = None,
        module_role_id: uuid.UUID | None = None,
        project_role_id: uuid.UUID | None = None,
        contractor_id: uuid.UUID | None = None,
        partner_id: uuid.UUID | None = None,
    ) -> tuple[Invitation, Email]:
        """Invite ``email`` into a role, revoking an earlier open invitation (this is "resend" too).

        ``actor`` is None for support. The returned email is for the caller to send AFTER the
        commit; the token is only ever inside that email.
        """
        email = email.strip().lower()
        if actor is not None:
            await consume(self.session, rate_key("invite:create", str(actor.user.id)), CREATE_RULES)
        await bind_tenant(self.session, organization_id)
        if target_type not in {"organization", "module", "project"}:
            raise UnprocessableError("Unknown invitation target type.")
        role_label: str | None = (
            None  # what the email says; the organization role for a plain invite
        )
        if partner_id is not None:
            if target_type != "module" or target_module_id != "crm":
                raise UnprocessableError("A partner invitation is an invitation to CRM.")
            if await partner_for_invitation(self.session, organization_id, partner_id) is None:
                raise NotFoundError("Partner not found.")
            if module_role_id is None:
                found = await self.repo.get_module_role(organization_id, "crm", PARTNER_ROLE)
                if found is None:
                    # An organization created before the role existed, or one that deleted it.
                    found = await self._add_partner_role(organization_id)
                module_role_id = found.id
        if target_type == "module":
            if target_module_id is None or module_role_id is None:
                raise UnprocessableError(
                    "A module invitation requires target_module_id and module_role_id."
                )
            if not await self.repo.is_module_enabled(organization_id, target_module_id):
                raise ModuleNotEnabledError
            module_role = await self.repo.get_module_role_by_id(
                organization_id, target_module_id, module_role_id
            )
            if module_role is None:
                raise NotFoundError("Module role not found.")
            if partner_id is not None and "partners:portal" not in (
                await self.repo.module_role_permissions(module_role.id)
            ):
                raise UnprocessableError("That is not a partner role: it lacks partners:portal.")
            if actor is not None:
                await ensure_may_grant_module_role(
                    self.repo, actor, target_module_id, module_role, portal=partner_id is not None
                )
            role_label = f"{module_role.name} in {_module_name(target_module_id)}"
            is_contractor_role = target_module_id == "hrms" and module_role.key == "contractor"
            if is_contractor_role and contractor_id is None:
                raise UnprocessableError(
                    "A contractor invitation requires contractor_id.",
                    details=[{"field": "contractor_id"}],
                )
            if contractor_id is not None and not is_contractor_role:
                raise UnprocessableError(
                    "Only the HRMS Contractor role takes a contractor_id.",
                    details=[{"field": "contractor_id"}],
                )
            if contractor_id is not None and not await contractor_exists(
                self.session, organization_id, contractor_id
            ):
                raise NotFoundError("Contractor not found.")
        elif contractor_id is not None:
            raise UnprocessableError(
                "Only the HRMS Contractor role takes a contractor_id.",
                details=[{"field": "contractor_id"}],
            )
        if target_type == "project":
            if target_project_id is None or project_role_id is None:
                raise UnprocessableError(
                    "A project invitation requires target_project_id and project_role_id."
                )
            project_role = await self.repo.get_project_role(
                organization_id, target_project_id, project_role_id
            )
            if project_role is None:
                raise NotFoundError("Project role not found.")
        if role_id is None:
            # Someone invited into a module other than CRM gets the no-access org role, so the
            # invitation cannot open CRM data (strict module separation). So does a channel
            # partner: their portal needs no organization permission at all. Other CRM and
            # project invitations keep the read-only Viewer.
            module_only = (
                target_type == "module" and target_module_id != "crm"
            ) or partner_id is not None
            role = await self.repo.get_role_by_name(
                organization_id, MEMBER if module_only else "Viewer"
            )
        else:
            role = await self.repo.get_role(organization_id, role_id)
        if role is None:
            raise NotFoundError("Role not found.")
        if target_type == "organization" and role_id is None:
            raise UnprocessableError("An organization invitation requires role_id.")
        if actor is not None:
            self._check_may_invite(actor, role)

        # An email belongs to one user in one organization. Looking across organizations needs the
        # login-email binding (the database policy lets exactly that one row through).
        await bind_login_email(self.session, email)
        if target_type == "organization" and await self.repo.find_user_for_login(email) is not None:
            raise ConflictError("A user with this email already exists.")
        if partner_id is not None and await self.repo.find_user_for_login(email) is not None:
            raise ConflictError(
                "A user with this email already exists. Link that login on the partner's page."
            )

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
            target_type=target_type,
            target_module_id=target_module_id,
            target_project_id=target_project_id,
            module_role_id=module_role_id,
            project_role_id=project_role_id,
            contractor_id=contractor_id,
            partner_id=partner_id,
        )
        invitation.role = role
        await self.repo.add_invitation(invitation)
        await self.identity.record_audit(
            context,
            organization_id=organization_id,
            category="Users",
            action="Invited user",
            target_type="invitation",
            target_id=invitation.id,
            detail=f"{email} as {role.name}",
        )
        organization = await self.repo.get_organization(organization_id)
        organization_name = organization.name if organization else "your organization"
        if partner_id is not None:
            message = partner_invitation_email(
                to=email,
                organization=organization_name,
                inviter=actor.user.name if actor else None,
                link=self.link(raw),
                sign_in_url=f"{self.base_url}/sign-in",
            )
        else:
            message = invitation_email(
                to=email,
                organization=organization_name,
                role=role_label or role.name,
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
            role_id=existing.role_id,
            name=existing.name,
            context=context,
            target_type=existing.target_type,
            target_module_id=existing.target_module_id,
            target_project_id=existing.target_project_id,
            module_role_id=existing.module_role_id,
            project_role_id=existing.project_role_id,
            contractor_id=existing.contractor_id,
            partner_id=existing.partner_id,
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
            else await self.repo.get_role_by_name(invitation.organization_id, "Viewer")
        )
        if organization is None or role is None or organization.status != "active":
            raise InvalidInvitationError
        label = role.name
        if invitation.target_module_id is not None and invitation.module_role_id is not None:
            module_role = await self.repo.get_module_role_by_id(
                invitation.organization_id, invitation.target_module_id, invitation.module_role_id
            )
            if module_role is not None:
                label = f"{module_role.name} in {_module_name(invitation.target_module_id)}"
        return InviteInfo(
            organization=organization.name,
            email=invitation.email,
            role=label,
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
        (
            organization_id,
            role_id,
            email,
            invited_by,
            target_module_id,
            module_role_id,
            target_project_id,
            project_role_id,
            contractor_id,
            partner_id,
        ) = (
            invitation.organization_id,
            invitation.role_id,
            invitation.email,
            invitation.invited_by,
            invitation.target_module_id,
            invitation.module_role_id,
            invitation.target_project_id,
            invitation.project_role_id,
            invitation.contractor_id,
            invitation.partner_id,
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
                email=email,
                name=display,
                password=password,
                context=context,
                commit=False,
            )
        except ConflictError as exc:  # the email became a user another way; nothing was used up
            raise InvalidInvitationError from exc
        user.last_login_at = now
        if target_module_id == "hrms" and contractor_id is None:
            # Everyone who joins HRMS on the organization's side is also one of its employees.
            # A contractor's staff work for the contractor, so they get no employee record.
            await ensure_hrms_employee(self.session, organization_id, email, display, user.id)
        else:
            await link_invited_user(self.session, organization_id, email, user.id)
        if target_module_id is not None and module_role_id is not None:
            membership = await self.session.scalar(
                select(ModuleMembership).where(
                    ModuleMembership.account_id == user.account_id,
                    ModuleMembership.organization_id == organization_id,
                    ModuleMembership.module_id == target_module_id,
                )
            )
            if membership is None:
                self.session.add(
                    ModuleMembership(
                        account_id=user.account_id,
                        organization_id=organization_id,
                        module_id=target_module_id,
                        role_id=module_role_id,
                        status="active",
                    )
                )
            else:
                membership.role_id = module_role_id
                membership.status = "active"
        if partner_id is not None:
            code = await link_portal_login(self.session, organization_id, partner_id, user.id)
            if code is not None:
                await self.identity.record_audit(
                    context,
                    organization_id=organization_id,
                    category="Partners",
                    action="Linked partner portal login",
                    target_type="partner",
                    target_id=partner_id,
                    detail=f"{code}: {email} accepted the portal invitation",
                )
        if contractor_id is not None:
            await link_contractor_user(
                self.session, organization_id, user.account_id, contractor_id
            )
        if target_project_id is not None and project_role_id is not None:
            membership = await self.session.scalar(
                select(ProjectMembership).where(
                    ProjectMembership.account_id == user.account_id,
                    ProjectMembership.organization_id == organization_id,
                    ProjectMembership.project_id == target_project_id,
                )
            )
            if membership is None:
                self.session.add(
                    ProjectMembership(
                        account_id=user.account_id,
                        organization_id=organization_id,
                        project_id=target_project_id,
                        role_id=project_role_id,
                        status="active",
                    )
                )
            else:
                membership.role_id = project_role_id
                membership.status = "active"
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
