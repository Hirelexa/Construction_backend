"""Context, lookups, the overview, month close with its period lock (S21), approvals, audit and exports (S22)."""

import csv
import io
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text, tuple_

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import new_key
from app.core.storage import document_storage
from app.core.tables import XLSX_TYPE, Table, safe_text, to_xlsx
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller, SettingsDep
from app.modules.fpna import calc
from app.modules.fpna.base import Stored, now, register, source
from app.modules.fpna.contract import (
    Rc4Approval,
    Rc4ApprovalPage,
    Rc4Audit,
    Rc4AuditPage,
    Rc4Change,
    Rc4Check,
    Rc4CloseInput,
    Rc4Closure,
    Rc4ClosurePage,
    Rc4Context,
    Rc4Coverage,
    Rc4Decision,
    Rc4Export,
    Rc4File,
    Rc4Option,
    Rc4OptionPage,
    Rc4Overview,
    Rc4Reopen,
)
from app.modules.fpna.errors import (
    InvalidTransitionError,
    LockedPeriodError,
    PolicyMissingError,
    ScopeDeniedError,
)
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaAdjustmentLeg,
    FpnaClosure,
    FpnaException,
    FpnaExportFile,
    FpnaForecast,
    FpnaMatch,
    FpnaPeriodLock,
    FpnaSnapshot,
)
from app.modules.fpna.svc_budget import allowed_actions, fiscal_start_month
from app.modules.fpna.svc_insight import InsightMixin
from app.modules.planhub.actions import close_action
from app.modules.planhub.approvals import bound_request, decide_bound, request_approval
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.models import PlanningApprovalBinding, PlanningAudit, PlanningFile
from app.modules.workflows.choices import SubjectType

CLOSURE = "fpna_closure"
REOPEN = "fpna_closure_reopen"
FPNA_SOURCES = (
    "fpna_plan",
    "fpna_adjustment",
    "fpna_revenue",
    "fpna_facility",
    "fpna_debt_event",
    "fpna_match",
    "fpna_transfer",
    CLOSURE,
    REOPEN,
)
EXPORT_GRANT = {
    "budget": "fpna_budget:view",
    "revenue": "fpna_revenue:view",
    "cash": "fpna_cash:view",
    "loan": "fpna_debt:view",
    "forecast": "fpna_forecast:view",
    "reconciliation": "fpna_reconcile:view",
    "audit": "fpna_audit:view",
}
EXPORT_HOURS = 24


