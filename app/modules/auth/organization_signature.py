"""The authorised signatory's signature: one PNG or JPEG per organization, with the person's name
and designation. It is printed on demand letters, invoices and payslips. This service commits.

The file follows the logo's rules (``organization_logo``): its type comes from its first bytes, its
size is bounded, and it is stored under a key the server makes. Unlike the logo it is not open to
everyone who is signed in: only Administrators, and people who can open finance documents, read it.
Others only see it printed on a document of their own, such as an approved payslip.
"""

import base64
import logging
import uuid
from dataclasses import dataclass

from app.core.errors import NotFoundError, UnprocessableError
from app.core.files import UnsupportedMediaTypeError, Upload, new_key, read_bounded
from app.core.images import image_size
from app.db.tenancy import bind_tenant
from app.modules.auth.organization_logo import LOGO_TYPES, OrganizationFileService
from app.modules.auth.service import AuditContext

logger = logging.getLogger(__name__)

SIGNATURE_MAX_BYTES = 1024 * 1024
MIN_SIDE = 16
MAX_SIDE = 4000


@dataclass(frozen=True)
class Signature:
    data: bytes
    content_type: str
    width: int
    height: int
    name: str
    title: str | None

    @property
    def data_url(self) -> str:
        """The image inside the document itself, so a saved or printed copy keeps it."""
        return f"data:{self.content_type};base64,{base64.b64encode(self.data).decode()}"


class OrganizationSignatureService(OrganizationFileService):
    async def get(self, organization_id: uuid.UUID) -> Signature | None:
        """The signature, or None when there is none or its file has gone."""
        org = await self.repo.get_organization(organization_id)
        if (
            org is None
            or org.signature_key is None
            or org.signature_content_type is None
            or org.signatory_name is None
        ):
            return None
        try:
            data = await self._read(org.signature_key)
        except FileNotFoundError:
            logger.warning("A signature file is missing from the storage")
            return None
        width, height = image_size(data, org.signature_content_type)
        return Signature(
            data, org.signature_content_type, width, height, org.signatory_name, org.signatory_title
        )

    async def save(
        self,
        organization_id: uuid.UUID,
        upload: Upload | None,
        name: str,
        title: str | None,
        audit: AuditContext,
    ) -> None:
        """Set or replace the signature. Without a file only the name and designation change."""
        await bind_tenant(self.session, organization_id)
        if upload is None:
            org = await self._lock(organization_id)
            if org.signature_key is None:
                raise UnprocessableError("Choose an image of the signature.")
            if (org.signatory_name, org.signatory_title) == (name, title):
                return
            org.signatory_name, org.signatory_title = name, title
            await self._audit(org.id, audit, "Signatory details changed", _who(name, title))
            await self.session.commit()
            return

        if await self.repo.get_organization(organization_id) is None:
            raise NotFoundError("Organization not found.")
        try:
            data, content_type, _ = await read_bounded(
                upload, max_bytes=SIGNATURE_MAX_BYTES, allowed=LOGO_TYPES
            )
        except UnsupportedMediaTypeError:
            raise UnsupportedMediaTypeError("The signature must be a PNG or JPEG image.") from None
        width, height = image_size(data, content_type)
        if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
            raise UnprocessableError(
                f"The signature must be between {MIN_SIDE} and {MAX_SIDE} pixels wide and high."
            )

        org = await self._lock(organization_id)
        key = new_key(organization_id)
        await self.storage.put(key, data)
        old_key = org.signature_key
        try:
            org.signature_key, org.signature_content_type = key, content_type
            org.signatory_name, org.signatory_title = name, title
            await self._audit(org.id, audit, "Signature changed", _who(name, title))
            await self.session.commit()
        except Exception:
            await self._discard(key)  # nothing points at the new file
            raise
        await self._discard(old_key)  # only after the new signature is committed

    async def remove(self, organization_id: uuid.UUID, audit: AuditContext) -> None:
        """Remove the signature. Removing one that is not there changes nothing."""
        await bind_tenant(self.session, organization_id)
        org = await self._lock(organization_id)
        old_key = org.signature_key
        if old_key is None:
            return
        detail = _who(org.signatory_name or "", org.signatory_title)
        org.signature_key = org.signature_content_type = None
        org.signatory_name = org.signatory_title = None
        await self._audit(org.id, audit, "Signature removed", detail)
        await self.session.commit()
        await self._discard(old_key)


def _who(name: str, title: str | None) -> str:
    return f"{name}, {title}" if title else name
