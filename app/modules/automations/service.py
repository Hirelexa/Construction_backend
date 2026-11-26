"""Automation rules and transaction boundaries (commits happen here and in the runner).

- An automation is created switched off. Switching it on (``activate``) starts it from that moment:
  event triggers see only what happens afterwards, and a state trigger records the leads that
  already match as ``baseline`` unless it should apply to them too (``include_existing``).
- Changing the trigger, the conditions or ``include_existing`` of an automation that is on starts
  it afresh in the same way, so a wider rule never fires at once for everyone it now matches.
- Everything an automation points at (a template, list, segment, person) must belong to the project
  or organization, and is checked again when it is switched on.
- Changes need the ``version`` they were based on (409 when stale); names are unique per project.
- The audit log records names and counts, never a lead's details.
"""

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.automations.models import Automation
from app.modules.automations.repository import AutomationRepository, Spec
from app.modules.automations.runner import AutomationRunner
from app.modules.automations.schemas import (
    AutomationCreate,
    AutomationOut,
    AutomationRule,
    AutomationUpdate,
    Outcome,
    PreviewOut,
    RunOut,
    RunReport,
    dump_actions,
    first_error,
)
from app.modules.leads.interface import (
    active_user_names,
    check_segment_rules,
    list_name,
    segment_rules,
)
from app.modules.outreach.interface import (
    cancel_queued_messages,
    channel_label,
    channel_ready,
    template_problem,
)
from app.modules.projects.interface import project_exists

STALE = "Someone else changed this automation meanwhile. Reload it and try again."
EVERY_PART = frozenset({"trigger", "conditions", "actions"})
TAKEN = "An automation with this name already exists."
# The prefix of each trigger key (docs/AUTOMATIONS.md), for the run history.
KEY_TRIGGERS = {
    "created": "lead_created",
    "no_response": "no_response",
    "calls": "call_attempts",
    "status": "status_changed",
    "score": "score_reached",
    "segment": "joined_segment",
    "visit_scheduled": "site_visit_scheduled",
    "visit_upcoming": "site_visit_upcoming",
    "visit_completed": "site_visit_completed",
    "visit_missed": "site_visit_missed",
    "booking": "booking_confirmed",
    "call": "ai_call_completed",
}
VISIT_TRIGGERS = frozenset({"site_visit_scheduled", "site_visit_upcoming"})


def _rule(values: dict[str, Any]) -> AutomationRule:
    try:
        return AutomationRule.model_validate(values)
    except ValidationError as exc:
        raise UnprocessableError(first_error(exc)) from None


def _stored_rule(row: Automation) -> dict[str, Any]:
    return {
        "trigger_type": row.trigger_type,
        "trigger_config": row.trigger_config,
        "conditions": row.conditions,
        "actions": row.actions,
        "include_existing": row.include_existing,
    }


