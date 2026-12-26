"""Revenue plans (S10), the cash projection (S11-S12), bank matching (S15) and reconciliation checks (S16).

The cash projection is rebuilt from the records that own the money (the forecast's source adapters); a
rebuild updates a row and never adds a second one for the same obligation. A bank row clears cash only
through an approved match, and the clearance is published once per match.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.fpna import calc
from app.modules.fpna import policy as pol
from app.modules.fpna.base import Stored, register, source
from app.modules.fpna.contract import (
    Rc4BankRow,
    Rc4BankRowPage,
    Rc4Bucket,
    Rc4Cash,
    Rc4CashPage,
    Rc4Check,
    Rc4CheckPage,
    Rc4Coverage,
    Rc4Decision,
    Rc4Exception,
    Rc4ExceptionPage,
    Rc4Match,
    Rc4MatchInput,
    Rc4MatchPage,
    Rc4MatchPart,
    Rc4Resolution,
    Rc4Revenue,
    Rc4RevenueInput,
    Rc4RevenuePage,
    Rc4RevenuePlan,
    Rc4RevenuePlanPage,
    Rc4Source,
)
from app.modules.fpna.errors import (
    DuplicateSourceError,
    InvalidTransitionError,
    OverAllocatedError,
    PolicyMissingError,
)
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaCash,
    FpnaCollectionRevision,
    FpnaException,
    FpnaMatch,
    FpnaMatchHistory,
    FpnaMatchPart,
    FpnaRevenuePlan,
)
from app.modules.fpna.svc_budget import allowed_actions
from app.modules.fpna.svc_debt import DebtMixin, _rows_from_json  # noqa: F401
from app.modules.planhub.actions import close_action
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.choices import SubjectType

REVENUE = "fpna_revenue"
MATCH = "fpna_match"
LIVE = ("draft", "submitted", "returned", "approved", "active")


def _mask(value: str | None) -> str:
    v = (value or "").strip()
    return ("*" * max(0, len(v) - 4) + v[-4:]) if v else "****"


class CashMixin(DebtMixin):
    # --- revenue plans ----------------------------------------------------------------------------

    def _rev_dto(self, caller: ModuleCaller, p: FpnaRevenuePlan) -> Rc4RevenuePlan:
        from app.modules.fpna.contract import Rc4RevenueInput as RI

        return Rc4RevenuePlan(
            id=p.id, project_id=p.project_id, version=p.version, status=p.status,
            approval_id=p.approval_id,
            data=RI(
                name=p.name, fiscal_start=p.fiscal_start, months=[Rc4Bucket(**m) for m in p.months], reason=p.reason,
                source=Rc4Source.model_validate(p.source),
            ),
            actions=[a for a in allowed_actions(p.status, caller.can("fpna_revenue:act"), submitted_by=p.submitted_by, actor=caller.context.actor_id) if a != "activate"],
        )  # fmt: skip

    async def _revenue_plan(
        self, caller: ModuleCaller, project_id: uuid.UUID, rid: uuid.UUID, *, lock: bool = False
    ) -> FpnaRevenuePlan:
        stmt = select(FpnaRevenuePlan).where(
            FpnaRevenuePlan.id == rid,
            FpnaRevenuePlan.project_id == project_id,
            FpnaRevenuePlan.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Revenue plan not found.")
        return row

    async def rc4_create_revenue_plan(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: Rc4RevenueInput,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4RevenuePlan]:
            from app.modules.fpna.svc_budget import fiscal_start_month

            fs = body.fiscal_start
            if fs.day != 1 or fs.month != await fiscal_start_month(
                self.session, caller.organization_id, project_id
            ):
                raise UnprocessableError(
                    "The fiscal year must start on the first of the fiscal start month."
                )
            keys = [calc.month_key(m) for m in calc.fiscal_months(fs)]
            if [b.month for b in body.months] != keys:
                raise UnprocessableError("Send the twelve months of the fiscal year in order.")
            if any(calc.dec(b.amount) < 0 for b in body.months):
                raise UnprocessableError("A planned revenue amount cannot be negative.")
            if body.source.project_id != project_id:
                raise UnprocessableError("The source must be a record of this project.")
            if body.source.entity_type == "sales_plan":
                ok = await self.session.scalar(
                    text("SELECT 1 FROM sales_plans WHERE id = :i AND project_id = :p"),
                    {"i": body.source.entity_id, "p": project_id},
                )
                if ok is None:
                    raise UnprocessableError("The sales plan named as the source does not exist.")
            await self.assert_open(project_id, calc.fiscal_months(fs))
            live = await self.session.scalar(
                select(FpnaRevenuePlan.id)
                .where(
                    FpnaRevenuePlan.project_id == project_id,
                    FpnaRevenuePlan.fiscal_start == fs,
                    FpnaRevenuePlan.status.in_(("draft", "submitted", "returned")),
                )
                .limit(1)
            )
            if live is not None:
                raise DuplicateSourceError(
                    "A revenue plan for this year is already being prepared."
                )
            plan = FpnaRevenuePlan(
                organization_id=caller.organization_id, project_id=project_id, name=body.name, fiscal_start=fs,
                months=[b.model_dump(mode="json", exclude_none=True) for b in body.months], reason=body.reason,
                source=body.source.model_dump(mode="json"), created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(plan)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                REVENUE,
                plan.id,
                plan.version,
                "created",
                body.reason,
                [
                    (
                        "total",
                        None,
                        calc.text(sum((calc.dec(b.amount) for b in body.months), Decimal(0))),
                    )
                ],
            )
            return 201, self._rev_dto(caller, plan)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.revenue.create", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_get_revenue_plan(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4RevenuePlan:
        await self.project(caller, project_id)
        return self._rev_dto(caller, await self._revenue_plan(caller, project_id, id))

    async def rc4_list_revenue_plans(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        fiscal_start: date,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4RevenuePlanPage:
        await self.project(caller, project_id)
        stmt = select(FpnaRevenuePlan).where(
            FpnaRevenuePlan.project_id == project_id,
            FpnaRevenuePlan.organization_id == caller.organization_id,
            FpnaRevenuePlan.fiscal_start == fiscal_start,
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaRevenuePlan.created_at, FpnaRevenuePlan.id, cursor, limit)
            )
        )
        return Rc4RevenuePlanPage(
            items=[self._rev_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_act_revenue_plan(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4RevenuePlan]:
            row = await self._revenue_plan(caller, project_id, id, lock=True)

            async def months(r: FpnaRevenuePlan) -> list[date]:
                return calc.fiscal_months(r.fiscal_start)

            await self.act(
                caller, project_id, row, body, source_type=REVENUE, subject=SubjectType.FPNA_REVENUE,
                action_kind="fpna_revenue_review", reference=f"Revenue plan {row.name}"[:160], needs_activation=False, locked_months=months,
            )  # fmt: skip
            return 200, self._rev_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.revenue.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_list_revenue(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, start: date, end: date, scope: str, department_id: uuid.UUID | None = None,
        cost_center_id: uuid.UUID | None = None, category_id: uuid.UUID | None = None, campaign_id: uuid.UUID | None = None, cursor: str | None = None, limit: int = 50,
    ) -> Rc4RevenuePage:  # fmt: skip
        """Bookings, billed amounts, collections and the approved plan, side by side and never added.
        Recognized revenue stays null: there is no accounting source for it in this ERP."""
        projects = await self.scope_projects(caller, project_id, scope)
        first = date(start.year, start.month, 1)
        months = [m for m in (calc.add_months(first, i) for i in range(60)) if m <= end]
        rows: list[Rc4Revenue] = []
        coverage = [
            Rc4Coverage(
                source="recognized_revenue",
                status="unavailable",
                as_of=None,
                reason="No accounting source for recognized revenue exists in this ERP.",
            )
        ]
        for pid in projects:
            plan = await self.session.scalar(
                select(FpnaRevenuePlan)
                .where(FpnaRevenuePlan.project_id == pid, FpnaRevenuePlan.status == "approved")
                .order_by(FpnaRevenuePlan.updated_at.desc())
                .limit(1)
            )
            planned = {m["month"]: m["amount"] for m in (plan.months if plan else [])}
            booked = await _q(
                self.session,
                "SELECT date_trunc('month', booked_on)::date AS m, sum(base_price) AS v FROM bookings WHERE project_id = :p AND status <> 'cancelled' AND booked_on BETWEEN :a AND :z GROUP BY 1",
                pid,
                first,
                end,
            )
            billed = await _q(
                self.session,
                "SELECT date_trunc('month', issued_on)::date AS m, sum(total_amount) AS v FROM invoices WHERE project_id = :p AND voided_at IS NULL AND issued_on BETWEEN :a AND :z GROUP BY 1",
                pid,
                first,
                end,
            )
            got = await _q(
                self.session,
                "SELECT date_trunc('month', received_on)::date AS m, sum(amount) AS v FROM payments WHERE project_id = :p AND status = 'recorded' AND received_on BETWEEN :a AND :z GROUP BY 1",
                pid,
                first,
                end,
            )
            for m in months:
                key = calc.month_key(m)
                rows.append(
                    Rc4Revenue(
                        month=key,
                        project_id=pid,
                        bookings=calc.text(booked.get(m, Decimal(0))),
                        billed=calc.text(billed.get(m, Decimal(0))),
                        collected=calc.text(got.get(m, Decimal(0))),
                        planned_revenue=planned.get(key),
                        recognized_revenue=None,
                        sources=[
                            source("sales", "booking_summary", pid, pid, 1, f"Bookings {key}"),
                            source("finance", "invoice_summary", pid, pid, 1, f"Invoices {key}"),
                        ],
                        coverage=coverage,
                    )  # fmt: skip
                )
        rows.sort(key=lambda r: (r.month, str(r.project_id)))
        after = decode_cursor(cursor, 2)
        if after:
            rows = [r for r in rows if (r.month, str(r.project_id)) > tuple(after)]
        page = rows[:limit]
        return Rc4RevenuePage(
            items=page,
            next_cursor=encode_cursor(page[-1].month, page[-1].project_id)
            if len(rows) > limit
            else None,
        )

    # --- the cash projection ----------------------------------------------------------------------

    async def rebuild_cash(
        self, caller_org: uuid.UUID, project_id: uuid.UUID, as_of: date
    ) -> list[Any]:
        """Bring the projection up to date with the owning records: one row per obligation."""
        from app.modules.forecast import outflows as fo
        from app.modules.forecast import sources as fs

        out = fs.Loaded()
        await fs._receivables(self.session, caller_org, project_id, as_of, out)
        plan_id = await self.session.scalar(
            text(
                "SELECT id FROM sales_plans WHERE project_id = :p AND organization_id = :o AND status IN ('active', 'approved') ORDER BY date_from DESC LIMIT 1"
            ),
            {"p": project_id, "o": caller_org},
        )
        if plan_id is not None:
            await fs._plan(
                self.session,
                caller_org,
                project_id,
                plan_id,
                as_of,
                calc.add_months(as_of, 24),
                0,
                out,
            )
        await fs._loans(self.session, caller_org, project_id, as_of, out)
        await fs._refunds(self.session, caller_org, project_id, as_of, out)
        since = date(as_of.year - 2, 1, 1)
        same = await fo.load_outflows(
            self.session,
            caller_org,
            project_id,
            as_of=as_of,
            date_from=as_of,
            date_to=calc.add_months(as_of, 24),
            since=since,
            out=out,
        )
        await fs._actual_outflows(
            self.session, caller_org, project_id, since, as_of, out, skip=same
        )
        await fs._financing(self.session, caller_org, project_id, since, as_of, out)
        maps = await self._mappings(project_id)
        existing = {
            r.obligation_key: r
            for r in await self.session.scalars(
                select(FpnaCash).where(FpnaCash.project_id == project_id)
            )
        }
        seen: set[str] = set()
        for ob in out.obligations:
            if ob.stage == "procurement_cash":
                continue  # a supplier settlement's own cash row (``procurement:`` key), cleared by matches
            key = str(ob.id)
            seen.add(key)
            module = self._module_of(ob.source_type)
            m = maps.get((module, ob.source_id)) or maps.get((module, None))
            dims = (
                {
                    "department_id": str(ob.dims[0]),
                    "cost_center_id": str(ob.dims[1]),
                    "category_id": str(ob.dims[2]),
                    "campaign_id": str(ob.dims[3]) if ob.dims[3] else None,
                }
                if ob.dims is not None
                else None
                if m is None
                else {
                    "department_id": str(m.department_id),
                    "cost_center_id": str(m.cost_center_id),
                    "category_id": str(m.category_id),
                    "campaign_id": str(m.campaign_id) if m.campaign_id else None,
                }
            )
            stage = (
                "cleared" if (ob.is_cash or ob.category == "actual" or (ob.direction == "in" and ob.settled >= ob.amount > 0))
                else "invoiced" if ob.category in ("approved", "scheduled", "overdue")
                else "committed" if ob.category in ("committed", "certified")
                else "planned" if ob.direction == "out" or (ob.stage in ("clp",) and ob.settled == 0 and ob.contract_due_on is None)
                else "invoiced"
            )  # fmt: skip
            amount = ob.amount
            remaining = (
                Decimal(0) if stage == "cleared" else max(Decimal(0), ob.amount - ob.settled)
            )
            klass = "financing" if ob.stage in ("financing_in", "financing_out") else "operating"
            hint = ob.stage
            src = {
                "module": module,
                "entity_type": ob.source_type,
                "entity_id": str(ob.source_id),
                "project_id": str(project_id),
                "version": ob.source_version,
                "reference": (ob.explanation or ob.source_type)[:200],
                "hint": hint,
            }
            digest = calc.digest(
                [
                    stage,
                    str(amount),
                    str(remaining),
                    str(ob.actual_on),
                    str(ob.expected_on),
                    str(ob.contract_due_on),
                    dims,
                ]
            )
            row = existing.get(key)
            if row is None:
                self.session.add(
                    FpnaCash(
                        organization_id=caller_org,
                        project_id=project_id,
                        obligation_key=key,
                        source=src,
                        direction=ob.direction,
                        class_=klass,
                        stage=stage,
                        amount=amount,
                        remaining=remaining,
                        due_on=ob.contract_due_on or ob.expected_on,
                        planned_on=ob.planned_on or ob.contract_due_on,
                        planned_on_basis="plan"
                        if ob.planned_on
                        else "contract"
                        if ob.contract_due_on
                        else "unavailable",
                        cleared_on=ob.actual_on if stage == "cleared" else None,
                        forecast_on=ob.expected_on,
                        dimensions=dims,
                        digest=digest,
                    )  # fmt: skip
                )
            elif (
                row.digest != digest
                or (
                    row.stage == "reversed"
                    and not key.startswith(("debt:", "transfer:", "assumption:", "procurement:"))
                )
            ) and row.matched == 0:  # money cleared through a match is not rewritten; a source that
                # lists an obligation again (an earlier day's view) brings it back
                if row.planned_on is None and (ob.planned_on or ob.contract_due_on):
                    row.planned_on = (
                        ob.planned_on or ob.contract_due_on
                    )  # never the (revised) expected date
                    row.planned_on_basis = "plan" if ob.planned_on else "contract"
                if (
                    ob.expected_on is not None
                    and row.forecast_on != ob.expected_on
                    and row.forecast_on is not None
                ):
                    self.session.add(
                        FpnaCollectionRevision(
                            organization_id=caller_org,
                            project_id=project_id,
                            cash_id=row.id,
                            expected_on=ob.expected_on,
                            reason="The expected date moved on a later rebuild",
                        )  # fmt: skip
                    )
                row.source, row.stage, row.amount, row.remaining, row.class_ = (
                    src,
                    stage,
                    amount,
                    remaining,
                    klass,
                )
                row.due_on, row.cleared_on, row.forecast_on = (
                    ob.contract_due_on or ob.expected_on,
                    ob.actual_on if stage == "cleared" else None,
                    ob.expected_on,
                )
                row.dimensions, row.digest, row.version = dims, digest, row.version + 1
        for key, row in existing.items():
            if (
                key not in seen
                and row.stage not in ("cleared", "reversed")
                and not key.startswith(("debt:", "transfer:", "assumption:", "procurement:"))
                and row.matched == 0
            ):
                row.stage, row.remaining, row.version = (
                    "reversed",
                    Decimal(0),
                    row.version + 1,
                )  # the source no longer says it is owed
        await self.session.flush()
        return list(out.statuses)

    def cash_dto(self, c: FpnaCash) -> Rc4Cash:
        s = {k: v for k, v in c.source.items() if k != "hint"}
        return Rc4Cash.model_validate(
            {
                "id": c.id, "source": s, "obligation_key": c.obligation_key, "direction": c.direction, "class": c.class_, "stage": c.stage,
                "amount": calc.text(c.amount), "currency": "INR", "due_on": c.due_on, "cleared_on": c.cleared_on, "remaining": calc.text(c.remaining),
                "dimensions": c.dimensions if c.dimensions else None, "bank_ref": c.bank_ref, "forecast_on": c.forecast_on,
            }
        )  # fmt: skip

    async def rc4_list_cash(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, start: date, end: date, scope: str, direction: str, source_module: str | None = None,
        stage: str | None = None, department_id: uuid.UUID | None = None, cost_center_id: uuid.UUID | None = None, category_id: uuid.UUID | None = None,
        campaign_id: uuid.UUID | None = None, cursor: str | None = None, limit: int = 50,
    ) -> Rc4CashPage:  # fmt: skip
        projects = await self.scope_projects(caller, project_id, scope)
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and scope != "project":
            raise ForbiddenError("The organization view covers every department.")
        for pid in projects:
            await self.rebuild_cash(
                caller.organization_id, pid, await self.today(caller.organization_id, pid)
            )
        await self.session.commit()
        when = func.coalesce(FpnaCash.cleared_on, FpnaCash.due_on, FpnaCash.forecast_on)
        stmt = select(FpnaCash).where(
            FpnaCash.project_id.in_(projects),
            FpnaCash.direction == direction,
            FpnaCash.stage != "reversed",
            when >= start,
            when <= end,
        )
        if limit_to is not None:  # only lines coded to one of their departments
            stmt = stmt.where(
                FpnaCash.dimensions["department_id"].astext.in_([str(d) for d in limit_to])
            )
        if source_module != "fpna":
            # A consolidated view lists external cash: both legs of a transfer between two projects of
            # the view are left out. ``source_module=fpna`` is the explicit audit listing of them.
            internal = await self.internal_transfer_legs(projects)
            if internal:
                stmt = stmt.where(FpnaCash.id.not_in(internal))
        if source_module:
            stmt = stmt.where(FpnaCash.source["module"].astext == source_module)
        if stage:
            stmt = stmt.where(FpnaCash.stage == stage)
        for col, val in (
            ("department_id", department_id),
            ("cost_center_id", cost_center_id),
            ("category_id", category_id),
            ("campaign_id", campaign_id),
        ):
            if val is not None:
                stmt = stmt.where(FpnaCash.dimensions[col].astext == str(val))
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaCash.created_at, FpnaCash.id, cursor, limit)
            )
        )
        return Rc4CashPage(
            items=[self.cash_dto(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_get_cash(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Cash:
        await self.project(caller, project_id)
        row = await self.session.scalar(
            select(FpnaCash).where(
                FpnaCash.id == id,
                FpnaCash.project_id == project_id,
                FpnaCash.organization_id == caller.organization_id,
            )
        )
        if row is None:
            raise NotFoundError("Cash entry not found.")
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and str((row.dimensions or {}).get("department_id")) not in {
            str(d) for d in limit_to
        }:
            raise NotFoundError("Cash entry not found.")
        return self.cash_dto(row)

    # --- bank rows and matches --------------------------------------------------------------------

    async def _bank_line(
        self, org: uuid.UUID, project_id: uuid.UUID, line_id: uuid.UUID, *, lock: bool = False
    ) -> Any:
        q = "SELECT l.id, l.bank_account_id, l.txn_date, l.debit, l.credit, l.reference, l.description FROM bank_statement_lines l JOIN bank_accounts a ON a.id = l.bank_account_id AND a.organization_id = l.organization_id WHERE l.id = :i AND a.project_id = :p AND l.organization_id = :o"
        row = (
            await self.session.execute(
                text(q + (" FOR UPDATE OF l" if lock else "")),
                {"i": line_id, "p": project_id, "o": org},
            )
        ).first()
        if row is None:
            raise NotFoundError("Bank row not found.")
        return row

    async def _matched(
        self, line_id: uuid.UUID, exclude: uuid.UUID | None = None
    ) -> tuple[Decimal, int]:
        rows = (
            await self.session.execute(
                select(
                    FpnaMatch.id,
                    func.coalesce(func.sum(FpnaMatchPart.amount), 0),
                    FpnaMatch.reversal_of,
                )
                .join(FpnaMatchPart, FpnaMatchPart.match_id == FpnaMatch.id, isouter=True)
                .where(
                    FpnaMatch.bank_row_id == line_id,
                    FpnaMatch.status == "approved",
                    FpnaMatch.id != (exclude or uuid.UUID(int=0)),
                )
                .group_by(FpnaMatch.id)
            )
        ).all()
        net = sum((Decimal(r[1]) * (-1 if r[2] else 1) for r in rows), Decimal(0))
        # A line the reconciliation screen has matched is cleared once, not again here.
        from app.modules.finance.interface import legacy_cleared_amount

        return max(net, await legacy_cleared_amount(self.session, line_id)), len(rows)

    async def bank_row_dto(self, line: Any) -> Rc4BankRow:
        amount = Decimal(line.credit) - Decimal(line.debit)
        net, count = await self._matched(line.id)
        legacy = (
            await self.session.scalar(
                text(
                    "SELECT coalesce(sum(amount), 0) FROM reconciliation_matches WHERE bank_line_id = :l"
                ),
                {"l": line.id},
            )
            if False
            else Decimal(0)
        )
        _ = legacy
        return Rc4BankRow(
            id=line.id, version=1 + count, account_id=line.bank_account_id, on=line.txn_date, amount=calc.text(abs(amount)),
            direction="in" if amount >= 0 else "out", masked_reference=_mask(line.reference), unmatched=calc.text(max(Decimal(0), abs(amount) - net)),
        )  # fmt: skip

    async def rc4_list_bank_rows(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        account_id: uuid.UUID,
        unmatched_only: bool | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4BankRowPage:
        await self.project(caller, project_id)
        acc = await self.session.scalar(
            text(
                "SELECT 1 FROM bank_accounts WHERE id = :a AND project_id = :p AND organization_id = :o"
            ),
            {"a": account_id, "p": project_id, "o": caller.organization_id},
        )
        if acc is None:
            raise NotFoundError("Bank account not found.")
        after = decode_cursor(cursor, 2)
        params: dict[str, Any] = {
            "a": account_id,
            "s": start,
            "e": end,
            "o": caller.organization_id,
            "n": 500,
        }
        rows = (
            await self.session.execute(
                text(
                    "SELECT id, bank_account_id, txn_date, debit, credit, reference, description FROM bank_statement_lines WHERE bank_account_id = :a AND organization_id = :o AND txn_date BETWEEN :s AND :e ORDER BY txn_date, id LIMIT :n"
                ),
                params,
            )
        ).all()
        dtos = [await self.bank_row_dto(r) for r in rows]
        if unmatched_only:
            dtos = [d for d in dtos if Decimal(d.unmatched) > 0]
        if after:
            dtos = [d for d in dtos if (d.on.isoformat(), str(d.id)) > tuple(after)]
        page = dtos[:limit]
        return Rc4BankRowPage(
            items=page,
            next_cursor=encode_cursor(page[-1].on.isoformat(), page[-1].id)
            if len(dtos) > limit
            else None,
        )

    async def _match_row(
        self, caller: ModuleCaller, project_id: uuid.UUID, mid: uuid.UUID, *, lock: bool = False
    ) -> FpnaMatch:
        stmt = select(FpnaMatch).where(
            FpnaMatch.id == mid,
            FpnaMatch.project_id == project_id,
            FpnaMatch.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Match not found.")
        return row

    async def match_dto(self, caller: ModuleCaller, m: FpnaMatch) -> Rc4Match:
        parts = list(
            await self.session.scalars(
                select(FpnaMatchPart)
                .where(FpnaMatchPart.match_id == m.id)
                .order_by(FpnaMatchPart.cash_id)
            )
        )
        return Rc4Match(
            id=m.id, project_id=m.project_id, version=m.version, status=m.status,
            approval_id=m.approval_id,
            data=Rc4MatchInput(
                bank_row_id=m.bank_row_id, bank_version=m.bank_version, reason=m.reason, reversal_of=m.reversal_of,
                allocations=[Rc4MatchPart(cash_id=p.cash_id, version=p.cash_version, amount=calc.text(p.amount)) for p in parts],
            ),
            actions=[
                a
                for a in allowed_actions(m.status, caller.can("fpna_bank:act"), can_submit=caller.can("fpna_bank:submit"), submitted_by=m.submitted_by, actor=caller.context.actor_id)
                if a != "activate"
                and (a not in ("submit", "cancel") or holds_match(m, caller))
            ],
        )  # fmt: skip

    async def _check_match(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        data: Rc4MatchInput,
        *,
        self_id: uuid.UUID | None = None,
        lock: bool = False,
    ) -> tuple[Any, list[FpnaCash]]:
        line = await self._bank_line(
            caller.organization_id, project_id, data.bank_row_id, lock=lock
        )
        net, count = await self._matched(line.id, exclude=self_id)
        amount = Decimal(line.credit) - Decimal(line.debit)
        direction = "in" if amount >= 0 else "out"
        if not lock and data.bank_version != 1 + count:
            raise StaleVersionError("The bank row changed since you opened it.")
        await self.assert_open(project_id, [line.txn_date])
        ids = sorted({p.cash_id for p in data.allocations}, key=str)
        if len(ids) != len(data.allocations):
            raise DuplicateSourceError("A cash entry appears twice in one match.")
        cash: dict[uuid.UUID, FpnaCash] = {}
        for cid in ids:  # fixed order: two matches never wait on each other
            stmt = select(FpnaCash).where(FpnaCash.id == cid, FpnaCash.project_id == project_id)
            row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
            if row is None:
                raise NotFoundError("A cash entry was not found.")
            cash[cid] = row
        total = Decimal(0)
        for p in data.allocations:
            c = cash[p.cash_id]
            a = calc.dec(p.amount)
            if a <= 0:
                raise UnprocessableError("An allocation must be positive.")
            if not lock and c.version != p.version:
                raise StaleVersionError("A cash entry changed since you opened it.")
            if c.direction != direction:
                raise PolicyMissingError(
                    "The bank row and the cash entry move money in different directions."
                )
            if data.reversal_of is None and a > c.remaining:
                raise OverAllocatedError(
                    f"A cash entry has only {calc.text(c.remaining)} left to clear."
                )
            total += a
        if data.reversal_of is None:
            if total > abs(amount) - net:
                raise OverAllocatedError(
                    f"The bank row has only {calc.text(abs(amount) - net)} left to match."
                )
        else:
            orig = await self.session.scalar(
                select(FpnaMatch).where(
                    FpnaMatch.id == data.reversal_of, FpnaMatch.bank_row_id == data.bank_row_id
                )
            )
            if orig is None or orig.status != "approved" or orig.reversal_of is not None:
                raise InvalidTransitionError(
                    "Only an approved match of this bank row can be reversed."
                )
            were = {
                p.cash_id: p.amount
                for p in await self.session.scalars(
                    select(FpnaMatchPart).where(FpnaMatchPart.match_id == orig.id)
                )
            }
            if {p.cash_id: calc.dec(p.amount) for p in data.allocations} != were:
                raise UnprocessableError("A reversal undoes exactly the original allocations.")
        return line, list(cash.values())

    async def match_history(
        self,
        caller: ModuleCaller,
        m: FpnaMatch,
        action: str,
        reason: str | None,
        to_owner: uuid.UUID | None = None,
    ) -> None:
        """One append-only line of the match's history (a trigger refuses any change of it)."""
        self.session.add(
            FpnaMatchHistory(
                organization_id=caller.organization_id,
                project_id=m.project_id,
                match_id=m.id,
                match_version=m.version,
                action=action,
                actor_id=caller.context.actor_id,
                to_owner_id=to_owner,
                reason=reason,
            )  # fmt: skip
        )
        await self.session.flush()

    async def _match_contributors(self, m: FpnaMatch) -> set[uuid.UUID]:
        """Everyone who prepared, corrected, was handed, handed over or sent this match."""
        rows = await self.session.execute(
            select(
                FpnaMatchHistory.actor_id, FpnaMatchHistory.to_owner_id, FpnaMatchHistory.action
            ).where(
                FpnaMatchHistory.match_id == m.id,
                FpnaMatchHistory.action.in_(("created", "corrected", "assigned", "submitted")),
            )
        )
        who = {m.created_by, m.owner_id, m.submitted_by}
        for actor, to_owner, _a in rows:
            who.update((actor, to_owner))
        who.discard(None)
        return {w for w in who if w is not None}

    async def propose_match_row(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4MatchInput
    ) -> FpnaMatch:
        """Checks and writes one proposed match (not yet approved), in the caller's transaction."""
        await self._check_match(caller, project_id, body)
        m = FpnaMatch(
            organization_id=caller.organization_id,
            project_id=project_id,
            bank_row_id=body.bank_row_id,
            bank_version=body.bank_version,
            reason=body.reason,
            reversal_of=body.reversal_of,
            created_by=caller.context.actor_id,
            owner_id=caller.context.actor_id,
        )
        self.session.add(m)
        await self.session.flush()
        await self.match_history(caller, m, "created", body.reason)
        for p in body.allocations:
            self.session.add(
                FpnaMatchPart(
                    organization_id=caller.organization_id,
                    project_id=project_id,
                    match_id=m.id,
                    cash_id=p.cash_id,
                    cash_version=p.version,
                    amount=calc.dec(p.amount),
                )
            )
        await self.session.flush()
        self.audit(
            caller,
            project_id,
            MATCH,
            m.id,
            m.version,
            "proposed",
            body.reason,
            [
                (
                    "amount",
                    None,
                    calc.text(sum((calc.dec(p.amount) for p in body.allocations), Decimal(0))),
                )
            ],
        )
        return m

    async def rc4_propose_match(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4MatchInput, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Match]:
            m = await self.propose_match_row(caller, project_id, body)
            return 201, await self.match_dto(caller, m)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.match.propose", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_get_match(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Match:
        await self.project(caller, project_id)
        return await self.match_dto(caller, await self._match_row(caller, project_id, id))

    async def rc4_list_matches(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        account_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4MatchPage:
        await self.project(caller, project_id)
        lines = (
            select(text("l.id"))
            .select_from(text("bank_statement_lines l"))
            .where(text("l.bank_account_id = :a AND l.txn_date BETWEEN :s AND :e"))
            .params(a=account_id, s=start, e=end)
        )
        stmt = select(FpnaMatch).where(
            FpnaMatch.project_id == project_id,
            FpnaMatch.organization_id == caller.organization_id,
            FpnaMatch.bank_row_id.in_(lines),
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaMatch.created_at, FpnaMatch.id, cursor, limit)
            )
        )
        return Rc4MatchPage(
            items=[await self.match_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_act_match(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Match]:
            m = await self._match_row(caller, project_id, id, lock=True)
            who = caller.context.actor_id
            if body.action in (
                "return",
                "reject",
                "approve",
            ) and who in await self._match_contributors(m):
                raise ForbiddenError(
                    "You prepared, corrected, held or sent this match, so you cannot decide it."
                )
            if body.action in ("submit", "cancel") and not holds_match(m, caller):
                raise ForbiddenError(
                    "Only the person who holds this match can send or withdraw it."
                )

            async def months(r: FpnaMatch) -> list[date]:
                line = await self._bank_line(caller.organization_id, project_id, r.bank_row_id)
                return [line.txn_date]

            await self.act(
                caller, project_id, m, body, source_type=MATCH, subject=SubjectType.FPNA_MATCH, action_kind="fpna_match_review",
                reference=f"Bank match {m.id}"[:160], needs_activation=False, locked_months=months,
                submit_keys=("fpna_bank:submit", "fpna_bank:act"), decide_key="fpna_bank:act",
                policy=await pol.for_match(self.session, m) if body.action == "submit" else None,
            )  # fmt: skip
            if body.action in ("submit", "cancel"):  # the hand-over is answered
                await close_action(
                    self.session, organization_id=caller.organization_id, project_id=project_id,
                    kind="fpna_match_assigned", source_id=m.id, actor_id=caller.context.actor_id,
                )  # fmt: skip
            await self.match_history(
                caller, m,
                {"submit": "submitted", "cancel": "withdrawn", "approve": "approved", "return": "returned", "reject": "rejected"}[body.action],
                body.reason,
            )  # fmt: skip
            return 200, await self.match_dto(caller, m)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.match.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- checks and exceptions --------------------------------------------------------------------

    async def month_check(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        kind: str,
        month: date,
        forecast_id: uuid.UUID | None,
    ) -> Rc4Check:
        key = calc.month_key(month)
        last = calc.month_end(month)
        opened = await self.session.scalar(
            select(func.count())
            .select_from(FpnaException)
            .where(
                FpnaException.project_id == project_id,
                FpnaException.month == month,
                FpnaException.kind == kind,
                FpnaException.state != "resolved",
            )
        )
        src = [source("fpna", f"{kind}_check", project_id, project_id, 1, f"{kind} {key}")]
        if kind == "bank":
            rows = (
                await self.session.execute(
                    text(
                        "SELECT l.id, l.debit, l.credit FROM bank_statement_lines l JOIN bank_accounts a ON a.id = l.bank_account_id WHERE a.project_id = :p AND l.txn_date BETWEEN :s AND :e"
                    ),
                    {"p": project_id, "s": month, "e": last},
                )
            ).all()
            expected = sum((abs(Decimal(r.credit) - Decimal(r.debit)) for r in rows), Decimal(0))
            observed = Decimal(0)
            for r in rows:
                net, _ = await self._matched(r.id)
                observed += min(net, abs(Decimal(r.credit) - Decimal(r.debit)))
            return Rc4Check(
                kind="bank",
                month=key,
                expected=calc.text(expected),
                observed=calc.text(observed),
                variance=calc.text(expected - observed),
                exception_count=opened or 0,
                sources=src,
                explanation="Bank rows against the cash cleared by approved matches.",
            )
        if kind == "budget":
            plans = await self._plans_for(caller, [project_id], None, month, last)
            revised = consumed = Decimal(0)
            for _p, _l, _m, u in await self.use_rows(
                project_id,
                caller.organization_id,
                plans,
                {month},
                min(last, await self.today(caller.organization_id, project_id)),
            ):
                revised += u.revised
                consumed += u.consumed + u.open_commitments
            if not plans:
                return Rc4Check(
                    kind="budget",
                    month=key,
                    expected=None,
                    observed=None,
                    variance=None,
                    exception_count=opened or 0,
                    sources=src,
                    explanation="No active budget covers this month.",
                )
            return Rc4Check(
                kind="budget",
                month=key,
                expected=calc.text(revised),
                observed=calc.text(consumed),
                variance=calc.text(revised - consumed),
                exception_count=opened or 0,
                sources=src,
                explanation="Approved authority against consumed cost and open commitments.",
            )
        fc = None
        if forecast_id is not None:
            from app.modules.fpna.models import FpnaForecast

            fc = await self.session.scalar(
                select(FpnaForecast).where(
                    FpnaForecast.id == forecast_id, FpnaForecast.project_id == project_id
                )
            )
        if fc is None:
            return Rc4Check(
                kind="forecast",
                month=key,
                expected=None,
                observed=None,
                variance=None,
                exception_count=opened or 0,
                sources=src,
                explanation="Name a forecast to compare against actual cash.",
            )
        exp = Decimal(0)
        for p in fc.periods:
            if date.fromisoformat(p["start"]) >= month and date.fromisoformat(p["start"]) <= last:
                exp += Decimal(p["operating_out"]) + Decimal(p["investing_out"])
        got = await self.session.scalar(
            select(func.coalesce(func.sum(FpnaCash.amount), 0)).where(
                FpnaCash.project_id == project_id,
                FpnaCash.direction == "out",
                FpnaCash.stage == "cleared",
                FpnaCash.cleared_on.between(month, last),
            )
        )
        return Rc4Check(
            kind="forecast",
            month=key,
            expected=calc.text(exp),
            observed=calc.text(Decimal(got or 0)),
            variance=calc.text(exp - Decimal(got or 0)),
            exception_count=opened or 0,
            sources=src,
            explanation="Forecast outflows of the month against outflows that cleared.",
        )

    async def rc4_list_checks(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        kind: str,
        forecast_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4CheckPage:
        await self.project(caller, project_id)
        months = [
            m
            for m in (calc.add_months(date(start.year, start.month, 1), i) for i in range(60))
            if m <= end
        ]
        items = [await self.month_check(caller, project_id, kind, m, forecast_id) for m in months]
        after = decode_cursor(cursor, 1)
        if after:
            items = [c for c in items if c.month > after[0]]
        page = items[:limit]
        return Rc4CheckPage(
            items=page, next_cursor=encode_cursor(page[-1].month) if len(items) > limit else None
        )

    async def refresh_exceptions(
        self, caller: ModuleCaller, project_id: uuid.UUID, start: date, end: date
    ) -> None:
        """Differences become exceptions (once each); an exception whose cause is gone can be resolved."""
        for m in [
            x
            for x in (calc.add_months(date(start.year, start.month, 1), i) for i in range(60))
            if x <= end
        ]:
            for kind in ("bank", "budget"):
                chk = await self.month_check(caller, project_id, kind, m, None)
                if chk.variance is None:
                    continue
                bad = Decimal(chk.variance) != 0 if kind == "bank" else Decimal(chk.variance) < 0
                key = f"{kind}:{calc.month_key(m)}"
                row = await self.session.scalar(
                    select(FpnaException).where(
                        FpnaException.project_id == project_id, FpnaException.dedupe_key == key
                    )
                )
                if bad and row is None:
                    self.session.add(
                        FpnaException(
                            organization_id=caller.organization_id,
                            project_id=project_id,
                            dedupe_key=key,
                            month=m,
                            kind=kind,
                            source=chk.sources[0].model_dump(mode="json"),
                            detail=f"{chk.explanation} Difference {chk.variance}."[:500],
                            blocking=kind == "bank",
                        )
                    )
                elif bad and row is not None and row.state == "resolved":
                    row.state, row.version = "open", row.version + 1  # it came back
        await self.session.flush()

    def exc_dto(self, e: FpnaException) -> Rc4Exception:
        return Rc4Exception(
            id=e.id,
            version=e.version,
            month=calc.month_key(e.month),
            state=e.state,
            owner_id=e.owner_id,
            source=Rc4Source.model_validate(e.source),
            kind=e.kind,
            detail=e.detail,
            blocking=e.blocking,
        )

    async def rc4_list_exceptions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Rc4ExceptionPage:
        limit = limit or 50
        await self.project(caller, project_id)
        await self.refresh_exceptions(caller, project_id, start, end)
        await self.session.commit()
        stmt = select(FpnaException).where(
            FpnaException.project_id == project_id,
            FpnaException.month.between(date(start.year, start.month, 1), end),
        )
        if kind:
            stmt = stmt.where(FpnaException.kind == kind)
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaException.created_at, FpnaException.id, cursor, limit)
            )
        )
        return Rc4ExceptionPage(
            items=[self.exc_dto(r) for r in rows[:limit]], next_cursor=self.next_cursor(rows, limit)
        )

    async def rc4_act_exception(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Resolution,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Exception]:
            e = await self.session.scalar(
                select(FpnaException)
                .where(FpnaException.id == id, FpnaException.project_id == project_id)
                .with_for_update()
            )
            if e is None:
                raise NotFoundError("Exception not found.")
            if e.version != body.expected_version:
                raise StaleVersionError
            before = e.state
            if body.action == "assign":
                if body.owner_id is None:
                    raise UnprocessableError("Name who owns it.")
                if (
                    await self.session.scalar(
                        text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
                        {"u": body.owner_id, "o": caller.organization_id},
                    )
                    is None
                ):
                    raise UnprocessableError("The owner is not in this organization.")
                e.owner_id, e.state = body.owner_id, "assigned"
            elif body.action == "resolve":
                if e.state == "resolved":
                    raise InvalidTransitionError("It is already resolved.")
                chk = await self.month_check(caller, project_id, e.kind, e.month, None)
                still = chk.variance is not None and (
                    Decimal(chk.variance) != 0 if e.kind == "bank" else Decimal(chk.variance) < 0
                )
                if still:  # a difference closes only when its cause is corrected, or a correction record is named
                    corrected = await self._correction_exists(project_id, body.source)
                    if not corrected:
                        raise InvalidTransitionError(
                            "The difference is still there. Correct its source, or name the approved correction that covers it."
                        )
                e.state, e.resolution = "resolved", body.reason
            else:  # reopen
                if e.state != "resolved":
                    raise InvalidTransitionError("Only a resolved exception is reopened.")
                e.state = "open"
            e.version += 1
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_exception",
                e.id,
                e.version,
                body.action,
                body.reason,
                [("state", before, e.state)],
            )
            return 200, self.exc_dto(e)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.exception.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _correction_exists(self, project_id: uuid.UUID, src: Rc4Source) -> bool:
        if src.project_id != project_id:
            return False
        if src.entity_type == "adjustment":
            return (
                await self.session.scalar(
                    select(FpnaAdjustment.id).where(
                        FpnaAdjustment.id == src.entity_id,
                        FpnaAdjustment.project_id == project_id,
                        FpnaAdjustment.status == "approved",
                    )
                )
                is not None
            )
        if src.entity_type == "match":
            return (
                await self.session.scalar(
                    select(FpnaMatch.id).where(
                        FpnaMatch.id == src.entity_id,
                        FpnaMatch.project_id == project_id,
                        FpnaMatch.status == "approved",
                    )
                )
                is not None
            )
        return False


