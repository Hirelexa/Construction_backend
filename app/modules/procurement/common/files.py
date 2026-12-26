# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""RC5 evidence on the existing private planning storage (``planning_files``).

Same rules as every planning file: a bounded read, the type from the bytes only, a server-made key,
a virus scan before anyone may read or use it, always an attachment, never a public URL or a local
path. RC5 purposes are stored as ``rc5_<purpose>``; a file belongs to one project and one purpose and
is readable by whoever may read the record it is attached to, or by its uploader until attached.
"""

import hashlib
import uuid
from collections.abc import Iterable

from fastapi import UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, UnprocessableError
from app.core.files import (
    MAX_FILE_BYTES,
    FileStorage,
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
    content_disposition,
    display_name,
    new_key,
    read_bounded,
)
from app.modules.planhub.files import sniff
from app.modules.planhub.models import PlanningFile
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.errors import HiddenError
from app.modules.procurement.contract import Rc5Evidence

PURPOSES = ("vendor", "quote", "order", "receipt", "inspection", "invoice", "payment", "other")
ALLOWED = frozenset({"application/pdf", "image/png", "image/jpeg"})
SCAN = {"pending": "pending", "clean": "clean", "infected": "rejected"}


def stored_purpose(purpose: str) -> str:
    return f"rc5_{purpose}"


def evidence(row: PlanningFile) -> Rc5Evidence:
    return Rc5Evidence(
        id=row.id,
        name=row.file_name,
        purpose=row.purpose.removeprefix("rc5_"),
        scan=SCAN.get(row.scan_status, "failed"),
        uploaded_at=row.created_at,
    )


async def read_upload(file: UploadFile) -> tuple[bytes, str]:
    """The whole file (bounded read) and its real type, from its bytes only."""
    raw, _, _ = await read_bounded(file, max_bytes=MAX_FILE_BYTES, allowed=ALLOWED)
    if not raw:
        raise UnprocessableError("The file is empty.")
    if len(raw) > MAX_FILE_BYTES:
        raise PayloadTooLargeError
    media = sniff(raw)
    if media is None or media not in ALLOWED:
        raise UnsupportedMediaTypeError("Only PDF, PNG and JPEG files are accepted here.")
    return raw, media


async def save(
    session: AsyncSession,
    storage: FileStorage,
    rc: Rc5Caller,
    raw: bytes,
    media: str,
    name: str | None,
    purpose: str,
) -> PlanningFile:
    key = new_key(rc.organization_id)
    await storage.put(key, raw)
    row = PlanningFile(
        organization_id=rc.organization_id,
        project_id=rc.project_id,
        purpose=stored_purpose(purpose),
        file_name=display_name(name),
        media_type=media,
        size_bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        storage_key=key,
        uploaded_by=rc.actor_id,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return row


async def load(session: AsyncSession, rc: Rc5Caller, file_id: uuid.UUID) -> PlanningFile:
    row = await session.scalar(
        select(PlanningFile).where(
            PlanningFile.id == file_id,
            PlanningFile.organization_id == rc.organization_id,
            PlanningFile.project_id == rc.project_id,
            PlanningFile.purpose.startswith("rc5_"),
        )
    )
    if row is None:
        raise HiddenError
    return row


async def claim_evidence(
    session: AsyncSession,
    rc: Rc5Caller,
    file_ids: Iterable[uuid.UUID],
    *,
    purposes: tuple[str, ...],
    kind: str,
    record_id: uuid.UUID,
) -> list[PlanningFile]:
    """Attach evidence to one record: in this project, an RC5 purpose listed, scanned clean, and not
    attached to another record. Revisions of the same record keep their files. Locked."""
    wanted = list(dict.fromkeys(file_ids))
    if not wanted:
        return []
    rows = list(
        await session.scalars(
            select(PlanningFile)
            .where(
                PlanningFile.id.in_(wanted),
                PlanningFile.organization_id == rc.organization_id,
                PlanningFile.project_id == rc.project_id,
            )
            .order_by(PlanningFile.id)
            .with_for_update()
        )
    )
    if len(rows) != len(wanted):
        raise UnprocessableError("A file is not available for this use.")
    allowed = {stored_purpose(p) for p in purposes}
    resource = f"procurement_{kind}"
    for row in rows:
        if row.purpose not in allowed:
            raise UnprocessableError("A file was uploaded for a different purpose.")
        if row.scan_status != "clean":
            raise ConflictError("A file has not passed the virus scan.")
        if row.resource_id is not None and (row.resource_type, row.resource_id) != (
            resource,
            record_id,
        ):
            raise ConflictError("A file is already attached to another record.")
        row.resource_type, row.resource_id = resource, record_id
    return rows


def download(row: PlanningFile, raw: bytes) -> Response:
    return Response(
        content=raw,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": content_disposition("attachment", row.file_name),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
