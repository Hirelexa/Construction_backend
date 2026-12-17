"""The organization logo: one PNG or JPEG per organization. This service commits.

The file is untrusted. Its type comes from its first bytes, its size is bounded, and its pixel size
is read from the header (no decoding). It is stored under a key the server makes, never under the
uploaded name. There is no virus scan step: only a real PNG or JPEG is accepted, and it is always
served back with its own type, ``nosniff`` and ``inline`` (docs/ORGANIZATION_LOGO.md).

``logo_version`` only goes up (a removal counts too), so a client can cache by it.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, UnprocessableError
from app.core.files import (
    FileStorage,
    UnsupportedMediaTypeError,
    Upload,
    new_key,
    read_bounded,
)
from app.core.images import image_size
from app.db.tenancy import bind_tenant
from app.modules.auth.models import Organization
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuditContext

logger = logging.getLogger(__name__)

LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_TYPES = frozenset({"image/png", "image/jpeg"})
MIN_SIDE = 16
MAX_SIDE = 4000
_LABELS = {"image/png": "PNG", "image/jpeg": "JPEG"}


@dataclass(frozen=True)
class LogoInfo:
    key: str
    content_type: str
    version: int


class OrganizationFileService:
    """What the logo and the signature share: one stored file named by the organization's row."""

    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.storage = storage
        self.repo = AuthRepository(session)

    async def _read(self, key: str) -> bytes:
        return b"".join([chunk async for chunk in self.storage.stream(key)])

    async def _lock(self, organization_id: uuid.UUID) -> Organization:
        organization = await self.repo.get_organization(organization_id, lock=True)
        if organization is None:
            raise NotFoundError("Organization not found.")
        return organization

    async def _audit(
        self, organization_id: uuid.UUID, context: AuditContext, action: str, detail: str
    ) -> None:
        await self.repo.add_audit(
            organization_id=organization_id,
            actor_id=context.actor_id,
            actor_label=context.actor_label,
            category="Organization",
            action=action,
            target_type="organization",
            target_id=organization_id,
            detail=detail,
            ip=context.ip,
            request_id=context.request_id,
        )

    async def _discard(self, key: str | None) -> None:
        """Delete a stored file. A failure is logged and ignored: it never fails the request."""
        if key is None:
            return
        try:
            await self.storage.delete(key)
        except Exception:
            logger.warning(
                "An organization file could not be deleted from the storage", exc_info=True
            )


class OrganizationLogoService(OrganizationFileService):
    # --- reading -------------------------------------------------------------------------------

    async def info(self, organization_id: uuid.UUID) -> LogoInfo:
        """Where the logo is and its version, or 404 when the organization has none."""
        organization = await self.repo.get_organization(organization_id)
        # A CHECK keeps the key and the type together; testing both is for the type checker.
        if (
            organization is None
            or organization.logo_key is None
            or organization.logo_content_type is None
        ):
            raise NotFoundError("This organization has no logo.")
        return LogoInfo(
            organization.logo_key, organization.logo_content_type, organization.logo_version
        )

    async def load(self, info: LogoInfo) -> bytes:
        """The logo's bytes (at most 2 MB). A row whose file has gone is a 404, not a 500."""
        try:
            return await self._read(info.key)
        except FileNotFoundError:
            logger.warning("A logo file is missing from the storage")
            raise NotFoundError("This organization has no logo.") from None

    # --- changing ------------------------------------------------------------------------------

    async def replace(self, organization_id: uuid.UUID, upload: Upload, audit: AuditContext) -> int:
        """Validate and store a new logo, replace the old one, and return the new version."""
        await bind_tenant(self.session, organization_id)
        if await self.repo.get_organization(organization_id) is None:
            raise NotFoundError("Organization not found.")

        try:
            data, content_type, _ = await read_bounded(
                upload, max_bytes=LOGO_MAX_BYTES, allowed=LOGO_TYPES
            )
        except UnsupportedMediaTypeError:
            raise UnsupportedMediaTypeError("The logo must be a PNG or JPEG image.") from None
        width, height = image_size(data, content_type)
        if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
            raise UnprocessableError(
                f"The logo must be between {MIN_SIDE} and {MAX_SIDE} pixels wide and high."
            )

        organization = await self._lock(organization_id)
        key = new_key(organization_id)
        await self.storage.put(key, data)
        old_key = organization.logo_key
        version = organization.logo_version + 1
        try:
            organization.logo_key = key
            organization.logo_content_type = content_type
            organization.logo_version = version
            organization.logo_updated_at = datetime.now(UTC)
            await self._audit(
                organization.id,
                audit,
                "Company logo changed",
                f"{_LABELS[content_type]}, {width} x {height} px",
            )
            await self.session.commit()
        except Exception:
            await self._discard(key)  # nothing points at the new file
            raise
        await self._discard(old_key)  # only after the new logo is committed
        return version

    async def rename(
        self, organization_id: uuid.UUID, name: str, audit: AuditContext
    ) -> Organization:
        """Update the organization's display name and record an audit event."""
        await bind_tenant(self.session, organization_id)
        organization = await self._lock(organization_id)
        previous = organization.name
        organization.name = name
        if name != previous:
            await self._audit(
                organization.id,
                audit,
                "Organization name changed",
                f"{previous} -> {name}",
            )
        await self.session.commit()
        return organization

    async def remove(self, organization_id: uuid.UUID, audit: AuditContext) -> None:
        """Remove the logo. Removing a logo that is not there changes nothing."""
        await bind_tenant(self.session, organization_id)
        organization = await self._lock(organization_id)
        old_key = organization.logo_key
        if old_key is None:
            return
        organization.logo_key = None
        organization.logo_content_type = None
        organization.logo_version += 1
        organization.logo_updated_at = datetime.now(UTC)
        await self._audit(organization.id, audit, "Company logo removed", "")
        await self.session.commit()
        await self._discard(old_key)
