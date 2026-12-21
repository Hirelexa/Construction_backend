"""Sales targets and receivables: the monthly view of how a project sells and collects.

Per tower and month: the target (units to sell, and the average price per sq ft aimed for), the
units not sold the month before (added to this month's target), the units sold and their value,
and whether the target is still achievable with the flats left. Per month: the money expected (at
booking, on work completion, and the rest) against the money received.

``rollup`` is pure, so the carrying forward can be tested on its own; the service reads the rows.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.sales.base import SalesBase
from app.modules.sales.models import SalesTarget
from app.modules.sales.schemas import (
    ReceivableRow,
    TargetCell,
    TargetReport,
    TargetReportRow,
    TargetsOut,
    TargetsSave,
    TargetTower,
)

MAX_MONTHS = 24


def month_start(value: str) -> date:
    """``2026-12`` as the first day of that month."""
    try:
        year, month = (int(part) for part in value.split("-"))
        return date(year, month, 1)
    except (ValueError, TypeError) as exc:
        raise UnprocessableError("A month is written as YYYY-MM.") from exc


def add_months(start: date, n: int) -> date:
    index = start.year * 12 + start.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def label(month: date) -> str:
    return f"{month:%Y-%m}"


@dataclass(frozen=True)
class Sold:
    units: int
    value: Decimal  # the agreement values (what the buyers pay, GST included)
    flat_value: Decimal  # the flats' own price (before parking, charges and GST)
    area: Decimal  # the saleable area sold, for the average price per sq ft


@dataclass(frozen=True)
class TowerMonth:
    tower_id: uuid.UUID
    month: date
    target: int
    target_avg_price: Decimal | None
    carried_in: int
    effective: int
    sold: Sold
    shortfall: int
    available: int  # flats of the tower not yet sold when the month starts
    cumulative_units: int
    cumulative_value: Decimal

    @property
    def not_achievable(self) -> bool:
        return self.effective > self.available


NONE_SOLD = Sold(0, Decimal(0), Decimal(0), Decimal(0))


def rollup(
    *,
    towers: Sequence[tuple[uuid.UUID, int]],  # (tower, how many flats it has)
    first: date,  # the first month to work out (the earliest target or the first shown)
    last: date,  # the last month to work out
    targets: dict[tuple[uuid.UUID, date], tuple[int, Decimal | None]],
    sold: dict[tuple[uuid.UUID, date], Sold],
    sold_before: dict[uuid.UUID, Sold],  # everything sold before ``first``
) -> list[TowerMonth]:
    """Month by month per tower: units not sold are added to the next month's target."""
    out: list[TowerMonth] = []
    for tower, flats in towers:
        before = sold_before.get(tower, NONE_SOLD)
        carried = 0
        units, value = before.units, before.value
        month = first
        while month <= last:
            target, avg = targets.get((tower, month), (0, None))
            got = sold.get((tower, month), NONE_SOLD)
            effective = target + carried
            shortfall = max(0, effective - got.units)
            out.append(
                TowerMonth(
                    tower_id=tower, month=month, target=target, target_avg_price=avg,
                    carried_in=carried, effective=effective, sold=got, shortfall=shortfall,
                    available=max(0, flats - units), cumulative_units=units + got.units,
                    cumulative_value=value + got.value,
                )
            )  # fmt: skip
            units, value = units + got.units, value + got.value
            carried = shortfall
            month = add_months(month, 1)
    return out


def _avg(flat_value: Decimal, area: Decimal) -> Decimal | None:
    return (flat_value / area).quantize(Decimal("0.01")) if area else None


def _row(tower_id: uuid.UUID | None, m: TowerMonth | None, parts: Iterable[TowerMonth]) -> Any:
    items = list(parts)
    sold = Sold(
        sum(i.sold.units for i in items),
        sum((i.sold.value for i in items), Decimal(0)),
        sum((i.sold.flat_value for i in items), Decimal(0)),
        sum((i.sold.area for i in items), Decimal(0)),
    )
    effective = sum(i.effective for i in items)
    return TargetReportRow(
        tower_id=tower_id,
        month=label(items[0].month),
        target=sum(i.target for i in items),
        target_avg_price=m.target_avg_price if m else None,
        carried_in=sum(i.carried_in for i in items),
        effective_target=effective,
        sold=sold.units,
        shortfall=sum(i.shortfall for i in items),
        sale_value=sold.value,
        avg_price=_avg(sold.flat_value, sold.area),
        available=sum(i.available for i in items),
        not_achievable=any(i.not_achievable for i in items),
        cumulative_sold=sum(i.cumulative_units for i in items),
        cumulative_value=sum((i.cumulative_value for i in items), Decimal(0)),
    )


class TargetsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def towers(self, org: uuid.UUID, project: uuid.UUID) -> list[Any]:
        rows = await self.session.execute(
            text(
                "SELECT t.id, t.name,"
                " (SELECT count(*) FROM units u WHERE u.tower_id = t.id) AS flats"
                " FROM towers t WHERE t.project_id = :p AND t.organization_id = :o"
                " ORDER BY t.sort_order, t.name"
            ),
            {"p": project, "o": org},
        )
        return list(rows.all())

    async def targets(
        self, org: uuid.UUID, project: uuid.UUID, start: date | None, end: date
    ) -> list[SalesTarget]:
        stmt = select(SalesTarget).where(
            SalesTarget.organization_id == org,
            SalesTarget.project_id == project,
            SalesTarget.month < end,
        )
        if start is not None:
            stmt = stmt.where(SalesTarget.month >= start)
        return list((await self.session.scalars(stmt)).all())

    async def first_target(self, org: uuid.UUID, project: uuid.UUID) -> date | None:
        found = await self.session.scalar(
            text(
                "SELECT min(month) FROM sales_targets"
                " WHERE project_id = :p AND organization_id = :o"
            ),
            {"p": project, "o": org},
        )
        return found  # type: ignore[no-any-return]

    async def sold(self, org: uuid.UUID, project: uuid.UUID, end: date) -> list[Any]:
        """Live bookings before ``end`` per tower and month: units, value, flat price, area."""
        rows = await self.session.execute(
            text(
                "SELECT u.tower_id, date_trunc('month', b.booked_on)::date AS month,"
                " count(*) AS units, sum(b.agreement_value) AS value,"
                " sum(b.base_price + b.floor_rise_amount + b.view_charge_amount"
                "     - b.discount_amount) AS flat_value,"
                " sum(u.saleable_area) AS area"
                " FROM bookings b JOIN units u ON u.id = b.unit_id"
                " WHERE b.project_id = :p AND b.organization_id = :o"
                " AND b.status <> 'cancelled' AND b.booked_on < :end"
                " GROUP BY 1, 2"
            ),
            {"p": project, "o": org, "end": end},
        )
        return list(rows.all())

    async def expected(
        self, org: uuid.UUID, project: uuid.UUID, tower: uuid.UUID | None
    ) -> list[Any]:
        """The money the live bookings are to pay, by kind and month (None: no date yet). An
        instalment already demanded counts its invoice (with GST); one still to come counts its
        amount plus the booking's GST, due when its stage is expected or its date falls."""
        rows = await self.session.execute(
            text(
                """
                WITH live AS (
                  SELECT b.id, b.booked_on, coalesce(b.gst_rate, 0) AS gst
                    FROM bookings b JOIN units u ON u.id = b.unit_id
                   WHERE b.project_id = :p AND b.organization_id = :o AND b.status <> 'cancelled'
                     AND (CAST(:t AS uuid) IS NULL OR u.tower_id = CAST(:t AS uuid))
                )
                SELECT CASE m.trigger WHEN 'on_booking' THEN 'booking'
                                      WHEN 'on_stage' THEN 'work' ELSE 'other' END AS kind,
                       date_trunc('month', coalesce(
                         i.due_date,
                         CASE WHEN m.trigger = 'on_stage' THEN m.expected_on
                              ELSE coalesce(m.due_date, l.booked_on + m.due_in_days) END
                       ))::date AS month,
                       sum(coalesce(i.total_amount, round(m.amount * (1 + l.gst / 100), 2)))
                         AS amount
                  FROM booking_milestones m
                  JOIN live l ON l.id = m.booking_id
                  LEFT JOIN invoices i ON i.milestone_id = m.id AND i.voided_at IS NULL
                 GROUP BY 1, 2
                UNION ALL
                SELECT 'other', date_trunc('month', i.due_date)::date, sum(i.total_amount)
                  FROM invoices i JOIN live l ON l.id = i.booking_id
                 WHERE i.milestone_id IS NULL AND i.voided_at IS NULL
                 GROUP BY 1, 2
                """
            ),
            {"p": project, "o": org, "t": tower},
        )
        return list(rows.all())

    async def received(
        self, org: uuid.UUID, project: uuid.UUID, tower: uuid.UUID | None
    ) -> list[Any]:
        """The money the live bookings have paid, by month. The same bookings as ``expected``: a
        cancelled one is owed nothing more, so its payments must not hide what the others owe."""
        rows = await self.session.execute(
            text(
                "SELECT date_trunc('month', pay.received_on)::date AS month,"
                " sum(pay.amount) AS amount"
                " FROM payments pay JOIN bookings b ON b.id = pay.booking_id"
                " JOIN units u ON u.id = b.unit_id"
                " WHERE pay.project_id = :p AND pay.organization_id = :o"
                " AND pay.status = 'recorded' AND b.status <> 'cancelled'"
                " AND (CAST(:t AS uuid) IS NULL OR u.tower_id = CAST(:t AS uuid))"
                " GROUP BY 1"
            ),
            {"p": project, "o": org, "t": tower},
        )
        return list(rows.all())

    async def managed(
        self, org: uuid.UUID, project: uuid.UUID, cells: set[tuple[uuid.UUID, date]]
    ) -> list[tuple[uuid.UUID, date]]:
        """Which of these tower-months belong to an active sales plan."""
        if not cells:
            return []
        rows = await self.session.execute(
            text(
                "SELECT tower_id, month FROM sales_targets WHERE organization_id = :o"
                " AND project_id = :p AND plan_id IS NOT NULL AND month >= :a AND month <= :z"
            ),
            {
                "o": org,
                "p": project,
                "a": min(m for _, m in cells),
                "z": max(m for _, m in cells),
            },
        )
        return [(r.tower_id, r.month) for r in rows if (r.tower_id, r.month) in cells]

    async def save(self, rows: list[dict[str, Any]], clear: list[tuple[uuid.UUID, date]]) -> None:
        if rows:
            stmt = insert(SalesTarget).values(rows)
            stmt = stmt.on_conflict_do_update(
                constraint="uq_sales_targets_tower_id_month",
                set_={
                    "target_units": stmt.excluded.target_units,
                    "avg_price": stmt.excluded.avg_price,
                    "updated_by": stmt.excluded.updated_by,
                    "updated_at": text("now()"),
                },
            )
            await self.session.execute(stmt)
        for tower, month in clear:
            await self.session.execute(
                delete(SalesTarget).where(SalesTarget.tower_id == tower, SalesTarget.month == month)
            )


