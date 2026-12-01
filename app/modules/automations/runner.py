"""Runs automations: ``python -m app.cli run-automations`` every minute, and "Run now" on one.

For each active automation, a batch at a time (100 leads, at most 500 per run):

1. Lock the automation row (``FOR UPDATE SKIP LOCKED``): a second runner busy with it moves on.
2. Find the leads its trigger catches that it has not handled for that event yet, in SQL.
3. Apply the conditions (an event trigger's lead that does not match gets a ``skipped`` run, so
   the event is used up; a state trigger's conditions are part of the state, see ``states``).
4. ``INSERT`` one run per lead and event ``ON CONFLICT DO NOTHING RETURNING``: only the runs that
   are new go on, so two runners at once, or a second run, never act twice.
5. Do the actions, each in its own savepoint (a failing action is recorded and the others still
   run), store each run's outcome, note ``last_run_at`` and commit.

Messages and AI calls are only queued here (``outreach.interface``); the ``send-messages``
dispatcher delivers them. Lead changes go through ``leads.interface``.
"""

import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.automations.models import Automation
from app.modules.automations.repository import AutomationRepository, Spec
from app.modules.automations.schemas import (
    STATE_TRIGGERS,
    PreviewAction,
    PreviewLead,
    PreviewOut,
    RunReport,
    SkipCount,
)
from app.modules.leads.interface import (
    CallAnswers,
    active_user_names,
    add_leads_follow_up,
    add_leads_label,
    add_leads_to_list,
    apply_call_answers,
    assign_leads,
    leads_matching,
    matching_lead_ids,
    remove_leads_from_list,
    remove_leads_label,
    set_leads_qualification,
    set_leads_rating,
    set_leads_status,
)
from app.modules.outreach.interface import (
    cancel_queued_messages,
    message_skip_reasons,
    queue_lead_messages,
    skip_text,
)

logger = logging.getLogger(__name__)

# Trigger keys of the site visit triggers (``visit_scheduled:<visit id>`` ...): a message sent
# for one of them can say when the visit is ({visit_date}, {visit_time}, {visit_host}).
VISIT_KEYS = ("visit_scheduled:", "visit_upcoming:")


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:200] or None


BATCH = 100  # leads per transaction
PER_RUN = 500  # leads per automation per run; the next run carries on
AUTOMATIONS_PER_RUN = 1000  # automations per ``run-automations`` (bounded)
PREVIEW_LEADS = 20
NO_MATCH = "Did not match the conditions."
UNEXPECTED = "Something went wrong; this was not done."

Changes = Mapping[uuid.UUID, str | None]  # per lead: None when done, otherwise why not
Results = dict[uuid.UUID, tuple[str, str | None]]  # per lead: (ok | skipped | failed, reason)


def actor_label(automation: Automation) -> str:
    """Who the lead's activity log says made a change."""
    return f"Automation: {automation.name}"[:150]


def spec_of(automation: Automation) -> Spec:
    return Spec(
        org=automation.organization_id,
        project=automation.project_id,
        automation_id=automation.id,
        trigger_type=automation.trigger_type,
        config=dict(automation.trigger_config),
        conditions=dict(automation.conditions) if automation.conditions else None,
        include_existing=automation.include_existing,
    )


def run_status(outcome: Sequence[Mapping[str, Any]]) -> str:
    """done: nothing failed and something was done; partial: some failed, some not; failed:
    nothing was done and something failed; skipped: every action was skipped."""
    results = {o["result"] for o in outcome}
    if "failed" in results:
        return "partial" if "ok" in results else "failed"
    return "done" if "ok" in results else "skipped"


def _results(changes: Changes, done: str | Mapping[uuid.UUID, str]) -> Results:
    def ok_text(lead: uuid.UUID) -> str:
        return done if isinstance(done, str) else done[lead]

    return {
        lead: ("ok", ok_text(lead)) if reason is None else ("skipped", reason)
        for lead, reason in changes.items()
    }


