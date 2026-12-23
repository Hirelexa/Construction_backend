# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The forecast module's public interface for other modules."""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


async def forecast_table(
    session: AsyncSession,
    caller: Any,
    project_id: uuid.UUID,
    kind: str,
    forecast_id: uuid.UUID,
    date_from: date,
    date_to: date,
    tower_id: uuid.UUID | None,
) -> Any:
    """The periods of a forecast (``cashflow``) or its expected customer receipts
    (``collections``), within the dates asked for."""
    from app.core.tables import Table
    from app.modules.forecast.service import ForecastService

    service = ForecastService(session)
    if kind == "cashflow":
        f = await service.get_forecast(caller, project_id, forecast_id)
        rows = [
            [p.start.isoformat(), p.end.isoformat(), p.opening, p.booking, p.aos, p.clp,
             p.other_receipts, p.financing_in, p.total_in, p.total_out, p.net, p.closing, p.available, p.gap]
            for p in f.periods
            if date_from <= p.start < date_to
        ]  # fmt: skip
        return Table(
            "Cash flow",
            ["From", "To", "Opening", "Booking", "AOS", "CLP", "Other receipts", "Financing", "Total in",
             "Total out", "Net", "Closing", "Available", "Gap"],
            rows,
            notes=["A blank figure is unknown, not zero."],
        )  # fmt: skip
    out: list[list[Any]] = []
    cursor: str | None = None
    while True:
        page = await service.list_entries(
            caller, project_id, forecast_id, cursor=cursor, limit=100, tower_id=tower_id,
            receipts_only=True,
        )  # fmt: skip
        out += [
            [e.stage, e.basis, (e.actual_on or e.expected_on or "").__str__(), e.amount, e.remaining,
             e.explanation]
            for e in page.items
            if (e.actual_on or e.expected_on) is None or date_from <= (e.actual_on or e.expected_on) < date_to  # type: ignore[operator]
        ]  # fmt: skip
        cursor = page.next_cursor
        if cursor is None or len(out) >= 5000:
            break
    return Table(
        "Expected collections", ["Stage", "Basis", "Date", "Amount", "Remaining", "Why"], out
    )


def is_rolling(as_of: date, computed_at: datetime, timezone: str) -> bool:
    """A forecast asked for the day it was worked out follows the calendar: recalculated later, it is
    for that later day. One asked for any other day (a past cutoff, a planned future one) is pinned:
    its cutoff is the request, never the day it happens to be recalculated."""
    from zoneinfo import ZoneInfo

    return as_of == computed_at.astimezone(ZoneInfo(timezone)).date()


async def project_zone(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> str | None:
    from sqlalchemy import text

    zone = await session.scalar(
        text("SELECT timezone FROM projects WHERE id = :p AND organization_id = :o"),
        {"p": project_id, "o": organization_id},
    )
    return str(zone) if zone is not None else None


async def queue_forecast_job(
    session: AsyncSession,
    f: Any,
    *,
    as_of: date,
    trigger: str,
    requested_by: uuid.UUID | None = None,
) -> bool:
    """Ask for the forecast ``f`` again at ``as_of`` (the job follows ``f``). A run already waiting
    with the same inputs is reused. Returns whether a job was queued."""
    import hashlib
    import json

    from sqlalchemy import func, select
    from sqlalchemy.exc import IntegrityError

    from app.modules.forecast.models import ForecastJob

    params = {
        "sales_plan_id": str(f.sales_plan_id),
        "as_of": as_of.isoformat(),
        "date_from": f.date_from.isoformat(),
        "date_to": f.date_to.isoformat(),
        "grain": f.grain,
        "reserve": f"{f.reserve:.2f}",
        "opening_source_id": str(f.opening_source_id),
        "currency": f.currency,
        "scenario_id": str(f.scenario_id),
    }
    coalesce = hashlib.sha256(
        json.dumps([str(f.project_id), f.scenario_version, params], sort_keys=True).encode()
    ).hexdigest()
    waiting = await session.scalar(
        select(ForecastJob.id).where(
            ForecastJob.project_id == f.project_id,
            ForecastJob.coalesce_key == coalesce,
            ForecastJob.status.in_(("queued", "running")),
        )
    )
    if waiting is not None:
        return False
    sequence = await session.scalar(
        select(func.coalesce(func.max(ForecastJob.sequence), 0) + 1).where(
            ForecastJob.project_id == f.project_id
        )
    )
    try:
        async with session.begin_nested():
            session.add(
                ForecastJob(
                    organization_id=f.organization_id,
                    project_id=f.project_id,
                    coalesce_key=coalesce,
                    scenario_id=f.scenario_id,
                    scenario_version=f.scenario_version,
                    params=params,
                    sequence=int(sequence or 1),
                    requested_by=requested_by,
                    trigger=trigger,
                    parent_id=f.id,
                )
            )
            await session.flush()
    except IntegrityError:
        return False  # another processor queued the same run a moment ago
    return True


async def refresh_forecasts(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    today: date | None = None,
) -> int:
    """Something a forecast depends on changed: queue a fresh run of the latest forecast of each
    scenario and each kind. A rolling forecast is worked out again for today; a pinned (historical)
    one keeps its own as-of date, so the same cutoff, scenario and records give the same figures on any
    day, and a new snapshot is made beside the old one (which is never changed). A run already waiting
    with the same inputs is reused, so a burst of changes costs one job. ``today`` is for tests.
    Returns how many jobs were queued."""

    from sqlalchemy import select, text

    from app.modules.forecast.models import CashflowForecast

    zone = await session.scalar(
        text("SELECT timezone FROM projects WHERE id = :p AND organization_id = :o"),
        {"p": project_id, "o": organization_id},
    )
    if zone is None:
        return 0
    if today is None:
        today = await session.scalar(text("SELECT (now() AT TIME ZONE :z)::date"), {"z": zone})
    assert today is not None  # noqa: S101 - the query always answers
    recent = await session.scalars(
        select(CashflowForecast)
        .where(
            CashflowForecast.organization_id == organization_id,
            CashflowForecast.project_id == project_id,
        )
        .order_by(
            CashflowForecast.job_sequence.desc(),
            CashflowForecast.computed_at.desc(),
            CashflowForecast.id.desc(),
        )
        .limit(200)
    )
    latest: dict[tuple[uuid.UUID, str], CashflowForecast] = {}
    for f in recent:
        kind = "rolling" if is_rolling(f.as_of, f.computed_at, zone) else f"pinned:{f.as_of}"
        latest.setdefault((f.scenario_id, kind), f)
    queued = 0
    for (_scenario, kind), f in list(latest.items())[:20]:
        as_of = today if kind == "rolling" else f.as_of
        if await queue_forecast_job(session, f, as_of=as_of, trigger="automatic"):
            queued += 1
    await session.flush()
    return queued


async def opening_anchor(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    date_from: date,
) -> tuple[Any, Any, str | None]:
    """The reconciled balance a cash figure starts from, the day it is true from, and why not."""
    from app.modules.forecast.sources import anchor

    return await anchor(session, organization_id, project_id, source_id, date_from)
