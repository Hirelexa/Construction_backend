"""Retention for notifications, run daily by ``python -m app.cli purge-expired``."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RETENTION_DAYS = 90
BATCH = 5000
MAX_BATCHES = 200


async def purge_old_notifications(
    session: AsyncSession, *, days: int = RETENTION_DAYS, batch: int = BATCH
) -> int:
    """Delete notifications (read or not, cleared or not) older than ``days``, in bounded batches.

    For a scheduled job: it runs outside any organization, so it needs a database role that sees
    every one (the owner role or a superuser), like the other purge commands.
    """
    total = 0
    for _ in range(MAX_BATCHES):
        result = await session.execute(
            text(
                "DELETE FROM notifications WHERE id IN (SELECT id FROM notifications "
                "WHERE created_at < clock_timestamp() - make_interval(days => :days) "
                "LIMIT :batch)"
            ),
            {"days": days, "batch": batch},
        )
        await session.commit()
        done = int(result.rowcount or 0)  # type: ignore[attr-defined]
        total += done
        if done < batch:
            break
    return total