async def _q(session: Any, sql: str, pid: uuid.UUID, a: date, z: date) -> dict[date, Decimal]:
    return {r.m: Decimal(r.v) for r in await session.execute(text(sql), {"p": pid, "a": a, "z": z})}


# --- what an approval does to a revenue plan or a match ----------------------------------------------


async def _apply_revenue(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    p = await session.get(FpnaRevenuePlan, binding.source_id, with_for_update=True)
    if p is None or p.version != binding.source_version:
        return
    before = p.status
    if outcome == "approved":  # the new plan replaces the one that was approved for the year, once
        for old in await session.scalars(
            select(FpnaRevenuePlan)
            .where(
                FpnaRevenuePlan.project_id == p.project_id,
                FpnaRevenuePlan.fiscal_start == p.fiscal_start,
                FpnaRevenuePlan.status == "approved",
                FpnaRevenuePlan.id != p.id,
            )
            .with_for_update()
        ):
            old.status, old.version = "superseded", old.version + 1
    p.status = outcome
    p.version += 1
    await session.flush()
    CashMixin(session).write_audit(
        auth,
        client,
        p.project_id,
        REVENUE,
        p.id,
        p.version,
        outcome,
        comment,
        [("status", before, p.status)],
    )
    await close_action(
        session,
        organization_id=p.organization_id,
        project_id=p.project_id,
        kind="fpna_revenue_review",
        source_id=p.id,
        actor_id=auth.actor_id,
    )


async def _sync_legacy(
    session: Any,
    auth: AuthContext,
    m: FpnaMatch,
    line: Any,
    parts: list[FpnaMatchPart],
    by: dict[uuid.UUID, FpnaCash],
) -> None:
    """A match that clears exactly one receipt or expense in full is also the reconciliation screen's
    confirmed match, so the existing views and the cleared position agree. A split or partial match has
    no legacy form (one bank line to one book entry) and stays in the RC4 records."""
    from app.modules.finance.interface import confirm_bank_match, unmatch_bank_match

    groups: dict[tuple[str, str], Decimal] = {}
    for p in parts:
        src = by[p.cash_id].source
        key = (str(src.get("entity_type")), str(src.get("entity_id")))
        groups[key] = groups.get(key, Decimal(0)) + p.amount
    if len(groups) != 1:
        return
    (kind, entry), total = next(iter(groups.items()))
    if total != abs(Decimal(line.credit) - Decimal(line.debit)):
        return
    if kind == "debt_event":
        await _sync_financing(session, auth, m, line, uuid.UUID(entry))
        return
    if kind not in ("payment", "expense"):
        return
    if m.reversal_of:
        await unmatch_bank_match(session, line.id, kind, uuid.UUID(entry), auth.actor_id)
    else:
        await confirm_bank_match(
            session, m.organization_id, line.id, kind, uuid.UUID(entry), auth.actor_id
        )


async def _sync_financing(
    session: Any, auth: AuthContext, m: FpnaMatch, line: Any, event_id: uuid.UUID
) -> None:
    """A whole bank line that clears one approved debt event (a drawdown, a repayment, a prepayment or
    a fee) is booked and matched on the reconciliation screen's own records."""
    from app.modules.finance.interface import confirm_financing_match, unmatch_financing_match
    from app.modules.fpna.models import FpnaDebtEvent

    e = await session.get(FpnaDebtEvent, event_id)
    kinds = {"draw": "drawdown", "repayment": "repayment", "prepayment": "prepayment", "fee": "fee"}
    if e is None or e.kind not in kinds:
        return
    if m.reversal_of:
        await unmatch_financing_match(
            session, line.id, source_type="fpna_debt_event", source_id=e.id, by=auth.actor_id
        )
    else:
        await confirm_financing_match(
            session, m.organization_id, line.id, source_type="fpna_debt_event", source_id=e.id,
            kind=kinds[e.kind], principal=e.principal, interest=e.interest, fees=e.fees,
            reference=e.reference, by=auth.actor_id,
        )  # fmt: skip


async def _apply_match(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    m = await session.get(FpnaMatch, binding.source_id, with_for_update=True)
    if m is None or m.version != binding.source_version:
        return
    svc = CashMixin(session)
    before = m.status
    if outcome == "approved":
        from app.modules.auth.dependencies import ModuleCaller as MC

        caller = MC(context=auth, account_id=auth.actor_id, permissions=frozenset(), client=client)
        parts = list(
            await session.scalars(select(FpnaMatchPart).where(FpnaMatchPart.match_id == m.id))
        )
        data = Rc4MatchInput(
            bank_row_id=m.bank_row_id,
            bank_version=m.bank_version,
            reason=m.reason,
            reversal_of=m.reversal_of,
            allocations=[
                Rc4MatchPart(cash_id=p.cash_id, version=p.cash_version, amount=calc.text(p.amount))
                for p in parts
            ],
        )
        line, cash = await svc._check_match(
            caller, m.project_id, data, self_id=m.id, lock=True
        )  # again, under locks
        by = {c.id: c for c in cash}
        sign = -1 if m.reversal_of else 1
        for p in parts:
            c = by[p.cash_id]
            c.matched = c.matched + sign * p.amount
            c.remaining = max(Decimal(0), c.amount - c.matched)
            c.stage = (
                "cleared"
                if c.remaining == 0 and c.matched > 0
                else ("invoiced" if c.matched <= 0 and c.stage == "cleared" else c.stage)
            )
            c.cleared_on = line.txn_date if c.stage == "cleared" else None
            c.bank_ref = _mask(line.reference)
            c.version += 1
        await _sync_legacy(session, auth, m, line, parts, by)
        m.status = "approved"
        # One clearance event per match, however often the decision is replayed.
        session.add(
            CRMDomainEventOutbox(
                organization_id=m.organization_id,
                project_id=m.project_id,
                event_type="fpna.cash.cleared",
                entity_type="fpna_match",
                entity_id=m.id,
                payload={
                    "version": m.version + 1,
                    "bank_row_id": str(m.bank_row_id),
                    "reversal": bool(m.reversal_of),
                    "correlation_id": getattr(client, "request_id", None) or "",
                },
                status="pending",
                next_attempt_at=datetime.now(UTC),
            )
        )
    else:
        m.status = outcome
    m.version += 1
    await session.flush()
    svc.write_audit(
        auth,
        client,
        m.project_id,
        MATCH,
        m.id,
        m.version,
        outcome,
        comment,
        [("status", before, m.status)],
    )
    await close_action(
        session,
        organization_id=m.organization_id,
        project_id=m.project_id,
        kind="fpna_match_review",
        source_id=m.id,
        actor_id=auth.actor_id,
    )


register(REVENUE, _apply_revenue)
register(MATCH, _apply_match)


def holds_match(m: FpnaMatch, caller: ModuleCaller) -> bool:
    """Whether the caller may send or withdraw the match: its owner, or a supervisor."""
    return m.owner_id in (None, caller.context.actor_id) or caller.can("fpna_bank:assign")
