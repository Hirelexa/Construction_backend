"""The file behind a contract worker's document (an ID card, a licence, a certificate).

A contractor uploads it for their own worker; HR and site managers can open it. The file goes
through the shared file service: bounded read, type from the first bytes (PDF, PNG or JPEG), a
server-made storage key, and it is only ever sent back as an attachment.
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.files import (
    MAX_FILE_BYTES,
    FileStorage,
    Upload,
    detect_content_type,
    display_name,
    new_key,
    read_bounded,
)
from app.modules.hrms.audit import Audit
from app.modules.hrms.workforce_models import ContractorWorker, ContractorWorkerDocument

ALLOWED = ("application/pdf", "image/png", "image/jpeg")
EXTENSION = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}


@dataclass(frozen=True)
class DocumentFile:
    chunks: AsyncIterator[bytes]
    content_type: str
    name: str


class WorkerDocumentFiles:
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.storage = storage

    async def _document(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        document_id: uuid.UUID,
        contractors: set[uuid.UUID] | None,
    ) -> tuple[ContractorWorkerDocument, ContractorWorker]:
        found = (
            await self.session.execute(
                select(ContractorWorkerDocument, ContractorWorker)
                .join(
                    ContractorWorker,
                    (ContractorWorker.id == ContractorWorkerDocument.worker_id)
                    & (
                        ContractorWorker.organization_id == ContractorWorkerDocument.organization_id
                    ),
                )
                .where(
                    ContractorWorkerDocument.organization_id == org,
                    ContractorWorkerDocument.id == document_id,
                    ContractorWorkerDocument.worker_id == worker_id,
                )
                .with_for_update(of=ContractorWorkerDocument)
            )
        ).first()
        if found is None or (contractors is not None and found[1].contractor_id not in contractors):
            raise NotFoundError("Document not found.")
        return found[0], found[1]

    async def attach(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        document_id: uuid.UUID,
        upload: Upload,
        audit: Audit,
        *,
        contractors: set[uuid.UUID] | None,
    ) -> ContractorWorkerDocument:
        """Store the file. A replaced file sends the document back to HR to be verified again."""
        document, worker = await self._document(org, worker_id, document_id, contractors)
        data, _, _ = await read_bounded(upload, max_bytes=MAX_FILE_BYTES, allowed=ALLOWED)
        key = new_key(org)
        await self.storage.put(key, data)
        old_key = document.file_key
        try:
            document.file_key = key
            document.verification_status = "pending"
            document.verified_by = document.verified_at = None
            await audit(
                "Worker document uploaded",
                f"{worker.worker_code} {document.document_type}: {display_name(upload.filename)}",
                document.id,
                "worker_document",
            )
            await self.session.commit()
        except Exception:
            await self.storage.delete(key)
            raise
        if old_key:
            await self.storage.delete(old_key)
        return document

    async def remove_rejected(
        self, org: uuid.UUID, worker_id: uuid.UUID, document_id: uuid.UUID, audit: Audit
    ) -> None:
        """Delete a document HR rejected, and its file. A verified or pending document is the
        worker's record and stays."""
        document, worker = await self._document(org, worker_id, document_id, None)
        if document.verification_status != "rejected":
            raise ConflictError("Only a rejected document can be deleted.")
        key = document.file_key
        await audit(
            "Worker document deleted",
            f"{worker.worker_code} {document.document_type} (rejected)",
            document.id,
            "worker_document",
        )
        await self.session.delete(document)
        await self.session.commit()
        if key:
            await self.storage.delete(key)

    async def open(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        document_id: uuid.UUID,
        contractors: set[uuid.UUID] | None,
    ) -> DocumentFile:
        document, worker = await self._document(org, worker_id, document_id, contractors)
        if document.file_key is None or not document.file_key.startswith(f"{org}/"):
            raise NotFoundError("No file has been uploaded for this document.")
        stream = self.storage.stream(document.file_key)
        try:
            first = await anext(stream)
        except (FileNotFoundError, StopAsyncIteration):
            raise NotFoundError("The file is missing.") from None
        content_type = detect_content_type(first[:16]) or "application/octet-stream"

        async def chunks() -> AsyncIterator[bytes]:
            yield first
            async for chunk in stream:
                yield chunk

        extension = EXTENSION.get(content_type, "bin")
        name = display_name(f"{worker.worker_code}-{document.document_type}.{extension}")
        return DocumentFile(chunks(), content_type, name)