class TargetService(SalesBase):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.targets_repo = TargetsRepository(session)

    @staticmethod
    def _window(start: str, months: int) -> tuple[date, date]:
        if not 1 <= months <= MAX_MONTHS:
            raise UnprocessableError(f"Show 1 to {MAX_MONTHS} months.")
        first = month_start(start)
        return first, add_months(first, months)

    async def _towers(self, org: uuid.UUID, project_id: uuid.UUID) -> list[Any]:
        return await self.targets_repo.towers(org, project_id)

    async def get_targets(
        self, ctx: AuthContext, project_id: uuid.UUID, start: str, months: int
    ) -> TargetsOut:
        org = await self._project(ctx, project_id)
        first, end = self._window(start, months)
        towers = await self._towers(org, project_id)
        found = await self.targets_repo.targets(org, project_id, first, end)
        return TargetsOut(
            months=[label(add_months(first, i)) for i in range(months)],
            towers=[TargetTower(id=t.id, name=t.name, flats=t.flats) for t in towers],
            cells=[
                TargetCell(
                    tower_id=t.tower_id,
                    month=label(t.month),
                    target_units=t.target_units,
                    avg_price=t.avg_price,
                )
                for t in found
            ],
        )

    async def save_targets(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: TargetsSave
    ) -> TargetsOut:
        org = await self._project(ctx, project_id)
        towers = {t.id for t in await self._towers(org, project_id)}
        rows: list[dict[str, Any]] = []
        clear: list[tuple[uuid.UUID, date]] = []
        seen: set[tuple[uuid.UUID, date]] = set()
        for cell in data.items:
            if cell.tower_id not in towers:
                raise UnprocessableError("A tower is not in this project.")
            month = month_start(cell.month)
            if (cell.tower_id, month) in seen:
                raise UnprocessableError("A tower and month are given twice.")
            seen.add((cell.tower_id, month))
            if cell.target_units == 0 and cell.avg_price is None:
                clear.append((cell.tower_id, month))  # nothing set: no row
                continue
            rows.append(
                {
                    "id": uuid.uuid4(), "organization_id": org, "project_id": project_id,
                    "tower_id": cell.tower_id, "month": month, "target_units": cell.target_units,
                    "avg_price": cell.avg_price, "updated_by": ctx.user.id,
                }
            )  # fmt: skip
        managed = await self.targets_repo.managed(org, project_id, seen)
        if managed:
            raise ConflictError(
                f"{len(managed)} of these months belong to an active sales plan. Revise the plan "
                "instead of editing its published targets."
            )
        await self.targets_repo.save(rows, clear)
        await self._audit(
            ctx, client, "Sales targets saved", f"{len(rows)} set, {len(clear)} cleared",
            project_id, "project",
        )  # fmt: skip
        await self.session.commit()
        months = sorted(seen)
        start = label(months[0][1]) if months else label(datetime.now(UTC).date())
        return await self.get_targets(ctx, project_id, start, 12)

    async def report(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        start: str,
        months: int,
        tower_id: uuid.UUID | None = None,
    ) -> TargetReport:
        org = await self._project(ctx, project_id)
        shown_first, end = self._window(start, months)
        last = add_months(end, -1)
        towers = await self._towers(org, project_id)
        if tower_id is not None and tower_id not in {t.id for t in towers}:
            raise UnprocessableError("The tower is not in this project.")
        picked = [t for t in towers if tower_id is None or t.id == tower_id]
        earliest = await self.targets_repo.first_target(org, project_id)
        first = min(earliest, shown_first) if earliest else shown_first

        targets = {
            (t.tower_id, t.month): (t.target_units, t.avg_price)
            for t in await self.targets_repo.targets(org, project_id, None, end)
        }
        sold: dict[tuple[uuid.UUID, date], Sold] = {}
        sold_before: dict[uuid.UUID, Sold] = defaultdict(lambda: NONE_SOLD)
        for r in await self.targets_repo.sold(org, project_id, end):
            month_sold = Sold(
                int(r.units),
                Decimal(r.value or 0),
                Decimal(r.flat_value or 0),
                Decimal(r.area or 0),
            )
            if r.month < first:
                b = sold_before[r.tower_id]
                sold_before[r.tower_id] = Sold(
                    b.units + month_sold.units,
                    b.value + month_sold.value,
                    b.flat_value + month_sold.flat_value,
                    b.area + month_sold.area,
                )
            else:
                sold[(r.tower_id, r.month)] = month_sold
        cells = rollup(
            towers=[(t.id, int(t.flats)) for t in picked], first=first, last=last,
            targets=targets, sold=sold, sold_before=dict(sold_before),
        )  # fmt: skip
        shown = [c for c in cells if c.month >= shown_first]
        rows = [_row(c.tower_id, c, [c]) for c in shown]
        by_month: dict[date, list[TowerMonth]] = defaultdict(list)
        for c in shown:
            by_month[c.month].append(c)
        totals = [_row(None, None, by_month[m]) for m in sorted(by_month)]

        # Receivables: expected by kind and month against received, with running totals.
        expected: dict[date | None, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
        for r in await self.targets_repo.expected(org, project_id, tower_id):
            expected[r.month][r.kind] += Decimal(r.amount or 0)
        received = {
            r.month: Decimal(r.amount or 0)
            for r in await self.targets_repo.received(org, project_id, tower_id)
        }
        unscheduled = sum(expected.pop(None, {}).values(), Decimal(0))
        cum_expected = sum(
            (sum(v.values(), Decimal(0)) for m, v in expected.items() if m and m < shown_first),
            Decimal(0),
        )
        cum_received = sum((v for m, v in received.items() if m < shown_first), Decimal(0))
        receivables: list[ReceivableRow] = []
        for i in range(months):
            m = add_months(shown_first, i)
            kinds = expected.get(m, {})
            total = sum(kinds.values(), Decimal(0))
            got = received.get(m, Decimal(0))
            cum_expected += total
            cum_received += got
            receivables.append(
                ReceivableRow(
                    month=label(m), expected_booking=kinds.get("booking", Decimal(0)),
                    expected_work=kinds.get("work", Decimal(0)),
                    expected_other=kinds.get("other", Decimal(0)), expected_total=total,
                    received=got, cumulative_expected=cum_expected,
                    cumulative_received=cum_received, outstanding=cum_expected - cum_received,
                )
            )  # fmt: skip
        return TargetReport(
            months=[label(add_months(shown_first, i)) for i in range(months)],
            towers=[TargetTower(id=t.id, name=t.name, flats=t.flats) for t in picked],
            rows=rows,
            totals=totals,
            receivables=receivables,
            unscheduled_work=unscheduled,
        )
