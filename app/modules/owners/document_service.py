"""Documents: upload, replace, delete and download, behind one service.

Uploaded files are untrusted (docs/OWNERS_REQUIREMENTS.md sections 6 and 10): a size limit, the type
from the first bytes, a key the server generates, a SHA-256, a virus scan before any download, and
no inline display. The controllers never touch storage; this service is the only caller.
"""

import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.owners.common import audit
from app.modules.owners.errors import (
    DocumentNotReadyError,
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
)
from app.modules.owners.files import MAX_FILE_BYTES, detect_content_type, display_name
from app.modules.owners.models import KYC_DOC_TYPES, Document
from app.modules.owners.projection import document_out
from app.modules.owners.repository import OwnersRepository
from app.modules.owners.schemas import DocumentOut
from app.modules.owners.storage import CHUNK, FileStorage, new_key

_BOOKING_ONLY = ("agreement_signed", "sale_deed")


class Upload(Protocol):
    """The part of an uploaded file the service needs (Starlette's ``UploadFile`` fits)."""

    filename: str | None

    async def read(self, size: int = -1, /) -> bytes: ...


async def read_bounded(upload: Upload) -> tuple[bytes, str, str]:
    """The whole file (at most 10 MB), its content type from its first bytes, and its SHA-256.

    Reads in small pieces and stops as soon as the limit is passed, so an oversized upload is
    rejected early and never held in memory.
    """
    buffer = bytearray()
    digest = hashlib.sha256()
    while chunk := await upload.read(CHUNK):
        buffer += chunk
        if len(buffer) > MAX_FILE_BYTES:
            raise PayloadTooLargeError
        digest.update(chunk)
    if not buffer:
        raise UnprocessableError("The file is empty.")
    content_type = detect_content_type(bytes(buffer[:16]))
    if content_type is None:
        raise UnsupportedMediaTypeError
    return bytes(buffer), content_type, digest.hexdigest()


class DocumentService:
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.repo = OwnersRepository(session)
        self.storage = storage

    # --- reads ------------------------------------------------------------------------------

    async def list_documents(
        self,
        ctx: AuthContext,
        *,
        customer_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        history: bool,
    ) -> list[DocumentOut]:
        if customer_id is None and booking_id is None:
            raise UnprocessableError("Give a customer_id or a booking_id.")
        docs = await self.repo.list_documents(
            ctx.organization.id, customer_id=customer_id, booking_id=booking_id, history=history
        )
        return [document_out(d) for d in docs]

    async def download(
        self, ctx: AuthContext, client: ClientInfo, document_id: uuid.UUID
    ) -> tuple[Document, AsyncIterator[bytes]]:
        doc = await self.repo.get_document(ctx.organization.id, document_id)
        if doc is None or doc.deleted_at is not None:
            raise NotFoundError("Document not found.")
        if doc.scan_status != "clean":
            raise DocumentNotReadyError(
                "The file is quarantined." if doc.scan_status == "infected" else None
            )
        if doc.doc_type in KYC_DOC_TYPES:
            await audit(
                self.session,
                ctx,
                client,
                "KYC document downloaded",
                target_type="document",
                target_id=doc.id,
                detail=f"{doc.doc_type} of customer {doc.customer_id}",
            )
            await self.session.commit()
        return doc, self.storage.stream(doc.storage_key)

    # --- writes -----------------------------------------------------------------------------

    async def store(
        self,
        ctx: AuthContext,
        upload: Upload,
        *,
        doc_type: str,
        customer_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        contract_id: uuid.UUID | None = None,
    ) -> Document:
        """Validate, write the file and add the row. The caller audits and commits."""
        org = ctx.organization.id
        if customer_id is None and booking_id is None:
            raise UnprocessableError("A document belongs to a customer or a booking.")
        if doc_type in KYC_DOC_TYPES and customer_id is None:
            raise UnprocessableError("KYC documents belong to a customer.")
        if doc_type in _BOOKING_ONLY and booking_id is None:
            raise UnprocessableError("This type of document belongs to a booking.")
        if customer_id is not None and await self.repo.get_customer(org, customer_id) is None:
            raise NotFoundError("Customer not found.")
        if booking_id is not None and await self.repo.get_booking(org, None, booking_id) is None:
            raise NotFoundError("Booking not found.")

        data, content_type, sha256 = await read_bounded(upload)
        key = new_key(org)
        await self.storage.put(key, data)
        doc = Document(
            organization_id=org,
            customer_id=customer_id,
            booking_id=booking_id,
            contract_id=contract_id,
            doc_type=doc_type,
            file_name=display_name(upload.filename),
            content_type=content_type,
            size_bytes=len(data),
            sha256=sha256,
            storage_key=key,
            uploaded_by=ctx.user.id,
        )
        try:
            async with self.session.begin_nested():
                await self.repo.add_document(doc)
        except IntegrityError:
            await self.storage.delete(key)
            raise
        return doc

    async def upload(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        upload: Upload,
        *,
        doc_type: str,
        customer_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
    ) -> DocumentOut:
        doc = await self.store(
            ctx, upload, doc_type=doc_type, customer_id=customer_id, booking_id=booking_id
        )
        await audit(
            self.session,
            ctx,
            client,
            "Document uploaded",
            target_type="document",
            target_id=doc.id,
            detail=f"{doc.doc_type}, {doc.size_bytes} bytes",
        )
        await self.session.commit()
        return document_out(doc)

    async def replace(
        self, ctx: AuthContext, client: ClientInfo, document_id: uuid.UUID, upload: Upload
    ) -> DocumentOut:
        old = await self.repo.get_document(ctx.organization.id, document_id, lock=True)
        if old is None or old.deleted_at is not None:
            raise NotFoundError("Document not found.")
        if old.replaced_by is not None:
            raise ConflictError("This document was already replaced by a newer one.")
        new = await self.store(
            ctx,
            upload,
            doc_type=old.doc_type,
            customer_id=old.customer_id,
            booking_id=old.booking_id,
            contract_id=old.contract_id,
        )
        old.replaced_by = new.id  # the old row and its file stay until purged
        await self.session.flush()
        await audit(
            self.session,
            ctx,
            client,
            "Document replaced",
            target_type="document",
            target_id=new.id,
            detail=f"{new.doc_type} replaced document {old.id}",
        )
        await self.session.commit()
        return document_out(new)

    async def delete(self, ctx: AuthContext, client: ClientInfo, document_id: uuid.UUID) -> None:
        doc = await self.repo.get_document(ctx.organization.id, document_id, lock=True)
        if doc is None or doc.deleted_at is not None:
            raise NotFoundError("Document not found.")
        if await self.repo.is_signed_copy(ctx.organization.id, doc.id):
            raise ConflictError("The signed copy of a contract cannot be deleted.")
        doc.deleted_at = datetime.now(UTC)  # a bounded job removes the file later
        await self.session.flush()
        await audit(
            self.session,
            ctx,
            client,
            "Document deleted",
            target_type="document",
            target_id=doc.id,
            detail=doc.doc_type,
        )
        await self.session.commit()
