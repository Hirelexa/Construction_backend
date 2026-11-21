"""Access requests: a company asks for Construction OS, the platform team reviews it.

There is no public sign-up (docs/AUTH_REQUIREMENTS.md section 3). The public form only records a
request; nothing is created until a support operator approves it, and approving goes through the
same support registration as every other organization (one transaction, an invitation email to
the first Administrator, retry-safe through an idempotency key derived from the request id).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.errors import ConflictError, NotFoundError
from app.core.mailer import Email
from app.core.rate_limit import Rule, consume, rate_key
from app.modules.auth.mail import access_request_notice_email, access_request_received_email
from app.modules.auth.models import AccessRequest
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas_requests import AccessRequestCreate
from app.modules.auth.service import AuditContext, IdentityService
from app.modules.auth.support import SupportService

SUBMIT_IP_RULES = [Rule(limit=5, window_seconds=600), Rule(limit=20, window_seconds=86400)]
SUBMIT_EMAIL_RULES = [Rule(limit=3, window_seconds=86400)]


def _now() -> datetime:
    return datetime.now(UTC)


class AccessRequestService:
    def __init__(
        self, support: SupportService, identity: IdentityService, notify_email: str | None
    ) -> None:
        self.support = support
        self.session = support.session
        self.identity = identity
        self.repo = AuthRepository(support.session)
        self.notify_email = (notify_email or "").strip() or None

    # --- the public form ---------------------------------------------------------------------

    async def submit(self, data: AccessRequestCreate, ip: str | None) -> list[Email]:
        """Record a request. Returns the emails to send after the commit.

        The caller answers 202 either way, so the form never reveals whether an address already
        asked (or already has an account). A second request from the same address while one is
        pending is simply not stored again.
        """
        await consume(self.session, rate_key("access:ip", ip or "unknown"), SUBMIT_IP_RULES)
        email = data.email.strip().lower()
        await consume(self.session, rate_key("access:email", email), SUBMIT_EMAIL_RULES)
        if await self.repo.get_pending_access_request(email) is not None:
            return []
        request = AccessRequest(
            id=uuid.uuid4(),
            company_name=data.company_name,
            contact_name=data.contact_name,
            email=email,
            phone=data.phone,
            message=data.message,
            status="pending",
            ip=ip,
            created_at=_now(),
        )
        try:
            await self.repo.add_access_request(request)
            await self.session.commit()
        except IntegrityError:  # two submissions raced; the other one is stored
            await self.session.rollback()
            return []
        emails = [access_request_received_email(to=email, company=data.company_name)]
        if self.notify_email:
            emails.append(
                access_request_notice_email(
                    to=self.notify_email,
                    company=data.company_name,
                    contact=data.contact_name,
                    email=email,
                    request_id=str(request.id),
                )
            )
        return emails

    # --- the platform team -------------------------------------------------------------------

    async def list(self, status: str | None, limit: int) -> list[AccessRequest]:
        return list(await self.repo.list_access_requests(status, limit))

    async def _pending(self, request_id: uuid.UUID) -> AccessRequest:
        request = await self.repo.get_access_request(request_id)
        if request is None:
            raise NotFoundError("Access request not found.")
        if request.status != "pending":
            raise ConflictError(f"This request was already {request.status}.")
        return request

    async def approve(
        self, request_id: uuid.UUID, *, key_id: str, ip: str | None, request_ref: str | None
    ) -> tuple[AccessRequest, Email | None]:
        """Register the organization for this request and invite its first Administrator."""
        request = await self._pending(request_id)
        _, body, email = await self.support.register_organization(
            name=request.company_name,
            admin_name=request.contact_name,
            admin_email=request.email,
            idempotency_key=f"access-request-{request.id}",
            key_id=key_id,
            ip=ip,
            request_id=request_ref,
        )
        request.status = "approved"
        request.organization_id = uuid.UUID(str(body["organization_id"]))
        request.reviewed_by = key_id
        request.reviewed_at = _now()
        await self.session.commit()
        return request, email

    async def reject(
        self,
        request_id: uuid.UUID,
        reason: str | None,
        *,
        key_id: str,
        ip: str | None,
        request_ref: str | None,
    ) -> AccessRequest:
        request = await self._pending(request_id)
        request.status = "rejected"
        request.reject_reason = reason
        request.reviewed_by = key_id
        request.reviewed_at = _now()
        await self.identity.record_audit(
            AuditContext(actor_label=f"support:{key_id}", ip=ip, request_id=request_ref),
            organization_id=None,
            category="Security",
            action="Rejected access request",
            target_type="access_request",
            target_id=request.id,
            detail=request.company_name,
        )
        await self.session.commit()
        return request


def request_summary(request: AccessRequest) -> dict[str, Any]:
    """Plain fields for the command line."""
    return {
        "id": str(request.id),
        "status": request.status,
        "company": request.company_name,
        "contact": f"{request.contact_name} <{request.email}>",
        "received": request.created_at.isoformat(timespec="minutes"),
    }