class MiscMixin(InsightMixin):
    # --- context, lookups, overview ---------------------------------------------------------------

    async def feeds(self, project_id: uuid.UUID, org: uuid.UUID) -> list[Rc4Coverage]:
        async def count(sql: str) -> int:
            return int(await self.session.scalar(text(sql), {"p": project_id, "o": org}) or 0)

        t = now()
        spec = [
            (
                "bank",
                await count(
                    "SELECT count(*) FROM bank_accounts WHERE project_id = :p AND organization_id = :o"
                ),
                "No bank account is set up.",
            ),
            (
                "receivables",
                await count(
                    "SELECT count(*) FROM invoices WHERE project_id = :p AND organization_id = :o"
                ),
                "No demands exist yet.",
            ),
            (
                "contractor_bills",
                await count(
                    "SELECT count(*) FROM contractor_invoices i JOIN contractor_work_orders w ON w.id = i.work_order_id WHERE w.project_id = :p AND i.organization_id = :o"
                ),
                "No contractor bills exist yet.",
            ),
            (
                "payroll",
                await count(
                    "SELECT count(*) FROM employee_projects WHERE project_id = :p AND organization_id = :o"
                ),
                "No employee is assigned to this project.",
            ),
            (
                "marketing",
                await count(
                    "SELECT count(*) FROM spend_entries WHERE project_id = :p AND organization_id = :o"
                ),
                "No marketing spend has been entered.",
            ),
        ]
        out = [
            Rc4Coverage(
                source=s, status="complete" if n else "partial", as_of=t, reason=None if n else why
            )
            for s, n, why in spec
        ]
        out += [
            Rc4Coverage(
                source=s,
                status="unavailable",
                as_of=None,
                reason="No such connector exists in this ERP.",
            )
            for s in (
                "procurement",
                "supplier_payment_schedules",
                "vendor_invoices",
                "recognized_revenue",
            )
        ]
        return out

    async def rc4_get_context(self, caller: ModuleCaller, project_id: uuid.UUID) -> Rc4Context:
        await self.project(caller, project_id)
        tz = await self.session.scalar(
            text("SELECT timezone FROM projects WHERE id = :p"), {"p": project_id}
        )
        return Rc4Context(
            project_id=project_id, organization_id=caller.organization_id, fiscal_start_month=await fiscal_start_month(self.session, caller.organization_id, project_id),
            currency="INR", timezone=str(tz or "Asia/Kolkata"), permissions=sorted(p for p in caller.permissions if p.startswith("fpna_")),
            feeds=await self.feeds(project_id, caller.organization_id),
        )  # fmt: skip

    async def rc4_list_lookups(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        kind: str,
        search: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4OptionPage:
        await self.project(caller, project_id)
        org = caller.organization_id
        sql = {
            "department": "SELECT id, name AS label, NULL::uuid AS pid, is_active AS active FROM departments WHERE organization_id = :o",
            "cost_center": "SELECT id, (code || ' ' || name) AS label, project_id AS pid, true AS active FROM cost_codes WHERE organization_id = :o AND project_id = :p AND parent_id IS NULL",
            "category": "SELECT id, (code || ' ' || name) AS label, project_id AS pid, true AS active FROM cost_codes WHERE organization_id = :o AND project_id = :p AND parent_id IS NOT NULL",
            "campaign": "SELECT id, name AS label, project_id AS pid, true AS active FROM lead_campaigns WHERE organization_id = :o AND project_id = :p",
            "lender": "SELECT id, name AS label, NULL::uuid AS pid, active FROM fpna_lenders WHERE organization_id = :o",
            "bank_account": "SELECT id, name AS label, project_id AS pid, is_active AS active FROM bank_accounts WHERE organization_id = :o AND project_id = :p",
            "opening_source": "SELECT id, name AS label, project_id AS pid, is_active AS active FROM bank_accounts WHERE organization_id = :o AND project_id = :p AND is_active",
            "user": "SELECT id, name AS label, NULL::uuid AS pid, true AS active FROM users WHERE organization_id = :o",
            "project": "SELECT id, name AS label, id AS pid, true AS active FROM projects WHERE organization_id = :o",
        }[kind]
        # A person's name (id and label only, nothing else) is offered to whoever has to choose a
        # person in a planning workflow: to prepare a budget or a transfer, to manage department
        # access, or to hand a bank match to someone (a read-only holder of the setup view is not one). It is not the employee directory.
        if kind == "user" and not any(
            caller.can(k)
            for k in (
                "fpna_budget:edit",
                "fpna_transfer:create",
                "fpna_setup:manage",
                "fpna_bank:assign",
            )
        ):
            raise ForbiddenError
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None:
            if kind in ("bank_account", "lender", "opening_source"):
                raise ForbiddenError("Treasury lists are for people who see every department.")
            if kind == "department":
                sql = f"SELECT * FROM ({sql}) d WHERE id = ANY(CAST(:allowed AS uuid[]))"
        after = decode_cursor(cursor, 1)
        params: dict[str, Any] = {
            "o": org,
            "p": project_id,
            "n": limit + 1,
            "q": f"%{search}%" if search else None,
            "a": uuid.UUID(after[0]) if after else None,
            "allowed": [str(d) for d in limit_to] if limit_to is not None else [],
        }
        rows = (
            await self.session.execute(
                text(
                    f"SELECT * FROM ({sql}) x WHERE (CAST(:q AS text) IS NULL OR label ILIKE CAST(:q AS text)) AND (CAST(:a AS uuid) IS NULL OR id > CAST(:a AS uuid)) ORDER BY id LIMIT :n"
                ),
                params,
            )
        ).all()
        page = rows[:limit]
        return Rc4OptionPage(
            items=[
                Rc4Option(
                    id=r.id, label=r.label, kind=kind, project_id=r.pid, active=bool(r.active)
                )
                for r in page
            ],
            next_cursor=encode_cursor(str(page[-1].id)) if len(rows) > limit else None,
        )

    async def rc4_get_overview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        scope: str,
        as_of: date,
        department_id: uuid.UUID | None = None,
        cost_center_id: uuid.UUID | None = None,
        category_id: uuid.UUID | None = None,
        campaign_id: uuid.UUID | None = None,
    ) -> Rc4Overview:
        projects = await self.scope_projects(caller, project_id, scope)
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and scope != "project":
            raise ForbiddenError("The organization view covers every department.")
        approved = consumed = committed = Decimal(0)
        any_plan = False
        months = {
            m
            for m in (calc.add_months(date(start.year, start.month, 1), i) for i in range(60))
            if m <= end
        }
        for pid in projects:
            plans = await self._plans_for(caller, [pid], None, start, end)
            any_plan = any_plan or bool(plans)
            for _p, ln, _m, u in await self.use_rows(
                pid,
                caller.organization_id,
                plans,
                months,
                min(as_of, await self.today(caller.organization_id, pid)),
            ):
                if (
                    (limit_to is not None and ln.department_id not in limit_to)
                    or (department_id and ln.department_id != department_id)
                    or (cost_center_id and ln.cost_center_id != cost_center_id)
                    or (category_id and ln.category_id != category_id)
                    or (campaign_id and ln.campaign_id != campaign_id)
                ):
                    continue
                approved += u.revised
                consumed += u.consumed
                committed += u.open_commitments
        collected = await self.session.scalar(
            text(
                "SELECT coalesce(sum(amount), 0) FROM payments WHERE project_id = ANY(:p) AND status = 'recorded' AND received_on BETWEEN :a AND :z"
            ),
            {"p": projects, "a": start, "z": end},
        )
        financing = await self.session.scalar(
            text(
                "SELECT coalesce(sum(principal), 0) FROM fpna_debt_events WHERE project_id = ANY(:p) AND kind = 'draw' AND status = 'approved' AND event_on BETWEEN :a AND :z"
            ),
            {"p": projects, "a": start, "z": end},
        )
        internal = list(await self.internal_transfer_legs(projects))
        actual_out = await self.session.scalar(
            text(
                "SELECT coalesce(sum(amount), 0) FROM fpna_cash WHERE project_id = ANY(:p) AND direction = 'out' AND stage = 'cleared' AND cleared_on BETWEEN :a AND :z AND NOT (id = ANY(:x))"
            ),
            {"p": projects, "a": start, "z": end, "x": internal},
        )
        latest = await self.session.scalar(
            select(FpnaForecast.id)
            .where(FpnaForecast.project_id == project_id)
            .order_by(FpnaForecast.created_at.desc())
            .limit(1)
        )
        if limit_to is not None:  # money that is not one department's is not theirs to see
            collected = financing = actual_out = None
            latest = None
        return Rc4Overview(
            as_of=as_of, scope=scope, currency="INR",
            approved=calc.text(approved) if any_plan else None, consumed=calc.text(consumed) if any_plan else None, committed=calc.text(committed) if any_plan else None,
            collected=None if collected is None else calc.text(Decimal(collected or 0)), recognized_revenue=None,
            financing_received=None if financing is None else calc.text(Decimal(financing or 0)),
            actual_out=None if actual_out is None else calc.text(Decimal(actual_out or 0)), cleared_balance=None, forecast_id=latest, coverage=await self.feeds(project_id, caller.organization_id),
        )  # fmt: skip

    # --- close ------------------------------------------------------------------------------------

    async def _closure(
        self, caller: ModuleCaller, project_id: uuid.UUID, cid: uuid.UUID, *, lock: bool = False
    ) -> FpnaClosure:
        stmt = select(FpnaClosure).where(
            FpnaClosure.id == cid,
            FpnaClosure.project_id == project_id,
            FpnaClosure.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Closure not found.")
        return row

    def closure_dto(self, caller: ModuleCaller, c: FpnaClosure) -> Rc4Closure:
        actions = (
            []
            if not caller.can("fpna_close:act")
            else (
                ["approve", "return", "reject"]
                if c.reopen_pending
                else [a for a in allowed_actions(c.status, True) if a != "activate"]
            )
        )
        return Rc4Closure(
            id=c.id, project_id=c.project_id, version=c.version, status=c.status,
            approval_id=c.approval_id, month=calc.month_key(c.month), blockers=list(c.blockers),
            checks=[Rc4Check.model_validate(x) for x in c.checks], snapshot_id=c.snapshot_id, actions=actions, reopen_pending=c.reopen_pending,
        )  # fmt: skip

    async def evaluate_close(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        month: date,
        exclude: uuid.UUID | None = None,
    ) -> tuple[list[Rc4Check], list[str]]:
        last = calc.month_end(month)
        latest = await self.session.scalar(
            select(FpnaForecast.id)
            .where(FpnaForecast.project_id == project_id)
            .order_by(FpnaForecast.created_at.desc())
            .limit(1)
        )
        await self.refresh_exceptions(caller, project_id, month, last)
        checks = [
            await self.month_check(caller, project_id, k, month, latest)
            for k in ("bank", "budget", "forecast")
        ]
        blockers: list[str] = []
        n = await self.session.scalar(
            select(func.count())
            .select_from(FpnaException)
            .where(
                FpnaException.project_id == project_id,
                FpnaException.month == month,
                FpnaException.blocking.is_(True),
                FpnaException.state != "resolved",
            )
        )
        if n:
            blockers.append(f"{n} blocking exception(s) are unresolved.")
        bank = checks[0]
        if bank.variance is not None and Decimal(bank.variance) != 0:
            blockers.append(f"Bank rows are not fully matched (difference {bank.variance}).")
        pending = await self.session.scalar(
            select(func.count(func.distinct(FpnaAdjustment.id)))
            .select_from(FpnaAdjustment)
            .join(FpnaAdjustmentLeg, FpnaAdjustmentLeg.adjustment_id == FpnaAdjustment.id)
            .where(
                FpnaAdjustment.project_id == project_id,
                FpnaAdjustment.status.in_(("draft", "submitted", "returned")),
                FpnaAdjustmentLeg.month == month,
            )
        )
        if pending:
            blockers.append(f"{pending} budget movement(s) are still pending.")
        m_pending = await self.session.scalar(
            select(func.count())
            .select_from(FpnaMatch)
            .where(FpnaMatch.project_id == project_id, FpnaMatch.status == "submitted")
        )
        if m_pending:
            blockers.append(f"{m_pending} bank match(es) await a decision.")
        # RC5: an unresolved blocking procurement control difference dated in the month (an unmatched
        # or disputed bill, a return awaiting supplier credit, a settlement whose cash and allocation
        # disagree) blocks the close. An ordinary open payable does not.
        rc5 = await self.session.scalar(
            text(
                "SELECT count(*) FROM planning_exceptions WHERE project_id = :p AND organization_id = :o"
                " AND source_type LIKE 'procurement_%' AND severity = 'blocking' AND status <> 'resolved'"
                " AND created_at < :end"
            ),
            {"p": project_id, "o": caller.organization_id, "end": last + timedelta(days=1)},
        )
        if rc5:
            blockers.append(f"{rc5} procurement control difference(s) are unresolved.")
        fc = await self.session.scalar(
            select(FpnaForecast)
            .where(FpnaForecast.project_id == project_id)
            .order_by(FpnaForecast.created_at.desc())
            .limit(1)
        )
        if fc is not None and not fc.complete:
            missing = [c["source"] for c in fc.coverage if c["status"] in ("missing", "stale")]
            blockers.append("A required feed is missing: " + ", ".join(missing) + ".")
        return checks, blockers

    async def rc4_prepare_close(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4CloseInput, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Closure]:
            month = calc.first_of(body.month)
            now_day = await self.today(caller.organization_id, project_id)
            if month > date(now_day.year, now_day.month, 1):
                raise UnprocessableError("A month that has not started cannot be closed.")
            row = await self.session.scalar(
                select(FpnaClosure)
                .where(FpnaClosure.project_id == project_id, FpnaClosure.month == month)
                .with_for_update()
            )
            if row is not None and row.status == "closed":
                raise LockedPeriodError(f"{calc.month_key(month)} is already closed.")
            checks, blockers = await self.evaluate_close(caller, project_id, month)
            if row is None:
                row = FpnaClosure(
                    organization_id=caller.organization_id,
                    project_id=project_id,
                    month=month,
                    reason=body.reason,
                    created_by=caller.context.actor_id,
                    blockers=[],
                    checks=[],
                )
                self.session.add(row)
            row.checks = [c.model_dump(mode="json") for c in checks]
            row.blockers = blockers
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                CLOSURE,
                row.id,
                row.version,
                "prepared",
                body.reason,
                [("blockers", None, len(blockers))],
            )
            return 201, self.closure_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.close.prepare", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_list_closures(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4ClosurePage:
        await self.project(caller, project_id)
        stmt = select(FpnaClosure).where(
            FpnaClosure.project_id == project_id,
            FpnaClosure.organization_id == caller.organization_id,
            FpnaClosure.month.between(date(start.year, start.month, 1), end),
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaClosure.created_at, FpnaClosure.id, cursor, limit)
            )
        )
        return Rc4ClosurePage(
            items=[self.closure_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_get_closure(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Closure:
        await self.project(caller, project_id)
        return self.closure_dto(caller, await self._closure(caller, project_id, id))

    async def rc4_act_closure(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Closure]:
            row = await self._closure(caller, project_id, id, lock=True)
            if row.reopen_pending:  # a separate, independent decision on reopening
                if row.version != body.expected_version:
                    raise StaleVersionError
                if (
                    body.action not in ("approve", "return", "reject")
                    or body.approval_id is None
                    or body.approval_id != row.approval_id
                ):
                    raise InvalidTransitionError(
                        "Decide the reopening request with its own approval."
                    )
                await bound_request(
                    self.session,
                    caller.organization_id,
                    project_id,
                    body.approval_id,
                    source_type=REOPEN,
                    source_id=row.id,
                    source_version=row.version,
                )
                outcome = {"approve": "approved", "return": "returned", "reject": "rejected"}[
                    body.action
                ]
                await decide_bound(
                    self.session,
                    caller.context,
                    caller.client,
                    project_id,
                    body.approval_id,
                    outcome,
                    body.reason,
                )
                await self.session.refresh(row)
                return 200, self.closure_dto(caller, row)
            if body.action == "submit":
                checks, blockers = await self.evaluate_close(caller, project_id, row.month)
                row.checks, row.blockers = [c.model_dump(mode="json") for c in checks], blockers
                if blockers:
                    await self.session.flush()
                    raise InvalidTransitionError(
                        "The month cannot be closed yet: " + " ".join(blockers)
                    )
            await self.act(
                caller, project_id, row, body, source_type=CLOSURE, subject=SubjectType.FPNA_CLOSURE, action_kind="fpna_closure_review",
                reference=f"Close {calc.month_key(row.month)}"[:160], needs_activation=False,
            )  # fmt: skip
            return 200, self.closure_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.close.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_request_reopen(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Reopen,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Closure]:
            row = await self._closure(caller, project_id, id, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.status != "closed" or row.reopen_pending:
                raise InvalidTransitionError(
                    "Only a closed month without a pending request can be reopened."
                )
            row.reopen_pending, row.reopen_reason = True, body.reason
            row.version += 1
            await self.session.flush()
            row.approval_id = await request_approval(  # the month stays locked while this is decided
                self.session, caller.context, caller.client, project_id, subject=SubjectType.FPNA_CLOSURE, source_type=REOPEN,
                source_id=row.id, source_version=row.version, reference=f"Reopen {calc.month_key(row.month)}"[:160], note=body.reason,
            )  # fmt: skip
            self.audit(
                caller,
                project_id,
                CLOSURE,
                row.id,
                row.version,
                "reopen_requested",
                body.reason,
                [("reopen_pending", False, True)],
            )
            return 200, self.closure_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.close.reopen.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- approvals and audit ----------------------------------------------------------------------

    async def rc4_list_approvals(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        mine: bool | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4ApprovalPage:
        await self.project(caller, project_id)
        after = decode_cursor(cursor, 2)
        rows = (
            await self.session.execute(
                text(
                    "SELECT b.id, b.source_type, b.source_id, b.source_version, b.approval_request_id, b.created_at, r.status, r.reference, r.current_level,"
                    " r.submitted_by, r.due_at FROM planning_approval_bindings b JOIN approval_requests r ON r.id = b.approval_request_id AND r.organization_id = b.organization_id"
                    " WHERE b.organization_id = :o AND b.project_id = :p AND b.source_type = ANY(:t) AND (CAST(:st AS text) IS NULL OR r.status = CAST(:st AS text))"
                    " AND (CAST(:me AS boolean) IS NOT TRUE OR r.submitted_by = :u OR r.status = 'pending')"
                    " AND (CAST(:at AS timestamptz) IS NULL OR (b.created_at, b.id) < (CAST(:at AS timestamptz), CAST(:aid AS uuid)))"
                    " ORDER BY b.created_at DESC, b.id DESC LIMIT :n"
                ),
                {
                    "o": caller.organization_id,
                    "p": project_id,
                    "t": list(FPNA_SOURCES),
                    "st": status,
                    "me": mine,
                    "u": caller.context.actor_id,
                    "at": after[0] if after else None,
                    "aid": after[1] if after else None,
                    "n": limit + 1,
                },
            )
        ).all()
        limit_to = await self.dept_scope(caller, project_id)
        if (
            limit_to is not None
        ):  # a limited person sees the decisions about their own departments only
            kept = []
            for r in rows:
                try:
                    if r.source_type == "fpna_plan":
                        await self._plan(caller, project_id, r.source_id)
                    elif r.source_type == "fpna_adjustment":
                        await self._adj(caller, project_id, r.source_id)
                    else:
                        continue
                except NotFoundError:
                    continue
                kept.append(r)
            rows = kept
        page = rows[:limit]
        need = {
            "fpna_plan": "fpna_budget:act",
            "fpna_adjustment": "fpna_transfer:act",
            "fpna_revenue": "fpna_revenue:act",
            "fpna_facility": "fpna_debt:act",
            "fpna_debt_event": "fpna_debt:act",
            "fpna_match": "fpna_bank:act",
            "fpna_transfer": "fpna_fundtransfer:act",
            CLOSURE: "fpna_close:act",
            REOPEN: "fpna_close:act",
        }
        from app.modules.workflows.interface import may_decide

        # Offer a decision only to someone the engine would accept: the grant, not their own request
        # and the role of the level the request is at.
        deciders = {
            r.approval_request_id
            for r in page
            if r.status == "pending"
            and await may_decide(
                self.session, caller.organization_id, project_id, r.approval_request_id,
                caller.context.actor_id,
            )
        }  # fmt: skip
        items = [
            Rc4Approval(
                id=r.approval_request_id,
                version=r.source_version,
                subject=source(
                    "fpna",
                    r.source_type,
                    r.source_id,
                    project_id,
                    r.source_version,
                    r.reference or r.source_type,
                ),
                level=int(r.current_level or 1),
                status=r.status,
                assigned_to=None,
                allowed_actions=["approve", "return", "reject"]
                if r.status == "pending"
                and r.submitted_by != caller.context.actor_id
                and caller.can(need[r.source_type])
                and r.approval_request_id in deciders
                else [],
                due_at=r.due_at,
            )  # fmt: skip
            for r in page
        ]
        return Rc4ApprovalPage(
            items=items,
            next_cursor=encode_cursor(page[-1].created_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None,
        )

    async def rc4_list_audit(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        start: date,
        end: date,
        subject_id: uuid.UUID | None = None,
        actor_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4AuditPage:
        await self.project(caller, project_id)
        stmt = select(PlanningAudit).where(
            PlanningAudit.project_id == project_id,
            PlanningAudit.organization_id == caller.organization_id,
            PlanningAudit.source_type.like("fpna_%"),
            PlanningAudit.occurred_at >= datetime.combine(start, datetime.min.time(), UTC),
            PlanningAudit.occurred_at
            < datetime.combine(end + timedelta(days=1), datetime.min.time(), UTC),
        )
        if subject_id:
            stmt = stmt.where(PlanningAudit.source_id == subject_id)
        if actor_id:
            stmt = stmt.where(PlanningAudit.actor_id == actor_id)
        after = decode_cursor(cursor, 2)
        if after:
            stmt = stmt.where(
                tuple_(PlanningAudit.occurred_at, PlanningAudit.id)
                > (datetime.fromisoformat(after[0]), uuid.UUID(after[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(PlanningAudit.occurred_at, PlanningAudit.id).limit(limit + 1)
            )
        )
        page = rows[:limit]
        items = [
            Rc4Audit(
                id=r.id,
                actor_id=r.actor_id or caller.context.actor_id,
                at=r.occurred_at,
                action=r.action,
                source=source(
                    "fpna",
                    r.source_type.removeprefix("fpna_"),
                    r.source_id,
                    project_id,
                    r.source_version,
                    r.source_type,
                ),
                request_id=r.request_id or "-",
                reason=r.reason,
                changes=[
                    Rc4Change(field=c["field"], before=c["before"], after=c["after"])
                    for c in (r.detail or {}).get("changes", [])
                ],
            )  # fmt: skip
            for r in page
        ]
        return Rc4AuditPage(
            items=items,
            next_cursor=encode_cursor(page[-1].occurred_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None,
        )

    # --- exports ----------------------------------------------------------------------------------

    async def rc4_create_export(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: Rc4Export,
        idempotency_key: str,
        *,
        settings: Any = None,
    ) -> Stored:
        projects = await self.scope_projects(caller, project_id, body.scope)
        if not caller.can(EXPORT_GRANT[body.report]):
            raise ScopeDeniedError("That report needs its own view grant.")
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and (
            body.scope != "project" or body.report not in ("budget", "cash")
        ):
            raise ForbiddenError("That report covers more than your departments.")

        async def work() -> tuple[int, Rc4File]:
            rows = await self._export_rows(caller, projects, body)
            table = Table(
                f"{body.report} {body.start} to {body.end}",
                rows[0],
                rows[1:],
                [f"Scope: {body.scope}", f"Period: {body.start} to {body.end}"],
            )
            if body.format == "xlsx":
                raw, media, ext = to_xlsx(table), XLSX_TYPE, "xlsx"
            else:
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow([safe_text(str(h)) for h in table.headers])
                for r in table.rows:
                    w.writerow([safe_text(str(c)) if isinstance(c, str) else c for c in r])
                raw, media, ext = buf.getvalue().encode(), "text/csv", "csv"
            from app.core.config import get_settings

            storage = document_storage(settings or get_settings())
            key = new_key(caller.organization_id)
            await storage.put(key, raw)
            name = f"fpna-{body.report}-{body.start}.{ext}"
            doc = PlanningFile(
                organization_id=caller.organization_id,
                project_id=project_id,
                purpose="export",
                file_name=name,
                media_type=media,
                size_bytes=len(raw),
                sha256=calc.digest(raw.hex()[:64]),
                storage_key=key,
                scan_status="clean",
                uploaded_by=caller.context.actor_id,
            )
            self.session.add(doc)
            await self.session.flush()
            expires = now() + timedelta(hours=EXPORT_HOURS)
            self.session.add(
                FpnaExportFile(
                    organization_id=caller.organization_id,
                    project_id=project_id,
                    document_id=doc.id,
                    report=body.report,
                    expires_at=expires,
                    requested_by=caller.context.actor_id,
                    scope=body.scope,
                    format=body.format,
                    view_grant=EXPORT_GRANT[body.report],
                    departments=None if limit_to is None else sorted(str(d) for d in limit_to),
                    scope_recorded=True,
                )
            )
            self.audit(
                caller,
                project_id,
                "fpna_export",
                doc.id,
                1,
                "exported",
                None,
                [("report", None, body.report), ("rows", None, len(rows) - 1)],
            )
            return 201, Rc4File(document_id=doc.id, expires_at=expires, name=name)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.export", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _export_rows(
        self, caller: ModuleCaller, projects: list[uuid.UUID], body: Rc4Export
    ) -> list[list[Any]]:
        head: list[Any]
        out: list[list[Any]]
        limit_to = await self.dept_scope(caller, projects[0] if len(projects) == 1 else None)
        if body.report == "budget":
            head, out = (
                [
                    "project",
                    "month",
                    "department",
                    "baseline",
                    "revised",
                    "consumed",
                    "committed",
                    "available",
                ],
                [],
            )
            for pid in projects:
                for p, ln, m, u in await self.use_rows(
                    pid,
                    caller.organization_id,
                    await self._plans_for(caller, [pid], None, body.start, body.end),
                    None,
                    min(body.end, await self.today(caller.organization_id, pid)),
                ):
                    if limit_to is not None and ln.department_id not in limit_to:
                        continue
                    if body.start <= m <= body.end:
                        out.append(
                            [
                                str(pid),
                                calc.month_key(m),
                                str(ln.department_id),
                                calc.q(u.baseline),
                                calc.q(u.revised),
                                calc.q(u.consumed),
                                calc.q(u.open_commitments),
                                calc.q(u.available),
                            ]
                        )
        elif body.report == "cash":
            head = [
                "project",
                "direction",
                "stage",
                "module",
                "amount",
                "remaining",
                "due",
                "cleared",
            ]
            out = [
                [
                    str(c.project_id),
                    c.direction,
                    c.stage,
                    c.source.get("module", ""),
                    c.amount,
                    c.remaining,
                    str(c.due_on or ""),
                    str(c.cleared_on or ""),
                ]
                for c in (
                    await self.session.scalars(
                        select(FpnaCash).where(
                            FpnaCash.project_id.in_(projects),
                            FpnaCash.stage != "reversed",
                            FpnaCash.id.not_in(await self.internal_transfer_legs(projects)),
                            FpnaCash.source["module"].astext != "payroll",
                            *(
                                []
                                if limit_to is None
                                else [
                                    FpnaCash.dimensions["department_id"].astext.in_(
                                        [str(d) for d in limit_to]
                                    )
                                ]
                            ),
                        )
                    )
                )  # payroll is aggregate-only
            ]
        elif body.report == "audit":
            head = ["at", "action", "record", "version", "reason"]
            out = [
                [str(r.occurred_at), r.action, r.source_type, r.source_version, r.reason or ""]
                for r in await self.session.scalars(
                    select(PlanningAudit)
                    .where(
                        PlanningAudit.project_id.in_(projects),
                        PlanningAudit.source_type.like("fpna_%"),
                        PlanningAudit.occurred_at
                        >= datetime.combine(body.start, datetime.min.time(), UTC),
                        PlanningAudit.occurred_at
                        < datetime.combine(body.end + timedelta(days=1), datetime.min.time(), UTC),
                    )
                    .order_by(PlanningAudit.occurred_at)
                    .limit(5000)
                )
            ]
        elif body.report == "forecast":
            if body.forecast_id is None:
                raise UnprocessableError("Name the forecast to export.")
            fc = await self.session.scalar(
                select(FpnaForecast).where(
                    FpnaForecast.id == body.forecast_id, FpnaForecast.project_id.in_(projects)
                )
            )
            if fc is None:
                raise NotFoundError("Forecast not found.")
            head = [
                "start",
                "end",
                "opening",
                "collected",
                "other_in",
                "financing_in",
                "operating_out",
                "principal",
                "interest",
                "fees",
                "closing",
            ]
            out = [
                [
                    p["start"],
                    p["end"],
                    p["opening"] or "",
                    p["collected"],
                    p["other_in"],
                    p["financing_in"],
                    p["operating_out"],
                    p["principal"],
                    p["interest"],
                    p["fees"],
                    p["closing"] or "",
                ]
                for p in fc.periods
            ]
        elif body.report == "reconciliation":
            head = ["month", "kind", "expected", "observed", "variance"]
            out = []
            for m in [
                x
                for x in (
                    calc.add_months(date(body.start.year, body.start.month, 1), i)
                    for i in range(60)
                )
                if x <= body.end
            ]:
                for k in ("bank", "budget"):
                    c = await self.month_check(caller, projects[0], k, m, None)
                    out.append(
                        [c.month, c.kind, c.expected or "", c.observed or "", c.variance or ""]
                    )
        elif body.report == "loan":
            head = ["project", "reference", "sanctioned", "status"]
            out = [
                [str(r.project_id), r.reference, r.sanctioned, r.status]
                for r in await self.session.execute(
                    text(
                        "SELECT project_id, reference, sanctioned, status FROM fpna_facilities WHERE project_id = ANY(:p)"
                    ),
                    {"p": projects},
                )
            ]
        else:
            head = ["project", "month", "bookings", "billed", "collected"]
            out = []
            for r in (
                await self.rc4_list_revenue(
                    caller, projects[0], start=body.start, end=body.end, scope=body.scope, limit=100
                )
            ).items:
                out.append([str(r.project_id), r.month, r.bookings, r.billed, r.collected])
        return [head, *out]


from app.modules.fpna.models import FpnaCash  # noqa: E402

# --- what an approval does to a closure -----------------------------------------------------------


async def _apply_close(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    c = await session.get(FpnaClosure, binding.source_id, with_for_update=True)
    if c is None or c.version != binding.source_version:
        return
    svc = MiscMixin(session)
    before = c.status
    if outcome == "approved":
        from app.modules.auth.dependencies import ModuleCaller as MC

        caller = MC(context=auth, account_id=auth.actor_id, permissions=frozenset(), client=client)
        checks, blockers = await svc.evaluate_close(
            caller, c.project_id, c.month
        )  # against live records, at the moment of closing
        if blockers:
            raise InvalidTransitionError("The month cannot be closed: " + " ".join(blockers))
        snap = FpnaSnapshot(
            organization_id=c.organization_id,
            project_id=c.project_id,
            closure_id=c.id,
            month=c.month,
            payload={
                "checks": [x.model_dump(mode="json") for x in checks],
                "closed_at": now().isoformat(),
                "version": c.version,
            },
        )
        session.add(snap)
        await session.flush()
        c.snapshot_id, c.checks, c.blockers, c.status = (
            snap.id,
            [x.model_dump(mode="json") for x in checks],
            [],
            "closed",
        )
        lock = await session.scalar(
            select(FpnaPeriodLock).where(
                FpnaPeriodLock.project_id == c.project_id, FpnaPeriodLock.month == c.month
            )
        )
        if lock is None:
            session.add(
                FpnaPeriodLock(
                    organization_id=c.organization_id,
                    project_id=c.project_id,
                    month=c.month,
                    closure_id=c.id,
                    locked=True,
                )
            )
        else:
            lock.locked, lock.closure_id = True, c.id
    else:
        c.status = outcome
    c.version += 1
    await session.flush()
    svc.write_audit(
        auth,
        client,
        c.project_id,
        CLOSURE,
        c.id,
        c.version,
        outcome,
        comment,
        [("status", before, c.status)],
    )
    await close_action(
        session,
        organization_id=c.organization_id,
        project_id=c.project_id,
        kind="fpna_closure_review",
        source_id=c.id,
        actor_id=auth.actor_id,
    )


async def _apply_reopen(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    c = await session.get(FpnaClosure, binding.source_id, with_for_update=True)
    if c is None or c.version != binding.source_version:
        return
    svc = MiscMixin(session)
    before = c.status
    c.reopen_pending = False
    if outcome == "approved":  # the old snapshot stays; the period is open to corrections again
        c.status = "draft"
        lock = await session.scalar(
            select(FpnaPeriodLock).where(
                FpnaPeriodLock.project_id == c.project_id, FpnaPeriodLock.month == c.month
            )
        )
        if lock is not None:
            lock.locked = False
    c.version += 1
    await session.flush()
    svc.write_audit(
        auth,
        client,
        c.project_id,
        CLOSURE,
        c.id,
        c.version,
        f"reopen_{outcome}",
        comment,
        [("status", before, c.status), ("later_periods", None, "flagged for review")],
    )


register(CLOSURE, _apply_close)
register(REOPEN, _apply_reopen)
_ = (Check := Rc4Check, PolicyMissingError, SettingsDep)
