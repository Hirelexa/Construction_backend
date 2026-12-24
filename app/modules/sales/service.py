"""Opportunities, site visits and cost sheets. Commits happen here, once per use case.

- Converting a lead creates the opportunity, sets the lead to ``Converted to Opportunity`` through
  the leads module's interface and writes the lead's activity, all in one transaction. A second
  conversion is a 409 (a unique index), not a check-then-insert. A lead whose site visit already
  started an opportunity converts that one instead of creating another.
- ``outcome`` always equals the stage's kind (a composite foreign key), so a won opportunity cannot
  sit in an open stage. ``won`` is set only by a booking.
- Every opportunity change goes through ``act``, one function for one or many ids.
- A cost sheet is a record of what was quoted and is never edited. The client sends the unit, the
  discount and the lines, never a total.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.inventory.booking import parking_quote, unit_price
from app.modules.leads.interface import convert_lead, get_lead, log_activity
from app.modules.sales.base import SalesBase
from app.modules.sales.models import CostSheet, Opportunity, SiteVisit
from app.modules.sales.pricing import build_price
from app.modules.sales.repository import (
    OpportunityFilters,
    Viewer,
    decode_cursor,
    number,
)
from app.modules.sales.schemas import (
    ActionResult,
    BoardColumn,
    BoardOut,
    BookingRow,
    ChargeLineOut,
    ConvertRequest,
    CostSheetCreate,
    CostSheetDetail,
    CostSheetPage,
    CostSheetRow,
    OpportunityActionRequest,
    OpportunityDetail,
    OpportunityPage,
    OpportunityRow,
    OpportunityUpdate,
    SiteVisitCreate,
    SiteVisitOut,
    SiteVisitPage,
    SiteVisitUpdate,
    Skipped,
    StageHistoryOut,
    StageOut,
    StatRow,
    StatsOut,
)

BOARD_CARDS = 20
HISTORY_LIMIT = 50
_ACTION_PERMISSION = {
    "move_stage": "sales:edit",
    "assign": "sales:assign",
    "close_lost": "sales:edit",
    "reopen": "sales:manage_bookings",
}
_ACTION_AUDIT = {
    "move_stage": "Moved opportunity stage",
    "assign": "Assigned opportunities",
    "close_lost": "Closed opportunities as lost",
    "reopen": "Reopened opportunities",
}


def opportunity_row(row: Any) -> OpportunityRow:
    """The one mapper for an opportunity row."""
    return OpportunityRow(
        id=row.id,
        opportunity_number=number("OP", row.opportunity_number),
        lead_id=row.lead_id,
        lead_number=number("LD", row.lead_number),
        lead_name=(row.lead_name or "").strip(),
        stage_id=row.stage_id,
        stage_name=row.stage_name,
        outcome=row.outcome,
        owner_id=row.owner_id,
        owner_name=row.owner_name,
        unit_type_id=row.unit_type_id,
        unit_id=row.unit_id,
        unit_number=row.unit_number,
        expected_value=row.expected_value,
        expected_close_date=row.expected_close_date,
        created_at=row.created_at,
    )


def booking_row(row: Any) -> BookingRow:
    """The one mapper for a booking row."""
    return BookingRow(
        id=row.id,
        booking_number=number("BK", row.booking_number),
        status=row.status,
        booked_on=row.booked_on,
        unit_id=row.unit_id,
        unit_number=row.unit_number,
        tower_name=row.tower_name,
        lead_id=row.lead_id,
        buyer_name=row.buyer_name,
        sales_executive_id=row.sales_executive_id,
        sales_executive_name=row.sales_executive_name,
        agreement_value=row.agreement_value,
        token_amount=row.token_amount,
        amount_paid=row.amount_paid,
        registered_on=row.registered_on,
        booking_approval_status=row.booking_approval_status,
    )


def visit_out(row: Any) -> SiteVisitOut:
    return SiteVisitOut(
        id=row.id,
        lead_id=row.lead_id,
        lead_name=(row.lead_name or "").strip(),
        unit_id=row.unit_id,
        unit_number=row.unit_number,
        host_id=row.host_id,
        host_name=row.host_name,
        scheduled_at=row.scheduled_at,
        status=row.status,
        completed_at=row.completed_at,
        outcome_note=row.outcome_note,
        version=row.version,
    )


class SalesService(SalesBase):
    # --- opportunities: reads ------------------------------------------------------------------

    async def list_opportunities(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        filters: OpportunityFilters,
        *,
        limit: int,
        cursor: str | None,
    ) -> OpportunityPage:
        org = await self._project(ctx, project_id)
        rows, next_cursor = await self.repo.list_opportunities(
            org, project_id, filters, self.viewer(ctx), limit=limit, cursor=cursor
        )
        return OpportunityPage(items=[opportunity_row(r) for r in rows], next_cursor=next_cursor)

    async def board(
        self, ctx: AuthContext, project_id: uuid.UUID, filters: OpportunityFilters
    ) -> BoardOut:
        """The stages with a count each and the first 20 cards of each: two queries in all."""
        org = await self._project(ctx, project_id)
        stages = await self.repo.ensure_stages(org, project_id)
        counts, cards = await self.repo.board(
            org, project_id, filters, self.viewer(ctx), BOARD_CARDS
        )
        by_stage: dict[uuid.UUID, list[OpportunityRow]] = {s.id: [] for s in stages}
        for card in cards:
            by_stage.setdefault(card.stage_id, []).append(opportunity_row(card))
        return BoardOut(
            columns=[
                BoardColumn(
                    stage=StageOut(id=s.id, name=s.name, kind=s.kind, sort_order=s.sort_order),
                    count=counts.get(s.id, 0),
                    cards=by_stage[s.id],
                )
                for s in stages
            ]
        )

    async def opportunity_stats(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        filters: OpportunityFilters,
        group_by: str,
    ) -> StatsOut:
        org = await self._project(ctx, project_id)
        rows = await self.repo.opportunity_stats(
            org, project_id, filters, self.viewer(ctx), group_by
        )
        return StatsOut(
            group_by=group_by,
            total=sum(r[2] for r in rows),
            total_value=sum((r[3] for r in rows), Decimal(0)),
            rows=[StatRow(key=k, label=lab, count=c, total_value=v) for k, lab, c, v in rows],
        )

    async def opportunity_detail(
        self, ctx: AuthContext, project_id: uuid.UUID, opportunity_id: uuid.UUID
    ) -> OpportunityDetail:
        org = await self._project(ctx, project_id)
        row = await self.repo.opportunity_row(org, project_id, opportunity_id, self.viewer(ctx))
        if row is None:
            raise NotFoundError("Opportunity not found.")
        entity = (
            await self.repo.lock_opportunities(org, project_id, [opportunity_id], self.viewer(ctx))
        )[0]
        lead = await get_lead(
            self.session, org, project_id, row.lead_id, viewer_id=ctx.user.id, see_all=True
        )
        history = await self.repo.stage_history(org, opportunity_id, HISTORY_LIMIT)
        sheets = await self.repo.sheets_of_lead(org, project_id, row.lead_id)
        booking = await self.repo.booking_of_opportunity(org, opportunity_id)
        return OpportunityDetail(
            **opportunity_row(row).model_dump(),
            version=entity.version,
            lost_reason=entity.lost_reason,
            closed_at=entity.closed_at,
            lead_status=lead.status if lead else "",
            lead_rating=lead.rating if lead else None,
            stage_history=[
                StageHistoryOut(
                    from_stage=h.from_stage,
                    to_stage=h.to_stage,
                    changed_by=h.changed_by_label,
                    reason=h.reason,
                    created_at=h.created_at,
                )
                for h in history
            ],
            cost_sheets=[
                CostSheetRow(
                    id=s.id,
                    sheet_number=number("CS", s.sheet_number),
                    lead_id=s.lead_id,
                    lead_name=(row.lead_name or "").strip(),
                    unit_id=s.unit_id,
                    unit_number=s.unit_number,
                    total_amount=s.total_amount,
                    valid_until=s.valid_until,
                    created_at=s.created_at,
                )
                for s in sheets
            ],
            booking=booking_row(booking) if booking else None,
        )

    @classmethod
    def negotiation_viewer(cls, ctx: AuthContext) -> Viewer:
        """Who may read which negotiation: those on the opportunities they may see, and all of them
        for someone who approves or rejects them."""
        if "sales:manage_bookings" in ctx.permissions:
            return cls.viewer_all(ctx)
        return cls.viewer(ctx)

    async def check_opportunity(
        self, ctx: AuthContext, project_id: uuid.UUID, opportunity_id: uuid.UUID, viewer: Viewer
    ) -> None:
        """404 unless ``viewer`` may see the opportunity."""
        org = ctx.organization.id
        if await self.repo.opportunity_row(org, project_id, opportunity_id, viewer) is None:
            raise NotFoundError("Opportunity not found.")

    # --- opportunities: convert, edit, actions -------------------------------------------------

    async def convert(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        data: ConvertRequest,
    ) -> OpportunityDetail:
        org = await self._project(ctx, project_id)
        lead = await self._lead(ctx, project_id, lead_id)
        owner_id = data.owner_id or lead.owner_id or ctx.user.id
        if data.owner_id is not None and data.owner_id != ctx.user.id:
            if "sales:assign" not in ctx.permissions:
                raise ForbiddenError("Choosing an owner needs permission to assign.")
            if data.owner_id not in await self.repo.active_user_ids(org, [data.owner_id]):
                raise UnprocessableError("The owner is not an active user.")
        await self._check_refs(org, project_id, data.unit_type_id, data.unit_id)

        stages = await self.repo.ensure_stages(org, project_id)
        first = next(s for s in stages if s.kind == "open")
        started = await self.repo.open_opportunity_for_lead(org, project_id, lead_id)
        if started is not None:
            # A site visit already started this lead's opportunity: converting adopts it.
            started.owner_id = owner_id
            for field in ("unit_type_id", "unit_id", "expected_value", "expected_close_date"):
                if (value := getattr(data, field)) is not None:
                    setattr(started, field, value)
            started.version += 1
            if not await convert_lead(
                self.session,
                org=org,
                project=project_id,
                lead_id=lead_id,
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
            ):
                raise ConflictError("This lead was already converted to an opportunity.")
            await self._audit(
                ctx,
                client,
                "Converted lead to opportunity",
                f"{lead.lead_number} as {number('OP', started.opportunity_number)}",
                started.id,
                "opportunity",
            )
            await self.session.commit()
            return await self.opportunity_detail(ctx, project_id, started.id)
        opportunity = Opportunity(
            organization_id=org,
            project_id=project_id,
            opportunity_number=await self.repo.next_number(org, project_id, "opportunity"),
            lead_id=lead_id,
            stage_id=first.id,
            owner_id=owner_id,
            unit_type_id=data.unit_type_id,
            unit_id=data.unit_id,
            expected_value=data.expected_value,
            expected_close_date=data.expected_close_date,
            created_by=ctx.user.id,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(opportunity)
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_opportunities_lead_id" in str(exc.orig):
                raise ConflictError("This lead was already converted to an opportunity.") from exc
            raise
        if not await convert_lead(
            self.session,
            org=org,
            project=project_id,
            lead_id=lead_id,
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
        ):
            raise ConflictError("This lead was already converted to an opportunity.")
        await self.repo.add_stage_history(
            [
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "opportunity_id": opportunity.id,
                    "from_stage_id": None,
                    "to_stage_id": first.id,
                    "changed_by": ctx.user.id,
                    "changed_by_label": ctx.user.name,
                    "reason": "Converted from lead",
                }
            ]
        )
        await self._audit(
            ctx,
            client,
            "Converted lead to opportunity",
            f"{lead.lead_number} as {number('OP', opportunity.opportunity_number)}",
            opportunity.id,
            "opportunity",
        )
        await self.session.commit()
        return await self.opportunity_detail(ctx, project_id, opportunity.id)

    async def _check_refs(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        unit_type_id: uuid.UUID | None,
        unit_id: uuid.UUID | None,
    ) -> None:
        if unit_type_id and not await self.repo.unit_type_in_org(org, project_id, unit_type_id):
            raise UnprocessableError("The unit type is not in this project.")
        if unit_id and not await self.repo.unit_in_project(org, project_id, unit_id):
            raise UnprocessableError("The unit is not in this project.")

    async def update_opportunity(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        opportunity_id: uuid.UUID,
        data: OpportunityUpdate,
    ) -> OpportunityDetail:
        org = await self._project(ctx, project_id)
        found = await self.repo.lock_opportunities(
            org, project_id, [opportunity_id], self.viewer(ctx)
        )
        if not found:
            raise NotFoundError("Opportunity not found.")
        opportunity = found[0]
        if opportunity.version != data.version:
            raise ConflictError("Someone else changed this opportunity. Reload it and try again.")
        sent = data.model_fields_set - {"version"}
        await self._check_refs(org, project_id, data.unit_type_id, data.unit_id)
        for name in sent:
            setattr(opportunity, name, getattr(data, name))
        opportunity.version += 1
        await self.session.commit()
        return await self.opportunity_detail(ctx, project_id, opportunity_id)

    async def act(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        body: OpportunityActionRequest,
    ) -> ActionResult:
        """move_stage, assign, close_lost and reopen. One id or many: the same code."""
        org = await self._project(ctx, project_id)
        if _ACTION_PERMISSION[body.action] not in ctx.permissions:
            raise ForbiddenError
        wanted = list(dict.fromkeys(body.opportunity_ids))
        stages = await self.repo.ensure_stages(org, project_id)
        by_id = {s.id: s for s in stages}
        target = None
        if body.action == "move_stage":
            target = by_id.get(body.stage_id) if body.stage_id else None
            if target is None:
                raise UnprocessableError("The stage does not exist in this project.")
            if target.kind != "open":
                raise UnprocessableError(
                    "Won is set by making a booking, and lost by closing the opportunity."
                )
        if (
            body.action == "assign"
            and body.owner_id is not None
            and body.owner_id not in await self.repo.active_user_ids(org, [body.owner_id])
        ):
            raise UnprocessableError("The owner is not an active user.")
        lost_stage = next((s for s in stages if s.kind == "lost"), None)
        first_open = next(s for s in stages if s.kind == "open")

        found = {
            o.id: o
            for o in await self.repo.lock_opportunities(org, project_id, wanted, self.viewer(ctx))
        }
        skipped = [Skipped(id=i, reason="Opportunity not found.") for i in wanted if i not in found]
        history: list[dict[str, Any]] = []
        changed = 0
        now = datetime.now(UTC)
        for opportunity in found.values():
            reason = await self._apply(
                ctx, org, opportunity, body, target, lost_stage, first_open, now, history
            )
            if reason is None:
                changed += 1
            else:
                skipped.append(Skipped(id=opportunity.id, reason=reason))
        await self.session.flush()
        await self.repo.add_stage_history(history)
        if changed:
            await self._audit(
                ctx, client, _ACTION_AUDIT[body.action], f"{changed} opportunity(ies)"
            )
        await self.session.commit()
        return ActionResult(changed=changed, skipped=skipped)

    async def _apply(
        self,
        ctx: AuthContext,
        org: uuid.UUID,
        opportunity: Opportunity,
        body: OpportunityActionRequest,
        target: Any,
        lost_stage: Any,
        first_open: Any,
        now: datetime,
        history: list[dict[str, Any]],
    ) -> str | None:
        def move(to_stage: Any, why: str | None) -> None:
            history.append(
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "opportunity_id": opportunity.id,
                    "from_stage_id": opportunity.stage_id,
                    "to_stage_id": to_stage.id,
                    "changed_by": ctx.user.id,
                    "changed_by_label": ctx.user.name,
                    "reason": why,
                }
            )

        action = body.action
        if action == "assign":
            if opportunity.owner_id == body.owner_id:
                return "Already has this owner."
            opportunity.owner_id = body.owner_id
        elif action == "move_stage":
            if opportunity.outcome != "open":
                return "The opportunity is closed."
            if opportunity.stage_id == target.id:
                return "Already in this stage."
            move(target, None)
            opportunity.stage_id = target.id
        elif action == "close_lost":
            if opportunity.outcome != "open":
                return "The opportunity is already closed."
            if lost_stage is None:  # pragma: no cover - defaults always include a lost stage
                return "This project has no lost stage."
            move(lost_stage, body.reason)
            opportunity.stage_id, opportunity.outcome = lost_stage.id, "lost"
            opportunity.lost_reason, opportunity.closed_at = body.reason, now
        else:  # reopen
            if opportunity.outcome == "open":
                return "The opportunity is open."
            if await self.repo.booking_of_opportunity_live(org, opportunity.id):
                return "It has a booking. Cancel the booking instead."
            move(first_open, "Reopened")
            opportunity.stage_id, opportunity.outcome = first_open.id, "open"
            opportunity.lost_reason, opportunity.closed_at = None, None
        opportunity.version += 1
        return None

    # --- site visits ---------------------------------------------------------------------------

    async def list_visits(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        lead_id: uuid.UUID | None,
        host_id: uuid.UUID | None,
        status: Sequence[str],
        from_: datetime | None,
        to: datetime | None,
        limit: int,
        cursor: str | None,
    ) -> SiteVisitPage:
        org = await self._project(ctx, project_id)
        if cursor:
            decode_cursor(cursor)
        rows, next_cursor = await self.repo.list_visits(
            org,
            project_id,
            self.viewer(ctx),
            lead_id=lead_id,
            host_id=host_id,
            status=status,
            from_=from_,
            to=to,
            limit=limit,
            cursor=cursor,
        )
        return SiteVisitPage(items=[visit_out(r) for r in rows], next_cursor=next_cursor)

    async def create_visit(
        self, ctx: AuthContext, project_id: uuid.UUID, data: SiteVisitCreate
    ) -> SiteVisitOut:
        org = await self._project(ctx, project_id)
        await self._lead(ctx, project_id, data.lead_id)
        if data.unit_id and not await self.repo.unit_in_project(org, project_id, data.unit_id):
            raise UnprocessableError("The unit is not in this project.")
        host = data.host_id or ctx.user.id
        if host not in await self.repo.active_user_ids(org, [host]):
            raise UnprocessableError("The host is not an active user.")
        visit = SiteVisit(
            organization_id=org,
            project_id=project_id,
            lead_id=data.lead_id,
            unit_id=data.unit_id,
            host_id=host,
            scheduled_at=data.scheduled_at,
            created_by=ctx.user.id,
        )
        self.session.add(visit)
        await self.session.flush()

        from sqlalchemy import text as sa_text

        from app.modules.automations.outbox import emit_domain_event

        existing_opp = (
            await self.session.execute(
                sa_text(
                    "SELECT id FROM opportunities WHERE organization_id = :oid "
                    "AND project_id = :pid AND lead_id = :lid AND outcome = 'open' LIMIT 1"
                ),
                {"oid": org, "pid": project_id, "lid": data.lead_id},
            )
        ).first()
        opp_id: uuid.UUID
        if existing_opp is not None:
            opp_id = existing_opp[0]
        else:
            stages = await self.repo.ensure_stages(org, project_id)
            sv_stage = next(
                (s for s in stages if s.name == "Site Visit Scheduled" and s.kind == "open"),
                next(s for s in stages if s.kind == "open"),
            )
            opp = Opportunity(
                organization_id=org,
                project_id=project_id,
                opportunity_number=await self.repo.next_number(org, project_id, "opportunity"),
                lead_id=data.lead_id,
                stage_id=sv_stage.id,
                owner_id=host,
                unit_id=data.unit_id,
                created_by=ctx.user.id,
            )
            self.session.add(opp)
            await self.session.flush()
            opp_id = opp.id
            await self.session.execute(
                sa_text(
                    "UPDATE opportunities SET created_trigger = 'site_visit_scheduled' "
                    "WHERE id = :oid"
                ),
                {"oid": opp_id},
            )
            await emit_domain_event(
                self.session,
                organization_id=org,
                project_id=project_id,
                event_type="opportunity.created",
                entity_type="opportunity",
                entity_id=opp_id,
                payload={"lead_id": str(data.lead_id), "trigger": "site_visit_scheduled"},
            )

        await self.session.execute(
            sa_text("UPDATE site_visits SET opportunity_id = :oid WHERE id = :vid"),
            {"oid": opp_id, "vid": visit.id},
        )
        await emit_domain_event(
            self.session,
            organization_id=org,
            project_id=project_id,
            event_type="site_visit.scheduled",
            entity_type="site_visit",
            entity_id=visit.id,
            payload={"lead_id": str(data.lead_id), "opportunity_id": str(opp_id)},
        )
        await log_activity(
            self.session,
            org=org,
            lead_id=data.lead_id,
            kind="note",
            detail=f"Site visit scheduled for {data.scheduled_at:%Y-%m-%d %H:%M}",
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
        )
        await self.session.commit()
        return await self._visit(ctx, org, project_id, visit.id)

    async def _visit(
        self, ctx: AuthContext, org: uuid.UUID, project_id: uuid.UUID, visit_id: uuid.UUID
    ) -> SiteVisitOut:
        row = await self.repo.visit_row(org, project_id, visit_id, self.viewer(ctx))
        if row is None:
            raise NotFoundError("Site visit not found.")
        return visit_out(row)

    async def update_visit(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        visit_id: uuid.UUID,
        data: SiteVisitUpdate,
    ) -> SiteVisitOut:
        org = await self._project(ctx, project_id)
        await self._visit(ctx, org, project_id, visit_id)  # 404 unless the caller may see it
        visit = await self.repo.lock_visit(org, project_id, visit_id)
        if visit is None:  # pragma: no cover - seen a moment ago
            raise NotFoundError("Site visit not found.")
        if visit.version != data.version:
            raise ConflictError("Someone else changed this visit. Reload it and try again.")
        if visit.status != "scheduled":
            raise ConflictError(f"A {visit.status.replace('_', ' ')} visit cannot be changed.")
        if data.scheduled_at is not None:
            visit.scheduled_at = data.scheduled_at
            from sqlalchemy import text as sa_text

            await self.session.execute(
                sa_text(
                    "UPDATE site_visits SET reschedule_count = reschedule_count + 1 WHERE id = :vid"
                ),
                {"vid": visit.id},
            )
            await log_activity(
                self.session,
                org=org,
                lead_id=visit.lead_id,
                kind="note",
                detail=f"Site visit rescheduled to {data.scheduled_at:%Y-%m-%d %H:%M}",
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
            )
        else:
            assert data.status is not None  # noqa: S101 - validated by the schema
            visit.status = data.status
            visit.completed_at = datetime.now(UTC) if data.status == "completed" else None
            visit.outcome_note = data.outcome_note
            outcome_label = {
                "completed": "Site visit completed",
                "no_show": "Site visit no show",
                "cancelled": "Site visit cancelled",
            }[data.status]
            detail = (
                f"{outcome_label} — {data.outcome_note}" if data.outcome_note else outcome_label
            )
            await log_activity(
                self.session,
                org=org,
                lead_id=visit.lead_id,
                kind="note",
                detail=detail,
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
            )
            if data.status == "completed":
                from sqlalchemy import text as sa_text

                from app.modules.leads.scoring import recompute_lead_temperature

                await self.session.flush()
                await recompute_lead_temperature(self.session, org, visit.lead_id)
                stages = await self.repo.ensure_stages(org, project_id)
                done_stage = next(
                    (s for s in stages if s.name == "Site Visit Done" and s.kind == "open"),
                    None,
                )
                opp_row = (
                    await self.session.execute(
                        sa_text(
                            "SELECT id FROM opportunities WHERE organization_id = :oid "
                            "AND project_id = :pid AND lead_id = :lid AND outcome = 'open' LIMIT 1"
                        ),
                        {"oid": org, "pid": project_id, "lid": visit.lead_id},
                    )
                ).first()
                if opp_row is None and done_stage is not None:
                    opp = Opportunity(
                        organization_id=org,
                        project_id=project_id,
                        opportunity_number=await self.repo.next_number(
                            org, project_id, "opportunity"
                        ),
                        lead_id=visit.lead_id,
                        stage_id=done_stage.id,
                        owner_id=visit.host_id,
                        unit_id=visit.unit_id,
                        created_by=ctx.user.id,
                    )
                    self.session.add(opp)
                    await self.session.flush()
                    await self.session.execute(
                        sa_text("UPDATE site_visits SET opportunity_id = :oid WHERE id = :vid"),
                        {"oid": opp.id, "vid": visit.id},
                    )
                elif opp_row is not None and done_stage is not None:
                    await self.session.execute(
                        sa_text(
                            "UPDATE opportunities SET stage_id = :sid "
                            "WHERE id = :oid AND stage_id IN ("
                            "  SELECT id FROM opportunity_stages "
                            "  WHERE project_id = :pid "
                            "    AND name IN ('New', 'Follow Up', 'Site Visit Scheduled')"
                            ")"
                        ),
                        {"sid": done_stage.id, "oid": opp_row[0], "pid": project_id},
                    )
        visit.version += 1
        await self.session.flush()  # the database trigger keeps leads.site_visit_count exact
        await self.session.commit()
        return await self._visit(ctx, org, project_id, visit_id)

    # --- cost sheets ---------------------------------------------------------------------------

    async def list_sheets(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        lead_id: uuid.UUID | None,
        unit_id: uuid.UUID | None,
        limit: int,
        cursor: str | None,
    ) -> CostSheetPage:
        org = await self._project(ctx, project_id)
        rows, next_cursor = await self.repo.list_sheets(
            org,
            project_id,
            self.viewer(ctx),
            lead_id=lead_id,
            unit_id=unit_id,
            limit=limit,
            cursor=cursor,
        )
        return CostSheetPage(
            items=[
                CostSheetRow(
                    id=r.id,
                    sheet_number=number("CS", r.sheet_number),
                    lead_id=r.lead_id,
                    lead_name=(r.lead_name or "").strip(),
                    unit_id=r.unit_id,
                    unit_number=r.unit_number,
                    total_amount=r.total_amount,
                    valid_until=r.valid_until,
                    created_at=r.created_at,
                )
                for r in rows
            ],
            next_cursor=next_cursor,
        )

    async def sheet_detail(
        self, ctx: AuthContext, project_id: uuid.UUID, sheet_id: uuid.UUID
    ) -> CostSheetDetail:
        org = await self._project(ctx, project_id)
        row = await self.repo.sheet_row(org, project_id, sheet_id, self.viewer(ctx))
        if row is None:
            raise NotFoundError("Cost sheet not found.")
        lines = await self.repo.charge_lines(org, cost_sheet_id=sheet_id)
        return self._sheet_out(row, lines)

    @staticmethod
    def _sheet_out(row: Any, lines: Sequence[Any]) -> CostSheetDetail:
        charges = [ChargeLineOut(name=ln.name, amount=ln.amount) for ln in lines]
        label = number("CS", row.sheet_number)
        rows = [
            ("Base price", row.base_price),
            ("Floor rise", row.floor_rise_amount),
            ("View charge", row.view_charge_amount),
            ("Parking", row.parking_amount),
            *[(c.name, c.amount) for c in charges],
        ]
        document = {
            "title": f"Cost sheet {label}",
            "prepared_for": (row.lead_name or "").strip(),
            "unit": f"{row.tower_name} {row.unit_number}",
            "valid_until": row.valid_until.isoformat() if row.valid_until else None,
            "lines": [{"label": n, "amount": f"{a:.2f}"} for n, a in rows if a],
            "discount": f"{row.discount_amount:.2f}",
            "total": f"{row.total_amount:.2f}",
        }
        return CostSheetDetail(
            id=row.id,
            sheet_number=label,
            lead_id=row.lead_id,
            lead_name=(row.lead_name or "").strip(),
            unit_id=row.unit_id,
            unit_number=row.unit_number,
            tower_name=row.tower_name,
            base_price=row.base_price,
            floor_rise_amount=row.floor_rise_amount,
            view_charge_amount=row.view_charge_amount,
            parking_amount=row.parking_amount,
            other_charges_amount=row.other_charges_amount,
            discount_amount=row.discount_amount,
            total_amount=row.total_amount,
            charge_lines=charges,
            valid_until=row.valid_until,
            created_at=row.created_at,
            document=document,
        )

    async def create_sheet(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        data: CostSheetCreate,
        idempotency_key: str,
    ) -> tuple[int, CostSheetDetail]:
        """Idempotent by key: a retry returns the first sheet and never makes a second."""
        org = await self._project(ctx, project_id)
        key = self.repo.scoped_key("sales:sheet", org, idempotency_key)
        fresh, stored = await self.repo.claim_key(
            key, self.repo.request_hash(data.model_dump(mode="json"))
        )
        if not fresh:
            if stored and stored.get("reused"):
                raise ConflictError("This Idempotency-Key was used with a different request.")
            sheet_id = uuid.UUID(str((stored or {})["id"]))
            return 200, await self.sheet_detail(ctx, project_id, sheet_id)
        lead = await self._lead(ctx, project_id, data.lead_id)
        unit = await unit_price(self.session, org, project_id, data.unit_id)
        if unit is None:
            raise UnprocessableError("The unit is not in this project.")
        if unit.status in ("booked", "registered"):
            raise ConflictError("The unit is already booked.")
        parking = await parking_quote(self.session, org, project_id, data.parking_slot_ids)
        price = build_price(
            base_price=unit.base_price,
            floor_rise_amount=unit.floor_rise_amount,
            view_charge_amount=unit.view_charge_amount,
            parking_amount=parking.amount,
            charge_amounts=[ln.amount for ln in data.charge_lines],
            discount_amount=data.discount_amount,
        )
        sheet = CostSheet(
            organization_id=org,
            project_id=project_id,
            sheet_number=await self.repo.next_number(org, project_id, "cost_sheet"),
            lead_id=lead.id,
            unit_id=data.unit_id,
            base_price=price.base_price,
            floor_rise_amount=price.floor_rise_amount,
            view_charge_amount=price.view_charge_amount,
            parking_amount=price.parking_amount,
            other_charges_amount=price.other_charges_amount,
            discount_amount=price.discount_amount,
            valid_until=data.valid_until,
            created_by=ctx.user.id,
        )
        self.session.add(sheet)
        await self.session.flush()
        await self.repo.add_charge_lines(
            [
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "cost_sheet_id": sheet.id,
                    "name": ln.name,
                    "amount": ln.amount,
                    "sort_order": i,
                }
                for i, ln in enumerate(data.charge_lines)
            ]
        )
        await log_activity(
            self.session,
            org=org,
            lead_id=lead.id,
            kind="note",
            detail=f"Cost sheet {number('CS', sheet.sheet_number)} for unit {unit.number}",
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
        )
        await self.repo.finish_key(key, 201, {"id": str(sheet.id)})
        await self.session.commit()
        return 201, await self.sheet_detail(ctx, project_id, sheet.id)
