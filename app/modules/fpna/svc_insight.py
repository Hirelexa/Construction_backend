"""AI financial insights (S19): six deterministic evidence services, optionally worded by a model.

Every number comes from a typed calculation with its period and source; a record's own text never
reaches an instruction. No model provider is configured here, so the rules run alone and say so
(``generated_by = rules``; ``insight_provider`` holds the optional, never-configured seam). A review or dismissal posts nothing; converting a suggestion goes through
the ordinary adjustment preview and approval.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import NotFoundError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna import insight_provider as provider
from app.modules.fpna.base import Stored, now, source
from app.modules.fpna.contract import (
    Rc4Analyse,
    Rc4Evidence,
    Rc4Insight,
    Rc4InsightPage,
    Rc4Leg,
    Rc4MoveInput,
    Rc4Review,
)
from app.modules.fpna.errors import InvalidTransitionError
from app.modules.fpna.models import FpnaForecast, FpnaInsight, FpnaPlan, FpnaPlanLine
from app.modules.fpna.svc_forecast import ForecastMixin
from app.modules.planhub.errors import StaleVersionError

RULES_VERSION = "rules-1"
VALID_DAYS = 7


class InsightMixin(ForecastMixin):
    def insight_dto(self, i: FpnaInsight) -> Rc4Insight:
        return Rc4Insight(
            id=i.id, version=i.version, kind=i.kind, status=i.status, title=i.title, rationale=i.rationale,
            evidence=[Rc4Evidence.model_validate(e) for e in i.evidence], confidence=None if i.confidence is None else format(i.confidence, "f"),
            limitations=list(i.limitations), generated_by=i.generated_by, model_version=i.model_version,
            generated_at=i.generated_at, expires_at=i.expires_at,
            suggested=Rc4MoveInput.model_validate(i.suggested) if i.suggested else None, linked_request_id=i.linked_request_id,
        )  # fmt: skip

    def _ev(
        self,
        project_id: uuid.UUID,
        metric: str,
        value: Any,
        unit: str,
        src_type: str,
        ref: str,
        entity: uuid.UUID,
    ) -> dict[str, Any]:
        return Rc4Evidence(
            metric=metric,
            value=str(value),
            unit=unit,
            source=source("fpna", src_type, entity, project_id, 1, ref),
            as_of=now(),
        ).model_dump(mode="json")

    async def rc4_analyse(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4Analyse, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4InsightPage]:
            today = await self.today(caller.organization_id, project_id)
            fc = await self.session.scalar(
                select(FpnaForecast).where(
                    FpnaForecast.id == body.forecast_id, FpnaForecast.project_id == project_id
                )
            )
            if fc is None:
                raise NotFoundError("Forecast not found.")
            month = calc.first_of(body.month)
            found: list[dict[str, Any]] = []
            limits_common = [
                "Rule-based: no probability is estimated.",
                "Only records you may read are used.",
            ]

            # shortage: the first period the reserve is breached
            if fc.first_breach and fc.peak_gap and caller.can("fpna_forecast:view"):
                found.append(
                    dict(
                        kind="shortage",
                        title="Cash falls below the reserve",
                        rationale=f"Available cash is below the reserve from {fc.first_breach.isoformat()}.",
                        evidence=[
                            self._ev(
                                project_id,
                                "first_breach",
                                fc.first_breach.isoformat(),
                                "date",
                                "forecast",
                                "First reserve breach",
                                fc.id,
                            ),
                            self._ev(
                                project_id,
                                "peak_gap",
                                calc.text(fc.peak_gap),
                                "INR",
                                "forecast",
                                "Largest shortfall",
                                fc.id,
                            ),
                        ],
                        limitations=[
                            *limits_common,
                            "A suggestion needs borrowing or deferral decisions made by people.",
                        ],
                        suggested=None,
                    )
                )
            # budget insights from the active plans
            if caller.can("fpna_budget:view"):
                plans = list(
                    await self.session.scalars(
                        select(FpnaPlan).where(
                            FpnaPlan.project_id == project_id, FpnaPlan.status == "active"
                        )
                    )
                )
                rows = await self.use_rows(
                    project_id,
                    caller.organization_id,
                    plans,
                    {month},
                    min(calc.month_end(month), today),
                )
                under = [
                    (p, ln, m, u)
                    for p, ln, m, u in rows
                    if u.transferable > 0 and calc.month_end(m) <= today
                ]
                nxt = calc.add_months(month, 1)
                for p, ln, m, u in under[:3]:
                    in_year = nxt in calc.fiscal_months(p.fiscal_start)
                    sug = (
                        Rc4MoveInput(
                            kind="carry_next",
                            reason="Carry unused authority to next month",
                            legs=[
                                Rc4Leg(
                                    plan_id=p.id,
                                    line_key=ln.key,
                                    month=calc.month_key(m),
                                    delta="-" + calc.text(u.transferable),
                                    expected_version=p.version,
                                ),
                                Rc4Leg(
                                    plan_id=p.id,
                                    line_key=ln.key,
                                    month=calc.month_key(nxt),
                                    delta=calc.text(u.transferable),
                                    expected_version=p.version,
                                ),
                            ],
                            reserve_delta="0.00",
                            authority_delta="0.00",
                        )
                        if in_year
                        else None
                    )
                    found.append(
                        dict(
                            kind="underspend",
                            title="Unused budget authority",
                            rationale=f"{calc.text(u.transferable)} of {calc.month_key(m)} was neither spent nor committed.",
                            evidence=[
                                self._ev(
                                    project_id,
                                    "transferable",
                                    calc.text(u.transferable),
                                    "INR",
                                    "budget_use",
                                    f"{calc.month_key(m)} utilization",
                                    ln.key,
                                ),
                                self._ev(
                                    project_id,
                                    "revised",
                                    calc.text(u.revised),
                                    "INR",
                                    "budget_use",
                                    f"{calc.month_key(m)} authority",
                                    ln.key,
                                ),
                            ],
                            limitations=[
                                *limits_common,
                                "Uncommitted balances only; spend not yet recorded is not known.",
                            ],
                            suggested=sug.model_dump(mode="json") if sug else None,
                        )
                    )
                for p, ln, m, u in [r for r in rows if r[3].available < 0][:3]:
                    found.append(
                        dict(
                            kind="overrun",
                            title="Spending is above the approved authority",
                            rationale=f"{calc.month_key(m)} is {calc.text(-u.available)} over.",
                            evidence=[
                                self._ev(
                                    project_id,
                                    "overrun",
                                    calc.text(-u.available),
                                    "INR",
                                    "budget_use",
                                    f"{calc.month_key(m)} utilization",
                                    ln.key,
                                ),
                                self._ev(
                                    project_id,
                                    "revised",
                                    calc.text(u.revised),
                                    "INR",
                                    "budget_use",
                                    f"{calc.month_key(m)} authority",
                                    ln.key,
                                ),
                            ],
                            limitations=[
                                *limits_common,
                                "The liability is real whatever the budget; this only asks for authority to be covered.",
                            ],
                            suggested=None,
                        )
                    )
            # collection risk: overdue receivables against what is expected this month
            if caller.can("fpna_cash:view"):
                od = await self.session.scalar(
                    text(
                        "SELECT coalesce(sum(total_amount - received_amount), 0) FROM invoices WHERE project_id = :p AND voided_at IS NULL AND due_date < :d AND received_amount < total_amount"
                    ),
                    {"p": project_id, "d": today},
                )
                total = await self.session.scalar(
                    text(
                        "SELECT coalesce(sum(total_amount - received_amount), 0) FROM invoices WHERE project_id = :p AND voided_at IS NULL AND received_amount < total_amount"
                    ),
                    {"p": project_id},
                )
                if (
                    od
                    and Decimal(od) > 0
                    and total
                    and Decimal(od) / Decimal(total) >= Decimal("0.2")
                ):
                    found.append(
                        dict(
                            kind="collection_risk",
                            title="Overdue demands are a large share of what is owed",
                            rationale="Overdue demands are at least a fifth of all unpaid demands (a fixed rule, not a prediction).",
                            evidence=[
                                self._ev(
                                    project_id,
                                    "overdue",
                                    calc.text(Decimal(od)),
                                    "INR",
                                    "receivables",
                                    "Overdue demands",
                                    project_id,
                                ),
                                self._ev(
                                    project_id,
                                    "owed",
                                    calc.text(Decimal(total)),
                                    "INR",
                                    "receivables",
                                    "Unpaid demands",
                                    project_id,
                                ),
                            ],
                            limitations=[*limits_common, "No history of payment delays was used."],
                            suggested=None,
                        )
                    )
            # channel cost per net booking: nothing is invented when there are no bookings
            if caller.can("fpna_budget:view"):
                spend = await self.session.scalar(
                    text(
                        "SELECT coalesce(sum(amount), 0) FROM spend_entries WHERE project_id = :p AND voided_at IS NULL AND spend_date BETWEEN :a AND :z"
                    ),
                    {"p": project_id, "a": month, "z": calc.month_end(month)},
                )
                bookings = await self.session.scalar(
                    text(
                        "SELECT count(*) FROM bookings WHERE project_id = :p AND status <> 'cancelled' AND booked_on BETWEEN :a AND :z"
                    ),
                    {"p": project_id, "a": month, "z": calc.month_end(month)},
                )
                if Decimal(spend or 0) > 0 and bookings:
                    per = calc.q(Decimal(spend) / int(bookings))
                    avg = await self.session.scalar(
                        text(
                            "SELECT coalesce(avg(base_price), 0) FROM bookings WHERE project_id = :p AND status <> 'cancelled'"
                        ),
                        {"p": project_id},
                    )
                    if avg and per > Decimal(avg) * Decimal("0.02"):
                        found.append(
                            dict(
                                kind="channel_cost",
                                title="Marketing cost per booking is high",
                                rationale=f"{calc.text(per)} was spent per booking in {calc.month_key(month)} (above 2% of the average booking value).",
                                evidence=[
                                    self._ev(
                                        project_id,
                                        "cost_per_booking",
                                        calc.text(per),
                                        "INR",
                                        "marketing",
                                        "Spend over net bookings",
                                        project_id,
                                    ),
                                    self._ev(
                                        project_id,
                                        "bookings",
                                        int(bookings),
                                        "count",
                                        "sales",
                                        "Net bookings",
                                        project_id,
                                    ),
                                ],
                                limitations=[
                                    *limits_common,
                                    "Spend is attributed to the month it was entered.",
                                ],
                                suggested=None,
                            )
                        )
            # debt dependency: the same run without new borrowing
            if caller.can("fpna_forecast:view") and fc.run.get("include_financing"):
                from app.modules.fpna.contract import Rc4Run

                run = Rc4Run.model_validate(
                    {**fc.run, "include_financing": False, "scenario_id": None}
                )
                alt = await self.compute(
                    caller.organization_id,
                    [uuid.UUID(p) for p in fc.scope_projects],
                    project_id,
                    run,
                    None,
                    None,
                )
                dependent = alt.first_breach is not None and fc.first_breach is None
                if dependent:
                    found.append(
                        dict(
                            kind="debt_dependency",
                            title="The plan depends on new borrowing",
                            rationale=f"Without new borrowing cash falls below the reserve from {alt.first_breach.isoformat() if alt.first_breach else ''}.",
                            evidence=[
                                self._ev(
                                    project_id,
                                    "first_breach_without_financing",
                                    alt.first_breach.isoformat() if alt.first_breach else "",
                                    "date",
                                    "forecast",
                                    "Same run without new funding",
                                    fc.id,
                                )
                            ],
                            limitations=[
                                *limits_common,
                                "Existing debt service is kept; only new funding is removed.",
                            ],
                            suggested=None,
                        )
                    )
                await self.session.delete(alt)
                await self.session.flush()
            saved: list[FpnaInsight] = []
            for f in found:
                wording, version, note = await provider.reword(f["kind"], f["evidence"])
                if note:
                    f["limitations"] = [*f["limitations"], note]
                f["wording"], f["version"] = wording, version
                key = f"{f['kind']}:{fc.id}:{calc.month_key(month)}:{f['evidence'][0]['source']['entity_id']}"
                row = await self.session.scalar(
                    select(FpnaInsight).where(
                        FpnaInsight.project_id == project_id, FpnaInsight.dedupe_key == key
                    )
                )
                if row is None:
                    row = FpnaInsight(
                        organization_id=caller.organization_id, project_id=project_id, dedupe_key=key, kind=f["kind"], title=f["title"], rationale=(f["rationale"] + " " + f["wording"]) if f["wording"] else f["rationale"],
                        evidence=f["evidence"], limitations=f["limitations"],
                        generated_by="model" if f["wording"] else "rules", model_version=f["version"] or RULES_VERSION,
                        expires_at=now() + timedelta(days=VALID_DAYS), suggested=f["suggested"],
                    )  # fmt: skip
                    self.session.add(row)
                    await self.session.flush()
                    self.audit(
                        caller,
                        project_id,
                        "fpna_insight",
                        row.id,
                        1,
                        "generated",
                        None,
                        [("kind", None, row.kind)],
                    )
                saved.append(row)
            return 200, Rc4InsightPage(items=[self.insight_dto(r) for r in saved], next_cursor=None)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.insight.analyse", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _insight_in_scope(self, row: FpnaInsight, allowed: frozenset[uuid.UUID]) -> bool:
        """An insight belongs to a department only when it proposes a move of that department's budget
        lines. One about the whole business (cash, borrowing) belongs to no single department."""
        legs = (row.suggested or {}).get("legs") or []
        if not legs:
            return False
        found = await self.session.execute(
            select(FpnaPlanLine.plan_id, FpnaPlanLine.key, FpnaPlanLine.department_id).where(
                FpnaPlanLine.plan_id.in_({uuid.UUID(str(x["plan_id"])) for x in legs})
            )
        )
        dept = {(r.plan_id, r.key): r.department_id for r in found}
        return all(dept.get((uuid.UUID(str(x["plan_id"])), x["line_key"])) in allowed for x in legs)

    async def rc4_list_insights(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        forecast_id: uuid.UUID | None = None,
        month: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4InsightPage:
        await self.project(caller, project_id)
        stmt = select(FpnaInsight).where(
            FpnaInsight.project_id == project_id,
            FpnaInsight.organization_id == caller.organization_id,
        )
        if forecast_id:
            stmt = stmt.where(FpnaInsight.dedupe_key.contains(str(forecast_id)))
        if month:
            stmt = stmt.where(FpnaInsight.dedupe_key.contains(f":{month}:"))
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaInsight.created_at, FpnaInsight.id, cursor, limit)
            )
        )
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None:
            rows = [r for r in rows if await self._insight_in_scope(r, limit_to)]
        return Rc4InsightPage(
            items=[self.insight_dto(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_get_insight(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Insight:
        await self.project(caller, project_id)
        row = await self.session.scalar(
            select(FpnaInsight).where(
                FpnaInsight.id == id,
                FpnaInsight.project_id == project_id,
                FpnaInsight.organization_id == caller.organization_id,
            )
        )
        if row is None:
            raise NotFoundError("Insight not found.")
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and not await self._insight_in_scope(row, limit_to):
            raise NotFoundError("Insight not found.")
        return self.insight_dto(row)

    async def rc4_review_insight(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Review,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Insight]:
            row = await self.session.scalar(
                select(FpnaInsight)
                .where(
                    FpnaInsight.id == id,
                    FpnaInsight.project_id == project_id,
                    FpnaInsight.organization_id == caller.organization_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Insight not found.")
            limit_to = await self.dept_scope(caller, project_id)
            if limit_to is not None and not await self._insight_in_scope(row, limit_to):
                raise NotFoundError("Insight not found.")
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.status == "converted":
                raise InvalidTransitionError("A converted insight is decided by its request.")
            before = row.status
            row.status = "reviewed" if body.action == "review" else "dismissed"
            row.version += 1
            row.reviewed_by = caller.context.actor_id
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_insight",
                row.id,
                row.version,
                body.action,
                body.reason,
                [("status", before, row.status)],
            )  # it posts nothing
            return 200, self.insight_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.insight.review.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip


__all__ = ["InsightMixin", "decode_cursor", "encode_cursor"]
