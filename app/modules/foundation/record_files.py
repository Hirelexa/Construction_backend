"""The file of a record: a drawing or document uploaded next to (or instead of) a link or reference.
Design deliverables, legal records and statutory approvals each take one.

Same rules as every upload (``app.core.files``): a size limit read in small pieces, the type
from the file's first bytes (never the name or header), a server-made storage key, and the
original name kept for display only. Accepted: PDF, PNG, JPEG, Word (.docx) and legacy Word
(.doc). A file is served with the type we detected and ``nosniff``; only PDFs and images show
inline.
"""

import io
import uuid
import zipfile
from collections.abc import AsyncIterator
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, UnprocessableError
from app.core.files import (
    MAX_FILE_BYTES,
    FileStorage,
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
    detect_content_type,
    display_name,
    new_key,
)
from app.modules.foundation.catalogue import (
    APPROVALS,
    DESIGN_DELIVERABLES,
    LEGAL_RECORDS,
    Register,
)
from app.modules.foundation.repository import FoundationRepository

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DOC = "application/msword"
ALLOWED = frozenset({"application/pdf", "image/png", "image/jpeg", DOCX, DOC})
INLINE = frozenset({"application/pdf", "image/png", "image/jpeg"})
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# The registers whose records take an uploaded file.
DOCUMENT_REGISTERS = (DESIGN_DELIVERABLES, LEGAL_RECORDS, APPROVALS)
MAX_ZIP_ENTRIES = 2000
MAX_UNPACKED = 100_000_000


def sniff(raw: bytes, file_name: str | None) -> str | None:
    """The real type of the file from its content: PDF, PNG, JPEG, .docx or .doc."""
    simple = detect_content_type(raw[:16])
    if simple:
        return simple
    if raw[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if len(z.namelist()) > MAX_ZIP_ENTRIES:
                    return None
                if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                    return None
                names = set(z.namelist())
                if "[Content_Types].xml" in names and "word/document.xml" in names:
                    return DOCX
        except zipfile.BadZipFile:
            return None
        return None
    if raw[:8] == _OLE and (file_name or "").lower().endswith(".doc"):
        return DOC
    return None


class RecordFiles:
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.storage = storage
        self.repo = FoundationRepository(session)

    async def _row(
        self, reg: Register, organization_id: uuid.UUID, project_id: uuid.UUID, row_id: uuid.UUID
    ) -> Any:
        row = await self.repo.get(reg, organization_id, project_id, row_id)
        if row is None:
            raise NotFoundError(f"This {reg.label} was not found.")
        return cast(Any, row)

    async def upload(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        raw: bytes,
        file_name: str | None,
    ) -> Any:
        row = await self._row(reg, organization_id, project_id, row_id)
        if not raw:
            raise UnprocessableError("The file is empty.")
        if len(raw) > MAX_FILE_BYTES:
            raise PayloadTooLargeError
        media = sniff(raw, file_name)
        if media is None or media not in ALLOWED:
            raise UnsupportedMediaTypeError(
                "Only PDF, image (PNG, JPEG) and Word (.doc, .docx) files are accepted."
            )
        key = new_key(organization_id)
        await self.storage.put(key, raw)
        old = row.document_key
        row.document_key = key
        row.document_name = display_name(file_name)
        row.document_type = media
        row.document_size = len(raw)
        try:
            await self.session.commit()
        except Exception:
            await self.storage.delete(key)
            raise
        if old:
            await self.storage.delete(old)
        await self.session.refresh(row)
        return row

    async def open(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
    ) -> tuple[Any, AsyncIterator[bytes]]:
        row = await self._row(reg, organization_id, project_id, row_id)
        if not row.document_key or not await self.storage.exists(row.document_key):
            raise NotFoundError(f"This {reg.label} has no uploaded file.")
        return row, self.storage.stream(row.document_key)

    async def remove(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
    ) -> Any:
        row = await self._row(reg, organization_id, project_id, row_id)
        old = row.document_key
        row.document_key = row.document_name = row.document_type = None
        row.document_size = None
        await self.session.commit()
        if old:
            await self.storage.delete(old)
        await self.session.refresh(row)
        return row
