# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Planning's outbox consumers: each event once, newest version wins, a burst makes one job."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.outbox import OutboxProcessor, emit_domain_event
from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, key, ok
from tests.test_forecast_api import TODAY, recalc_body, rig, run  # noqa: F401


async def deliver(
    session: AsyncSession,
    app_role: AppRole,
    fin: fs.Fin,
    event_type: str,
    entity: str,
    version: int,
) -> uuid.UUID:
    async with inv.tamper(session, app_role):
        row = await emit_domain_event(
            session,
            organization_id=uuid.UUID(fin.org),
            project_id=uuid.UUID(fin.project),
            event_type=event_type,
            entity_type="booking",
            entity_id=uuid.UUID(entity),
            payload={"version": version},
        )
        assert row is not None
        await session.flush()
        event_id = row.id
        await OutboxProcessor(session).process_batch(project_id=uuid.UUID(fin.project))
    return event_id


async def ledger(session: AsyncSession, app_role: AppRole, event: uuid.UUID) -> list[str]:
    async with inv.tamper(session, app_role):
        rows = await session.execute(
            text(
                "select consumer || ':' || state from planning_event_ledger where event_id = :e order by 1"
            ),
            {"e": event},
        )
        return [r[0] for r in rows]


async def jobs(session: AsyncSession, app_role: AppRole, fin: fs.Fin) -> int:
    async with inv.tamper(session, app_role):
        return int(
            await session.scalar(
                text(
                    "select count(*) from forecast_jobs where project_id = :p and status = 'queued'"
                ),
                {"p": fin.project},
            )
            or 0
        )


async def test_a_booking_replaces_its_plan_line_once_and_a_late_older_event_is_ignored(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r: dict[str, Any] = await rig(api, session, app_role)
    fin = r["fin"]
    await run(api, session, app_role, r)  # a forecast exists, so there is something to refresh
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    first = await deliver(session, app_role, fin, "booking.changed", booking, 2)
    assert await ledger(session, app_role, first) == ["planning.booking:processed"]
    async with inv.tamper(session, app_role):
        links = await session.scalar(
            text("select count(*) from sales_plan_fulfilments where booking_id = :b"),
            {"b": booking},
        )
    assert links == 1  # the booking now replaces its own assumption
    assert await jobs(session, app_role, fin) == 1  # and the forecast is queued for a fresh run
    # An older version of the same booking, arriving late, changes nothing.
    late = await deliver(session, app_role, fin, "booking.changed", booking, 1)
    assert await ledger(session, app_role, late) == ["planning.booking:ignored"]
    # A burst of cash changes still waits as one job.
    for n in range(3):
        await deliver(session, app_role, fin, "planning.changed", str(uuid.uuid4()), n + 1)
    assert await jobs(session, app_role, fin) == 1
    async with inv.tamper(session, app_role):
        await process_pending(session)
    assert await jobs(session, app_role, fin) == 0


async def test_the_same_event_delivered_twice_is_handled_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r: dict[str, Any] = await rig(api, session, app_role)
    fin = r["fin"]
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    event = await deliver(session, app_role, fin, "booking.changed", booking, 1)
    async with inv.tamper(
        session, app_role
    ):  # the processor delivers it again (a lost acknowledgement)
        await session.execute(
            text(
                "update crm_domain_events_outbox set status = 'pending', next_attempt_at = now() where id = :e"
            ),
            {"e": event},
        )
        await OutboxProcessor(session).process_batch(project_id=uuid.UUID(fin.project))
        count = await session.scalar(
            text("select count(*) from planning_event_ledger where event_id = :e"), {"e": event}
        )
    assert count == 1
    _ = call, ok, key, ADMIN
