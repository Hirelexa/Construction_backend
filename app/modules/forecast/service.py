# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Cash flow forecasts: scenarios, jobs, published forecasts and their entries.

A forecast is a snapshot computed from the live records by the engine and published in one
transaction. A scenario only reads the facts it is applied to; nothing it assumes is written back.
Requests for the same forecast while one waits share one job, and an older job that finishes late
never becomes the current forecast: the highest job sequence is current.
"""

import hashlib
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.clock import utcnow
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.forecast import engine as eng
from app.modules.forecast import sources
from app.modules.forecast.interface import is_rolling
from app.modules.forecast.models import (
    CashflowForecast,
    ForecastEntry,
    ForecastJob,
    ForecastScenario,
)
from app.modules.forecast.outflows import OUTFLOW_SOURCES
from app.modules.planhub.interface import (
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    load_settings,
    raise_issue,
    require_project,
    resolve_issue,
)
from app.modules.planhub.models import PlanningAudit

MAX_PERIODS = 400
MAX_ATTEMPTS = 3
STALE_LOCK = timedelta(minutes=10)
MAX_COMPARE = 6
BATCH = 500


def _assumptions(s: ForecastScenario) -> eng.Assumptions:
    return eng.Assumptions(
        price_multiplier=s.price_multiplier,
        cost_multiplier=s.cost_multiplier,
        collection_lag_days=s.collection_lag_days,
        loan_lag_days=s.loan_lag_days,
        milestone_delay_days=s.milestone_delay_days,
        payable_shift_days=s.payable_shift_days,
        cancellation=s.cancellation,
        financing=s.financing,
    )


def _issue(
    code: str, message: str, severity: str = "warning", source_id: uuid.UUID | None = None
) -> c.Issue:
    return c.Issue(code=code, message=message, severity=severity, source_id=source_id)


class ForecastService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    # --- scenarios ---------------------------------------------------------------------------

    @staticmethod
    def scenario_dto(s: ForecastScenario) -> c.Scenario:
        return c.Scenario(
            id=s.id,
            project_id=s.project_id,
            version=s.version,
            name=s.name,
            kind=s.kind,
            sales_plan_id=s.sales_plan_id,
            price_multiplier=s.price_multiplier,
            units_per_month=s.units_per_month,
            cancellation=s.cancellation,
            cpl=s.cpl,
            conversion=s.conversion,
            collection_lag_days=s.collection_lag_days,
            loan_lag_days=s.loan_lag_days,
            milestone_delay_days=s.milestone_delay_days,
            cost_multiplier=s.cost_multiplier,
            payable_shift_days=s.payable_shift_days,
            financing=s.financing,
            currency=s.currency,
            immutable=s.kind == "baseline",
        )

    async def _scenario(
        self, org: uuid.UUID, project_id: uuid.UUID, sid: uuid.UUID, *, lock: bool = False
    ) -> ForecastScenario:
        stmt = select(ForecastScenario).where(
            ForecastScenario.id == sid,
            ForecastScenario.organization_id == org,
            ForecastScenario.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Scenario not found.")
        return row

    async def _plan_ok(self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text(
                "SELECT 1 FROM sales_plans WHERE id = :i AND project_id = :p AND organization_id = :o"
            ),
            {"i": plan_id, "p": project_id, "o": org},
        )
        if found is None:
            raise UnprocessableError("The sales plan is not in this project.")

    async def list_scenarios(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        sales_plan_id: uuid.UUID | None,
    ) -> c.ScenarioPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(ForecastScenario).where(
            ForecastScenario.organization_id == org, ForecastScenario.project_id == project_id
        )
        if sales_plan_id:
            stmt = stmt.where(ForecastScenario.sales_plan_id == sales_plan_id)
        after = decode_cursor(cursor, 1)
        if after:
            try:
                stmt = stmt.where(ForecastScenario.id > uuid.UUID(after[0]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = list(await self.session.scalars(stmt.order_by(ForecastScenario.id).limit(limit + 1)))
        page = rows[:limit]
        return c.ScenarioPage(
            items=[self.scenario_dto(r) for r in page],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def get_scenario(
        self, caller: ModuleCaller, project_id: uuid.UUID, sid: uuid.UUID
    ) -> c.Scenario:
        await require_project(self.session, caller.organization_id, project_id)
        return self.scenario_dto(await self._scenario(caller.organization_id, project_id, sid))

    async def create_scenario(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.ScenarioDraft, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Scenario]:
            await self._plan_ok(org, project_id, body.sales_plan_id)
            if body.price_multiplier <= 0 or body.cost_multiplier <= 0:
                raise UnprocessableError("Multipliers must be above zero.")
            row = ForecastScenario(
                organization_id=org,
                project_id=project_id,
                name=body.name,
                kind=body.kind,
                sales_plan_id=body.sales_plan_id,
                price_multiplier=body.price_multiplier,
                units_per_month=body.units_per_month,
                cancellation=body.cancellation,
                cpl=body.cpl,
                conversion=body.conversion,
                collection_lag_days=body.collection_lag_days,
                loan_lag_days=body.loan_lag_days,
                milestone_delay_days=body.milestone_delay_days,
                cost_multiplier=body.cost_multiplier,
                payable_shift_days=body.payable_shift_days,
                financing=body.financing,
                currency=body.currency,
                created_by=caller.context.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="forecast_scenario",
                source_id=row.id,
                source_version=row.version,
                action="created",
                detail={"kind": row.kind},
            )
            return 201, self.scenario_dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="forecast_scenario.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def update_scenario(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        sid: uuid.UUID,
        patch: c.ScenarioUpdate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Scenario]:
            row = await self._scenario(org, project_id, sid, lock=True)
            if row.version != patch.expected_version:
                raise StaleVersionError
            if row.kind == "baseline":
                raise ConflictError("The baseline scenario is immutable; make another.")
            fields = patch.model_fields_set - {"expected_version"}
            if "sales_plan_id" in fields and patch.sales_plan_id is not None:
                await self._plan_ok(org, project_id, patch.sales_plan_id)
            if patch.kind == "baseline":
                raise ConflictError("A scenario cannot be turned into the baseline.")
            for name in fields:
                value = getattr(patch, name)
                if value is not None:
                    setattr(row, name, value)
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="forecast_scenario",
                source_id=row.id,
                source_version=row.version,
                action="updated",
            )
            return 200, self.scenario_dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"forecast_scenario.update.{sid}",
            key=key,
            payload=patch.model_dump(mode="json"),
            work=work,
        )

    # --- computing and publishing -----------------------------------------------------------

    async def _check_params(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        *,
        sales_plan_id: uuid.UUID,
        date_from: date,
        date_to: date,
        grain: str,
        opening_source_id: uuid.UUID,
        currency: str,
    ) -> None:
        if date_from >= date_to:
            raise UnprocessableError("date_to is exclusive and must be after date_from.")
        if len(eng.boundaries(date_from, date_to, grain)) > MAX_PERIODS:
            raise UnprocessableError(
                f"The range has more than {MAX_PERIODS} periods; use a longer grain."
            )
        await self._plan_ok(org, project_id, sales_plan_id)
        found = await self.session.scalar(
            text(
                "SELECT 1 FROM bank_accounts WHERE id = :i AND project_id = :p AND organization_id = :o"
            ),
            {"i": opening_source_id, "p": project_id, "o": org},
        )
        if found is None:
            raise UnprocessableError("The opening source is not a bank account of this project.")
        settings = await load_settings(self.session, org, project_id)
        if currency != settings.currency:
            raise UnprocessableError(f"The project plans in {settings.currency}.")

    async def compute(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        scenario: ForecastScenario,
        *,
        sales_plan_id: uuid.UUID,
        as_of: date,
        date_from: date,
        date_to: date,
        grain: str,
        reserve: Decimal,
        opening_source_id: uuid.UUID,
        currency: str,
        job_sequence: int,
        created_by: uuid.UUID | None,
        owner_for_issues: uuid.UUID | None,
        fingerprint: str | None = None,
    ) -> CashflowForecast:
        """Work the forecast out from the live records and publish it. The forecast row and every
        entry are written in the caller's transaction, so it appears whole or not at all."""
        balance, anchor_day, why = await sources.anchor(
            self.session, org, project_id, opening_source_id, date_from
        )
        loaded = await sources.load(
            self.session,
            org,
            project_id,
            sales_plan_id=sales_plan_id,
            as_of=as_of,
            date_from=date_from,
            date_to=date_to,
            since=anchor_day or date_from,
            units_per_month=scenario.units_per_month,
        )
        forecast_id = uuid.uuid4()
        obligations = eng.apply_scenario(loaded.obligations, _assumptions(scenario), as_of=as_of)
        entries = eng.entries_of(
            obligations, forecast_id=forecast_id, date_from=date_from, date_to=date_to
        )
        opening: Decimal | None = None
        if balance is not None and anchor_day is not None:
            # Money that moved between the reconciled day and the start of the range is part of the
            # opening, so no transaction is counted twice.
            moved = eng.entries_of(
                [o for o in obligations if o.is_cash or o.actual_on],
                forecast_id=forecast_id,
                date_from=anchor_day,
                date_to=date_from,
            )
            net = Decimal(0)
            for e in moved:
                if e.basis == "actual" and e.actual_on and anchor_day <= e.actual_on < date_from:
                    net += e.amount if e.direction == "in" else -e.amount
            opening = balance + net
        outflow_sources = {"expenses", "marketing_spend"}
        outflows_known = any(
            s.source in outflow_sources and s.status in ("current", "partial")
            for s in loaded.statuses
        )
        missing = [s.source for s in loaded.statuses if s.status == "missing"]
        partial = [
            s.source
            for s in loaded.statuses
            if s.status == "partial" and s.source in OUTFLOW_SOURCES
        ]
        missing_outflows = [s for s in missing if s in OUTFLOW_SOURCES]
        completeness = "incomplete" if missing_outflows else "partial" if partial else "complete"
        period_issues = ("Not included (no feed yet): " + ", ".join(missing),) if missing else ()
        result = eng.compute_periods(
            entries,
            date_from=date_from,
            date_to=date_to,
            grain=grain,
            opening=opening,
            reserve=reserve,
            restricted_percent=loaded.restricted_percent,
            outflows_known=outflows_known,
            issues=period_issues,
        )
        if loaded.unscheduled_budget:
            result.totals.unscheduled_out += loaded.unscheduled_budget
        now = utcnow()
        statuses = [
            {
                "source": s.source,
                "status": s.status,
                "refreshed_at": now.isoformat(),
                "reason": s.reason,
            }
            for s in loaded.statuses
        ]
        if opening is None:
            statuses.append(
                {
                    "source": "opening_balance",
                    "status": "missing",
                    "refreshed_at": None,
                    "reason": why,
                }
            )
        else:
            statuses.append(
                {
                    "source": "opening_balance",
                    "status": "current",
                    "refreshed_at": now.isoformat(),
                    "reason": None,
                }
            )
        funding = eng.funding_of(result.periods)
        exceptions: list[dict[str, Any]] = []
        if opening is None:
            exceptions.append(
                _issue(
                    "opening_unknown", why or "The opening balance is unknown.", "blocking"
                ).model_dump(mode="json", exclude_none=True)
            )
        for s in loaded.statuses:
            if s.status == "missing":
                exceptions.append(
                    _issue(f"{s.source}_missing", s.reason or s.source, "warning").model_dump(
                        mode="json", exclude_none=True
                    )
                )
        breach_key = f"reserve-breach:{project_id}:{scenario.id}"
        if funding.first_breach is not None and funding.peak_gap and funding.peak_gap > 0:
            message = (
                f"Cash available falls below the reserve of {reserve} from {funding.first_breach}; "
                f"the largest shortfall is {funding.peak_gap}."
            )
            exceptions.append(
                _issue("reserve_breach", message, "blocking", forecast_id).model_dump(
                    mode="json", exclude_none=True
                )
            )
            await raise_issue(
                self.session,
                organization_id=org,
                project_id=project_id,
                dedupe_key=breach_key,
                code="reserve_breach",
                message=message,
                severity="blocking",
                source_type="cashflow_forecast",
                source_id=forecast_id,
                threshold={
                    "reserve": str(reserve),
                    "peak_gap": str(funding.peak_gap),
                    "first_breach": funding.first_breach.isoformat(),
                    "scenario_id": str(scenario.id),
                },
                owner_id=owner_for_issues,
            )
        elif opening is not None:
            await resolve_issue(
                self.session, organization_id=org, project_id=project_id, dedupe_key=breach_key
            )
        t = result.totals
        row = CashflowForecast(
            id=forecast_id,
            organization_id=org,
            project_id=project_id,
            scenario_id=scenario.id,
            scenario_version=scenario.version,
            as_of=as_of,
            date_from=date_from,
            date_to=date_to,
            grain=grain,
            currency=currency,
            reserve=reserve,
            opening_source_id=opening_source_id,
            sales_plan_id=sales_plan_id,
            job_sequence=job_sequence,
            computed_at=now,
            source_status=statuses,
            periods=[self._period_json(p) for p in result.periods],
            totals={
                "total_in": str(t.total_in) if t.total_in is not None else None,
                "total_out": str(t.total_out) if t.total_out is not None else None,
                "net": str(t.net) if t.net is not None else None,
                "closing": str(t.closing) if t.closing is not None else None,
                "unscheduled_in": str(eng.money(t.unscheduled_in)),
                "unscheduled_out": str(eng.money(t.unscheduled_out)),
                "outside_range_in": str(eng.money(t.outside_range_in)),
                "outside_range_out": str(eng.money(t.outside_range_out)),
            },
            exceptions=exceptions,
            summary={
                "fingerprint": fingerprint or await self.inputs_fingerprint(org, project_id),
                "completeness": completeness,
                "missing_dependencies": missing_outflows,
                "partial_sources": partial,
                "peak_gap": str(funding.peak_gap) if funding.peak_gap is not None else None,
                "first_breach": funding.first_breach.isoformat() if funding.first_breach else None,
                "minimum_available": str(funding.minimum_available)
                if funding.minimum_available is not None
                else None,
            },
            created_by=created_by,
        )
        self.session.add(row)
        await self.session.flush()
        for start in range(0, len(entries), BATCH):
            for e in entries[start : start + BATCH]:
                self.session.add(
                    ForecastEntry(
                        id=e.id,
                        organization_id=org,
                        project_id=project_id,
                        forecast_id=forecast_id,
                        obligation_id=e.obligation_id,
                        source_type=e.source_type,
                        source_id=e.source_id,
                        source_version=e.source_version,
                        stage=e.stage,
                        direction=e.direction,
                        amount=e.amount,
                        currency=currency,
                        contract_due_on=e.contract_due_on,
                        expected_on=e.expected_on,
                        actual_on=e.actual_on,
                        remaining=e.remaining,
                        booking_id=e.booking_id,
                        tower_id=e.tower_id,
                        replaces_id=e.replaces_id,
                        explanation=e.explanation or e.stage,
                        basis=e.basis,
                        cohort=e.cohort,
                        category=e.category,
                    )
                )
            await self.session.flush()
        return row

    @staticmethod
    def _period_json(p: eng.PeriodOut) -> dict[str, Any]:
        def s(v: Decimal | None) -> str | None:
            return str(v) if v is not None else None

        return {
            "start": p.start.isoformat(),
            "end": p.end.isoformat(),
            "opening": s(p.opening),
            "booking": s(p.by_stage["booking"]),
            "aos": s(p.by_stage["aos"]),
            "clp": s(p.by_stage["clp"]),
            "other_receipts": s(p.by_stage["other_receipts"]),
            "financing_in": s(p.by_stage["financing_in"]),
            "total_in": s(p.total_in),
            "total_out": s(p.total_out),
            "net": s(p.net),
            "closing": s(p.closing),
            "restricted": s(p.restricted),
            "available": s(p.available),
            "reserve": str(p.reserve),
            "gap": s(p.gap),
            "issues": [
                {"code": "source_gap", "message": m, "severity": "warning"} for m in p.issues
            ],
        }

    # --- jobs ----------------------------------------------------------------------------------

    async def recalculate(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.Recalculate, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.JobAccepted]:
            scenario = await self._scenario(org, project_id, body.scenario_id)
            if scenario.sales_plan_id != body.sales_plan_id:
                raise UnprocessableError("The scenario belongs to another sales plan.")
            await self._check_params(
                org,
                project_id,
                sales_plan_id=body.sales_plan_id,
                date_from=body.date_from,
                date_to=body.date_to,
                grain=body.grain,
                opening_source_id=body.opening_source_id,
                currency=body.currency,
            )
            params = body.model_dump(mode="json")
            coalesce = hashlib.sha256(
                json.dumps([str(project_id), scenario.version, params], sort_keys=True).encode()
            ).hexdigest()
            existing = await self.session.scalar(
                select(ForecastJob).where(
                    ForecastJob.project_id == project_id,
                    ForecastJob.coalesce_key == coalesce,
                    ForecastJob.status.in_(("queued", "running")),
                )
            )
            if existing is not None:  # the same forecast is already waiting
                return 202, c.JobAccepted(job_id=existing.id, status=existing.status)
            nxt = await self.session.scalar(
                select(func.coalesce(func.max(ForecastJob.sequence), 0) + 1).where(
                    ForecastJob.project_id == project_id
                )
            )
            job = ForecastJob(
                organization_id=org,
                project_id=project_id,
                coalesce_key=coalesce,
                scenario_id=scenario.id,
                scenario_version=scenario.version,
                params=params,
                sequence=int(nxt or 1),
                requested_by=caller.context.actor_id,
            )
            try:
                async with self.session.begin_nested():
                    self.session.add(job)
                    await self.session.flush()
            except IntegrityError:
                # Another request queued the same forecast a moment ago: share its job.
                twin = await self.session.scalar(
                    select(ForecastJob).where(
                        ForecastJob.project_id == project_id,
                        ForecastJob.coalesce_key == coalesce,
                        ForecastJob.status.in_(("queued", "running")),
                    )
                )
                if twin is None:
                    raise
                return 202, c.JobAccepted(job_id=twin.id, status=twin.status)
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type="forecast_job",
                source_id=job.id,
                source_version=1,
                action="requested",
            )
            return 202, c.JobAccepted(job_id=job.id, status="queued")

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="forecast.recalculate",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def get_job(
        self, caller: ModuleCaller, project_id: uuid.UUID, job_id: uuid.UUID
    ) -> c.Job:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        job = await self.session.scalar(
            select(ForecastJob).where(
                ForecastJob.id == job_id,
                ForecastJob.organization_id == org,
                ForecastJob.project_id == project_id,
            )
        )
        if job is None:
            raise NotFoundError("Job not found.")
        error = None
        if job.error and job.status == "failed":  # a job waiting to retry shows no error yet
            error = c.ErrorDetail(
                code=str(job.error.get("code", "failed")),
                message=str(job.error.get("message", "The forecast could not be worked out.")),
                details=None,
                request_id="-",
            )
        return c.Job(
            job_id=job.id,
            status=job.status,
            progress=job.progress,
            result_id=job.result_id,
            error=error,
        )

    async def inputs_fingerprint(self, org: uuid.UUID, project_id: uuid.UUID) -> str:
        """A short fingerprint of everything a forecast reads: when anything it depends on changes,
        the fingerprint changes. Used to reuse a forecast whose inputs have not moved."""
        row = (
            await self.session.execute(
                text(
                    "SELECT"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM bookings"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM payments"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM invoices"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM expenses"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM forecast_settings"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM contractor_payments"
                    "   WHERE organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM contractor_invoices"
                    "   WHERE organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM labour_cost_entries"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM hrms_pay_runs"
                    "   WHERE organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM hrms_salary_structures"
                    "   WHERE organization_id = :o),"
                    " (SELECT count(*)::text FROM employee_projects WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM marketing_plans"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(sum(amount)::text, '') FROM spend_entries"
                    "   WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL),"
                    " (SELECT count(*) || ':' || coalesce(sum(amount)::text, '') FROM investments"
                    "   WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM refund_requests"
                    "   WHERE project_id = :p AND organization_id = :o),"
                    " (SELECT count(*) || ':' || coalesce(max(occurred_at)::text, '') FROM planning_audit"
                    "   WHERE project_id = :p AND organization_id = :o"
                    "   AND source_type <> ALL(ARRAY['forecast_job', 'planning_file', 'planning_export', 'fpna_forecast_job', 'fpna_export', 'fpna_insight', 'fpna_scenario']))"
                ),
                {"p": project_id, "o": org},
            )
        ).one()
        return hashlib.sha256("|".join(row).encode()).hexdigest()

    async def stale_reason(self, row: CashflowForecast) -> str | None:
        """Why this forecast no longer matches the records, or None if it still does."""
        now = await self.inputs_fingerprint(row.organization_id, row.project_id)
        if row.summary.get("fingerprint") != now:
            return "Records it reads have changed since it was worked out; a fresh run is queued."
        return None

    async def run_job(self, job_id: uuid.UUID) -> bool:
        """The worker's step: work one job out and publish it. A failure is kept on the job and the
        job is tried again later (up to ``MAX_ATTEMPTS``), then given up with its error visible.
        Two workers never run the same scenario at once. Returns True if it succeeded."""
        job = await self.session.scalar(
            select(ForecastJob).where(ForecastJob.id == job_id).with_for_update(skip_locked=True)
        )
        if job is None or job.status not in ("queued", "running"):
            return False
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 5))"),
            {"k": f"forecast:{job.project_id}:{job.scenario_id}"},
        )
        job.status, job.progress, job.started_at = "running", 10, datetime.now(UTC)
        job.locked_at, job.attempts = datetime.now(UTC), job.attempts + 1
        await self.session.flush()
        try:
            p = c.Recalculate.model_validate(job.params)
            async with self.session.begin_nested():
                scenario = await self.session.get(ForecastScenario, job.scenario_id)
                if scenario is None:
                    raise NotFoundError("Scenario not found.")
                fingerprint = await self.inputs_fingerprint(job.organization_id, job.project_id)
                same = await self.session.scalar(
                    select(CashflowForecast)
                    .where(
                        CashflowForecast.project_id == job.project_id,
                        CashflowForecast.scenario_id == job.scenario_id,
                        CashflowForecast.scenario_version == scenario.version,
                        CashflowForecast.as_of == p.as_of,
                        CashflowForecast.date_from == p.date_from,
                        CashflowForecast.date_to == p.date_to,
                        CashflowForecast.grain == p.grain,
                        CashflowForecast.reserve == p.reserve,
                        CashflowForecast.opening_source_id == p.opening_source_id,
                        CashflowForecast.summary["fingerprint"].astext == fingerprint,
                    )
                    .order_by(CashflowForecast.computed_at.desc())
                    .limit(1)
                )
                if same is not None:  # nothing it reads has moved: reuse, do not rebuild
                    forecast = same
                else:
                    forecast = await self.compute(
                        job.organization_id,
                        job.project_id,
                        scenario,
                        sales_plan_id=p.sales_plan_id,
                        as_of=p.as_of,
                        date_from=p.date_from,
                        date_to=p.date_to,
                        grain=p.grain,
                        reserve=p.reserve,
                        opening_source_id=p.opening_source_id,
                        currency=p.currency,
                        job_sequence=job.sequence,
                        created_by=job.requested_by,
                        owner_for_issues=job.requested_by,
                        fingerprint=fingerprint,
                    )
        except Exception as exc:
            job.error = {"code": type(exc).__name__, "message": str(exc)[:500]}
            job.locked_at = None
            if job.attempts >= MAX_ATTEMPTS:
                job.status, job.progress = "failed", 100
                job.finished_at = datetime.now(UTC)
            else:
                job.status, job.progress = "queued", 0
                job.next_attempt_at = datetime.now(UTC) + timedelta(minutes=2**job.attempts)
            await self.session.commit()
            return False
        job.status, job.progress, job.result_id = "succeeded", 100, forecast.id
        job.error, job.locked_at = None, None
        if same is None:  # a new snapshot keeps how it was made; a reused one already has its own
            from app.modules.forecast.interface import project_zone
            from app.modules.forecast.versions import stamp

            zone = await project_zone(self.session, job.organization_id, job.project_id)
            rolling = zone is not None and is_rolling(p.as_of, forecast.computed_at, zone)
            await stamp(
                self.session, kind="collections", organization_id=job.organization_id,
                project_id=job.project_id, forecast_id=forecast.id, as_of=p.as_of,
                calculated_at=forecast.computed_at, pinned=not rolling,
                scenario_id=job.scenario_id,
                source_fingerprint=fingerprint,
                source_versions={"scenario_version": scenario.version, "sales_plan_id": str(p.sales_plan_id)},
                assumptions=p.model_dump(mode="json"), trigger=job.trigger, parent_id=job.parent_id,
            )  # fmt: skip
        self.session.add(
            PlanningAudit(
                organization_id=job.organization_id,
                project_id=job.project_id,
                actor_id=job.requested_by,
                source_type="forecast_job",
                source_id=job.id,
                source_version=max(1, job.attempts),
                action="published",
                detail={
                    "forecast_id": str(forecast.id),
                    "completeness": forecast.summary.get("completeness"),
                    "reused": same is not None,
                    "attempts": job.attempts,
                },
            )
        )
        job.finished_at = datetime.now(UTC)
        await self.session.commit()
        return True

    # --- reading forecasts -------------------------------------------------------------------

    async def _forecast(
        self, org: uuid.UUID, project_id: uuid.UUID, fid: uuid.UUID
    ) -> CashflowForecast:
        row = await self.session.scalar(
            select(CashflowForecast).where(
                CashflowForecast.id == fid,
                CashflowForecast.organization_id == org,
                CashflowForecast.project_id == project_id,
            )
        )
        if row is None:
            raise NotFoundError("Forecast not found.")
        return row

    @staticmethod
    def _period_dto(p: dict[str, Any]) -> c.Period:
        return c.Period.model_validate(p)

    def forecast_dto(self, row: CashflowForecast) -> c.Forecast:
        return c.Forecast(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            scenario_id=row.scenario_id,
            as_of=row.as_of,
            date_from=row.date_from,
            date_to=row.date_to,
            grain=row.grain,
            currency=row.currency,
            computed_at=row.computed_at,
            source_status=[c.SourceStatus.model_validate(s) for s in row.source_status],
            periods=[self._period_dto(p) for p in row.periods],
            totals=c.ForecastTotals.model_validate(row.totals),
            exceptions=[c.Issue.model_validate(i) for i in row.exceptions],
        )

    async def _live_dto(self, row: CashflowForecast) -> c.Forecast:
        """The forecast as stored, marked stale when what it reads has changed since."""
        dto = self.forecast_dto(row)
        why = await self.stale_reason(row)
        if why is not None:
            dto.source_status.append(
                c.SourceStatus(
                    source="inputs", status="stale", refreshed_at=row.computed_at, reason=why
                )
            )
        return dto

    async def get_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID
    ) -> c.Forecast:
        await require_project(self.session, caller.organization_id, project_id)
        return await self._live_dto(await self._forecast(caller.organization_id, project_id, fid))

    async def latest_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, scenario_id: uuid.UUID | None
    ) -> c.Forecast:
        """The newest calculation of a project (and scenario): the one a screen should open."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(CashflowForecast).where(
            CashflowForecast.organization_id == org, CashflowForecast.project_id == project_id
        )
        if scenario_id is not None:
            stmt = stmt.where(CashflowForecast.scenario_id == scenario_id)
        row = await self.session.scalar(
            stmt.order_by(
                CashflowForecast.job_sequence.desc(),
                CashflowForecast.computed_at.desc(),
                CashflowForecast.id.desc(),
            ).limit(1)
        )
        if row is None:
            raise NotFoundError("No forecast has been calculated yet; recalculate first.")
        return await self._live_dto(row)

    def _entry_dto(self, e: ForecastEntry) -> c.Entry:
        return c.Entry(
            id=e.id,
            obligation_id=e.obligation_id,
            source_type=e.source_type,
            source_id=e.source_id,
            source_version=e.source_version,
            stage=e.stage,
            direction=e.direction,
            amount=e.amount,
            currency=e.currency,
            contract_due_on=e.contract_due_on,
            expected_on=e.expected_on,
            actual_on=e.actual_on,
            remaining=e.remaining,
            booking_id=e.booking_id,
            tower_id=e.tower_id,
            replaces_id=e.replaces_id,
            explanation=e.explanation,
            basis=e.basis,
        )

    async def list_entries(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        fid: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        period: date | None = None,
        stage: str | None = None,
        source_type: str | None = None,
        source_id: uuid.UUID | None = None,
        direction: str | None = None,
        tower_id: uuid.UUID | None = None,
        booking_id: uuid.UUID | None = None,
        cohort: date | None = None,
        receipts_only: bool = False,
    ) -> c.EntryPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        forecast = await self._forecast(org, project_id, fid)
        stmt = select(ForecastEntry).where(ForecastEntry.forecast_id == fid)
        if period is not None:
            window = next((p for p in forecast.periods if p["start"] == period.isoformat()), None)
            if window is None:
                raise UnprocessableError("That is not the start of a period of this forecast.")
            start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
            when = func.coalesce(ForecastEntry.actual_on, ForecastEntry.expected_on)
            stmt = stmt.where(when >= start, when < end)
        if stage:
            stmt = stmt.where(ForecastEntry.stage == stage)
        if source_type:
            stmt = stmt.where(ForecastEntry.source_type == source_type)
        if source_id:
            stmt = stmt.where(ForecastEntry.source_id == source_id)
        if direction:
            stmt = stmt.where(ForecastEntry.direction == direction)
        if tower_id:
            stmt = stmt.where(ForecastEntry.tower_id == tower_id)
        if booking_id:
            stmt = stmt.where(ForecastEntry.booking_id == booking_id)
        if cohort:
            stmt = stmt.where(ForecastEntry.cohort == cohort)
        if receipts_only:
            stmt = stmt.where(
                ForecastEntry.direction == "in",
                ForecastEntry.stage.in_(("booking", "aos", "clp")),
            )
        after = decode_cursor(cursor, 1)
        if after:
            try:
                stmt = stmt.where(ForecastEntry.id > uuid.UUID(after[0]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = list(await self.session.scalars(stmt.order_by(ForecastEntry.id).limit(limit + 1)))
        page = rows[:limit]
        return c.EntryPage(
            items=[self._entry_dto(e) for e in page],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def funding(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID
    ) -> c.Funding:
        await require_project(self.session, caller.organization_id, project_id)
        row = await self._forecast(caller.organization_id, project_id, fid)
        s = row.summary
        return c.Funding(
            forecast_id=row.id,
            currency=row.currency,
            peak_gap=s.get("peak_gap"),
            first_breach=date.fromisoformat(s["first_breach"]) if s.get("first_breach") else None,
            minimum_available=s.get("minimum_available"),
            computed_at=row.computed_at,
            issues=[c.Issue.model_validate(i) for i in row.exceptions],
            periods=[self._period_dto(p) for p in row.periods],
        )

    async def health(self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID) -> c.Health:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        row = await self._forecast(org, project_id, fid)
        s = row.summary
        t = row.totals

        async def ids(**flt: Any) -> list[uuid.UUID]:
            stmt = select(ForecastEntry.id).where(ForecastEntry.forecast_id == fid)
            if flt.get("direction"):
                stmt = stmt.where(ForecastEntry.direction == flt["direction"])
            if flt.get("basis"):
                stmt = stmt.where(ForecastEntry.basis == flt["basis"])
            return list(
                (await self.session.scalars(stmt.order_by(ForecastEntry.id).limit(100))).all()
            )

        def kpi(
            key: str, value: Any, unit: str, entry_ids: list[uuid.UUID], why: str | None
        ) -> c.KPI:
            return c.KPI(
                key=key,
                value=value if value is None else str(value),
                unit=unit,
                entry_ids=entry_ids,
                reason=why if value is None else None,
            )

        unknown = "Not known: an input is missing."
        kpis = [
            kpi("closing_cash", t.get("closing"), "currency", [], unknown),
            kpi("minimum_available", s.get("minimum_available"), "currency", [], unknown),
            kpi("peak_gap", s.get("peak_gap"), "currency", [], unknown),
            kpi("total_receipts", t.get("total_in"), "currency", await ids(direction="in"), None),
            kpi(
                "total_expenditure",
                t.get("total_out"),
                "currency",
                await ids(direction="out"),
                "Outflows are not known.",
            ),
            kpi("unscheduled_receipts", t.get("unscheduled_in"), "currency", [], None),
            kpi("outside_range_receipts", t.get("outside_range_in"), "currency", [], None),
        ]
        return c.Health(
            forecast_id=row.id,
            currency=row.currency,
            peak_gap=s.get("peak_gap"),
            first_breach=date.fromisoformat(s["first_breach"]) if s.get("first_breach") else None,
            minimum_available=s.get("minimum_available"),
            computed_at=row.computed_at,
            issues=[c.Issue.model_validate(i) for i in row.exceptions],
            kpis=kpis,
            source_status=[c.SourceStatus.model_validate(x) for x in row.source_status],
        )

    # --- comparing scenarios -----------------------------------------------------------------

    async def compare(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.ComparisonInput,
        key: str | None,
    ) -> Stored:
        """Work each scenario out on the same facts and set the results side by side."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Comparison]:
            if not 1 <= len(body.scenario_ids) <= MAX_COMPARE:
                raise UnprocessableError(f"Compare 1 to {MAX_COMPARE} scenarios.")
            if len(set(body.scenario_ids)) != len(body.scenario_ids):
                raise UnprocessableError("A scenario is listed twice.")
            await self._check_params(
                org,
                project_id,
                sales_plan_id=body.sales_plan_id,
                date_from=body.date_from,
                date_to=body.date_to,
                grain=body.grain,
                opening_source_id=body.opening_source_id,
                currency=body.currency,
            )
            rows: list[c.ComparisonRow] = []
            for sid in body.scenario_ids:
                scenario = await self._scenario(org, project_id, sid)
                if scenario.sales_plan_id != body.sales_plan_id:
                    raise UnprocessableError("A scenario belongs to another sales plan.")
                forecast = await self.compute(
                    org,
                    project_id,
                    scenario,
                    sales_plan_id=body.sales_plan_id,
                    as_of=body.as_of,
                    date_from=body.date_from,
                    date_to=body.date_to,
                    grain=body.grain,
                    reserve=body.reserve,
                    opening_source_id=body.opening_source_id,
                    currency=body.currency,
                    job_sequence=0,
                    created_by=caller.context.actor_id,
                    owner_for_issues=None,
                )
                s, t = forecast.summary, forecast.totals
                breaches = sum(1 for p in forecast.periods if p.get("gap") not in (None, "0.00"))
                known = any(p.get("gap") is not None for p in forecast.periods)
                plan_value = await self.sales_value(org, project_id, body.sales_plan_id)
                sales = eng.money(
                    plan_value
                    * scenario.price_multiplier
                    * (Decimal(100) - scenario.cancellation)
                    / Decimal(100)
                )
                notes = [c.Issue.model_validate(i) for i in forecast.exceptions]
                if t.get("total_out") is None:
                    notes.append(
                        _issue(
                            "expenditure_unknown",
                            "Expenditure is not known, so it is shown as 0.00 here.",
                        )
                    )
                rows.append(
                    c.ComparisonRow(
                        scenario_id=sid,
                        forecast_id=forecast.id,
                        currency=forecast.currency,
                        sales=sales,
                        receipts=Decimal(t["total_in"]) if t.get("total_in") else Decimal("0.00"),
                        expenditure=Decimal(t["total_out"])
                        if t.get("total_out")
                        else Decimal("0.00"),
                        closing=t.get("closing"),
                        minimum_available=s.get("minimum_available"),
                        peak_gap=s.get("peak_gap"),
                        breach_periods=breaches if known else None,
                        issues=notes,
                    )
                )
            return 200, c.Comparison(results=rows)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="forecast.compare",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def sales_value(
        self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> Decimal:
        value = await self.session.scalar(
            text(
                "SELECT coalesce(sum(sales_value), 0) FROM sales_plan_lines WHERE plan_id = :i"
                " AND organization_id = :o AND project_id = :p"
            ),
            {"i": plan_id, "o": org, "p": project_id},
        )
        return Decimal(value or 0)


async def process_pending(session: AsyncSession, *, limit: int = 20) -> dict[str, int]:
    """For the scheduled job (``run-forecasts``): recover jobs whose worker died, then work the
    waiting ones out, oldest first. A failed job waits and is tried again; see ``run_job``."""
    from app.db.tenancy import bind_tenant

    counts = {
        "succeeded": 0,
        "failed": 0,
        "recovered": 0,
        "refreshed": 0,
        "fpna_done": 0,
        "fpna_refreshed": 0,
        "fpna_failed": 0,
    }
    now = datetime.now(UTC)
    stuck = await session.scalars(
        select(ForecastJob).where(
            ForecastJob.status == "running", ForecastJob.locked_at < now - STALE_LOCK
        )
    )
    for job in list(stuck):
        job.status, job.progress, job.locked_at = "queued", 0, None
        job.error = {"code": "worker_lost", "message": "The worker stopped; the job was requeued."}
        counts["recovered"] += 1
    await session.commit()
    counts["refreshed"] = await sweep_stale(session)  # new jobs are worked out in this same pass
    from app.modules.fpna.svc_forecast import process_jobs as process_fpna_jobs
    from app.modules.fpna.svc_forecast import sweep_stale as sweep_fpna_stale

    counts["fpna_refreshed"] = await sweep_fpna_stale(session)  # the same pass works them out
    fpna = await process_fpna_jobs(session)
    counts["fpna_done"] = fpna["succeeded"]
    counts["fpna_failed"] = fpna["failed"]
    ids = list(
        await session.scalars(
            select(ForecastJob.id)
            .where(
                ForecastJob.status == "queued",
                (ForecastJob.next_attempt_at.is_(None)) | (ForecastJob.next_attempt_at <= now),
            )
            .order_by(ForecastJob.created_at, ForecastJob.id)
            .limit(limit)
        )
    )
    for job_id in ids:
        # A job runs in its organization's own tenant context, as a request would.
        org = await session.scalar(
            select(ForecastJob.organization_id).where(ForecastJob.id == job_id)
        )
        if org is not None:
            await bind_tenant(session, org)
        done = await ForecastService(session).run_job(job_id)
        counts["succeeded" if done else "failed"] += 1
    return counts


async def sweep_stale(session: AsyncSession, *, limit: int = 50) -> int:
    """Queue a fresh run for each project whose latest forecast no longer matches the records it
    reads. Records from other modules (contractor bills, payroll, spend, loans) raise no event, so
    the scheduled worker looks for them. Bounded per run, oldest forecast first; a burst of changes
    is one job (the queue coalesces equal requests)."""
    from sqlalchemy.dialects.postgresql import distinct_on

    from app.db.tenancy import bind_tenant
    from app.modules.forecast.interface import refresh_forecasts

    latest = (
        select(CashflowForecast)
        .ext(distinct_on(CashflowForecast.project_id))
        .order_by(
            CashflowForecast.project_id,
            CashflowForecast.job_sequence.desc(),
            CashflowForecast.computed_at.desc(),
        )
        .subquery()
    )
    rows = list(
        await session.scalars(
            select(CashflowForecast)
            .join(latest, CashflowForecast.id == latest.c.id)
            .order_by(CashflowForecast.computed_at)
            .limit(limit)
        )
    )
    queued = 0
    for row in rows:
        await bind_tenant(session, row.organization_id)
        service = ForecastService(session)
        if await service.stale_reason(row) is not None:
            queued += await refresh_forecasts(session, row.organization_id, row.project_id)
            await session.commit()
    return queued
