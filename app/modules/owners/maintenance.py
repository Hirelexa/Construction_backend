"""Document jobs for the existing scheduler: virus scan and purge, both in bounded batches.

Run from cron or Task Scheduler (no in-process timer):

- ``python -m app.cli scan-documents`` sends each pending file to ClamAV (``clamd``, INSTREAM) and
  marks it ``clean`` or ``infected``. An infected file stays quarantined: it is never served.
- ``python -m app.cli purge-documents`` removes the files of documents deleted more than
  ``PURGE_AFTER_DAYS`` ago, and their rows when nothing points at them.

Like ``purge-expired``, these run outside any tenant, so the database role must see every
organization (the owner with BYPASSRLS, or a superuser).
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.files import FileStorage, Scanner
from app.modules.owners.repository import OwnersRepository

BATCH = 100
PURGE_AFTER_DAYS = 30


async def scan_pending(
    session: AsyncSession, storage: FileStorage, scanner: Scanner, *, batch: int = BATCH
) -> dict[str, int]:
    repo = OwnersRepository(session)
    counts = {"clean": 0, "infected": 0, "missing": 0}
    for row in await repo.documents_to_scan(batch):
        try:
            clean = await scanner.is_clean(storage.stream(row.storage_key))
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
