"""Document jobs for the existing scheduler: virus scan and purge, both in bounded batches.

Run from cron or Task Scheduler (no in-process timer):

- ``python -m app.cli scan-documents`` sends each pending file to ClamAV (``clamd``, INSTREAM) and
  marks it ``clean`` or ``infected``. An infected file stays quarantined: it is never served.
- ``python -m app.cli purge-documents`` removes the files of documents deleted more than
  ``PURGE_AFTER_DAYS`` ago, and their rows when nothing points at them.

Like ``purge-expired``, these run outside any tenant, so the database role must see every
organization (the owner with BYPASSRLS, or a superuser).
"""

import asyncio
import struct
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.owners.repository import OwnersRepository
from app.modules.owners.storage import FileStorage

BATCH = 100
PURGE_AFTER_DAYS = 30
_CLAMD_CHUNK = 64 * 1024


class Scanner(Protocol):
    async def is_clean(self, chunks: "AsyncChunks") -> bool: ...


class AsyncChunks(Protocol):
    def __aiter__(self) -> "AsyncChunks": ...
    async def __anext__(self) -> bytes: ...


class ClamdScanner:
    """ClamAV over TCP using the INSTREAM command. The verdict ends in ``OK`` or ``FOUND``."""

    def __init__(self, host: str, port: int, timeout: float = 60.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    async def is_clean(self, chunks: AsyncChunks) -> bool:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timeout
        )
        try:
            writer.write(b"zINSTREAM\0")
            async for chunk in chunks:
                for start in range(0, len(chunk), _CLAMD_CHUNK):
                    piece = chunk[start : start + _CLAMD_CHUNK]
                    writer.write(struct.pack("!L", len(piece)) + piece)
                    await writer.drain()
            writer.write(struct.pack("!L", 0))
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(4096), self.timeout)
        finally:
            writer.close()
            await writer.wait_closed()
        verdict = reply.rstrip(b"\0").strip()
        if verdict.endswith(b"OK"):
            return True
        if verdict.endswith(b"FOUND"):
            return False
        raise RuntimeError("Unexpected reply from clamd")


class TrustAllScanner:
    """Local development only: marks every file clean. The CLI refuses it outside local/test."""

    async def is_clean(self, chunks: AsyncChunks) -> bool:
        async for _ in chunks:
            pass
        return True


async def scan_pending(
    session: AsyncSession, storage: FileStorage, scanner: Scanner, *, batch: int = BATCH
) -> dict[str, int]:
    repo = OwnersRepository(session)
    counts = {"clean": 0, "infected": 0, "missing": 0}
    for row in await repo.documents_to_scan(batch):
        try:
            clean = await scanner.is_clean(storage.stream(row.storage_key))  # type: ignore[arg-type]
        except FileNotFoundError:
            counts["missing"] += 1
            continue
        status = "clean" if clean else "infected"
        await repo.set_scan_status(row.id, status)
        await session.commit()  # one file at a time, so a crash keeps the finished verdicts
        counts[status] += 1
    return counts


_PURGE = text(
    """
    DELETE FROM documents d
    WHERE d.id IN (
      SELECT id FROM documents
      WHERE deleted_at < clock_timestamp() - make_interval(days => :days)
      ORDER BY deleted_at
      LIMIT :batch
    )
    AND NOT EXISTS (SELECT 1 FROM documents o WHERE o.replaced_by = d.id)
    AND NOT EXISTS (SELECT 1 FROM contracts c WHERE c.signed_document_id = d.id)
    RETURNING d.storage_key
    """
)


async def purge_deleted(session: AsyncSession, storage: FileStorage, *, batch: int = BATCH) -> int:
    """Remove rows (and then files) of documents deleted long ago. Returns how many went."""
    result = await session.execute(_PURGE, {"days": PURGE_AFTER_DAYS, "batch": batch})
    keys = [row[0] for row in result]
    await session.commit()
    for key in keys:  # after the commit: a lost file is harmless, a dangling row is not
        await storage.delete(key)
    return len(keys)
