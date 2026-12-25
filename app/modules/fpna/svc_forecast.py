"""Rolling cash flow forecasts and scenarios (S17-S18).

A run is queued as a job and worked out by the scheduled worker from the cash projection (the owning
records), the reconciled opening balance and the company facilities' schedules. The result is an
immutable snapshot with the versions of what it read. A missing opening or a missing required source
makes the run incomplete: balances stay null, known subtotals are still shown.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select, text

from app.core.clock import utcnow
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna.base import Stored
from app.modules.fpna.contract import (
    Rc4CashPage,
    Rc4Coverage,
    Rc4Forecast,
    Rc4ForecastPage,
    Rc4Job,
    Rc4Period,
    Rc4Run,
    Rc4Scenario,
    Rc4ScenarioInput,
    Rc4ScenarioPage,
)
from app.modules.fpna.errors import PolicyMissingError
from app.modules.fpna.models import (
    FpnaCash,
    FpnaDebtEvent,
    FpnaFacility,
    FpnaForecast,
    FpnaForecastEntry,
    FpnaJob,
    FpnaScenario,
    FpnaTransfer,
)
from app.modules.fpna.svc_cash import CashMixin
from app.modules.fpna.svc_debt import _rows_from_json

MAX_ATTEMPTS = 3
REQUIRED_FEEDS = {"payroll", "contractor_bills", "opening_balance"}
NO_CONNECTOR = {
    "procurement",
    "supplier_payment_schedules",
    "vendor_invoices",
    "other_liabilities",
    "loan_repayments",
}
CUSTOMER_STAGES = {"booking", "aos", "clp", "customer_loan"}


def _coverage(statuses: list[Any]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for s in statuses:
        if s.status == "current":
            status = "complete"
        elif s.status == "partial":
            status = "partial"
        elif s.source in NO_CONNECTOR:
            status = "unavailable"
        elif s.status == "missing":
            status = "missing" if s.source in REQUIRED_FEEDS else "unavailable"
        else:
            status = s.status
        cur = out.get(s.source)
        if cur is None or ["complete", "partial", "unavailable", "stale", "missing"].index(
            status
        ) > ["complete", "partial", "unavailable", "stale", "missing"].index(cur["status"]):
            out[s.source] = {
                "source": s.source,
                "status": status,
                "as_of": datetime.now(UTC).isoformat(),
                "reason": s.reason,
            }
    return list(out.values())


class ForecastMixin(CashMixin):
    # --- scenarios --------------------------------------------------------------------------------

    def _scn_dto(self, s: FpnaScenario) -> Rc4Scenario:
        return Rc4Scenario(
            id=s.id,
            project_id=s.project_id,
            version=s.version,
            status=s.status,
            approval_id=s.approval_id,
            data=Rc4ScenarioInput.model_validate(s.data),
        )

    async def rc4_create_scenario(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: Rc4ScenarioInput,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Scenario]:
            base = await self.session.scalar(
                select(FpnaForecast.id).where(
                    FpnaForecast.id == body.base_forecast_id, FpnaForecast.project_id == project_id
                )
            )
            if base is None:
                raise NotFoundError("The base forecast was not found.")
            for f in (body.sales_factor, body.cost_factor):
                if calc.dec(f) < 0:
                    raise UnprocessableError("A factor cannot be negative.")
            if abs(body.collection_delay_days) > 365 or abs(body.payable_delay_days) > 365:
                raise UnprocessableError("A delay is at most a year either way.")
            if not body.include_financing and body.financing_draws:
                raise PolicyMissingError("Financing draws need include_financing.")
            if any(calc.dec(d.amount) <= 0 for d in body.financing_draws):
                raise UnprocessableError("A financing draw is positive.")
            s = FpnaScenario(
                organization_id=caller.organization_id,
                project_id=project_id,
                data=body.model_dump(mode="json"),
                created_by=caller.context.actor_id,
            )
            self.session.add(s)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_scenario",
                s.id,
                s.version,
                "created",
                body.name,
                [("name", None, body.name)],
            )
            return 201, self._scn_dto(s)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.scenario.create", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_list_scenarios(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4ScenarioPage:
        await self.project(caller, project_id)
        stmt = select(FpnaScenario).where(
            FpnaScenario.project_id == project_id,
            FpnaScenario.organization_id == caller.organization_id,
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaScenario.created_at, FpnaScenario.id, cursor, limit)
            )
        )
        return Rc4ScenarioPage(
            items=[self._scn_dto(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    # --- jobs -------------------------------------------------------------------------------------

    def _job_dto(self, j: FpnaJob) -> Rc4Job:
        return Rc4Job(
            id=j.id, state=j.state, result_id=j.result_id, error=j.error, updated_at=j.updated_at
        )

    async def rc4_run_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4Run, idempotency_key: str
    ) -> Stored:
        await self.scope_projects(caller, project_id, body.scope)

        async def work() -> tuple[int, Rc4Job]:
            acc = await self.session.scalar(
                text(
                    "SELECT 1 FROM bank_accounts WHERE id = :a AND project_id = :p AND organization_id = :o"
                ),
                {"a": body.opening_source_id, "p": project_id, "o": caller.organization_id},
            )
            if acc is None:
                raise UnprocessableError(
                    "The opening source is not a bank account of this project."
                )
            if body.scenario_id is not None:
                found = await self.session.scalar(
                    select(FpnaScenario.id).where(
                        FpnaScenario.id == body.scenario_id, FpnaScenario.project_id == project_id
                    )
                )
                if found is None:
                    raise NotFoundError("Scenario not found.")
            if body.start.day != 1 and body.grain == "month":
                raise UnprocessableError("A monthly view starts on the first of a month.")
            params = body.model_dump(mode="json", exclude_none=True)
            key = calc.digest([str(project_id), params])
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"fpna-job:{project_id}:{key}"},
            )
            open_job = await self.session.scalar(
                select(FpnaJob).where(
                    FpnaJob.project_id == project_id,
                    FpnaJob.coalesce_key == key,
                    FpnaJob.state.in_(("queued", "running")),
                )
            )
            if (
                open_job is not None
            ):  # the same request already waits: one job, however often it is asked
                return 202, self._job_dto(open_job)
            job = FpnaJob(
                organization_id=caller.organization_id,
                project_id=project_id,
                params=params,
                coalesce_key=key,
                requested_by=caller.context.actor_id,
            )
            self.session.add(job)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_forecast_job",
                job.id,
                1,
                "queued",
                None,
                [("scope", None, body.scope)],
            )
            return 202, self._job_dto(job)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.forecast.run", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_get_job(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Job:
        await self.project(caller, project_id)
        j = await self.session.scalar(
            select(FpnaJob).where(
                FpnaJob.id == id,
                FpnaJob.project_id == project_id,
                FpnaJob.organization_id == caller.organization_id,
            )
        )
        if j is None:
            raise NotFoundError("Job not found.")
        return self._job_dto(j)

    # --- the calculation --------------------------------------------------------------------------

    async def _period_bounds(self, run: Rc4Run) -> list[tuple[date, date]]:
        end_all = (
            calc.add_months(date(run.start.year, run.start.month, 1), run.months)
            if run.grain == "month"
            else run.start + timedelta(days=round(run.months * 30.4375)) - timedelta(days=1)
        )
        if run.grain == "month":
            return [
                (
                    calc.add_months(date(run.start.year, run.start.month, 1), i),
                    calc.month_end(calc.add_months(date(run.start.year, run.start.month, 1), i)),
                )
                for i in range(run.months)
            ]
        if run.grain == "week":
            return calc.weekly_boundaries(run.start, end_all)
        return [
            (run.start + timedelta(days=i), run.start + timedelta(days=i))
            for i in range((end_all - run.start).days + 1)
        ]

    async def compute(
        self,
        org: uuid.UUID,
        project_ids: list[uuid.UUID],
        request_project: uuid.UUID,
        run: Rc4Run,
        scenario: dict[str, Any] | None,
        job_id: uuid.UUID | None,
    ) -> FpnaForecast:
        bounds = await self._period_bounds(run)
        flows = [calc.Flows() for _ in bounds]
        h_start, h_end = bounds[0][0], bounds[-1][1]
        unscheduled = beyond = Decimal(0)
        openings: list[Decimal | None] = []
        all_cov: list[dict[str, Any]] = []
        entries: list[dict[str, Any]] = []
        pct = Decimal(0)
        versions: dict[str, Any] = {}
        c_delay = int(scenario["collection_delay_days"]) if scenario else 0
        p_delay = int(scenario["payable_delay_days"]) if scenario else 0
        s_factor = calc.dec(scenario["sales_factor"]) if scenario else Decimal(1)
        k_factor = calc.dec(scenario["cost_factor"]) if scenario else Decimal(1)
        financing_on = run.include_financing and (
            scenario is None or scenario.get("include_financing", True)
        )

        def place(d: date) -> int | None:
            for i, (a, b) in enumerate(bounds):
                if a <= d <= b:
                    return i
            return None

        from app.modules.forecast import sources as fs

        # Both legs of a transfer between two projects of the view add nothing to it.
        skip = await self.internal_transfer_legs(project_ids)
        # A forecast of a past day reads the cash register as that day saw it, in a savepoint that is
        # undone afterwards: the shared register always describes today and a pinned run never
        # rewrites it (a later rolling view would otherwise see the past, or the past the present).
        pinned = run.as_of < await self.today(org, request_project)
        for pid in project_ids:
            savepoint = await self.session.begin_nested() if pinned else None
            statuses = await self.rebuild_cash(org, pid, run.as_of)
            all_cov += _coverage(statuses)
            account = (
                run.opening_source_id
                if pid == request_project
                else await self.session.scalar(
                    text(
                        "SELECT id FROM bank_accounts WHERE project_id = :p AND organization_id = :o AND is_active ORDER BY created_at LIMIT 1"
                    ),
                    {"p": pid, "o": org},
                )
            )
            start_bal0, anchor_day, why = (
                (None, None, "No bank account is set as the opening source.")
                if account is None
                else await fs.anchor(self.session, org, pid, account, h_start)
            )
            cash = list(
                await self.session.scalars(
                    select(FpnaCash).where(FpnaCash.project_id == pid, FpnaCash.stage != "reversed")
                )
            )
            events = {
                e.id: e
                for e in await self.session.scalars(
                    select(FpnaDebtEvent).where(
                        FpnaDebtEvent.project_id == pid, FpnaDebtEvent.status == "approved"
                    )
                )
            }
            moved = Decimal(0)
            for c in cash:
                if c.id in skip:
                    continue
                kind = c.source.get("hint", "")
                debt = (
                    events.get(uuid.UUID(c.obligation_key[5:]))
                    if c.obligation_key.startswith("debt:")
                    else None
                )
                if c.stage == "cleared":
                    d = c.cleared_on or run.as_of
                    if anchor_day and anchor_day <= d < h_start:
                        moved += c.amount if c.direction == "in" else -c.amount
                    i = place(d)
                    if i is None or d > run.as_of:
                        continue
                    amount, expected = c.amount, False
                else:
                    if c.remaining <= 0:
                        continue
                    d0 = c.forecast_on or c.due_on
                    if d0 is None:
                        unscheduled += c.remaining
                        continue
                    d = max(d0, run.as_of)
                    d += timedelta(days=c_delay if c.direction == "in" else p_delay)
                    d = max(d, h_start)
                    amount = c.remaining
                    if c.direction == "in" and c.stage == "planned":
                        amount *= s_factor
                    if c.direction == "out" and c.stage in ("planned", "committed"):
                        amount *= k_factor
                    amount = calc.q(amount)
                    expected = True
                    # "Without new borrowing" drops funding that is still to come. A draw dated on or
                    # before the as-of day has happened: it stays, exactly as in the run with funding.
                    if (
                        not financing_on
                        and c.direction == "in"
                        and c.class_ == "financing"
                        and (d0 or run.as_of) > run.as_of
                    ):
                        continue
                    i = place(d)
                    if i is None:
                        beyond += amount
                        continue
                f = flows[i]
                if debt is not None:
                    if debt.kind == "draw":
                        f.financing_in += debt.principal
                    else:
                        f.principal += debt.principal
                        f.interest += debt.interest
                        f.fees += debt.fees
                elif c.direction == "in":
                    if c.class_ == "financing":
                        f.financing_in += amount
                    elif kind in CUSTOMER_STAGES:
                        f.collected += amount
                    else:
                        f.other_in += amount
                elif c.class_ == "financing":
                    f.interest += amount
                elif c.class_ == "investing":
                    f.investing_out += amount
                else:
                    f.operating_out += amount
                entries.append(
                    {
                        **self.cash_dto(c).model_dump(mode="json", by_alias=True),
                        "forecast_on": d.isoformat() if expected else None,
                    }
                )
            for fac in await self.session.scalars(
                select(FpnaFacility).where(
                    FpnaFacility.project_id == pid, FpnaFacility.status == "active"
                )
            ):
                paid = sum(
                    (
                        e.principal + e.interest + e.fees
                        for e in events.values()
                        if e.facility_id == fac.id and e.kind in ("repayment", "prepayment")
                    ),
                    Decimal(0),
                )
                # The schedule is built on the sanction; principal and interest are owed only on what was
                # drawn. An annuity is linear in its principal, so those scale by drawn / sanctioned; fees
                # are charged on the facility and stay as scheduled.
                reversed_ids = {
                    e.reverses_id for e in events.values() if e.kind == "reversal" and e.reverses_id
                }
                drawn = sum(
                    (
                        e.principal
                        for e in events.values()
                        if e.facility_id == fac.id and e.kind == "draw" and e.id not in reversed_ids
                    ),
                    Decimal(0),
                )
                ratio = min(Decimal(1), drawn / fac.sanctioned) if fac.sanctioned else Decimal(0)
                for srow in _rows_from_json(fac.schedule or []):
                    p, n, fee = srow.principal * ratio, srow.interest * ratio, srow.fees
                    due = p + n + fee
                    take = min(paid, due)
                    paid -= take
                    left = due - take
                    if left <= 0 or srow.due_on < run.as_of:
                        continue
                    i = place(max(srow.due_on, h_start))
                    if i is None:
                        beyond += calc.q(left)
                        continue
                    share = left / due
                    flows[i].principal += calc.q(p * share)
                    flows[i].interest += calc.q(n * share)
                    flows[i].fees += calc.q(fee * share)
            st = await self.session.scalar(
                text(
                    "SELECT restricted_cash_percent FROM forecast_settings WHERE project_id = :p AND organization_id = :o"
                ),
                {"p": pid, "o": org},
            )
            pct = max(pct, Decimal(st or 0))
            openings.append(None if start_bal0 is None else start_bal0 + moved)
            if start_bal0 is None:
                all_cov.append(
                    {"source": "opening_balance", "status": "missing", "as_of": None, "reason": why}
                )
            else:
                all_cov.append(
                    {
                        "source": "opening_balance",
                        "status": "complete",
                        "as_of": datetime.now(UTC).isoformat(),
                        "reason": None,
                    }
                )
            rows_used = len(cash)
            if savepoint is not None:
                await savepoint.rollback()
            # The fingerprint describes the source state that is actually stored. A pinned run's
            # transient register (undone just above) is never part of it; fingerprinting inside the
            # savepoint made every historical snapshot look stale at once and refreshed it forever.
            versions[str(pid)] = {
                "cash_rows": rows_used,
                "fingerprint": await self._fingerprint(org, pid),
            }
        if scenario and financing_on:
            for d in scenario.get("financing_draws", []):
                i = place(date.fromisoformat(str(d["on"])))
                if i is not None:
                    flows[i].financing_in += calc.dec(d["amount"])
        # Transfers between projects: say plainly which are not paired in this view or not yet reconciled.
        xfers = list(
            await self.session.scalars(
                select(FpnaTransfer).where(
                    FpnaTransfer.organization_id == org,
                    FpnaTransfer.status.in_(("approved", "recorded")),
                    or_(
                        FpnaTransfer.project_id.in_(project_ids),
                        FpnaTransfer.destination_project_id.in_(project_ids),
                    ),
                )
            )
        )
        if xfers:
            unpaired = sum(
                1
                for x in xfers
                if x.project_id not in project_ids or x.destination_project_id not in project_ids
            )
            by_key: dict[str, Decimal] = {}
            for leg in await self.session.scalars(
                select(FpnaCash).where(
                    FpnaCash.project_id.in_(project_ids),
                    FpnaCash.obligation_key.like("transfer:%"),
                    FpnaCash.stage != "reversed",
                )
            ):
                by_key[leg.obligation_key] = by_key.get(leg.obligation_key, Decimal(0)) + (
                    leg.amount - leg.matched
                )
            unsettled = sum(1 for v in by_key.values() if v > 0)
            parts = []
            if unpaired:
                parts.append(
                    f"{unpaired} transfer(s) have a leg in another project outside this view"
                )
            if unsettled:
                parts.append(f"{unsettled} transfer(s) are not fully reconciled to the bank")
            all_cov.append(
                {
                    "source": "internal_transfers",
                    "status": "partial" if parts else "complete",
                    "as_of": datetime.now(UTC).isoformat(),
                    "reason": "; ".join(parts) or None,
                }
            )
        merged: dict[str, dict[str, Any]] = {}
        for cv in all_cov:
            cur = merged.get(cv["source"])
            order = ["complete", "partial", "unavailable", "stale", "missing"]
            if cur is None or order.index(cv["status"]) > order.index(cur["status"]):
                merged[cv["source"]] = cv
        coverage = list(merged.values())
        complete = not any(cv["status"] in ("missing", "stale") for cv in coverage)
        opening = (
            None
            if any(o is None for o in openings)
            else sum((o for o in openings if o is not None), Decimal(0))
        )
        periods: list[dict[str, Any]] = []
        prev: Decimal | None = opening if complete else None
        first_breach: date | None = None
        peak: Decimal | None = None
        for (a, b), f in zip(bounds, flows, strict=True):
            step = calc.roll(prev, f, Decimal(run.reserve), Decimal(0))
            closing = step["closing"]
            restricted: Decimal | None = None
            if closing is not None:
                restricted = calc.q(max(Decimal(0), closing) * pct / 100)
                step = calc.roll(prev, f, Decimal(run.reserve), restricted)
            gap = step["gap"]
            if gap is not None and gap > 0:
                first_breach = first_breach or a
                peak = gap if peak is None else max(peak, gap)
            available = step["available"]
            periods.append(
                {
                    "start": a.isoformat(),
                    "end": b.isoformat(),
                    "opening": None if prev is None else calc.text(prev),
                    "collected": calc.text(f.collected),
                    "other_in": calc.text(f.other_in),
                    "financing_in": calc.text(f.financing_in),
                    "operating_out": calc.text(f.operating_out),
                    "investing_out": calc.text(f.investing_out),
                    "principal": calc.text(f.principal),
                    "interest": calc.text(f.interest),
                    "fees": calc.text(f.fees),
                    "closing": None if closing is None else calc.text(closing),
                    "restricted": None if restricted is None else calc.text(restricted),
                    "available": None if available is None else calc.text(available),
                    "gap": None if gap is None else calc.text(gap),
                }
            )
            prev = closing
        fingerprint = calc.digest([versions, run.model_dump(mode="json"), scenario])
        row = FpnaForecast(
            organization_id=org, project_id=request_project, run=run.model_dump(mode="json", exclude_none=True), coverage=coverage, complete=complete,
            periods=periods, first_breach=first_breach, peak_gap=peak, unscheduled=unscheduled, out_of_horizon=beyond,
            scope_projects=[str(p) for p in project_ids], source_versions=versions, fingerprint=fingerprint, job_id=job_id,
            scenario_id=run.scenario_id, generated_at=utcnow(),
        )  # fmt: skip
        self.session.add(row)
        await self.session.flush()
        for e in entries:
            self.session.add(
                FpnaForecastEntry(
                    organization_id=org, project_id=request_project, forecast_id=row.id, payload=e
                )
            )
        await self.session.flush()
        return row

    async def _fingerprint(self, org: uuid.UUID, project_id: uuid.UUID) -> str:
        from app.modules.forecast.service import ForecastService

        # Only the register rows that are themselves sources (debt, transfer, assumption) count: the
        # obligation rows are derived from the records fingerprinted below, so rebuilding them is not a change.
        base = await ForecastService(self.session).inputs_fingerprint(org, project_id)
        extra = (
            await self.session.execute(
                text(
                    "SELECT (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_cash WHERE project_id = :p"
                    "   AND (obligation_key LIKE 'debt:%' OR obligation_key LIKE 'transfer:%' OR obligation_key LIKE 'assumption:%')),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_debt_events WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_facilities WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_matches WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(m.decided_at)::text, '') FROM reconciliation_matches m"
                    "   JOIN bank_statement_lines l ON l.id = m.bank_line_id JOIN bank_accounts a ON a.id = l.bank_account_id"
                    "   WHERE a.project_id = :p AND m.status = 'confirmed'),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM bank_financing_entries WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(x.updated_at)::text, '') FROM bank_adjustments x"
                    "   JOIN bank_accounts a ON a.id = x.bank_account_id WHERE a.project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM sales_plans WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(sum(m.percent)::text, '') || ':' || coalesce(max(m.expected_on)::text, '')"
                    "   || ':' || coalesce(max(m.completed_on)::text, '') FROM payment_plan_milestones m"
                    "   JOIN payment_plans pl ON pl.id = m.plan_id WHERE pl.project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM payment_milestone_mappings WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM construction_milestones WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM unit_milestones WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_source_mappings WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_plans WHERE project_id = :p),"
                    " (SELECT count(*) || ':' || coalesce(max(updated_at)::text, '') FROM fpna_transfers"
                    "   WHERE project_id = :p OR destination_project_id = :p)"
                ),
                {"p": project_id},
            )
        ).one()
        return calc.digest([base, list(extra)])

    # --- reading ----------------------------------------------------------------------------------

    def forecast_dto(self, f: FpnaForecast) -> Rc4Forecast:
        return Rc4Forecast(
            id=f.id, data=Rc4Run.model_validate(f.run), generated_at=f.generated_at,
            coverage=[Rc4Coverage.model_validate(c) for c in f.coverage], complete=f.complete,
            periods=[Rc4Period.model_validate(p) for p in f.periods], first_breach=f.first_breach,
            peak_gap=None if f.peak_gap is None else calc.text(f.peak_gap), unscheduled=calc.text(f.unscheduled),
            out_of_horizon=calc.text(f.out_of_horizon), scope_projects=[uuid.UUID(p) for p in f.scope_projects],
        )  # fmt: skip

    async def _forecast_row(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID
    ) -> FpnaForecast:
        row = await self.session.scalar(
            select(FpnaForecast).where(
                FpnaForecast.id == fid,
                FpnaForecast.project_id == project_id,
                FpnaForecast.organization_id == caller.organization_id,
            )
        )
        if row is None:
            raise NotFoundError("Forecast not found.")
        if row.run.get("scope") == "organization" and not caller.can("fpna_access:organization"):
            raise NotFoundError("Forecast not found.")
        return row

    async def rc4_get_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Forecast:
        await self.project(caller, project_id)
        return self.forecast_dto(await self._forecast_row(caller, project_id, id))

    async def rc4_list_forecasts(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        scope: str,
        scenario_id: uuid.UUID | None = None,
        as_of: date | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4ForecastPage:
        await self.scope_projects(caller, project_id, scope)
        stmt = select(FpnaForecast).where(
            FpnaForecast.project_id == project_id,
            FpnaForecast.organization_id == caller.organization_id,
            FpnaForecast.run["scope"].astext == scope,
        )
        if scenario_id:
            stmt = stmt.where(FpnaForecast.scenario_id == scenario_id)
        if as_of:
            stmt = stmt.where(FpnaForecast.run["as_of"].astext == as_of.isoformat())
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt, FpnaForecast.created_at, FpnaForecast.id, cursor, limit, newest_first=True
                )
            )
        )
        return Rc4ForecastPage(
            items=[self.forecast_dto(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_list_entries(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        *,
        start: date,
        end: date,
        direction: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4CashPage:
        await self.project(caller, project_id)
        await self._forecast_row(caller, project_id, id)
        rows = list(
            await self.session.scalars(
                select(FpnaForecastEntry)
                .where(FpnaForecastEntry.forecast_id == id)
                .order_by(FpnaForecastEntry.id)
            )
        )
        out = []
        for r in rows:
            p = r.payload
            d = date.fromisoformat(
                p.get("cleared_on") or p.get("forecast_on") or p.get("due_on") or start.isoformat()
            )
            if start <= d <= end and (direction is None or p["direction"] == direction):
                out.append((r.id, p))
        after = decode_cursor(cursor, 1)
        if after:
            out = [x for x in out if str(x[0]) > after[0]]
        page = out[:limit]
        from app.modules.fpna.contract import Rc4Cash

        return Rc4CashPage(
            items=[Rc4Cash.model_validate(p) for _, p in page],
            next_cursor=encode_cursor(str(page[-1][0])) if len(out) > limit else None,
        )


# --- the worker -----------------------------------------------------------------------------------


async def process_jobs(session: Any, *, limit: int = 20) -> dict[str, int]:
    """Work out waiting forecast jobs: retry a failure with back-off, requeue a lost worker's job, and
    reuse a snapshot whose inputs have not moved. Safe to run twice at once."""
    from app.db.tenancy import bind_tenant

    counts = {"succeeded": 0, "failed": 0, "recovered": 0, "reused": 0}
    now = datetime.now(UTC)
    for job in list(
        await session.scalars(
            select(FpnaJob).where(
                FpnaJob.state == "running", FpnaJob.locked_at < now - timedelta(minutes=10)
            )
        )
    ):
        job.state, job.locked_at = "queued", None
        job.error = "The worker stopped; the job was requeued."
        counts["recovered"] += 1
    await session.commit()
    ids = list(
        await session.scalars(
            select(FpnaJob.id)
            .where(
                FpnaJob.state == "queued",
                (FpnaJob.next_attempt_at.is_(None)) | (FpnaJob.next_attempt_at <= now),
            )
            .order_by(FpnaJob.created_at, FpnaJob.id)
            .limit(limit)
        )
    )
    for jid in ids:
        job = await session.scalar(
            select(FpnaJob)
            .where(FpnaJob.id == jid, FpnaJob.state == "queued")
            .with_for_update(skip_locked=True)
        )
        if job is None:
            continue
        await bind_tenant(session, job.organization_id)
        job.state, job.locked_at, job.attempts = "running", now, job.attempts + 1
        await session.commit()
        svc = ForecastMixin(session)
        try:
            run = Rc4Run.model_validate(job.params)
            scenario = None
            if run.scenario_id is not None:
                s = await session.get(FpnaScenario, run.scenario_id)
                scenario = s.data if s else None
            projects = [job.project_id]
            if run.scope == "organization":
                projects = [
                    r.id
                    for r in await session.execute(
                        text(
                            "SELECT id FROM projects WHERE organization_id = :o ORDER BY id LIMIT 200"
                        ),
                        {"o": job.organization_id},
                    )
                ]
            async with session.begin_nested():
                row = await svc.compute(
                    job.organization_id, projects, job.project_id, run, scenario, job.id
                )
                twin = await session.scalar(
                    select(FpnaForecast)
                    .where(
                        FpnaForecast.project_id == job.project_id,
                        FpnaForecast.fingerprint == row.fingerprint,
                        FpnaForecast.id != row.id,
                    )
                    .order_by(FpnaForecast.created_at.desc())
                    .limit(1)
                )
                if twin is not None:  # nothing it reads has moved: keep the earlier snapshot
                    await session.delete(row)
                    await session.flush()
                    row = twin
                    counts["reused"] += 1
                else:  # a new snapshot keeps how it was made
                    from app.modules.forecast.interface import is_rolling, project_zone
                    from app.modules.forecast.versions import stamp

                    zone = await project_zone(session, job.organization_id, job.project_id)
                    rolling = zone is not None and is_rolling(run.as_of, row.generated_at, zone)
                    await stamp(
                        session, kind="planning", organization_id=job.organization_id,
                        project_id=job.project_id, forecast_id=row.id, as_of=run.as_of,
                        calculated_at=row.generated_at, pinned=not rolling, scenario_id=run.scenario_id,
                        source_fingerprint=row.fingerprint, source_versions=row.source_versions,
                        assumptions={
                            "run": job.params, "scenario": scenario,
                            # what the calculation actually applied, kept so a financing and an
                            # operations-only version compare on recorded facts (RC4 final.2)
                            "financing": {
                                "requested": bool(run.include_financing),
                                "effective": bool(run.include_financing and (
                                    scenario is None or scenario.get("include_financing", True)
                                )),
                                "debt_service_basis": "drawn_share_of_sanction",
                                "fees_basis": "as_scheduled",
                                "reserve": run.reserve,
                            },
                        },
                        trigger=job.trigger, parent_id=job.parent_id,
                    )  # fmt: skip
            job.state, job.result_id, job.error, job.locked_at = "succeeded", row.id, None, None
            counts["succeeded"] += 1
        except Exception as exc:  # recorded on the job, retried with back-off
            job.error = f"{type(exc).__name__}: {exc}"[:500]
            job.locked_at = None
            if job.attempts >= MAX_ATTEMPTS:
                job.state = "failed"
            else:
                job.state, job.next_attempt_at = "queued", now + timedelta(minutes=2**job.attempts)
            counts["failed"] += 1
        await session.commit()
    return counts


# --- keeping snapshots fresh ----------------------------------------------------------------------


async def moved_projects(session: Any, f: FpnaForecast) -> list[str]:
    """The projects of this snapshot whose records have changed since it was worked out."""
    svc = ForecastMixin(session)
    moved = []
    for pid in f.scope_projects:
        now = await svc._fingerprint(f.organization_id, uuid.UUID(pid))
        if (f.source_versions.get(pid) or {}).get("fingerprint") != now:
            moved.append(pid)
    return moved


async def queue_refresh(session: Any, f: FpnaForecast) -> bool:
    """Ask for the same run again (the same request waiting already is reused). False if one waits."""
    from app.db.tenancy import bind_tenant
    from app.modules.forecast.interface import is_rolling
    from app.modules.planhub.models import PlanningAudit

    await bind_tenant(session, f.organization_id)
    zone = await session.scalar(
        text("SELECT timezone FROM projects WHERE id = :p"), {"p": f.project_id}
    )
    params = dict(f.run)
    # A snapshot asked for the day it was made rolls to the new day; one asked for any other day (a past
    # cutoff) keeps its own, so the same request gives the same figures on any day.
    if zone and is_rolling(date.fromisoformat(str(f.run["as_of"])), f.generated_at, zone):
        params["as_of"] = (
            await session.scalar(text("SELECT (now() AT TIME ZONE :z)::date"), {"z": zone})
        ).isoformat()
    key = calc.digest([str(f.project_id), params])
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"fpna-job:{f.project_id}:{key}"},
    )
    waiting = await session.scalar(
        select(FpnaJob.id).where(
            FpnaJob.project_id == f.project_id,
            FpnaJob.coalesce_key == key,
            FpnaJob.state.in_(("queued", "running")),
        )
    )
    if waiting is not None:
        return False
    job = FpnaJob(
        organization_id=f.organization_id,
        project_id=f.project_id,
        params=params,
        coalesce_key=key,
        trigger="automatic",
        parent_id=f.id,
    )
    session.add(job)
    await session.flush()
    session.add(
        PlanningAudit(
            organization_id=f.organization_id, project_id=f.project_id, actor_id=None,
            source_type="fpna_forecast_job", source_id=job.id, source_version=1,
            action="queued", reason="A record it reads changed; refreshed automatically", detail={},
        )
    )  # fmt: skip
    return True


async def sweep_stale(
    session: Any,
    *,
    organization_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    limit: int = 50,
    commit: bool = True,
) -> int:
    """Queue a fresh run for every latest snapshot (one per project and request) whose source records
    have moved. Called when a change event arrives and on every worker pass, so a change of any source
    produces a fresh forecast without anyone pressing Recalculate. Failures and retries are the job's
    own (``process_jobs``); a burst of changes is one job."""
    import json

    stmt = select(FpnaForecast).order_by(FpnaForecast.generated_at.desc()).limit(500)
    if organization_id is not None:
        stmt = stmt.where(FpnaForecast.organization_id == organization_id)
    if project_id is not None:
        stmt = stmt.where(FpnaForecast.project_id == project_id)
    from app.modules.forecast.interface import is_rolling

    snapshots = list(await session.scalars(stmt))
    # only the projects these (at most 500) snapshots belong to, never the whole projects table
    ids = list({f.project_id for f in snapshots})
    zones = {
        r.id: r.timezone
        for r in await session.execute(
            text("SELECT id, timezone FROM projects WHERE id = ANY(:ids)"), {"ids": ids}
        )
    }
    groups: dict[tuple[str, str], list[FpnaForecast]] = {}
    for f in snapshots:
        shown = dict(f.run)
        zone = zones.get(f.project_id)
        if zone and is_rolling(date.fromisoformat(str(f.run["as_of"])), f.generated_at, zone):
            shown["as_of"] = "rolling"  # a rolling request is one request, whatever day it ran on
        groups.setdefault((str(f.project_id), json.dumps(shown, sort_keys=True)), []).append(f)
    queued = 0
    for found in list(groups.values())[:limit]:
        # a request is fresh while any of its snapshots still matches the records (the newest two or
        # three are enough: older ones are never fresher than the newest)
        fresh = False
        for f in found[:3]:
            if not await moved_projects(session, f):
                fresh = True
                break
        if fresh:
            continue
        if await queue_refresh(session, found[0]):
            queued += 1
    if commit:  # a caller inside its own transaction (an event handler) commits for itself
        await session.commit()
    return queued
