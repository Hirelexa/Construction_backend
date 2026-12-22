# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""RC3 additions to the cash flow forecast (additive to RC2): outflows by stage of commitment,
forecast runs (the audit history), and the consolidated forecast of all projects.

Everything here reads a forecast that was already worked out; nothing is recalculated or written.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.forecast.models import ForecastSettings
from app.modules.forecast.outflows import MISSING, OUTFLOW_SOURCES
from app.modules.planhub.interface import (
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    require_project,
)

CATEGORIES = ("planned", "committed", "certified", "approved", "scheduled", "overdue", "actual")
# which feed (source status) each kind of record belongs to
FEED = {
    "contractor_invoice": "contractor_bills",
    "contractor_payment": "contractor_bills",
    "contractor_retention": "contractor_bills",
    "labour_cost": "site_labour",
    "payroll_run": "payroll",
    "salary_structure": "payroll",
    "expense": "expenses",
    "marketing_spend": "marketing_spend",
    "marketing_plan": "marketing_budget",
    "refund_request": "refunds",
    "loan_interest": "loan_interest",
}
MAX_PROJECTS = 200


class Rc3(BaseModel):
    model_config = ConfigDict(extra="forbid")


def two(value: Decimal) -> str:
    return f"{value:.2f}"


class CategoryAmounts(Rc3):
    planned: str
    committed: str
    certified: str
    approved: str
    scheduled: str
    overdue: str
    actual: str


class OutflowSource(Rc3):
    source_type: str
    feed: str | None
    stage: str
    in_range: CategoryAmounts
    unscheduled: str
    outside_range: str
    entries: int


class FeedStatus(Rc3):
    source: str
    status: str
    reason: str | None
    dependency_missing: bool


class Measures(Rc3):
    opening: str | None
    actual_in: str
    expected_in: str
    actual_out: str
    committed_out: str
    projected_out: str
    unscheduled_out: str
    closing: str | None
    reconciles: bool


class Shortage(Rc3):
    first_breach: date | None
    peak_gap: str | None
    minimum_available: str | None


class OutflowSummary(Rc3):
    forecast_id: uuid.UUID
    project_id: uuid.UUID
    completeness: str
    missing_dependencies: list[str]
    partial_sources: list[str]
    feeds: list[FeedStatus]
    sources: list[OutflowSource]
    totals: CategoryAmounts
    measures: Measures
    shortage: Shortage


class OutflowEntry(Rc3):
    id: uuid.UUID
    source_type: str
    source_id: uuid.UUID
    source_version: int
    stage: str
    category: str | None
    basis: str
    amount: str
    remaining: str
    contract_due_on: date | None
    expected_on: date | None
    actual_on: date | None
    explanation: str


class OutflowEntryPage(Rc3):
    items: list[OutflowEntry]
    next_cursor: str | None


class ForecastRun(Rc3):
    forecast_id: uuid.UUID
    scenario_id: uuid.UUID
    computed_at: datetime
    as_of: date
    job_sequence: int
    completeness: str | None
    total_in: str | None
    total_out: str | None
    closing: str | None
    stale: bool


class ForecastRunPage(Rc3):
    items: list[ForecastRun]
    next_cursor: str | None


class ConsolidatedProject(Rc3):
    project_id: uuid.UUID
    project_name: str
    forecast_id: uuid.UUID
    computed_at: datetime
    completeness: str | None
    stale: bool
    opening: str | None
    total_in: str | None
    total_out: str | None
    closing: str | None
    first_breach: date | None


class ConsolidatedPeriod(Rc3):
    start: date
    end: date
    projects: int
    opening: str | None
    total_in: str | None
    total_out: str | None
    net: str | None
    closing: str | None
    incomplete: bool


class Consolidated(Rc3):
    scenario_kind: str
    grain: str | None
    completeness: str
    projects: list[ConsolidatedProject]
    without_forecast: list[uuid.UUID]
    different_grain: list[uuid.UUID]
    periods: list[ConsolidatedPeriod]


