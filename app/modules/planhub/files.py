"""Private files for planning: import workbooks, payment proofs and settlement evidence.

Same rules as the owner documents: a size limit read in small pieces, the type from the file's first
bytes (never the name or header), a server-made storage key, a virus scan before anyone can
download, and always an attachment. On top of that, every file belongs to one project and one
purpose, and an id can only be used for what its purpose says.
"""

import hashlib
import io
import uuid
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import (
    MAX_FILE_BYTES,
    FileStorage,
    PayloadTooLargeError,
    Scanner,
    UnsupportedMediaTypeError,
    detect_content_type,
    display_name,
    new_key,
)
from app.modules.auth.dependencies import ModuleCaller
from app.modules.planhub.audit import add_audit
from app.modules.planhub.idempotency import Idempotency, Stored
from app.modules.planhub.models import PlanningFile
from app.modules.planhub.support import require_project

Purpose = Literal[
    "import_xlsx",
    "payment_proof",
    "settlement_evidence",
    "dispute_evidence",
    "debt_evidence",
    "transfer_evidence",
]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ALLOWED: dict[str, frozenset[str]] = {
    "import_xlsx": frozenset({XLSX}),
    "payment_proof": frozenset({"application/pdf", "image/png", "image/jpeg"}),
    "settlement_evidence": frozenset({"application/pdf", "image/png", "image/jpeg"}),
    "dispute_evidence": frozenset({"application/pdf", "image/png", "image/jpeg"}),
    "debt_evidence": frozenset({"application/pdf", "image/png", "image/jpeg"}),
    "transfer_evidence": frozenset({"application/pdf", "image/png", "image/jpeg"}),
    "export": frozenset({XLSX, "application/pdf"}),
}
# who may put a file of this purpose in, and who may read it back
UPLOAD_PERMISSION = {
    "import_xlsx": "planning:import",
    "payment_proof": "payment_evidence:create",
    "settlement_evidence": "payment_evidence:action",
    "dispute_evidence": "collections:action",
    "debt_evidence": "fpna_debt:record",
    "transfer_evidence": "fpna_fundtransfer:create",
}
READ_PERMISSION = {
    "import_xlsx": "planning:import",
    "payment_proof": "payment_evidence:view",
    "settlement_evidence": "payment_evidence:view",
    "dispute_evidence": "collections:view",
    "debt_evidence": "fpna_debt:view",
    "transfer_evidence": "fpna_fundtransfer:view",
    "export": "planning:export",
}
MAX_ZIP_ENTRIES = 2000
MAX_UNPACKED = 60_000_000


