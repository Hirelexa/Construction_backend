# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The forecast module's public interface for other modules."""

import uuid
from datetime import date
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


async def refresh_forecasts(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """Something a forecast depends on changed: queue a fresh run of the latest forecast of each
    scenario, for today. A run already waiting with the same inputs is reused, so a burst of
    changes costs one job. Returns how many jobs were queued."""
    import hashlib
    import json

    from sqlalchemy import func, select, text
    from sqlalchemy.dialects.postgresql import distinct_on
    from sqlalchemy.exc import IntegrityError

    from app.modules.forecast.models import CashflowForecast, ForecastJob

    today = await session.scalar(
        text(
            "SELECT (now() AT TIME ZONE timezone)::date FROM projects WHERE id = :p AND organization_id = :o"
        ),
        {"p": project_id, "o": organization_id},
    )
    if today is None:
        return 0
    latest = await session.scalars(
        select(CashflowForecast)
        .where(
            CashflowForecast.organization_id == organization_id,
            CashflowForecast.project_id == project_id,
        )
        .ext(distinct_on(CashflowForecast.scenario_id))
        .order_by(
            CashflowForecast.scenario_id,
            CashflowForecast.job_sequence.desc(),
            CashflowForecast.computed_at.desc(),
        )
    )
    queued = 0
    for f in latest:
        params = {
            "sales_plan_id": str(f.sales_plan_id),
            "as_of": today.isoformat(),
            "date_from": f.date_from.isoformat(),
            "date_to": f.date_to.isoformat(),
            "grain": f.grain,
            "reserve": f"{f.reserve:.2f}",
            "opening_source_id": str(f.opening_source_id),
            "currency": f.currency,
            "scenario_id": str(f.scenario_id),
        }
        coalesce = hashlib.sha256(
            json.dumps([str(project_id), f.scenario_version, params], sort_keys=True).encode()
        ).hexdigest()
        waiting = await session.scalar(
            select(ForecastJob.id).where(
                ForecastJob.project_id == project_id,
                ForecastJob.coalesce_key == coalesce,
                ForecastJob.status.in_(("queued", "running")),
            )
        )
        if waiting is not None:
            continue
        sequence = await session.scalar(
            select(func.coalesce(func.max(ForecastJob.sequence), 0) + 1).where(
                ForecastJob.project_id == project_id
            )
        )
        try:
            async with session.begin_nested():
                session.add(
                    ForecastJob(
                        organization_id=organization_id,
                        project_id=project_id,
                        coalesce_key=coalesce,
                        scenario_id=f.scenario_id,
                        scenario_version=f.scenario_version,
                        params=params,
                        sequence=int(sequence or 1),
                        requested_by=None,
                    )
                )
                await session.flush()
        except IntegrityError:
            continue  # another processor queued the same run a moment ago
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
