"""Movements of budget authority (S07-S09): carry, spread, transfer, reserve, defer, lapse, supplement.

A movement is signed legs on plan lines and months. It is previewed, saved against the preview's
digest, approved through the workflow and applied once, inside the approval's own transaction, after
every balance is checked again under row locks. A leg that no longer fits rolls the whole movement back.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from app.core.errors import ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.fpna import authority as ledger
from app.modules.fpna import budget_policy as bp
from app.modules.fpna import calc, carry
from app.modules.fpna import policy as pol
from app.modules.fpna.base import Stored, register
from app.modules.fpna.contract import (
    Rc4Decision,
    Rc4Leg,
    Rc4Move,
    Rc4MoveCreate,
    Rc4MoveInput,
    Rc4MovePage,
    Rc4MovePreview,
)
from app.modules.fpna.errors import DuplicateSourceError, OverAllocatedError, PolicyMissingError
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaAdjustmentLeg,
    FpnaInsight,
    FpnaPlan,
    FpnaPlanLine,
)
from app.modules.fpna.svc_budget import BudgetMixin
from app.modules.planhub.actions import close_action
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.choices import SubjectType

SOURCE = "fpna_adjustment"


class MoveMixin(BudgetMixin):
    async def guard_leg_departments(
        self, caller: ModuleCaller, project_id: uuid.UUID, legs: list[Rc4Leg]
    ) -> None:
        """A movement may only touch lines of the departments the caller manages."""
        allowed = await self.dept_scope(caller, project_id)
        if allowed is None or not legs:
            return
        found = await self.session.execute(
            select(FpnaPlanLine.plan_id, FpnaPlanLine.key, FpnaPlanLine.department_id).where(
                FpnaPlanLine.plan_id.in_({x.plan_id for x in legs})
            )
        )
        dept = {(r.plan_id, r.key): r.department_id for r in found}
        if any(dept.get((x.plan_id, x.line_key)) not in allowed for x in legs):
            raise ForbiddenError("That budget line is for a department you do not manage.")

    def _legs_sum(self, legs: list[Rc4Leg]) -> Decimal:
        return sum((calc.dec(x.delta) for x in legs), Decimal(0))

    async def _check_move(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        data: Rc4MoveInput,
        *,
        at_approval: bool = False,
        adjustment_id: uuid.UUID | None = None,
        lock: bool = False,
    ) -> tuple[list[Any], dict[uuid.UUID, FpnaPlan]]:
        """Every rule of a movement against the live records. Returns the affected rows (before)."""
        legs = data.legs
        if not legs:
            raise UnprocessableError("A movement needs at least one leg.")
        total, reserve, authority = (
            self._legs_sum(legs),
            calc.dec(data.reserve_delta),
            calc.dec(data.authority_delta),
        )
        if total + reserve != authority:
            raise OverAllocatedError(
                "The legs and the reserve must balance with the change in authority."
            )
        if data.kind in ("transfer", "carry_next", "spread", "defer") and (
            total != 0 or reserve != 0 or authority != 0
        ):
            raise OverAllocatedError("This kind of movement must net to zero.")
        if data.kind == "reserve" and (reserve == 0 or authority != 0):
            raise PolicyMissingError(
                "A reserve movement changes the reserve and not the annual authority."
            )
        if data.kind == "lapse" and (authority >= 0 or reserve != 0):
            raise PolicyMissingError("A lapse reduces the annual authority.")
        if data.kind == "supplement" and (
            authority <= 0 or reserve != 0 or any(calc.dec(x.delta) <= 0 for x in legs)
        ):
            raise PolicyMissingError(
                "A supplement adds authority and needs its own finance approval."
            )
        if data.kind != "supplement" and data.kind != "lapse" and authority != 0:
            raise OverAllocatedError("Only a supplement or a lapse changes the annual authority.")
        ids = sorted({x.plan_id for x in legs}, key=str)
        plans: dict[uuid.UUID, FpnaPlan] = {}
        for pid in ids:  # a fixed order, so two movements never wait on each other
            stmt = select(FpnaPlan).where(
                FpnaPlan.id == pid,
                FpnaPlan.project_id == project_id,
                FpnaPlan.organization_id == caller.organization_id,
            )
            plan = await self.session.scalar(
                stmt.with_for_update() if (at_approval or lock) else stmt
            )
            if plan is None:
                raise NotFoundError("Budget not found.")
            if plan.status != "active":
                raise PolicyMissingError("Authority can be moved only on an active budget.")
            plans[pid] = plan
        today = await self.today(caller.organization_id, project_id)
        await bp.check(self.session, caller.organization_id, project_id, data, plans, today)
        seen: set[tuple[uuid.UUID, uuid.UUID, date]] = set()
        months: list[date] = []
        rows_before: dict[tuple[uuid.UUID, uuid.UUID, date], Any] = {}
        for leg in legs:
            plan = plans[leg.plan_id]
            if not at_approval and plan.version != leg.expected_version:
                raise StaleVersionError("The budget changed since the preview.")
            month = calc.first_of(leg.month)
            if month not in calc.fiscal_months(plan.fiscal_start):
                raise UnprocessableError(
                    "A leg must name a month of that budget's fiscal year. Nothing moves silently into another year."
                )
            if calc.dec(leg.delta) == 0:
                raise UnprocessableError("A leg cannot be zero.")
            ident = (leg.plan_id, leg.line_key, month)
            if ident in seen:
                raise DuplicateSourceError("A line and month appear twice in one movement.")
            seen.add(ident)
            months.append(month)
        years = {plans[x.plan_id].fiscal_start for x in legs}
        if (
            len(years) > 1
            and data.kind == "carry_next"
            and any(plans[x.plan_id].policy != "carry_next" for x in legs if calc.dec(x.delta) < 0)
        ):
            raise PolicyMissingError(
                "The budget's policy does not allow carrying authority into next year."
            )
        if len(years) > 1 and data.kind != "carry_next":
            raise PolicyMissingError("Only an approved carry may cross into another fiscal year.")
        await self.assert_open(project_id, months)
        by_plan: dict[uuid.UUID, list[date]] = {}
        for pid, _k, m in seen:
            by_plan.setdefault(pid, []).append(m)
        for pid, plan in plans.items():
            for p, ln, m, use in await self.use_rows(
                project_id,
                caller.organization_id,
                [plan],
                set(by_plan[pid]),
                today,
                adjustment_id,
            ):
                if (p.id, ln.key, m) in seen:
                    rows_before[(p.id, ln.key, m)] = (p, ln, m, use)
        if authority > 0:  # a pool release cannot ask for more than the pool holds
            await ledger.check_pool_release(
                self.session, project_id, data.kind, data.reason, authority, adjustment_id
            )
        if data.kind == "reserve":
            await self._check_reserve_direction(data, plans, reserve, adjustment_id)
        frozen_now = await carry.frozen_by_key(self.session, project_id)
        for leg in legs:
            ident = (leg.plan_id, leg.line_key, calc.first_of(leg.month))
            if ident not in rows_before:
                raise NotFoundError("A leg names a line or month that the budget does not have.")
            use = rows_before[ident][3]
            delta = calc.dec(leg.delta)
            frozen = frozen_now.get(
                (rows_before[ident][0].root_id, leg.line_key, ident[2]), Decimal(0)
            )
            ceiling = max(Decimal(0), use.available) if at_approval else use.transferable
            if at_approval and data.kind != "lapse":
                ceiling = max(Decimal(0), ceiling - frozen)  # expired authority is frozen
            if not at_approval and data.kind == "lapse":
                ceiling += frozen  # ... except to surrender or lapse it
            if delta < 0 and -delta > ceiling:
                raise OverAllocatedError(
                    f"{calc.month_key(ident[2])} has only {calc.text(ceiling)} that can move."
                )
        return list(rows_before.values()), plans

    async def _check_reserve_direction(
        self,
        data: Rc4MoveInput,
        plans: dict[uuid.UUID, FpnaPlan],
        reserve: Decimal,
        adjustment_id: uuid.UUID | None,
    ) -> None:
        """A retain only takes authority out of months, and a release only puts back what is held.

        Without this a "release" of reserve nobody ever held would create authority from nothing."""
        deltas = [calc.dec(x.delta) for x in data.legs]
        if reserve > 0:
            if any(d > 0 for d in deltas):
                raise PolicyMissingError(
                    "Holding authority in reserve takes it out of months only."
                )
            return
        if any(d < 0 for d in deltas):
            raise PolicyMissingError("Releasing a reserve puts authority back into months only.")
        roots = {p.root_id for p in plans.values()}
        in_roots = select(FpnaAdjustmentLeg.adjustment_id).where(
            FpnaAdjustmentLeg.plan_id.in_(select(FpnaPlan.id).where(FpnaPlan.root_id.in_(roots)))
        )
        base = select(func.coalesce(func.sum(FpnaAdjustment.reserve_delta), 0)).where(
            FpnaAdjustment.kind == "reserve",
            FpnaAdjustment.id.in_(in_roots),
            FpnaAdjustment.id != (adjustment_id or uuid.UUID(int=0)),
        )
        approved = Decimal(
            await self.session.scalar(base.where(FpnaAdjustment.status == "approved")) or 0
        )
        waiting = Decimal(
            await self.session.scalar(
                base.where(
                    FpnaAdjustment.status.in_(("draft", "submitted")),
                    FpnaAdjustment.reserve_delta < 0,
                )
            )
            or 0
        )  # releases already asked for
        free = approved + waiting
        if -reserve > free:
            raise OverAllocatedError(
                f"Only {calc.text(max(Decimal(0), free))} is held in reserve for this budget; "
                f"{calc.text(-reserve)} cannot be released."
            )

    async def _with_legs(self, rows: list[Any], legs: list[Rc4Leg]) -> list[Any]:
        by = {(x.plan_id, x.line_key, calc.first_of(x.month)): calc.dec(x.delta) for x in legs}
        out = []
        for p, ln, m, use in rows:
            after = calc.Use(
                **{**use.__dict__, "adjustment": use.adjustment + by[(p.id, ln.key, m)]}
            )
            out.append((p, ln, m, after))
        return out

    async def rc4_preview_adjustment(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4MoveInput, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4MovePreview]:
            await self.guard_leg_departments(caller, project_id, body.legs)
            await self._check_insight(caller, project_id, body)
            rows, plans = await self._check_move(caller, project_id, body)
            before = [self.use_dto(*r) for r in rows]
            after = [self.use_dto(*r) for r in await self._with_legs(rows, body.legs)]
            versions = {str(k): v.version for k, v in plans.items()}
            payload = body.model_dump(mode="json")
            digest, expires = await self.new_preview(caller, project_id, "move", payload, versions)
            warnings = [
                f"{calc.month_key(r[2])} is left with {calc.text(r[3].available)} available."
                for r in await self._with_legs(rows, body.legs)
                if r[3].available < 0
            ]
            return 200, Rc4MovePreview(
                data=body,
                before=before,
                after=after,
                warnings=warnings,
                digest=digest,
                expires_at=expires,
            )

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.move.preview", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _check_insight(
        self, caller: ModuleCaller, project_id: uuid.UUID, data: Rc4MoveInput
    ) -> FpnaInsight | None:
        if data.insight_id is None:
            return None
        ins = await self.session.scalar(
            select(FpnaInsight).where(
                FpnaInsight.id == data.insight_id, FpnaInsight.project_id == project_id
            )
        )
        if ins is None:
            raise NotFoundError("Insight not found.")
        from app.modules.fpna.base import now
        from app.modules.fpna.errors import StalePreviewError

        if ins.expires_at < now():
            raise StalePreviewError("That suggestion has expired. Run the analysis again.")
        if ins.suggested is None:
            raise UnprocessableError("That insight offers no adjustment to convert.")
        if ins.status == "dismissed":
            raise PolicyMissingError("A dismissed insight cannot be converted.")
        return ins

    async def rc4_create_adjustment(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4MoveCreate, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Move]:
            await self.guard_leg_departments(caller, project_id, body.data.legs)
            # The plans are locked while the movement is checked and saved, so two movements created at
            # the same instant cannot both reserve the same free authority.
            rows, plans = await self._check_move(caller, project_id, body.data, lock=True)
            versions = {str(k): v.version for k, v in plans.items()}
            await self.use_preview(
                caller, project_id, "move", body.data.model_dump(mode="json"), body.digest, versions
            )
            ins = await self._check_insight(caller, project_id, body.data)
            if ins is not None:
                taken = await self.session.scalar(
                    select(FpnaAdjustment.id)
                    .where(
                        FpnaAdjustment.insight_id == ins.id,
                        FpnaAdjustment.status.notin_(("cancelled", "rejected")),
                    )
                    .limit(1)
                )
                if taken is not None:
                    raise DuplicateSourceError("That insight already has a request.")
            adj = FpnaAdjustment(
                organization_id=caller.organization_id, project_id=project_id, kind=body.data.kind, reason=body.data.reason,
                reserve_delta=calc.dec(body.data.reserve_delta), authority_delta=calc.dec(body.data.authority_delta),
                insight_id=body.data.insight_id, digest=body.digest, created_by=caller.context.actor_id,
                action_label=ledger.label_of(body.data.kind, body.data.reason),
            )  # fmt: skip
            self.session.add(adj)
            await self.session.flush()
            for i, leg in enumerate(body.data.legs):
                self.session.add(
                    FpnaAdjustmentLeg(
                        organization_id=caller.organization_id,
                        project_id=project_id,
                        adjustment_id=adj.id,
                        position=i,
                        plan_id=leg.plan_id,
                        line_key=leg.line_key,
                        month=calc.first_of(leg.month),
                        delta=calc.dec(leg.delta),
                        expected_version=leg.expected_version,
                    )  # fmt: skip
                )
            if ins is not None:  # the insight and its request are linked in the same transaction
                ins.status, ins.linked_request_id, ins.version = (
                    "converted",
                    adj.id,
                    ins.version + 1,
                )
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                SOURCE,
                adj.id,
                adj.version,
                "created",
                body.data.reason,
                [("kind", None, adj.kind), ("insight_id", None, adj.insight_id)],
            )
            return 201, await self.move_dto(caller, adj)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.move.create", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _adj(
        self, caller: ModuleCaller, project_id: uuid.UUID, adj_id: uuid.UUID, *, lock: bool = False
    ) -> FpnaAdjustment:
        stmt = select(FpnaAdjustment).where(
            FpnaAdjustment.id == adj_id,
            FpnaAdjustment.project_id == project_id,
            FpnaAdjustment.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Adjustment not found.")
        allowed = await self.dept_scope(caller, project_id)
        if allowed is not None and await self.session.scalar(
            select(func.count())
            .select_from(FpnaAdjustmentLeg)
            .join(
                FpnaPlanLine,
                (FpnaPlanLine.plan_id == FpnaAdjustmentLeg.plan_id)
                & (FpnaPlanLine.key == FpnaAdjustmentLeg.line_key),
            )
            .where(
                FpnaAdjustmentLeg.adjustment_id == row.id,
                FpnaPlanLine.department_id.notin_(allowed),
            )
        ):
            raise NotFoundError("Adjustment not found.")
        return row

    async def move_dto(self, caller: ModuleCaller, adj: FpnaAdjustment) -> Rc4Move:
        legs = list(
            await self.session.scalars(
                select(FpnaAdjustmentLeg)
                .where(FpnaAdjustmentLeg.adjustment_id == adj.id)
                .order_by(FpnaAdjustmentLeg.position)
            )
        )
        from app.modules.fpna.svc_budget import allowed_actions

        return Rc4Move(
            id=adj.id, project_id=adj.project_id, version=adj.version, status=adj.status,
            approval_id=adj.approval_id,
            data=Rc4MoveInput(
                kind=adj.kind, reason=adj.reason,
                legs=[Rc4Leg(plan_id=x.plan_id, line_key=x.line_key, month=calc.month_key(x.month), delta=calc.text(x.delta), expected_version=x.expected_version) for x in legs],
                reserve_delta=calc.text(adj.reserve_delta), authority_delta=calc.text(adj.authority_delta), insight_id=adj.insight_id,
            ),
            actions=[a for a in allowed_actions(adj.status, caller.can("fpna_transfer:act"), can_submit=caller.can("fpna_transfer:submit"), submitted_by=adj.submitted_by, actor=caller.context.actor_id) if a != "activate"],
            effective_at=adj.effective_at,
        )  # fmt: skip

    async def rc4_get_adjustment(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Move:
        await self.project(caller, project_id)
        return await self.move_dto(caller, await self._adj(caller, project_id, id))

    async def rc4_list_adjustments(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        plan_id: uuid.UUID | None = None,
        month: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4MovePage:
        await self.project(caller, project_id)
        stmt = select(FpnaAdjustment).where(
            FpnaAdjustment.project_id == project_id,
            FpnaAdjustment.organization_id == caller.organization_id,
        )
        if status:
            stmt = stmt.where(FpnaAdjustment.status == status)
        allowed = await self.dept_scope(caller, project_id)
        if allowed is not None:
            stmt = stmt.where(
                ~select(FpnaAdjustmentLeg.id)
                .join(
                    FpnaPlanLine,
                    (FpnaPlanLine.plan_id == FpnaAdjustmentLeg.plan_id)
                    & (FpnaPlanLine.key == FpnaAdjustmentLeg.line_key),
                )
                .where(
                    FpnaAdjustmentLeg.adjustment_id == FpnaAdjustment.id,
                    FpnaPlanLine.department_id.notin_(allowed),
                )
                .exists()
            )
        if plan_id or month:
            sub = select(FpnaAdjustmentLeg.adjustment_id)
            if plan_id:
                sub = sub.where(FpnaAdjustmentLeg.plan_id == plan_id)
            if month:
                sub = sub.where(FpnaAdjustmentLeg.month == calc.first_of(month))
            stmt = stmt.where(FpnaAdjustment.id.in_(sub))
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaAdjustment.created_at, FpnaAdjustment.id, cursor, limit)
            )
        )
        return Rc4MovePage(
            items=[await self.move_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def _move_data(self, adj: FpnaAdjustment) -> Rc4MoveInput:
        legs = list(
            await self.session.scalars(
                select(FpnaAdjustmentLeg)
                .where(FpnaAdjustmentLeg.adjustment_id == adj.id)
                .order_by(FpnaAdjustmentLeg.position)
            )
        )
        return Rc4MoveInput(
            kind=adj.kind, reason=adj.reason,
            legs=[Rc4Leg(plan_id=x.plan_id, line_key=x.line_key, month=calc.month_key(x.month), delta=calc.text(x.delta), expected_version=x.expected_version) for x in legs],
            reserve_delta=calc.text(adj.reserve_delta), authority_delta=calc.text(adj.authority_delta), insight_id=adj.insight_id,
        )  # fmt: skip

    async def rc4_act_adjustment(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Move]:
            row = await self._adj(caller, project_id, id, lock=True)

            async def months(r: FpnaAdjustment) -> list[date]:
                return [
                    x.month
                    for x in await self.session.scalars(
                        select(FpnaAdjustmentLeg).where(FpnaAdjustmentLeg.adjustment_id == r.id)
                    )
                ]

            if body.action == "submit":
                await self._check_move(
                    caller, project_id, await self._move_data(row), adjustment_id=row.id
                )  # still valid when sent
            await self.act(
                caller, project_id, row, body, source_type=SOURCE, subject=SubjectType.FPNA_ADJUSTMENT,
                action_kind="fpna_adjustment_review", reference=f"Budget movement: {row.kind}"[:160],
                needs_activation=False, locked_months=months,
                submit_keys=("fpna_transfer:submit", "fpna_transfer:act"), decide_key="fpna_transfer:act",
                policy=await pol.for_move(self.session, row) if body.action == "submit" else None,
            )  # fmt: skip
            return 200, await self.move_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.move.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip


async def _apply(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    adj = await session.get(FpnaAdjustment, binding.source_id, with_for_update=True)
    if adj is None or adj.version != binding.source_version:
        return
    svc = MoveMixin(session)
    before = adj.status
    if outcome == "approved":
        # Everything is checked again, under locks, at the moment the authority would change. A failure
        # raises: the approval, the legs and the status roll back together.
        caller = ModuleCaller_for(auth, client)
        await svc._check_move(
            caller,
            adj.project_id,
            await svc._move_data(adj),
            at_approval=True,
            adjustment_id=adj.id,
        )
        adj.status, adj.effective_at = (
            "approved",
            __import__("datetime").datetime.now(__import__("datetime").UTC),
        )
        ins = (
            await session.scalar(select(FpnaInsight).where(FpnaInsight.id == adj.insight_id))
            if adj.insight_id
            else None
        )
        if ins is not None:
            ins.status = "converted"
        today = await svc.today(adj.organization_id, adj.project_id)
        await carry.track_approved_carry(session, svc, adj, today)  # validity of carried authority
        await carry.release_on_lapse(session, adj, today)  # a surrender frees what had expired
        await ledger.record_approved(session, adj, today)  # the ledger and the central pool
    else:
        adj.status = outcome
        if adj.insight_id:  # a returned or rejected request frees the insight for a new one
            ins = await session.scalar(select(FpnaInsight).where(FpnaInsight.id == adj.insight_id))
            if ins is not None and outcome == "rejected":
                ins.status, ins.linked_request_id = "reviewed", None
    adj.version += 1
    await session.flush()
    svc.write_audit(
        auth,
        client,
        adj.project_id,
        SOURCE,
        adj.id,
        adj.version,
        outcome,
        comment,
        [("status", before, adj.status)],
    )
    await close_action(
        session,
        organization_id=adj.organization_id,
        project_id=adj.project_id,
        kind="fpna_adjustment_review",
        source_id=adj.id,
        actor_id=auth.actor_id,
    )


def ModuleCaller_for(auth: AuthContext, client: ClientInfo) -> ModuleCaller:
    return ModuleCaller(
        context=auth,
        account_id=auth.account.id if auth.account else auth.actor_id,
        permissions=frozenset(),
        client=client,
    )


register(SOURCE, _apply)