def sniff(raw: bytes) -> str | None:
    """The real type of the file: PDF, PNG, JPEG or a workbook, from its content only."""
    simple = detect_content_type(raw[:16])
    if simple:
        return simple
    if raw[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                names = z.namelist()
                if len(names) > MAX_ZIP_ENTRIES:
                    return None
                if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                    return None
                if "[Content_Types].xml" in names and "xl/workbook.xml" in names:
                    return XLSX
        except zipfile.BadZipFile:
            return None
    return None


class PlanningFiles:
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.storage = storage
        self.idem = Idempotency(session)

    async def upload(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        raw: bytes,
        file_name: str | None,
        purpose: Purpose,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        needed = UPLOAD_PERMISSION[purpose]
        if not caller.can(needed):
            raise ForbiddenError
        if not raw:
            raise UnprocessableError("The file is empty.")
        if len(raw) > MAX_FILE_BYTES:
            raise PayloadTooLargeError
        media = sniff(raw)
        if media is None or media not in ALLOWED[purpose]:
            raise UnsupportedMediaTypeError(
                "A workbook (.xlsx) is accepted here."
                if purpose == "import_xlsx"
                else "Only PDF, PNG and JPEG files are accepted here."
            )
        digest = hashlib.sha256(raw).hexdigest()
        name = display_name(file_name)

        async def work() -> tuple[int, c.Document]:
            storage_key = new_key(org)
            await self.storage.put(storage_key, raw)
            row = PlanningFile(
                organization_id=org,
                project_id=project_id,
                purpose=purpose,
                file_name=name,
                media_type=media,
                size_bytes=len(raw),
                sha256=digest,
                storage_key=storage_key,
                uploaded_by=caller.context.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="planning_file",
                source_id=row.id,
                source_version=1,
                action="uploaded",
                detail={"purpose": purpose, "bytes": len(raw)},
            )
            return 201, c.Document(document_id=row.id, file_name=name, media_type=media)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="planning_file.upload",
            key=key,
            payload={"purpose": purpose, "sha256": digest, "name": name},
            work=work,
        )

    async def _row(self, org: uuid.UUID, project_id: uuid.UUID, file_id: uuid.UUID) -> PlanningFile:
        row = await self.session.scalar(
            select(PlanningFile).where(
                PlanningFile.id == file_id,
                PlanningFile.organization_id == org,
                PlanningFile.project_id == project_id,
            )
        )
        if row is None:
            raise NotFoundError("File not found.")
        return row

    async def _check_export_access(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        export: Any,
        uploaded_by: uuid.UUID | None,
    ) -> None:
        """The creator's own export is read while their access still covers it: the export grant,
        the grant of the report itself and, for a person limited to departments, only a file whose
        recorded departments are all still theirs (re-evaluated now, on every download). Anyone else
        also needs the download grant."""
        from app.modules.fpna.interface import export_readable

        mine = caller.context.actor_id in (export.requested_by, uploaded_by)
        if not mine and not caller.can("planning:download"):
            raise ForbiddenError
        if export.view_grant and not caller.can(export.view_grant):
            raise ForbiddenError("You no longer hold the grant this report needs.")
        if not await export_readable(
            self.session, caller, project_id, scope=export.scope, report=export.report,
            scope_recorded=export.scope_recorded, departments=export.departments,
        ):  # fmt: skip
            # Fail closed (D-09): the file holds departments outside the person's current access, or
            # was made before its departments were recorded.
            raise ForbiddenError(
                "This saved file holds departments outside your current access: "
                "prepare the report again."
            )

    async def download(
        self, caller: ModuleCaller, project_id: uuid.UUID, document_id: uuid.UUID
    ) -> tuple[PlanningFile, AsyncIterator[bytes]]:
        """Authorization is checked here, on every download, from the file's purpose."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        row = await self._row(org, project_id, document_id)
        if row.purpose not in READ_PERMISSION:
            # RC5 evidence and procurement exports are read only through the procurement file and
            # export routes, which recheck the record's own scope: never through this one.
            raise NotFoundError("File not found.")
        needed = READ_PERMISSION[row.purpose]
        if row.purpose == "export":
            # A financial planning export is read with its own grant, only until it expires, and
            # its creator may read it while still authorized. Everyone else needs the download
            # grant too.
            limit = (
                await self.session.execute(
                    text(
                        "SELECT expires_at, requested_by, report, scope, view_grant, departments,"
                        " scope_recorded FROM fpna_export_files"
                        " WHERE document_id = :d AND organization_id = :o AND project_id = :p"
                    ),
                    {"d": row.id, "o": org, "p": project_id},
                )
            ).first()
            if limit is not None:
                needed = "fpna_report:export"
                if limit.expires_at < datetime.now(UTC):
                    raise NotFoundError("The file is no longer available.")
                await self._check_export_access(caller, project_id, limit, row.uploaded_by)
        elif not caller.can("planning:download"):
            raise ForbiddenError  # only an export has a download of its own
        if not caller.can(needed):
            raise ForbiddenError
        if row.scan_status != "clean":
            raise ConflictError(
                "The file is quarantined."
                if row.scan_status == "infected"
                else "The file is still being checked. Try again shortly."
            )
        if not await self.storage.exists(row.storage_key):
            raise NotFoundError("The file is no longer stored.")
        add_audit(
            self.session,
            caller.context,
            caller.client,
            project_id=project_id,
            source_type="planning_file",
            source_id=row.id,
            source_version=1,
            action="downloaded",
            detail={"purpose": row.purpose},
        )
        await self.session.commit()
        return row, self.storage.stream(row.storage_key)

    async def read_bytes(self, row: PlanningFile) -> bytes:
        buffer = bytearray()
        async for chunk in self.storage.stream(row.storage_key):
            buffer += chunk
        return bytes(buffer)


async def claim_file(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    file_id: uuid.UUID,
    purposes: tuple[str, ...],
    *,
    resource_type: str,
    resource_id: uuid.UUID,
) -> PlanningFile:
    """Use a scanned file for one thing. It must be in this project, of the right purpose, clean,
    and not already used for something else. Evidence is never accepted unscanned."""
    row = await session.scalar(
        select(PlanningFile)
        .where(
            PlanningFile.id == file_id,
            PlanningFile.organization_id == organization_id,
            PlanningFile.project_id == project_id,
        )
        .with_for_update()
    )
    if row is None or row.purpose not in purposes:
        raise UnprocessableError("That file is not available for this use.")
    if row.scan_status != "clean":
        raise ConflictError("The file has not passed the virus scan yet.")
    if row.resource_id is not None and (row.resource_type, row.resource_id) != (
        resource_type,
        resource_id,
    ):
        raise ConflictError("That file was already used for something else.")
    row.resource_type, row.resource_id = resource_type, resource_id
    return row


async def scan_pending(
    session: AsyncSession, storage: FileStorage, scanner: Scanner, *, batch: int = 50
) -> dict[str, int]:
    """For the scheduled job: give each new file its verdict. A crash keeps finished verdicts."""
    counts = {"clean": 0, "infected": 0, "missing": 0}
    rows = await session.scalars(
        select(PlanningFile)
        .where(PlanningFile.scan_status == "pending")
        .order_by(PlanningFile.created_at)
        .limit(batch)
    )
    for row in list(rows):
        try:
            clean = await scanner.is_clean(storage.stream(row.storage_key))
        except FileNotFoundError:
            counts["missing"] += 1
            continue
        row.scan_status = "clean" if clean else "infected"
        await session.commit()
        counts[row.scan_status] += 1
    return counts