class Rc3Forecast:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _forecast(self, org: uuid.UUID, project_id: uuid.UUID, fid: uuid.UUID) -> Any:
        row = (
            await self.session.execute(
                text(
                    "SELECT id, project_id, date_from, date_to, summary, totals, periods, source_status"
                    " FROM cashflow_forecasts WHERE id = :f AND project_id = :p AND organization_id = :o"
                ),
                {"f": fid, "p": project_id, "o": org},
            )
        ).first()
        if row is None:
            raise NotFoundError("Forecast not found.")
        return row

    async def outflows(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID
    ) -> OutflowSummary:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        f = await self._forecast(org, project_id, fid)
        rows = (
            await self.session.execute(
                text(
                    "SELECT source_type, stage, direction, category, basis, actual_on, amount"
                    " FROM forecast_entries WHERE forecast_id = :f AND organization_id = :o"
                ),
                {"f": fid, "o": org},
            )
        ).all()
        zero = Decimal(0)
        per: dict[tuple[str, str], dict[str, Decimal]] = {}
        entries: dict[tuple[str, str], int] = {}
        totals = {c: zero for c in CATEGORIES}
        actual_in = expected_in = zero
        for r in rows:
            amount = Decimal(r.amount)
            in_range = r.basis == "expected" or (
                r.basis == "actual"
                and r.actual_on is not None
                and f.date_from <= r.actual_on < f.date_to
            )
            if r.direction == "in":
                if in_range:
                    if r.basis == "actual":
                        actual_in += amount
                    else:
                        expected_in += amount
                continue
            key = (r.source_type, r.stage)
            bucket = per.setdefault(
                key, {**{c: zero for c in CATEGORIES}, "unscheduled": zero, "outside_range": zero}
            )
            entries[key] = entries.get(key, 0) + 1
            if r.basis in ("unscheduled", "outside_range"):
                bucket[r.basis] += amount
            elif in_range:
                bucket[r.category or "planned"] += amount
                totals[r.category or "planned"] += amount
        sources = [
            OutflowSource(
                source_type=st,
                feed=FEED.get(st),
                stage=stage,
                in_range=CategoryAmounts(**{c: two(b[c]) for c in CATEGORIES}),
                unscheduled=two(b["unscheduled"]),
                outside_range=two(b["outside_range"]),
                entries=entries[(st, stage)],
            )
            for (st, stage), b in sorted(per.items())
        ]
        missing_names = {m[0] for m in MISSING} | {"loan_repayments"}
        feeds = [
            FeedStatus(
                source=s["source"],
                status=s["status"],
                reason=s.get("reason"),
                dependency_missing=s["status"] == "missing"
                and s["source"] in missing_names | set(OUTFLOW_SOURCES),
            )
            for s in f.source_status
            if s["source"] in OUTFLOW_SOURCES
        ]
        committed = sum(
            (totals[c] for c in ("committed", "certified", "approved", "scheduled", "overdue")),
            zero,
        )
        periods = f.periods
        opening = periods[0]["opening"] if periods else None
        closing = periods[-1]["closing"] if periods else None
        t = f.totals
        reconciles = False
        if (
            opening is not None
            and closing is not None
            and t.get("total_in") is not None
            and t.get("total_out") is not None
        ):
            reconciles = Decimal(opening) + Decimal(t["total_in"]) - Decimal(
                t["total_out"]
            ) == Decimal(closing)
        s = f.summary
        return OutflowSummary(
            forecast_id=f.id,
            project_id=f.project_id,
            completeness=s.get("completeness", "unknown"),
            missing_dependencies=s.get("missing_dependencies", []),
            partial_sources=s.get("partial_sources", []),
            feeds=feeds,
            sources=sources,
            totals=CategoryAmounts(**{c: two(v) for c, v in totals.items()}),
            measures=Measures(
                opening=opening,
                actual_in=two(actual_in),
                expected_in=two(expected_in),
                actual_out=two(totals["actual"]),
                committed_out=two(committed),
                projected_out=two(totals["planned"]),
                unscheduled_out=t.get("unscheduled_out", "0.00"),
                closing=closing,
                reconciles=reconciles,
            ),
            shortage=Shortage(
                first_breach=date.fromisoformat(s["first_breach"])
                if s.get("first_breach")
                else None,
                peak_gap=s.get("peak_gap"),
                minimum_available=s.get("minimum_available"),
            ),
        )

    async def outflow_entries(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        fid: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        source_type: str | None,
        source_id: uuid.UUID | None,
        category: str | None,
        basis: str | None,
    ) -> OutflowEntryPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        await self._forecast(org, project_id, fid)
        if category is not None and category not in CATEGORIES:
            raise UnprocessableError(f"category is one of {', '.join(CATEGORIES)}.")
        params: dict[str, Any] = {"f": fid, "o": org, "n": limit + 1}
        where = ""
        for name, value, column in (
            ("st", source_type, "source_type"),
            ("sid", source_id, "source_id"),
            ("cat", category, "category"),
            ("bas", basis, "basis"),
        ):
            if value is not None:
                where += f" AND {column} = :{name}"
                params[name] = value
        after = decode_cursor(cursor, 1)
        if after:
            try:
                params["after"] = uuid.UUID(after[0])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            where += " AND id > :after"
        rows = list(
            await self.session.execute(
                text(
                    "SELECT id, source_type, source_id, source_version, stage, category, basis, amount,"
                    " remaining, contract_due_on, expected_on, actual_on, explanation FROM forecast_entries"
                    " WHERE forecast_id = :f AND organization_id = :o AND direction = 'out'"
                    + where
                    + " ORDER BY id LIMIT :n"
                ),
                params,
            )
        )
        page = rows[:limit]
        return OutflowEntryPage(
            items=[
                OutflowEntry(
                    id=r.id,
                    source_type=r.source_type,
                    source_id=r.source_id,
                    source_version=r.source_version,
                    stage=r.stage,
                    category=r.category,
                    basis=r.basis,
                    amount=two(Decimal(r.amount)),
                    remaining=two(Decimal(r.remaining)),
                    contract_due_on=r.contract_due_on,
                    expected_on=r.expected_on,
                    actual_on=r.actual_on,
                    explanation=r.explanation,
                )
                for r in page
            ],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def runs(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        scenario_id: uuid.UUID | None,
    ) -> ForecastRunPage:
        """Every calculation of the project, newest first: what was worked out, when, and how complete."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        params: dict[str, Any] = {"o": org, "p": project_id, "n": limit + 1}
        where = ""
        if scenario_id is not None:
            where += " AND scenario_id = :s"
            params["s"] = scenario_id
        after = decode_cursor(cursor, 2)
        if after:
            try:
                params["t"] = datetime.fromisoformat(after[0])
                params["i"] = uuid.UUID(after[1])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            where += " AND (computed_at, id) < (:t, :i)"
        rows = list(
            await self.session.execute(
                text(
                    "SELECT id, scenario_id, computed_at, as_of, job_sequence, summary, totals FROM cashflow_forecasts"
                    " WHERE organization_id = :o AND project_id = :p"
                    + where
                    + " ORDER BY computed_at DESC, id DESC LIMIT :n"
                ),
                params,
            )
        )
        page = rows[:limit]
        newest = await self.session.scalar(
            text(
                "SELECT id FROM cashflow_forecasts WHERE organization_id = :o AND project_id = :p"
                " ORDER BY computed_at DESC, id DESC LIMIT 1"
            ),
            {"o": org, "p": project_id},
        )
        return (
            ForecastRunPage(
                items=[
                    ForecastRun(
                        forecast_id=r.id,
                        scenario_id=r.scenario_id,
                        computed_at=r.computed_at,
                        as_of=r.as_of,
                        job_sequence=r.job_sequence,
                        completeness=r.summary.get("completeness"),
                        total_in=r.totals.get("total_in"),
                        total_out=r.totals.get("total_out"),
                        closing=r.totals.get("closing"),
                        stale=False,
                    )
                    for r in page
                ],
                next_cursor=(
                    encode_cursor(page[-1].computed_at.isoformat(), page[-1].id)
                    if len(rows) > limit
                    else None
                ),
            )
            if newest is not None
            else ForecastRunPage(items=[], next_cursor=None)
        )

    async def consolidated(self, caller: ModuleCaller, *, scenario_kind: str) -> Consolidated:
        """The latest forecast of each project for one kind of scenario, added up period by period.
        An unknown figure in any project makes the sum unknown: it is never counted as zero."""
        org = caller.organization_id
        rows = list(
            await self.session.execute(
                text(
                    "SELECT DISTINCT ON (f.project_id) f.id, f.project_id, p.name, f.computed_at, f.grain,"
                    " f.periods, f.summary, f.totals FROM cashflow_forecasts f"
                    " JOIN forecast_scenarios s ON s.id = f.scenario_id AND s.organization_id = f.organization_id"
                    " JOIN projects p ON p.id = f.project_id AND p.organization_id = f.organization_id"
                    " WHERE f.organization_id = :o AND s.kind = :k"
                    " ORDER BY f.project_id, f.job_sequence DESC, f.computed_at DESC LIMIT :n"
                ),
                {"o": org, "k": scenario_kind, "n": MAX_PROJECTS},
            )
        )
        every = [
            r.id
            for r in await self.session.execute(
                text("SELECT id FROM projects WHERE organization_id = :o ORDER BY id LIMIT :n"),
                {"o": org, "n": MAX_PROJECTS},
            )
        ]
        have = {r.project_id for r in rows}
        grains = [r.grain for r in rows]
        grain = max(set(grains), key=grains.count) if grains else None
        used = [r for r in rows if r.grain == grain]
        periods: dict[date, dict[str, Any]] = {}
        for r in used:
            for p in r.periods:
                start = date.fromisoformat(p["start"])
                slot = periods.setdefault(
                    start,
                    {
                        "end": date.fromisoformat(p["end"]),
                        "n": 0,
                        "bad": False,
                        **{
                            k: Decimal(0)
                            for k in ("opening", "total_in", "total_out", "net", "closing")
                        },
                    },
                )
                slot["n"] += 1
                for k in ("opening", "total_in", "total_out", "net", "closing"):
                    if p[k] is None:
                        slot["bad"] = True
                    else:
                        slot[k] += Decimal(p[k])
        order = {"incomplete": 2, "partial": 1, "complete": 0}
        worst = max(
            (r.summary.get("completeness", "incomplete") for r in used),
            key=lambda c: order.get(c, 2),
            default="incomplete",
        )
        return Consolidated(
            scenario_kind=scenario_kind,
            grain=grain,
            completeness=worst if used else "incomplete",
            projects=[
                ConsolidatedProject(
                    project_id=r.project_id,
                    project_name=r.name,
                    forecast_id=r.id,
                    computed_at=r.computed_at,
                    completeness=r.summary.get("completeness"),
                    stale=False,
                    opening=r.periods[0]["opening"] if r.periods else None,
                    total_in=r.totals.get("total_in"),
                    total_out=r.totals.get("total_out"),
                    closing=r.totals.get("closing"),
                    first_breach=date.fromisoformat(r.summary["first_breach"])
                    if r.summary.get("first_breach")
                    else None,
                )
                for r in rows
            ],
            without_forecast=[i for i in every if i not in have],
            different_grain=[r.project_id for r in rows if r.grain != grain],
            periods=[
                ConsolidatedPeriod(
                    start=start,
                    end=slot["end"],
                    projects=slot["n"],
                    opening=None if slot["bad"] else two(slot["opening"]),
                    total_in=None if slot["bad"] else two(slot["total_in"]),
                    total_out=None if slot["bad"] else two(slot["total_out"]),
                    net=None if slot["bad"] else two(slot["net"]),
                    closing=None if slot["bad"] else two(slot["closing"]),
                    incomplete=slot["bad"] or slot["n"] < len(used),
                )
                for start, slot in sorted(periods.items())
            ],
        )


class ForecastSettingsOut(Rc3):
    project_id: uuid.UUID
    version: int
    contractor_payment_days: int | None
    restricted_cash_percent: str
    saved: bool


class ForecastSettingsPatch(Rc3):
    expected_version: int = Field(ge=1)
    contractor_payment_days: int | None = Field(default=None, ge=0, le=365)
    restricted_cash_percent: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)
    clear_contractor_payment_days: bool = False


class Rc3Settings:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    @staticmethod
    def _dto(project_id: uuid.UUID, row: ForecastSettings | None) -> ForecastSettingsOut:
        if row is None:
            return ForecastSettingsOut(
                project_id=project_id,
                version=1,
                contractor_payment_days=None,
                restricted_cash_percent="0.00",
                saved=False,
            )
        return ForecastSettingsOut(
            project_id=project_id,
            version=row.version,
            contractor_payment_days=row.contractor_payment_days,
            restricted_cash_percent=two(Decimal(row.restricted_cash_percent)),
            saved=True,
        )

    async def get(self, caller: ModuleCaller, project_id: uuid.UUID) -> ForecastSettingsOut:
        await require_project(self.session, caller.organization_id, project_id)
        row = await self.session.scalar(_select_settings(caller.organization_id, project_id))
        return self._dto(project_id, row)

    async def update(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: ForecastSettingsPatch,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, Any]:
            row = await self.session.scalar(_select_settings(org, project_id, lock=True))
            current = row.version if row is not None else 1
            if body.expected_version != current:
                raise StaleVersionError
            if row is None:
                row = ForecastSettings(organization_id=org, project_id=project_id, version=2)
                self.session.add(row)
            else:
                row.version += 1
            if body.clear_contractor_payment_days:
                row.contractor_payment_days = None
            elif body.contractor_payment_days is not None:
                row.contractor_payment_days = body.contractor_payment_days
            if body.restricted_cash_percent is not None:
                row.restricted_cash_percent = body.restricted_cash_percent
            row.updated_by = caller.context.actor_id
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="forecast_settings",
                source_id=row.id,
                source_version=row.version,
                action="updated",
                detail={
                    "contractor_payment_days": row.contractor_payment_days,
                    "restricted_cash_percent": str(row.restricted_cash_percent),
                },
            )
            return 200, self._dto(project_id, row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="forecast_settings.update",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )


def _select_settings(org: uuid.UUID, project_id: uuid.UUID, *, lock: bool = False) -> Any:
    from sqlalchemy import select

    stmt = select(ForecastSettings).where(
        ForecastSettings.organization_id == org, ForecastSettings.project_id == project_id
    )
    return stmt.with_for_update() if lock else stmt
