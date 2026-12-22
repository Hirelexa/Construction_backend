# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""RC3 additions to collections and refunds (additive to RC2; the RC2 operations are unchanged).

* refund links: which customer, booking, flat and original receipt a refund request belongs to
  (RC2's Refund carries only the settlement and payment ids);
* dispute documents: files that back a customer's dispute of a demand, attached to its follow-up.
  They are private, type-sniffed and scanned like every planning file and are never a receipt.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.files import FileStorage
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.rcv_models import CollectionFollowup
from app.modules.planhub.audit import add_audit
from app.modules.planhub.files import PlanningFiles
from app.modules.planhub.idempotency import Stored
from app.modules.planhub.support import require_project


class Rc3(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RefundLink(Rc3):
    refund_id: uuid.UUID
    status: str
    amount: Decimal
    currency: str
    settlement_id: uuid.UUID
    booking_id: uuid.UUID
    customer_name: str
    unit_id: uuid.UUID | None
    unit_number: str | None
    payment_id: uuid.UUID
    receipt_number: str
    payment_amount: Decimal
    received_on: date


class RefundLinkPage(Rc3):
    items: list[RefundLink]
    next_cursor: str | None


class DisputeDocument(Rc3):
    document_id: uuid.UUID
    file_name: str
    media_type: str
    size_bytes: int
    scan_status: str
    uploaded_by: uuid.UUID | None
    uploaded_at: datetime


class DisputeDocumentPage(Rc3):
    followup_id: uuid.UUID
    items: list[DisputeDocument]


FOLLOWUP = "collection_followup"


class Rc3Finance:
    def __init__(self, session: AsyncSession, storage: FileStorage | None = None) -> None:
        self.session = session
        self.storage = storage

    async def refund_links(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        refund_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        payment_id: uuid.UUID | None,
    ) -> RefundLinkPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        after = decode_cursor(cursor, 1)
        params: dict[str, Any] = {"o": org, "p": project_id, "n": limit + 1}
        where = ""
        for name, value, column in (
            ("r", refund_id, "r.id"),
            ("b", booking_id, "s.booking_id"),
            ("pay", payment_id, "r.payment_id"),
        ):
            if value is not None:
                where += f" AND {column} = :{name}"
                params[name] = value
        if after:
            try:
                params["after"] = uuid.UUID(after[0])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            where += " AND r.id > :after"
        rows = list(
            await self.session.execute(
                text(
                    "SELECT r.id, r.status, r.amount, r.currency, r.settlement_id, s.booking_id,"
                    " b.buyer_name, b.unit_id, u.number AS unit_number, r.payment_id,"
                    " pay.receipt_number, pay.amount AS payment_amount, pay.received_on"
                    " FROM refund_requests r"
                    " JOIN cancellation_settlements s ON s.id = r.settlement_id AND s.organization_id = r.organization_id"
                    " JOIN bookings b ON b.id = s.booking_id AND b.organization_id = r.organization_id"
                    " JOIN payments pay ON pay.id = r.payment_id AND pay.organization_id = r.organization_id"
                    " LEFT JOIN units u ON u.id = b.unit_id AND u.organization_id = r.organization_id"
                    " WHERE r.organization_id = :o AND r.project_id = :p"
                    + where
                    + " ORDER BY r.id LIMIT :n"
                ),
                params,
            )
        )
        page = rows[:limit]
        return RefundLinkPage(
            items=[
                RefundLink(
                    refund_id=r.id,
                    status=r.status,
                    amount=r.amount,
                    currency=r.currency,
                    settlement_id=r.settlement_id,
                    booking_id=r.booking_id,
                    customer_name=r.buyer_name,
                    unit_id=r.unit_id,
                    unit_number=r.unit_number,
                    payment_id=r.payment_id,
                    receipt_number=r.receipt_number,
                    payment_amount=r.payment_amount,
                    received_on=r.received_on,
                )
                for r in page
            ],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def _followup(
        self, org: uuid.UUID, project_id: uuid.UUID, followup_id: uuid.UUID
    ) -> CollectionFollowup:
        row = await self.session.get(CollectionFollowup, followup_id)
        if row is None or row.organization_id != org or row.project_id != project_id:
            raise NotFoundError("Follow-up not found.")
        return row

    async def dispute_documents(
        self, caller: ModuleCaller, project_id: uuid.UUID, followup_id: uuid.UUID
    ) -> DisputeDocumentPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        await self._followup(org, project_id, followup_id)
        rows = await self.session.execute(
            text(
                "SELECT id, file_name, media_type, size_bytes, scan_status, uploaded_by, created_at"
                " FROM planning_files WHERE organization_id = :o AND project_id = :p"
                " AND purpose = 'dispute_evidence' AND resource_type = :t AND resource_id = :f"
                " ORDER BY created_at, id LIMIT 100"
            ),
            {"o": org, "p": project_id, "t": FOLLOWUP, "f": followup_id},
        )
        return DisputeDocumentPage(
            followup_id=followup_id,
            items=[
                DisputeDocument(
                    document_id=r.id,
                    file_name=r.file_name,
                    media_type=r.media_type,
                    size_bytes=r.size_bytes,
                    scan_status=r.scan_status,
                    uploaded_by=r.uploaded_by,
                    uploaded_at=r.created_at,
                )
                for r in rows
            ],
        )

    async def attach_dispute_document(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        followup_id: uuid.UUID,
        raw: bytes,
        file_name: str | None,
        key: str | None,
    ) -> Stored:
        """Store the file (checked and scanned like any planning file) and tie it to the follow-up."""
        if self.storage is None:  # pragma: no cover - the router always passes it
            raise RuntimeError("storage is required")
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        followup = await self._followup(org, project_id, followup_id)
        if followup.status == "resolved":
            raise ConflictError("The follow-up is resolved; open a new one to add documents.")
        stored = await PlanningFiles(self.session, self.storage).upload(
            caller, project_id, raw, file_name, "dispute_evidence", key
        )
        document_id = uuid.UUID(str(stored.body["document_id"]))
        await self.session.execute(
            text(
                "UPDATE planning_files SET resource_type = :t, resource_id = :f"
                " WHERE id = :i AND organization_id = :o AND resource_id IS NULL"
            ),
            {"t": FOLLOWUP, "f": followup_id, "i": document_id, "o": org},
        )
        if not stored.replayed:
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="collection_followup",
                source_id=followup_id,
                source_version=followup.version,
                action="document_added",
                detail={"document_id": str(document_id)},
            )
        await self.session.flush()
        return stored
