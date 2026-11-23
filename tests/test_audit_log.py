"""The audit log is append-only, enforced by the database even for a superuser."""

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import AuditLog
from app.modules.auth.service import IdentityService
from tests.support import SYSTEM


@pytest.fixture
async def entry(identity: IdentityService, session: AsyncSession) -> AuditLog:
    await identity.create_organization("Acme Builders", SYSTEM)
    return (await session.scalars(select(AuditLog))).first() or AuditLog()


async def test_entries_can_be_appended(entry: AuditLog) -> None:
    assert entry.action == "Created organization"
    assert entry.created_at is not None


async def test_an_entry_cannot_be_updated(session: AsyncSession, entry: AuditLog) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        await session.execute(
            text("update audit_log set detail = 'edited' where id = :id"), {"id": entry.id}
        )


async def test_an_entry_cannot_be_deleted(session: AsyncSession, entry: AuditLog) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        await session.execute(text("delete from audit_log where id = :id"), {"id": entry.id})


async def test_the_table_cannot_be_truncated(session: AsyncSession, entry: AuditLog) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        await session.execute(text("truncate audit_log"))


async def test_a_rolled_back_change_leaves_no_audit_entry(
    identity: IdentityService, session: AsyncSession
) -> None:
    """The entry is written in the same transaction as the change it records."""
    before = len((await session.scalars(select(AuditLog))).all())
    nested = await session.begin_nested()
    await identity.record_audit(
        SYSTEM, organization_id=None, category="Security", action="Will be rolled back"
    )
    await nested.rollback()
    after = len((await session.scalars(select(AuditLog))).all())
    assert after == before


async def test_long_detail_is_cut_to_fit_the_column(
    identity: IdentityService, session: AsyncSession
) -> None:
    await identity.record_audit(
        SYSTEM, organization_id=None, category="Security", action="Long", detail="x" * 5000
    )
    stored = await session.scalar(select(AuditLog.detail).where(AuditLog.action == "Long"))
    assert stored is not None
    assert len(stored) == 500


async def test_the_category_must_be_a_known_one(
    identity: IdentityService, session: AsyncSession
) -> None:
    with pytest.raises(DBAPIError, match="ck_audit_log_category"):
        await identity.record_audit(SYSTEM, organization_id=None, category="Gossip", action="Nope")
