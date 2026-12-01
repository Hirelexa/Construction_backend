"""Documents: upload, replace, delete and download, behind one service.

Uploaded files are untrusted (docs/OWNERS_REQUIREMENTS.md sections 6 and 10): a size limit, the type
from the first bytes, a key the server generates, a SHA-256, a virus scan before any download, and
no inline display. The controllers never touch storage; this service is the only caller.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.file_links import FileLinkOut, issue_link, streamed
from app.core.files import FileStorage, Upload, display_name, new_key, read_bounded
from app.db.tenancy import bind_tenant
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.owners.common import audit
from app.modules.owners.errors import DocumentNotReadyError
from app.modules.owners.links import DocumentLinks
from app.modules.owners.models import (
    CONTENT_TYPES,
    KYC_DOC_TYPES,
    LIBRARY_DOC_TYPES,
    MAX_FILE_BYTES,
    MEDIA_DOC_TYPES,
    Document,
)
from app.modules.owners.projection import document_out
from app.modules.owners.repository import OwnersRepository
from app.modules.owners.schemas import DocumentLink, DocumentOut, KeysetPage
from app.modules.projects.interface import project_exists

_BOOKING_ONLY = ("agreement_signed", "sale_deed")
# The project files that may be fetched by a short-lived direct link: sales material and the
# Inventory drawings and layouts. Everything else (agreements, the RERA document, any other type
# that is added later) streams through the API. An allow-list, so a new type is private by default.
LINKABLE_DOC_TYPES = (
    "brochure",
    "cost_sheet",
    "application_form",
    "project_plan",
    "floor_plan",
    "unit_plan",
    *MEDIA_DOC_TYPES,
)

__all__ = ["DocumentService", "Upload"]


class DocumentService:
    def __init__(
        self, session: AsyncSession, storage: FileStorage, links: DocumentLinks | None = None
    ) -> None:
        self.session = session
        self.repo = OwnersRepository(session)
        self.storage = storage
        self.links = links

    # --- reads ------------------------------------------------------------------------------

    async def list_documents(
        self,
        ctx: AuthContext,
        *,
        customer_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        history: bool,
        cursor: str | None,
        limit: int,
    ) -> KeysetPage[DocumentOut]:
        if customer_id is None and booking_id is None:
            raise UnprocessableError("Give a customer_id or a booking_id.")
        docs, next_cursor = await self.repo.page_documents(
            ctx.organization.id,
            customer_id=customer_id,
            booking_id=booking_id,
            history=history,
            cursor=cursor,
            limit=limit,
        )
        return KeysetPage[DocumentOut](
            items=[document_out(d) for d in docs], next_cursor=next_cursor
        )

    async def _servable(self, org: uuid.UUID, document_id: uuid.UUID) -> Document:
        doc = await self.repo.get_document(org, document_id)
        if doc is None or doc.deleted_at is not None:
            raise NotFoundError("Document not found.")
        if doc.scan_status != "clean":
            raise DocumentNotReadyError(
                "The file is quarantined." if doc.scan_status == "infected" else None
            )
        if not await self.storage.exists(doc.storage_key):
            raise NotFoundError("The file is no longer stored.")
        return doc

    async def _audit_kyc(
        self, ctx: AuthContext, client: ClientInfo, doc: Document, action: str
    ) -> None:
        if doc.doc_type in KYC_DOC_TYPES:
            await audit(
                self.session,
                ctx,
                client,
                action,
                target_type="document",
                target_id=doc.id,
                detail=doc.doc_type,
            )
            await self.session.commit()

    async def download(
        self, ctx: AuthContext, client: ClientInfo, document_id: uuid.UUID
    ) -> tuple[Document, AsyncIterator[bytes]]:
        doc = await self._servable(ctx.organization.id, document_id)
        await self._audit_kyc(ctx, client, doc, "KYC document downloaded")
        return doc, self.storage.stream(doc.storage_key)

    async def create_link(
        self, ctx: AuthContext, client: ClientInfo, document_id: uuid.UUID
    ) -> DocumentLink:
        """A short-lived signed link, for a browser download without the bearer token.

        The permission is checked and the KYC download audited here, when the link is made.
        """
        if self.links is None:  # pragma: no cover - wired by the router
            raise RuntimeError("document links are not configured")
        doc = await self._servable(ctx.organization.id, document_id)
        token, expires_at = self.links.issue(ctx.organization.id, doc.id)
        await self._audit_kyc(ctx, client, doc, "KYC document link created")
        return DocumentLink(path=f"/api/v1/document-links/{token}", expires_at=expires_at)

    async def download_by_link(self, token: str) -> tuple[Document, AsyncIterator[bytes]]:
        if self.links is None:  # pragma: no cover - wired by the router
            raise RuntimeError("document links are not configured")
        org, document_id = self.links.verify(token)
        await bind_tenant(self.session, org)  # no signed-in user: the link names the tenant
        doc = await self._servable(org, document_id)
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
        project_id: uuid.UUID | None = None,
        tower_id: uuid.UUID | None = None,
        unit_id: uuid.UUID | None = None,
        description: str | None = None,
    ) -> Document:
        """Validate, write the file and add the row. The caller audits and commits."""
        org = ctx.organization.id
        if project_id is not None:
            if customer_id is not None or booking_id is not None:
                raise UnprocessableError("A project file has no customer or booking.")
            if doc_type not in (*LIBRARY_DOC_TYPES, *MEDIA_DOC_TYPES, "other"):
                raise UnprocessableError("This type of document does not belong to a project.")
            if not await project_exists(self.session, org, project_id):
                raise NotFoundError("Project not found.")
            if tower_id is not None and not await self._tower_of(org, project_id, tower_id):
                raise NotFoundError("Tower not found.")
            if unit_id is not None and not await self._unit_of(org, project_id, unit_id):
                raise NotFoundError("Flat not found.")
        elif tower_id is not None or unit_id is not None:
            raise UnprocessableError("A tower or flat is only given for a project file.")
        elif doc_type in (*LIBRARY_DOC_TYPES, *MEDIA_DOC_TYPES):
            raise UnprocessableError("This type of document belongs to a project.")
        elif customer_id is None and booking_id is None:
            raise UnprocessableError("A document belongs to a customer or a booking.")
        if doc_type in KYC_DOC_TYPES and customer_id is None:
            raise UnprocessableError("KYC documents belong to a customer.")
        if doc_type in _BOOKING_ONLY and booking_id is None:
            raise UnprocessableError("This type of document belongs to a booking.")
        if customer_id is not None and await self.repo.get_customer(org, customer_id) is None:
            raise NotFoundError("Customer not found.")
        if booking_id is not None and await self.repo.get_booking(org, None, booking_id) is None:
            raise NotFoundError("Booking not found.")

        data, content_type, sha256 = await read_bounded(
            upload, max_bytes=MAX_FILE_BYTES, allowed=CONTENT_TYPES
        )
        key = new_key(org)
        await self.storage.put(key, data)
        doc = Document(
            organization_id=org,
            customer_id=customer_id,
            booking_id=booking_id,
            project_id=project_id,
            tower_id=tower_id,
            unit_id=unit_id,
            description=description,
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
            project_id=old.project_id,
            tower_id=old.tower_id,
            unit_id=old.unit_id,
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

    # --- the files a project keeps: for the sales team, and the media of the Inventory page ----

    async def _tower_of(self, org: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID) -> bool:
        """Raw SQL on purpose: the inventory module's internals are not this module's business."""
        found = await self.session.scalar(
            text("SELECT 1 FROM towers WHERE id = :t AND project_id = :p AND organization_id = :o"),
            {"t": tower_id, "p": project_id, "o": org},
        )
        return found is not None

    async def _unit_of(self, org: uuid.UUID, project_id: uuid.UUID, unit_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            text("SELECT 1 FROM units WHERE id = :u AND project_id = :p AND organization_id = :o"),
            {"u": unit_id, "p": project_id, "o": org},
        )
        return found is not None

    async def list_project_documents(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        media: bool,
        cursor: str | None,
        limit: int,
        kinds: Sequence[str] | None = None,
        unit_id: uuid.UUID | None = None,
    ) -> KeysetPage[DocumentOut]:
        """The sales team's files, or (``media``) the drawings and layouts of the Inventory page."""
        if not await project_exists(self.session, ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        docs, next_cursor = await self.repo.page_documents(
            ctx.organization.id,
            customer_id=None,
            booking_id=None,
            project_id=project_id,
            types=(kinds or MEDIA_DOC_TYPES) if media else None,
            not_types=None if media else MEDIA_DOC_TYPES,
            unit_id=unit_id,
            history=False,
            cursor=cursor,
            limit=limit,
        )
        return KeysetPage[DocumentOut](
            items=[document_out(d) for d in docs], next_cursor=next_cursor
        )

    async def upload_project_document(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        upload: Upload,
        *,
        doc_type: str,
        media: bool,
        tower_id: uuid.UUID | None = None,
        unit_id: uuid.UUID | None = None,
        description: str | None = None,
    ) -> DocumentOut:
        description = (description or "").strip() or None
        if (doc_type == "media_other") != (description is not None):
            raise UnprocessableError(
                "Describe an other picture; a description is only for that type."
            )
        if description is not None and len(description) > 500:
            raise UnprocessableError("The description is longer than 500 characters.")
        if media and (doc_type == "drawing") != (unit_id is not None):
            raise UnprocessableError(
                "A drawing belongs to a flat; a site or parking layout belongs to the project."
            )
        if (doc_type in MEDIA_DOC_TYPES) != media:
            raise UnprocessableError(
                "Choose a drawing or a layout here."
                if media
                else "Drawings and layouts are added from the Inventory page."
            )
        doc = await self.store(
            ctx,
            upload,
            doc_type=doc_type,
            customer_id=None,
            booking_id=None,
            project_id=project_id,
            tower_id=tower_id,
            unit_id=unit_id,
            description=description,
        )
        await audit(
            self.session,
            ctx,
            client,
            "Project document uploaded",
            target_type="document",
            target_id=doc.id,
            detail=f"{doc.doc_type}, {doc.size_bytes} bytes",
        )
        await self.session.commit()
        return document_out(doc)

    async def _of_project(
        self, ctx: AuthContext, project_id: uuid.UUID, document_id: uuid.UUID, *, media: bool
    ) -> Document:
        """The document, only when it is one of this project's files of this kind (else 404)."""
        doc = await self.repo.get_document(ctx.organization.id, document_id)
        if (
            doc is None
            or doc.deleted_at is not None
            or doc.project_id != project_id
            or (doc.doc_type in MEDIA_DOC_TYPES) != media
        ):
            raise NotFoundError("Document not found.")
        return doc

    async def download_project_document(
        self, ctx: AuthContext, project_id: uuid.UUID, document_id: uuid.UUID, *, media: bool
    ) -> tuple[Document, AsyncIterator[bytes]]:
        await self._of_project(ctx, project_id, document_id, media=media)
        doc = await self._servable(ctx.organization.id, document_id)
        return doc, self.storage.stream(doc.storage_key)

    async def link_project_document(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        media: bool,
        ttl_seconds: int,
    ) -> FileLinkOut:
        """How the browser may fetch one project file: a short-lived direct link for the kinds
        on ``LINKABLE_DOC_TYPES``, otherwise the answer to stream it through the API. The same
        checks as the download (this project's file, not deleted, virus scan clean, stored)."""
        await self._of_project(ctx, project_id, document_id, media=media)
        doc = await self._servable(ctx.organization.id, document_id)
        if doc.doc_type not in LINKABLE_DOC_TYPES:
            return streamed(doc.file_name, doc.content_type)
        return await issue_link(
            self.storage,
            doc.storage_key,
            file_name=doc.file_name,
            content_type=doc.content_type,
            ttl_seconds=ttl_seconds,
        )

    async def delete_project_document(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        media: bool,
    ) -> None:
        await self._of_project(ctx, project_id, document_id, media=media)
        await self.delete(ctx, client, document_id)
