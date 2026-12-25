"""RC4.3.2 workflow automation (Phase 16): rules that notice things in the financial plan and tell the
right person, never act.

Every rule only **creates** an Action Center item (assigned to someone who holds the permission, and
notified) or a budget recommendation. A rule never moves money, approves or posts anything: a person
decides through the ordinary approval. Each item is keyed by what it is about and the period, so running a
rule twice, or the worker and a person at the same time, creates it once and counts the repeat as a
duplicate. A rule that fails is recorded as failed (with the reason) and tried again on the next pass;
one failing rule never stops the others. No model provider is used: the rules are fixed and say so.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import budget_policy as bp
from app.modules.fpna import calc
from app.modules.fpna.models import (
    FpnaAutomationRun,
    FpnaBudgetRecommendation,
    FpnaClosure,
    FpnaForecast,
    FpnaPlan,
    FpnaPolicyBinding,
)
from app.modules.fpna.rc432 import Rc432
from app.modules.fpna.rc432_budget import BudgetMixin2
from app.modules.notifications.interface import notify
from app.modules.planhub.actions import open_action
from app.modules.planhub.idempotency import Stored
from app.modules.planhub.models import PlanningException
from app.modules.planhub.support import project_today

RULES = (
    "month_end", "unused_budget", "overspend", "projected_overrun", "delayed_collection", "cash_shortage",
    "financing_due", "channel_efficiency", "borrowing_dependency", "pending_approvals", "unreconciled_bank",
    "carry_expiry",
)  # fmt: skip
Rule = Literal[
    "month_end", "unused_budget", "overspend", "projected_overrun", "delayed_collection", "cash_shortage",
    "financing_due", "channel_efficiency", "borrowing_dependency", "pending_approvals", "unreconciled_bank",
    "carry_expiry",
]  # fmt: skip
RECOMMENDATION_DAYS = 30


class Rc432AutomationInput(Rc432):
    rules: list[Rule]
    month: str


class Rc432AutomationRun(Rc432):
    id: uuid.UUID
    rule: Rule
    period: str
    status: Literal["succeeded", "failed", "skipped"]
    created: int
    duplicates_skipped: int
    error: str | None
    started_at: datetime


class Rc432AutomationRunPage(Rc432):
    items: list[Rc432AutomationRun]
    next_cursor: str | None


def _key(project_id: uuid.UUID, rule: str, period: str, extra: str = "") -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"fpna:{project_id}:{rule}:{period}:{extra}")


class AutomationMixin(BudgetMixin2):
    async def _item(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        rule: str,
        period: str,
        message: str,
        *,
        extra: str = "",
    ) -> bool:
        """One Action Center item for this rule and period. False when it already existed."""
        source = _key(project_id, rule, period, extra)
        kind = f"fpna_auto_{rule}"
        if await self.session.scalar(
            select(PlanningException.id).where(
                PlanningException.organization_id == org,
                PlanningException.project_id == project_id,
                PlanningException.dedupe_key == f"{kind}:{source}",
            )
        ):
            return False
        await open_action(
            self.session, organization_id=org, project_id=project_id, kind=kind, source_type="fpna_automation",
            source_id=source, message=message[:280], requested_by=None,
        )  # fmt: skip
        return True

    async def _recommend(
        self, org: uuid.UUID, project_id: uuid.UUID, *, kind: str, plan: FpnaPlan, line: Any, month: date, amount: Decimal,
        action: str, role: str, explanation: str, figures: dict[str, Decimal], variant: str = "",
    ) -> bool:  # fmt: skip
        dedupe = f"{kind}:{plan.id}:{line.key}:{month}" + (f":{variant}" if variant else "")
        if await self.session.scalar(
            select(FpnaBudgetRecommendation.id).where(FpnaBudgetRecommendation.dedupe_key == dedupe)
        ):
            return False
        period = calc.month_key(month)
        evidence = [
            {
                "metric": "line",
                "value": str(line.key),
                "unit": "id",
                "period": period,
                "line_key": str(line.key),
            }
        ]
        evidence += [
            {"metric": k, "value": calc.text(v), "unit": "INR", "period": period}
            for k, v in figures.items()
        ]
        self.session.add(
            FpnaBudgetRecommendation(
                organization_id=org,
                project_id=project_id,
                kind=kind,
                plan_id=plan.id,
                department_id=line.department_id,
                month=month,
                amount=amount,
                suggested_action=action,
                explanation=explanation,
                evidence=evidence,
                assigned_role=role,
                status="open",
                expires_at=datetime.now(UTC) + timedelta(days=RECOMMENDATION_DAYS),
                dedupe_key=dedupe,
            )  # fmt: skip
        )
        await self.session.flush()
        return True

    async def _carry_rule(self, org: uuid.UUID, project_id: uuid.UUID) -> tuple[int, int]:
        """Warn before carried authority expires, freeze what expired, close what was used up. It only records
        events and recommendations and tells people; no money or cash moves."""
        from app.modules.fpna import carry
        from app.modules.fpna.models import FpnaCarryBalance, FpnaPlanLine

        today = await self.today(org, project_id)
        balances = list(
            await self.session.scalars(
                select(FpnaCarryBalance)
                .where(FpnaCarryBalance.project_id == project_id, FpnaCarryBalance.status.in_(("active", "expired")))
                .order_by(FpnaCarryBalance.destination_month, FpnaCarryBalance.expires_on, FpnaCarryBalance.created_at, FpnaCarryBalance.id)
                .limit(500)
                .with_for_update()  # an extension or a surrender decided at the same moment waits for the run
            )
        )  # fmt: skip
        info = await carry.remaining_by_balance(
            self.session, self, project_id, org, balances, today
        )
        made = dups = 0
        for b in balances:
            d = info.get(b.id)
            if d is None:
                continue
            eligible = d["eligible"]
            if b.status == "expired":
                b.frozen_amount = min(
                    b.frozen_amount, eligible
                )  # spending recorded since is never frozen
                if b.frozen_amount <= 0:
                    b.status = "closed"
                    await carry.event(
                        self.session, b, "closed", Decimal(0), today, "used up after it expired"
                    )
                continue
            if eligible <= 0:
                b.status = "closed"
                await carry.event(
                    self.session, b, "closed", Decimal(0), today, "nothing left to expire"
                )
                continue
            variant = ""
            if today > b.expires_on:
                b.status, b.frozen_amount, variant = "expired", eligible, "expired"
                await carry.event(
                    self.session, b, "expired", eligible, today, f"expired after {b.expires_on}"
                )
            elif (b.expires_on - today).days <= carry.WARN_DAYS and b.warned_on is None:
                b.warned_on, variant = today, "warning"
                await carry.event(
                    self.session, b, "warned", eligible, today, f"expires after {b.expires_on}"
                )
            if not variant:
                continue
            plan = await self.session.scalar(
                select(FpnaPlan)
                .where(FpnaPlan.root_id == b.root_id, FpnaPlan.status == "active")
                .limit(1)
            )
            line = (
                await self.session.scalar(
                    select(FpnaPlanLine).where(
                        FpnaPlanLine.plan_id == plan.id, FpnaPlanLine.key == b.line_key
                    )
                )
                if plan
                else None
            )
            if plan is None or line is None:
                continue
            pol = await bp.active_policy(self.session, org, project_id, line.department_id, today)
            allowed = pol.actions_allowed if pol else []
            action = (
                "surrender"
                if (variant == "expired" and "surrender" in allowed)
                else "lapse"
                if (variant == "expired" and "lapse" in allowed)
                else "review"
            )
            when = (
                f"expires after {b.expires_on}"
                if variant == "warning"
                else f"expired after {b.expires_on} and is now frozen"
            )
            ok = await self._recommend(
                org, project_id, kind="carry_expiry", plan=plan, line=line, month=b.destination_month, amount=eligible, action=action,
                role="Budget owner and Finance",
                explanation=f"{calc.text(eligible)} carried into {calc.month_key(b.destination_month)} {when}; nothing moves or posts until someone approves a surrender or lapse.",
                figures={"carried": b.original_amount, "remaining": d["remaining"], "used": d["used"], "reserved": d["reserved"], "eligible_to_expire": eligible},
                variant=f"{b.id}:{variant}",
            )  # fmt: skip
            made += 1 if ok else 0
            dups += 0 if ok else 1
            dept, finance = await carry.responsible_users(
                self.session, org, project_id, b.department_id
            )
            for uid in {*dept, *finance}:
                await notify(
                    self.session, organization_id=org, user_id=uid, kind="fpna_carry_expiry", title="Carried budget " + ("expires soon" if variant == "warning" else "has expired"),
                    body=f"{calc.text(eligible)} carried into {calc.month_key(b.destination_month)} {when}."[:280], link="/crm/finance/fpna/budgets",
                    project_id=project_id, dedupe_key=f"carry_expiry:{b.id}:{variant}:{uid}", actor_id=None,
                )  # fmt: skip
        return made, dups

    async def _budget_rule(
        self, org: uuid.UUID, project_id: uuid.UUID, rule: str, month: date
    ) -> tuple[int, int]:
        plans = list(
            await self.session.scalars(
                select(FpnaPlan).where(
                    FpnaPlan.project_id == project_id, FpnaPlan.status == "active"
                )
            )
        )
        plans = [p for p in plans if month in calc.fiscal_months(p.fiscal_start)]
        today = await self.today(org, project_id)
        made = dups = 0
        for plan, line, m, use in await self.use_rows(
            project_id, org, plans, {month}, min(today, calc.month_end(month))
        ):
            fig = {
                "revised": use.revised,
                "consumed": use.consumed,
                "committed": use.open_commitments,
                "available": use.available,
                "transferable": use.transferable,
            }
            if rule == "unused_budget" and calc.month_end(m) < today and use.transferable > 0:
                pol = await bp.active_policy(
                    self.session, org, project_id, line.department_id, today
                )
                nxt_ok = calc.add_months(m, 1) in calc.fiscal_months(plan.fiscal_start)
                order = [
                    a
                    for a in ("carry_forward", "redistribute", "retain", "surrender")
                    if pol and a in pol.actions_allowed
                ]
                action = order[0] if order else ("carry_forward" if nxt_ok else "review")
                ok = await self._recommend(
                    org, project_id, kind="unused_budget", plan=plan, line=line, month=m, amount=use.transferable, action=action,
                    role="Budget owner", explanation=f"{calc.month_key(m)} has {calc.text(use.transferable)} unused and free to move; nothing moves until it is approved.",
                    figures=fig,
                )  # fmt: skip
            elif rule == "overspend" and use.consumed > use.revised:
                ok = await self._recommend(
                    org, project_id, kind="overspend", plan=plan, line=line, month=m, amount=use.consumed - use.revised, action="review",
                    role="Finance", explanation=f"{calc.month_key(m)} spent {calc.text(use.consumed - use.revised)} more than its authority.", figures=fig,
                )  # fmt: skip
            elif (
                rule == "projected_overrun"
                and use.consumed <= use.revised < use.consumed + use.open_commitments
            ):
                ok = await self._recommend(
                    org, project_id, kind="projected_overrun", plan=plan, line=line, month=m,
                    amount=use.consumed + use.open_commitments - use.revised, action="review", role="Budget owner",
                    explanation=f"{calc.month_key(m)} will pass its authority by {calc.text(use.consumed + use.open_commitments - use.revised)} once its commitments are billed.",
                    figures=fig,
                )  # fmt: skip
            else:
                continue
            made += 1 if ok else 0
            dups += 0 if ok else 1
        return made, dups

    async def _scalar(self, sql: str, **p: Any) -> Any:
        return await self.session.scalar(text(sql), p)

    async def _run_rule(
        self, org: uuid.UUID, project_id: uuid.UUID, rule: str, month: date
    ) -> tuple[int, int]:
        period = calc.month_key(month)
        today = await self.today(org, project_id)
        if rule == "carry_expiry":
            return await self._carry_rule(org, project_id)
        if rule in ("unused_budget", "overspend", "projected_overrun"):
            return await self._budget_rule(org, project_id, rule, month)
        message: str | None = None
        extra = ""
        if rule == "month_end":
            closed = await self.session.scalar(
                select(FpnaClosure.id).where(
                    FpnaClosure.project_id == project_id,
                    FpnaClosure.month == month,
                    FpnaClosure.status.in_(("approved", "active", "closed")),
                )
            )
            if closed is None and (calc.month_end(month) - today).days <= 3:
                message = f"{period} ends on {calc.month_end(month)}; it has not been closed yet."
        elif rule == "delayed_collection":
            od = await self._scalar(
                "SELECT coalesce(sum(total_amount - received_amount), 0) FROM invoices WHERE project_id = :p AND voided_at IS NULL AND due_date < :d AND received_amount < total_amount",
                p=project_id,
                d=today,
            )
            owed = await self._scalar(
                "SELECT coalesce(sum(total_amount - received_amount), 0) FROM invoices WHERE project_id = :p AND voided_at IS NULL AND received_amount < total_amount",
                p=project_id,
            )
            if od and owed and Decimal(od) / Decimal(owed) >= Decimal("0.2"):
                message = f"Overdue demands are {calc.text(Decimal(od))} of {calc.text(Decimal(owed))} owed (a fixed rule: a fifth or more)."
        elif rule in ("cash_shortage", "borrowing_dependency"):
            fc = await self.session.scalar(
                select(FpnaForecast)
                .where(FpnaForecast.project_id == project_id)
                .order_by(FpnaForecast.generated_at.desc())
                .limit(1)
            )
            if fc is not None and rule == "cash_shortage" and fc.first_breach is not None:
                message = f"The latest forecast falls below the reserve from {fc.first_breach}."
                extra = str(fc.first_breach)
            if fc is not None and rule == "borrowing_dependency":
                fin = sum((Decimal(p["financing_in"]) for p in fc.periods), Decimal(0))
                inn = fin + sum(
                    (Decimal(p["collected"]) + Decimal(p["other_in"]) for p in fc.periods),
                    Decimal(0),
                )
                if inn > 0 and fin / inn >= Decimal("0.5"):
                    message = f"New borrowing is {calc.text(fin)} of {calc.text(inn)} expected inflow in the latest forecast (half or more)."
        elif rule == "financing_due":
            due = await self._scalar(
                "SELECT count(*) FROM fpna_cash WHERE project_id = :p AND class = 'financing' AND direction = 'out' AND stage NOT IN ('cleared', 'reversed') AND coalesce(due_on, forecast_on) BETWEEN :a AND :b",
                p=project_id, a=today, b=today + timedelta(days=14),
            )  # fmt: skip
            if due:
                message = f"{due} financing payment(s) fall due in the next 14 days."
        elif rule == "channel_efficiency":
            spend = await self._scalar(
                "SELECT coalesce(sum(amount), 0) FROM spend_entries WHERE project_id = :p AND voided_at IS NULL AND spend_date BETWEEN :a AND :z",
                p=project_id,
                a=month,
                z=calc.month_end(month),
            )
            books = await self._scalar(
                "SELECT count(*) FROM bookings WHERE project_id = :p AND status <> 'cancelled' AND booked_on BETWEEN :a AND :z",
                p=project_id,
                a=month,
                z=calc.month_end(month),
            )
            avg = await self._scalar(
                "SELECT coalesce(avg(base_price), 0) FROM bookings WHERE project_id = :p AND status <> 'cancelled'",
                p=project_id,
            )
            if (
                Decimal(spend or 0) > 0
                and books
                and avg
                and Decimal(spend) / int(books) > Decimal(avg) * Decimal("0.02")
            ):
                message = f"{calc.text(calc.q(Decimal(spend) / int(books)))} was spent per booking in {period} (above 2% of the average booking value)."
        elif rule == "pending_approvals":
            return await self._escalate(org, project_id)
        elif rule == "unreconciled_bank":
            n = await self._scalar(
                "SELECT count(*) FROM bank_statement_lines l JOIN bank_accounts a ON a.id = l.bank_account_id WHERE a.project_id = :p AND l.txn_date < :d "
                "AND NOT EXISTS (SELECT 1 FROM reconciliation_matches m WHERE m.bank_line_id = l.id AND m.status = 'confirmed') "
                "AND NOT EXISTS (SELECT 1 FROM fpna_matches f WHERE f.bank_row_id = l.id AND f.status = 'approved')",
                p=project_id, d=today - timedelta(days=7),
            )  # fmt: skip
            if n:
                message = f"{n} bank row(s) older than a week are still not matched."
        if message is None:
            return 0, 0
        return (
            (1, 0)
            if await self._item(org, project_id, rule, period, message, extra=extra)
            else (0, 1)
        )

    async def _escalate(self, org: uuid.UUID, project_id: uuid.UUID) -> tuple[int, int]:
        """A request that has waited longer than its policy allows is escalated once to the person or role the
        policy names. Nothing is decided."""
        made = dups = 0
        now = datetime.now(UTC)
        # keyset pages of 500: every binding is visited, never the whole table at once
        last: tuple[datetime, uuid.UUID] | None = None
        while True:
            q = select(FpnaPolicyBinding).where(
                FpnaPolicyBinding.organization_id == org, FpnaPolicyBinding.project_id == project_id
            )
            if last is not None:
                q = q.where(
                    tuple_(FpnaPolicyBinding.created_at, FpnaPolicyBinding.id) > tuple_(*last)
                )
            page = list(
                await self.session.scalars(
                    q.order_by(FpnaPolicyBinding.created_at, FpnaPolicyBinding.id).limit(500)
                )
            )
            for b in page:
                esc = b.snapshot.get("escalation") or {}
                after = esc.get("after_hours")
                if not after:
                    continue
                from app.modules.fpna import policy as pol

                if pol.satisfied(b) or b.created_at + timedelta(hours=int(after)) > now:
                    continue
                if b.escalated_at is not None:
                    dups += 1
                    continue
                target = esc.get("to_user_id")
                who: list[uuid.UUID] = [uuid.UUID(str(target))] if target else []
                if esc.get("to_role_id"):
                    for r in await self.session.execute(
                        text(
                            "SELECT u.id FROM users u JOIN module_memberships m ON m.account_id = u.account_id AND m.organization_id = u.organization_id AND m.module_id = 'crm' AND m.status = 'active' WHERE m.role_id = :r AND u.organization_id = :o AND u.status = 'active'"
                        ),
                        {"r": uuid.UUID(str(esc["to_role_id"])), "o": org},
                    ):
                        who.append(r.id)
                for u in who:
                    await notify(
                        self.session, organization_id=org, user_id=u, kind="fpna_escalation", title="An approval is waiting",
                        body=f"{b.source_type} {b.source_id} has waited more than {after} hours under '{b.snapshot['name']}'."[:280],
                        link="/crm/finance/fpna/approvals", project_id=project_id, dedupe_key=f"fpna_escalation:{b.id}", actor_id=None,
                    )  # fmt: skip
                b.escalated_at = now
                made += 1
            if len(page) < 500:
                break
            last = (page[-1].created_at, page[-1].id)
        return made, dups

    async def run_rules(
        self, org: uuid.UUID, project_id: uuid.UUID, rules: list[str], month: date
    ) -> list[FpnaAutomationRun]:
        out: list[FpnaAutomationRun] = []
        period = calc.month_key(month)
        for rule in rules:
            run = await self.session.scalar(
                select(FpnaAutomationRun).where(
                    FpnaAutomationRun.organization_id == org, FpnaAutomationRun.project_id == project_id,
                    FpnaAutomationRun.rule == rule, FpnaAutomationRun.period == period,
                ).with_for_update()
            )  # fmt: skip
            if run is None:
                run = FpnaAutomationRun(
                    organization_id=org, project_id=project_id, rule=rule, period=period, attempts=0
                )
                self.session.add(run)
                await self.session.flush()
            run.attempts += 1
            try:
                async with self.session.begin_nested():
                    made, dups = await self._run_rule(org, project_id, rule, month)
                run.status, run.created_count, run.duplicates_skipped, run.error = (
                    "succeeded",
                    made,
                    dups,
                    None,
                )
            except Exception as exc:
                run.status, run.error = "failed", f"{type(exc).__name__}: {exc}"[:500]
            out.append(run)
            await self.session.flush()
        return out

    def run_dto(self, r: FpnaAutomationRun) -> Rc432AutomationRun:
        return Rc432AutomationRun(
            id=r.id, rule=r.rule, period=r.period, status=r.status, created=r.created_count,
            duplicates_skipped=r.duplicates_skipped, error=r.error, started_at=r.started_at,
        )  # fmt: skip

    async def rc432_run_automation(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432AutomationInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432AutomationRunPage]:
            if not body.rules:
                raise UnprocessableError("Name at least one rule.")
            runs = await self.run_rules(
                caller.organization_id,
                project_id,
                list(dict.fromkeys(body.rules)),
                calc.first_of(body.month),
            )
            self.audit(
                caller,
                project_id,
                "fpna_automation",
                project_id,
                1,
                "run",
                None,
                [("rules", None, ",".join(body.rules))],
            )
            return 202, Rc432AutomationRunPage(
                items=[self.run_dto(r) for r in runs], next_cursor=None
            )

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.automation.run", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_list_runs(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        rule: str | None,
        cursor: str | None,
        limit: int,
    ) -> Rc432AutomationRunPage:
        await self.project(caller, project_id)
        stmt = select(FpnaAutomationRun).where(
            FpnaAutomationRun.organization_id == caller.organization_id,
            FpnaAutomationRun.project_id == project_id,
        )
        if rule:
            stmt = stmt.where(FpnaAutomationRun.rule == rule)
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaAutomationRun.created_at,
                    FpnaAutomationRun.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        return Rc432AutomationRunPage(
            items=[self.run_dto(r) for r in rows[:limit]], next_cursor=self.next_cursor(rows, limit)
        )


async def run_scheduled(session: AsyncSession) -> dict[str, int]:
    """For the worker: once a month and rule, for every project that has an active budget. Safe to run
    twice at once (the run row is unique) and never raises."""
    from app.db.tenancy import bind_tenant

    counts = {"projects": 0, "rules_run": 0, "failed": 0}
    pairs = (
        await session.execute(
            select(FpnaPlan.organization_id, FpnaPlan.project_id)
            .where(FpnaPlan.status == "active")
            .distinct()
        )
    ).all()
    for org, project_id in pairs:
        try:
            await bind_tenant(session, org)
            # the month is the project's own current month (its calendar, not the server's)
            month = (await project_today(session, org, project_id)).replace(day=1)
            period = calc.month_key(month)
            done = set(
                await session.scalars(
                    select(FpnaAutomationRun.rule).where(
                        FpnaAutomationRun.project_id == project_id,
                        FpnaAutomationRun.period == period,
                        FpnaAutomationRun.status == "succeeded",
                    )
                )
            )
            todo = [r for r in RULES if r not in done]
            if not todo:
                continue
            from app.modules.fpna.service import Rc4Service

            runs = await Rc4Service(session).run_rules(org, project_id, todo, month)
            await session.commit()
            counts["projects"] += 1
            counts["rules_run"] += len(runs)
            counts["failed"] += sum(1 for r in runs if r.status == "failed")
        except Exception:
            await session.rollback()
            counts["failed"] += 1
    return counts