class AutomationRunner:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.repo = AutomationRepository(session)

    # --- switching on --------------------------------------------------------------------------

    async def switch_on(self, automation: Automation) -> int:
        """Start (or restart) the automation from now: event triggers see only what happens from
        here on, and a state trigger records the leads that already match as ``baseline`` (unless
        it applies to them too). Returns how many were recorded. Does not commit."""
        now = await self.repo.database_now()
        automation.active, automation.activated_at = True, now
        await self.session.flush()
        if automation.trigger_type not in STATE_TRIGGERS or automation.include_existing:
            return 0
        source = await self.repo.states(spec_of(automation))
        if source is None:
            return 0
        return await self.repo.insert_baseline(automation, self.repo.pending(source, automation.id))

    # --- running -------------------------------------------------------------------------------

    async def run_all(self) -> tuple[int, RunReport]:
        """Every active automation once (bounded). An automation that fails is logged and the
        others still run."""
        total = RunReport()
        seen = 0
        after: uuid.UUID | None = None
        while seen < AUTOMATIONS_PER_RUN:
            ids = await self.repo.active_ids(after=after, limit=100)
            await self.session.commit()
            for automation_id in ids:
                try:
                    report = await self.run_one(automation_id)
                except Exception:
                    logger.exception("Automation %s could not run", automation_id)
                    await self.session.rollback()
                    continue
                for name in ("handled", "done", "partial", "failed", "skipped"):
                    setattr(total, name, getattr(total, name) + getattr(report, name))
            seen += len(ids)
            if len(ids) < 100:
                break
            after = ids[-1]
        return seen, total

    async def run_for_event(
        self, org: uuid.UUID, project_id: uuid.UUID, trigger_type: str
    ) -> RunReport:
        """Run all active automations of ``trigger_type`` in one project right away."""
        report = RunReport()
        ids = await self.repo.project_active_ids(org, project_id, trigger_type)
        for automation_id in ids:
            try:
                part = await self.run_one(automation_id)
            except Exception:
                logger.exception("Automation %s could not run on %s", automation_id, trigger_type)
                await self.session.rollback()
                continue
            for name in ("handled", "done", "partial", "failed", "skipped"):
                setattr(report, name, getattr(report, name) + getattr(part, name))
        return report

    async def run_one(self, automation_id: uuid.UUID, *, limit: int = PER_RUN) -> RunReport:
        """One run of one automation: up to ``limit`` leads, a batch per transaction. Nothing
        happens when it is switched off or another runner holds it right now."""
        report = RunReport()
        for _ in range(limit // BATCH + 2):  # bounded even if every insert loses a race
            if report.handled >= limit:
                break
            automation = await self.repo.lock_active(automation_id)
            if automation is None:
                await self.session.commit()
                break
            wanted = min(BATCH, limit - report.handled)
            picked = await self._next(automation, wanted)
            if picked:
                await self._handle(automation, picked, report)
            await self.repo.touch_last_run(automation.id)
            await self.session.commit()
            if len(picked) < wanted:
                break
        return report

    async def _next(self, automation: Automation, limit: int) -> list[tuple[uuid.UUID, str]]:
        spec = spec_of(automation)
        if spec.trigger_type in STATE_TRIGGERS:
            source = await self.repo.states(spec)
        elif automation.activated_at is None:  # never: an active automation was switched on
            return []
        else:
            source = self.repo.events(spec, automation.activated_at)
        if source is None:
            return []
        return await self.repo.batch(self.repo.pending(source, automation.id), limit)

    async def _handle(
        self, automation: Automation, picked: list[tuple[uuid.UUID, str]], report: RunReport
    ) -> None:
        org, project = automation.organization_id, automation.project_id
        lead_ids = [lead for lead, _ in picked]
        matched = set(lead_ids)
        if automation.conditions and automation.trigger_type not in STATE_TRIGGERS:
            matched = await leads_matching(
                self.session, org, project, automation.conditions, lead_ids
            )
        new = await self.repo.insert_runs(
            [
                {
                    "organization_id": org,
                    "project_id": project,
                    "automation_id": automation.id,
                    "lead_id": lead,
                    "trigger_key": key,
                    "status": "done" if lead in matched else "skipped",
                    "outcome": [],
                    "error": None if lead in matched else NO_MATCH,
                }
                for lead, key in picked
            ]
        )
        acting = [r for r in new if r.status == "done"]
        report.handled += len(new)
        report.skipped += len(new) - len(acting)
        if not acting:
            return
        keys = dict(picked)
        visits = {
            r.lead_id: uuid.UUID(keys[r.lead_id].partition(":")[2])
            for r in acting
            if keys.get(r.lead_id, "").startswith(VISIT_KEYS)
        }
        outcomes = await self.act(automation, [r.lead_id for r in acting], visits)
        finished = []
        for run in acting:
            outcome = outcomes[run.lead_id]
            status = run_status(outcome)
            setattr(report, status, getattr(report, status) + 1)
            finished.append({"id": run.id, "status": status, "outcome": outcome, "error": None})
        await self.repo.finish_runs(finished)

    # --- actions -------------------------------------------------------------------------------

    async def act(
        self,
        automation: Automation,
        lead_ids: list[uuid.UUID],
        visits: Mapping[uuid.UUID, uuid.UUID] | None = None,
    ) -> dict[uuid.UUID, list[dict[str, Any]]]:
        """Every action for every lead, in order. Each action runs in its own savepoint: when it
        fails, what it did is undone, it is recorded as failed (with why) and the next one runs."""
        outcomes: dict[uuid.UUID, list[dict[str, Any]]] = {lead: [] for lead in lead_ids}
        for action in automation.actions:
            kind = str(action.get("type"))
            try:
                async with self.session.begin_nested():
                    results = await self._do(automation, action, lead_ids, visits or {})
            except ValueError as exc:  # a refusal in a sentence: the list is gone, ...
                results = {lead: ("failed", str(exc)[:300]) for lead in lead_ids}
            except Exception:
                logger.exception("Automation %s: the action %s failed", automation.id, kind)
                results = {lead: ("failed", UNEXPECTED) for lead in lead_ids}
            for lead in lead_ids:
                result, reason = results.get(lead, ("skipped", "The lead is not available."))
                outcomes[lead].append({"action": kind, "result": result, "reason": reason})
        return outcomes

    async def _do(
        self,
        automation: Automation,
        action: Mapping[str, Any],
        lead_ids: list[uuid.UUID],
        visits: Mapping[uuid.UUID, uuid.UUID],
    ) -> Results:
        session = self.session
        org, project = automation.organization_id, automation.project_id
        label = actor_label(automation)
        kind = action["type"]
        if kind in ("send_message", "ai_call"):
            channel = str(action.get("channel", "call"))
            template = action.get("template_id")
            queued = await queue_lead_messages(
                session,
                self.settings,
                org=org,
                project=project,
                automation_id=automation.id,
                channel=channel,
                template_id=uuid.UUID(str(template)) if template else None,
                lead_ids=lead_ids,
                site_visits=visits or None,
            )
            done = "Call queued." if channel == "call" else "Message queued."
            return _results(
                {lead: skip_text(r, channel) if r else None for lead, r in queued.items()}, done
            )
        if kind == "assign_owner":
            return await self._assign(automation, action, lead_ids)
        if kind == "add_to_list":
            changes = await add_leads_to_list(
                session,
                org=org,
                project=project,
                list_id=uuid.UUID(str(action["list_id"])),
                lead_ids=lead_ids,
                actor_label=label,
            )
            return _results(changes, "Added to the list.")
        if kind == "set_status":
            status = str(action["status"])
            changes = await set_leads_status(
                session,
                org=org,
                project=project,
                lead_ids=lead_ids,
                status=status,
                lost_reason=action.get("lost_reason"),
                actor_label=label,
            )
            return _results(changes, f"Status set to {status}.")
        if kind == "set_rating":
            rating = str(action["rating"])
            changes = await set_leads_rating(
                session, org=org, project=project, lead_ids=lead_ids, rating=rating,
                actor_label=label,
            )  # fmt: skip
            return _results(changes, f"Rating set to {rating}.")
        if kind == "add_label":
            changes = await add_leads_label(
                session,
                org=org,
                project=project,
                lead_ids=lead_ids,
                label=str(action["label"]),
                actor_label=label,
            )
            return _results(changes, "Label added.")
        if kind == "create_follow_up":
            due = await self.repo.database_now() + timedelta(hours=int(action["due_in_hours"]))
            changes = await add_leads_follow_up(
                session,
                org=org,
                project=project,
                lead_ids=lead_ids,
                title=str(action["title"]),
                due_at=due,
                actor_label=label,
            )
            return _results(changes, "Follow-up added.")
        if kind == "remove_from_list":
            changes = await remove_leads_from_list(
                session,
                org=org,
                project=project,
                list_id=uuid.UUID(str(action["list_id"])),
                lead_ids=lead_ids,
                actor_label=label,
            )
            return _results(changes, "Removed from the list.")
        if kind == "set_qualification":
            qualification = str(action["qualification"])
            changes = await set_leads_qualification(
                session,
                org=org,
                project=project,
                lead_ids=lead_ids,
                qualification=qualification,
                actor_label=label,
            )
            return _results(changes, f"Marked {qualification}.")
        if kind == "remove_label":
            changes = await remove_leads_label(
                session,
                org=org,
                project=project,
                lead_ids=lead_ids,
                label=str(action["label"]),
                actor_label=label,
            )
            return _results(changes, "Label removed.")
        if kind == "apply_call_answers":
            found = await self.repo.latest_call_answers(org, lead_ids)
            answers = {
                lead: CallAnswers(
                    budget=_text(said.get("budget")),
                    bhk_preference=_text(said.get("bhk_preference")),
                    purchase_timeline=_text(said.get("purchase_timeline")),
                )
                for lead, said in found.items()
            }
            changes = await apply_call_answers(
                session,
                org=org,
                project=project,
                answers=answers,
                overwrite=bool(action.get("overwrite")),
                actor_label=label,
            )
            return {
                lead: ("skipped", "No AI call answers yet.")
                if lead not in answers
                else ("ok", "Profile filled from the AI call.")
                if changes.get(lead) is None
                else ("skipped", str(changes[lead]))
                for lead in lead_ids
            }
        if kind == "stop_messages":
            stopped = await cancel_queued_messages(
                session, org=org, project=project, lead_ids=lead_ids
            )
            return {
                lead: ("ok", f"Stopped {stopped[lead]} queued message(s).")
                if stopped[lead]
                else ("skipped", "Nothing was waiting to go out.")
                for lead in lead_ids
            }
        raise ValueError(f"Unknown action {kind}.")

    async def _assign(
        self, automation: Automation, action: Mapping[str, Any], lead_ids: list[uuid.UUID]
    ) -> Results:
        org = automation.organization_id
        if action.get("user_id"):
            people = [uuid.UUID(str(action["user_id"]))]
        else:
            people = [uuid.UUID(str(p)) for p in action.get("round_robin") or ()]
        active = await active_user_names(self.session, org, people)
        turns = [p for p in people if p in active]
        if not turns:
            raise ValueError(
                "The chosen owner is no longer an active user."
                if len(people) == 1
                else "None of the chosen people is an active user any more."
            )
        start = 0
        if len(turns) > 1:
            start = await self.repo.take_round_robin(automation.id, len(lead_ids))
        owners = {lead: turns[(start + i) % len(turns)] for i, lead in enumerate(lead_ids)}
        changes = await assign_leads(
            self.session,
            org=org,
            project=automation.project_id,
            owners=owners,
            actor_label=actor_label(automation),
        )
        return _results(changes, {lead: f"Assigned to {active[owners[lead]]}." for lead in owners})

    # --- preview -------------------------------------------------------------------------------

    async def preview(
        self,
        spec: Spec,
        *,
        active: bool,
        activated_at: datetime | None,
        actions: Sequence[Mapping[str, Any]],
        viewer_id: uuid.UUID,
        see_all: bool,
        see_own: bool,
    ) -> PreviewOut:
        """Who the next run would act on if it ran now (as if switched on now when it is off),
        and what its messages would do. The same queries as a run; nothing is written."""
        already = 0
        last_7_days: int | None = None
        picked: list[tuple[uuid.UUID, str]] = []
        if spec.trigger_type in STATE_TRIGGERS:
            source = await self.repo.states(spec)
            if source is not None:
                pending = self.repo.pending(source, spec.automation_id)
                if active or spec.include_existing:
                    picked = await self.repo.batch(pending, PER_RUN + 1)
                else:
                    already = await self.repo.count(pending)
        else:
            now = await self.repo.database_now()
            since: datetime | None = None
            if active and activated_at is not None:
                since = activated_at
            elif spec.trigger_type == "site_visit_upcoming":
                since = now  # visits coming up are caught as soon as it is switched on
            # Otherwise nothing yet: an event trigger only acts on what happens once it is on.
            events = self.repo.events(spec, since) if since is not None else None
            if events is not None:
                picked = await self.repo.batch(
                    self.repo.pending(events, spec.automation_id), PER_RUN + 1
                )
            if spec.trigger_type != "site_visit_upcoming":
                window = self.repo.events(spec, now - timedelta(days=7))
                if window is not None:
                    matching = None
                    if spec.conditions:
                        matching = await matching_lead_ids(
                            self.session, spec.org, spec.project, spec.conditions
                        )
                    last_7_days = await self.repo.count(window, matching=matching)
        lead_ids = [lead for lead, _ in picked]
        if spec.conditions and spec.trigger_type not in STATE_TRIGGERS:
            matched = await leads_matching(
                self.session, spec.org, spec.project, spec.conditions, lead_ids
            )
            lead_ids = [lead for lead in lead_ids if lead in matched]
        more = len(lead_ids) > PER_RUN
        lead_ids = lead_ids[:PER_RUN]
        labels = await self.repo.lead_labels(
            spec.org,
            lead_ids[:PREVIEW_LEADS],
            viewer_id=viewer_id,
            see_all=see_all,
            see_own=see_own,
        )
        return PreviewOut(
            count=len(lead_ids),
            more=more,
            already_matching=already,
            last_7_days=last_7_days,
            leads=[
                PreviewLead(lead_id=lead, lead_number=labels[lead][0], lead_name=labels[lead][1])
                for lead in lead_ids[:PREVIEW_LEADS]
                if lead in labels
            ],
            actions=[await self._preview_action(spec, action, lead_ids) for action in actions],
        )

    async def _preview_action(
        self, spec: Spec, action: Mapping[str, Any], lead_ids: list[uuid.UUID]
    ) -> PreviewAction:
        kind = str(action.get("type"))
        if kind not in ("send_message", "ai_call"):
            return PreviewAction(type=kind, will_do=len(lead_ids), skipped=[])
        channel = str(action.get("channel", "call"))
        skips = await message_skip_reasons(
            self.session, org=spec.org, project=spec.project, channel=channel, lead_ids=lead_ids
        )
        return PreviewAction(
            type=kind,
            will_do=len(lead_ids) - sum(skips.values()),
            skipped=[
                SkipCount(reason=skip_text(reason, channel), count=n)
                for reason, n in skips.most_common()
            ],
        )