class AutomationService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.repo = AutomationRepository(session)
        self.runner = AutomationRunner(session, settings)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await project_exists(self.session, ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    async def _get(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        automation_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Automation:
        org = await self._project(ctx, project_id)
        row = await self.repo.get(org, project_id, automation_id, lock=lock)
        if row is None:
            raise NotFoundError("Automation not found.")
        return row

    async def _audit(
        self, ctx: AuthContext, client: ClientInfo, action: str, detail: str, row: Automation
    ) -> None:
        # Names and counts only: no lead's personal data goes into the audit log.
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action=action,
            detail=detail[:500],
            target_type="automation",
            target_id=row.id,
        )

    async def _outs(self, org: uuid.UUID, rows: list[Automation]) -> list[AutomationOut]:
        counts = await self.repo.recent_run_counts([r.id for r in rows])
        names = await self.repo.user_names(org, [r.created_by for r in rows])
        return [
            AutomationOut(
                id=r.id,
                name=r.name,
                description=r.description,
                active=r.active,
                activated_at=r.activated_at,
                trigger_type=r.trigger_type,
                trigger_config=r.trigger_config,
                conditions=r.conditions,
                actions=r.actions,
                include_existing=r.include_existing,
                last_run_at=r.last_run_at,
                runs_last_7_days=counts.get(r.id, 0),
                created_by_name=names.get(r.created_by) if r.created_by else None,
                created_at=r.created_at,
                updated_at=r.updated_at,
                version=r.version,
            )
            for r in rows
        ]

    async def _out(self, row: Automation) -> AutomationOut:
        return (await self._outs(row.organization_id, [row]))[0]

    async def _check(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        rule: AutomationRule,
        parts: frozenset[str] = EVERY_PART,
    ) -> dict[str, Any] | None:
        """Everything the rule points at (in ``parts``: its trigger, conditions, actions) belongs
        to the project (or organization) and can be used; returns the conditions as stored
        (compact). 422 with what is wrong."""
        conditions = rule.conditions
        if rule.conditions and "conditions" in parts:
            conditions = await check_segment_rules(self.session, org, project, rule.conditions)
        if rule.trigger_type == "joined_segment" and "trigger" in parts:
            segment = uuid.UUID(str(rule.trigger_config["segment_id"]))
            if await segment_rules(self.session, org, project, segment) is None:
                raise UnprocessableError("Choose a segment of this project.")
        for action in rule.actions if "actions" in parts else ():
            if action.type in ("send_message", "ai_call"):
                channel = getattr(action, "channel", "call")
                if not channel_ready(self.settings, channel):
                    raise UnprocessableError(
                        f"{channel_label(channel)} is not set up on this server."
                    )
                template = getattr(action, "template_id", None)
                if template is not None:
                    problem = await template_problem(
                        self.session,
                        org,
                        project,
                        template,
                        channel,
                        about_visit=rule.trigger_type in VISIT_TRIGGERS,
                    )
                    if problem is not None:
                        raise UnprocessableError(problem)
            elif action.type in ("add_to_list", "remove_from_list"):
                if await list_name(self.session, org, project, action.list_id) is None:
                    raise UnprocessableError("Choose a list of this project.")
            elif action.type == "assign_owner":
                people = [action.user_id] if action.user_id else list(action.round_robin or ())
                found = await active_user_names(
                    self.session, org, [p for p in people if p is not None]
                )
                if len(found) != len(people):
                    raise UnprocessableError("Choose people who are active users here.")
        return conditions

    async def _save(
        self, row: Automation, *, new: bool = False, values: dict[str, Any] | None = None
    ) -> None:
        """Write a new row, or ``values`` onto ``row``, inside a savepoint: a taken name is a 409
        and leaves the session usable (the savepoint flushes what was pending before it, so the
        changes are made inside it)."""
        try:
            async with self.session.begin_nested():
                if new:
                    self.session.add(row)
                for name, value in (values or {}).items():
                    setattr(row, name, value)
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_automations_project_id_name" in str(exc.orig):
                raise ConflictError(TAKEN) from exc
            raise

    # --- reading -------------------------------------------------------------------------------

    async def list_automations(
        self, ctx: AuthContext, project_id: uuid.UUID, q: str | None, page: PageParams
    ) -> Page[AutomationOut]:
        org = await self._project(ctx, project_id)
        rows, total = await self.repo.page(
            org, project_id, q=q, limit=page.limit, offset=page.offset
        )
        return Page[AutomationOut](
            items=await self._outs(org, rows), total=total, limit=page.limit, offset=page.offset
        )

    async def get(
        self, ctx: AuthContext, project_id: uuid.UUID, automation_id: uuid.UUID
    ) -> AutomationOut:
        return await self._out(await self._get(ctx, project_id, automation_id))

    async def runs(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        automation_id: uuid.UUID,
        statuses: list[str],
        page: PageParams,
    ) -> Page[RunOut]:
        row = await self._get(ctx, project_id, automation_id)
        rows, total = await self.repo.runs(
            row.organization_id,
            row.id,
            statuses=statuses,
            limit=page.limit,
            offset=page.offset,
            viewer_id=ctx.user.id,
            see_all="sales:view_all" in ctx.permissions,
            see_own="sales:view" in ctx.permissions,
        )
        return Page[RunOut](
            items=[
                RunOut(
                    id=r.id,
                    lead_id=r.lead_id,
                    lead_number=f"LD-{r.lead_number:06d}",
                    lead_name=f"{r.first_name or ''} {r.last_name or ''}".strip() or None,
                    trigger_type=KEY_TRIGGERS.get(r.trigger_key.split(":", 1)[0]),
                    trigger_key=r.trigger_key,
                    status=r.status,
                    outcome=[Outcome.model_validate(o) for o in r.outcome],
                    error=r.error,
                    ran_at=r.ran_at,
                )
                for r in rows
            ],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    async def _preview(
        self, ctx: AuthContext, spec: Spec, row: Automation | None, actions: Any
    ) -> PreviewOut:
        return await self.runner.preview(
            spec,
            active=bool(row and row.active),
            activated_at=row.activated_at if row else None,
            actions=actions,
            viewer_id=ctx.user.id,
            see_all="sales:view_all" in ctx.permissions,
            see_own="sales:view" in ctx.permissions,
        )

    async def preview(
        self, ctx: AuthContext, project_id: uuid.UUID, automation_id: uuid.UUID
    ) -> PreviewOut:
        """Who the saved automation would catch if it ran now. Nothing is written."""
        row = await self._get(ctx, project_id, automation_id)
        spec = Spec(
            org=row.organization_id,
            project=row.project_id,
            automation_id=row.id,
            trigger_type=row.trigger_type,
            config=dict(row.trigger_config),
            conditions=dict(row.conditions) if row.conditions else None,
            include_existing=row.include_existing,
        )
        return await self._preview(ctx, spec, row, row.actions)

    async def preview_draft(
        self, ctx: AuthContext, project_id: uuid.UUID, data: AutomationRule
    ) -> PreviewOut:
        """Who an automation not saved yet would catch if it were switched on now."""
        org = await self._project(ctx, project_id)
        conditions = None
        if data.conditions:
            conditions = await check_segment_rules(self.session, org, project_id, data.conditions)
        spec = Spec(
            org=org,
            project=project_id,
            automation_id=None,
            trigger_type=data.trigger_type,
            config=data.trigger_config,
            conditions=conditions,
            include_existing=data.include_existing,
        )
        return await self._preview(ctx, spec, None, dump_actions(data.actions))

    # --- changing ------------------------------------------------------------------------------

    async def create(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: AutomationCreate
    ) -> AutomationOut:
        org = await self._project(ctx, project_id)
        conditions = await self._check(org, project_id, data)
        row = Automation(
            organization_id=org,
            project_id=project_id,
            name=data.name,
            description=data.description,
            trigger_type=data.trigger_type,
            trigger_config=data.trigger_config,
            conditions=conditions,
            actions=dump_actions(data.actions),
            include_existing=data.include_existing,
            created_by=ctx.user.id,
        )
        await self._save(row, new=True)
        await self._audit(ctx, client, "Created automation", row.name, row)
        await self.session.commit()
        return await self._out(row)

    async def update(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        automation_id: uuid.UUID,
        data: AutomationUpdate,
    ) -> AutomationOut:
        row = await self._get(ctx, project_id, automation_id, lock=True)
        if row.version != data.version:
            raise ConflictError(STALE)
        sent = data.model_fields_set - {"version"}
        merged = _stored_rule(row)
        for name in ("trigger_type", "trigger_config", "conditions", "include_existing"):
            if name in sent:
                merged[name] = getattr(data, name)
        if "actions" in sent and data.actions is not None:
            merged["actions"] = dump_actions(data.actions)
        rule = _rule(merged)
        # Only what changes is checked again (renaming one whose template was archived since is
        # fine); switching on checks everything.
        parts = frozenset(
            part
            for part, fields in (
                ("trigger", {"trigger_type", "trigger_config"}),
                ("conditions", {"conditions"}),
                ("actions", {"actions"}),
            )
            if fields & sent
        )
        conditions = await self._check(row.organization_id, project_id, rule, parts)
        restart = row.active and (
            rule.trigger_type != row.trigger_type
            or rule.trigger_config != row.trigger_config
            or conditions != row.conditions
            or rule.include_existing != row.include_existing
        )
        values: dict[str, Any] = {
            "trigger_type": rule.trigger_type,
            "trigger_config": rule.trigger_config,
            "conditions": conditions,
            "actions": dump_actions(rule.actions),
            "include_existing": rule.include_existing,
            "version": row.version + 1,
        }
        if data.name is not None:
            values["name"] = data.name
        if data.description is not None:
            values["description"] = data.description
        await self._save(row, values=values)
        detail = f"{row.name}: {', '.join(sorted(sent)) or 'nothing'}"
        if restart:
            baseline = await self.runner.switch_on(row)
            detail += f"; started afresh ({baseline} matching lead(s) left alone)"
        await self._audit(ctx, client, "Changed automation", detail, row)
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)

    async def delete(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, automation_id: uuid.UUID
    ) -> None:
        """Its history goes with it; messages it queued that have not gone out are stopped."""
        row = await self._get(ctx, project_id, automation_id, lock=True)
        stopped = await cancel_queued_messages(
            self.session, org=row.organization_id, project=project_id, automation_id=row.id
        )
        await self._audit(
            ctx,
            client,
            "Deleted automation",
            f"{row.name}; {sum(stopped.values())} queued message(s) stopped",
            row,
        )
        await self.session.delete(row)
        await self.session.commit()

    async def activate(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        automation_id: uuid.UUID,
        version: int,
    ) -> AutomationOut:
        row = await self._get(ctx, project_id, automation_id, lock=True)
        if row.version != version:
            raise ConflictError(STALE)
        if row.active:
            return await self._out(row)
        await self._check(row.organization_id, project_id, _rule(_stored_rule(row)))
        baseline = await self.runner.switch_on(row)
        row.version += 1
        await self.session.flush()
        detail = row.name
        if baseline:
            detail += f"; {baseline} lead(s) already matched and are left alone"
        await self._audit(ctx, client, "Switched on automation", detail, row)
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)

    async def deactivate(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        automation_id: uuid.UUID,
        version: int,
    ) -> AutomationOut:
        """Stops new runs. Messages already queued still go out (``stop_messages`` or deleting
        the automation stops them)."""
        row = await self._get(ctx, project_id, automation_id, lock=True)
        if row.version != version:
            raise ConflictError(STALE)
        if not row.active:
            return await self._out(row)
        row.active = False
        row.version += 1
        await self.session.flush()
        await self._audit(ctx, client, "Switched off automation", row.name, row)
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)

    async def run_now(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, automation_id: uuid.UUID
    ) -> RunReport:
        """One run of this automation, exactly as ``run-automations`` runs it."""
        row = await self._get(ctx, project_id, automation_id)
        if not row.active:
            raise ConflictError("Switch the automation on first.")
        await self.session.commit()  # the runner locks and commits batch by batch
        report = await self.runner.run_one(automation_id)
        row = await self._get(ctx, project_id, automation_id)
        await self._audit(
            ctx,
            client,
            "Ran automation now",
            f"{row.name}: {report.handled} lead(s), {report.done} done, {report.partial} partly, "
            f"{report.failed} failed, {report.skipped} skipped",
            row,
        )
        await self.session.commit()
        return report
