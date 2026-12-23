"""Business rules and transaction boundaries (commit happens here, once per use case).

The engine records who decided what and moves a request along its levels. It never changes another
module's records: the module that asked for the approval reads the outcome through ``interface.py``
and applies it itself.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.foundation.interface import (
    ensure_team_role,
    team_role_exists,
    team_role_names,
    team_role_users,
)
from app.modules.hrms.interface import employee_briefs, employee_user_ids
from app.modules.notifications.interface import notify
from app.modules.projects.interface import project_exists
from app.modules.workflows import choices as c
from app.modules.workflows import models as m
from app.modules.workflows import schemas as s
from app.modules.workflows.hooks import Decision, fire_decision
from app.modules.workflows.repository import OPEN, WorkflowRepository

NUMBER_ATTEMPTS = 4
LINK = "/project-management/workflow"


def _now() -> datetime:
    return datetime.now(UTC)


def _plain(data: s.Input) -> dict[str, Any]:
    return {
        field: value.value if isinstance(value, StrEnum) else value
        for field, value in data.model_dump().items()
    }


class WorkflowService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = WorkflowRepository(session)

    async def _check_project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        if not await project_exists(self.session, organization_id, project_id):
            raise NotFoundError("Project not found.")

    async def _audit(
        self,
        auth: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str,
        target_type: str,
        target_id: uuid.UUID,
    ) -> None:
        await record_audit(
            self.session,
            auth,
            client,
            category="Organization",
            action=action,
            detail=detail,
            target_type=target_type,
            target_id=target_id,
        )

    async def _tell(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        users: set[uuid.UUID],
        *,
        title: str,
        body: str,
        key: str,
        actor_id: uuid.UUID | None,
    ) -> None:
        for user_id in users:
            await notify(
                self.session,
                organization_id=organization_id,
                user_id=user_id,
                kind="approval",
                title=title,
                body=body,
                link=LINK,
                project_id=project_id,
                dedupe_key=key,
                actor_id=actor_id,
            )

    # --- workflows ---------------------------------------------------------------------------

    async def _workflow_outs(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, rows: Sequence[m.ApprovalWorkflow]
    ) -> list[s.WorkflowOut]:
        levels = await self.repo.levels(organization_id, project_id)
        names = await team_role_names(self.session, organization_id, project_id)
        outs: list[s.WorkflowOut] = []
        for row in rows:
            own = [lv for lv in levels if lv.workflow_id == row.id]
            out = s.WorkflowOut.model_validate(row)
            out.levels = len(own)
            out.route = " → ".join(names.get(lv.approver_role_id, "?") for lv in own)
            if row.escalation_role_id:
                out.escalation_role_name = names.get(row.escalation_role_id)
            outs.append(out)
        return outs

    async def list_workflows(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        text: str | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[s.WorkflowOut], int]:
        await self._check_project(organization_id, project_id)
        rows, total = await self.repo.search_workflows(
            organization_id,
            project_id,
            text=text.strip() if text else None,
            status=status,
            limit=limit,
            offset=offset,
        )
        return await self._workflow_outs(organization_id, project_id, rows), total

    async def _check_workflow(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.WorkflowIn,
        *,
        row: m.ApprovalWorkflow | None,
    ) -> None:
        if data.escalation_role_id is not None and not await team_role_exists(
            self.session, organization_id, project_id, data.escalation_role_id
        ):
            raise UnprocessableError("The escalation role is not part of this project's team.")
        taken = await self.repo.workflow_of_subject(
            organization_id,
            project_id,
            data.subject_type.value,
            except_id=row.id if row else None,
        )
        if taken is not None:
            label = c.SUBJECT_LABELS[data.subject_type]
            raise UnprocessableError(f"This project already has a workflow for {label}.")
        if data.status == c.WorkflowStatus.ACTIVE:
            levels = await self.repo.levels(organization_id, project_id)
            if row is None or not any(lv.workflow_id == row.id for lv in levels):
                raise UnprocessableError(
                    "Add at least one approval level before making the workflow active. Save it "
                    "as a draft, add a level in Approval levels, then set it to Active."
                )

    async def create_workflow(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        data: s.WorkflowIn,
    ) -> s.WorkflowOut:
        org = auth.organization_id
        await self._check_project(org, project_id)
        await self._check_workflow(org, project_id, data, row=None)
        for _ in range(NUMBER_ATTEMPTS):
            number = await self.repo.next_number(m.ApprovalWorkflow, org, project_id)
            row = m.ApprovalWorkflow(
                organization_id=org, project_id=project_id, number=number, **_plain(data)
            )
            try:
                await self.repo.add(row)
                await self._audit(
                    auth, client, "Added approval workflow", row.name, "approval_workflow", row.id
                )
                await self.session.commit()
            except IntegrityError:
                await self.session.rollback()
                continue
            await self.session.refresh(row)
            return (await self._workflow_outs(org, project_id, [row]))[0]
        raise ConflictError("The workflow could not be added. Try again.")

    async def create_defaults(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID
    ) -> s.ReadinessOut:
        """Give billing batches and refunds an active workflow with one level, decided by the
        Project Manager, where the project has none. A workflow that exists is left as it is."""
        org = auth.organization_id
        await self._check_project(org, project_id)
        for _ in range(NUMBER_ATTEMPTS):
            taken = {w.subject_type for w in await self.repo.workflows(org, project_id)}
            missing = [kind for kind in c.DEFAULT_SUBJECTS if kind.value not in taken]
            if missing:
                try:
                    await self._add_defaults(auth, client, project_id, missing)
                    await self.session.commit()
                except IntegrityError:
                    # Someone added one of them, or the role, at the same moment: look again.
                    await self.session.rollback()
                    continue
            return await self._readiness(org, project_id, created=set(missing))
        raise ConflictError("The approval workflows could not be added. Try again.")

    async def _add_defaults(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        kinds: Sequence[c.SubjectType],
    ) -> None:
        org = auth.organization_id
        role_id = await ensure_team_role(self.session, auth, client, project_id, c.DEFAULT_APPROVER)
        for kind in kinds:
            label = c.SUBJECT_LABELS[kind]
            data = s.WorkflowIn(
                name=f"{label} approval",
                subject_type=kind,
                source_module="Finance",
                trigger_event=f"{label} submitted",
                status=c.WorkflowStatus.ACTIVE,
            )
            flow = m.ApprovalWorkflow(
                organization_id=org,
                project_id=project_id,
                number=await self.repo.next_number(m.ApprovalWorkflow, org, project_id),
                **_plain(data),
            )
            await self.repo.add(flow)
            await self._audit(
                auth, client, "Added approval workflow", flow.name, "approval_workflow", flow.id
            )
            step = s.LevelIn(
                workflow_id=flow.id,
                level_order=1,
                name=c.DEFAULT_APPROVER,
                approver_role_id=role_id,
            )
            level = m.ApprovalLevel(organization_id=org, project_id=project_id, **_plain(step))
            await self.repo.add(level)
            await self._audit(
                auth, client, "Added approval level", level.name, "approval_level", level.id
            )

    async def readiness(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.ReadinessOut:
        """Whether billing batches and refunds can be sent for approval, and if not, what to do."""
        await self._check_project(organization_id, project_id)
        return await self._readiness(organization_id, project_id, created=set())

    async def _readiness(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, *, created: set[c.SubjectType]
    ) -> s.ReadinessOut:
        flows = {w.subject_type: w for w in await self.repo.workflows(organization_id, project_id)}
        names = await team_role_names(self.session, organization_id, project_id)
        items: list[s.ReadinessItem] = []
        for kind, things in c.DEFAULT_SUBJECTS.items():
            flow = flows.get(kind.value)
            levels = await self._levels_of(organization_id, project_id, flow.id) if flow else []
            approvers: list[str] = []
            count = 0
            if levels:
                approvers = await self._approver_names(organization_id, levels[0], names)
                count = len(await self._level_users(organization_id, project_id, levels[0]))
            active = flow is not None and flow.status == c.WorkflowStatus.ACTIVE.value
            items.append(
                s.ReadinessItem(
                    subject_type=kind,
                    workflow_id=flow.id if flow else None,
                    workflow_status=c.WorkflowStatus(flow.status) if flow else None,
                    approver_roles=approvers,
                    approver_count=count,
                    ready=active and count > 0,
                    message=self._readiness_message(things, flow, approvers, count),
                    created=kind in created,
                )
            )
        return s.ReadinessOut(items=items)

    async def _approver_names(
        self, organization_id: uuid.UUID, level: m.ApprovalLevel, names: dict[uuid.UUID, str]
    ) -> list[str]:
        held = [r for r in (level.approver_role_id, level.alternate_role_id) if r is not None]
        found = [names.get(role_id, "?") for role_id in held]
        person = level.alternate_employee_id
        if person is not None:
            briefs = await employee_briefs(self.session, organization_id, {person})
            found += [brief.name for brief in briefs.values()]
        return found

    @staticmethod
    def _readiness_message(
        things: str, flow: m.ApprovalWorkflow | None, approvers: Sequence[str], count: int
    ) -> str | None:
        if flow is None:
            return (
                f"No approval workflow is set up for {things} yet. Add the default one, or make "
                "your own in Workflow & Approvals."
            )
        if not approvers:
            return (
                f"{flow.name} has no approval levels. Add a level to it in Workflow & Approvals, "
                "and make sure it is active."
            )
        if flow.status != c.WorkflowStatus.ACTIVE.value:
            return f"{flow.name} is still a draft. Set it to active in Workflow & Approvals."
        if count == 0:
            return (
                f"Nobody with a login can approve {things} yet. Add someone who has a login as "
                f"{approvers[0]} in Project Team."
            )
        if count == 1:
            return (
                f"Only one person can approve {things}, and nobody can approve their own request. "
                "If they also submit, add a second approver in Project Team."
            )
        return None

    async def _workflow(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, workflow_id: uuid.UUID
    ) -> m.ApprovalWorkflow:
        row = await self.repo.workflow(organization_id, project_id, workflow_id)
        if row is None:
            raise NotFoundError("This workflow was not found.")
        return row

    async def replace_workflow(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        workflow_id: uuid.UUID,
        data: s.WorkflowIn,
    ) -> s.WorkflowOut:
        org = auth.organization_id
        row = await self._workflow(org, project_id, workflow_id)
        await self._check_workflow(org, project_id, data, row=row)
        if data.subject_type.value != row.subject_type and await self.repo.requests_of_workflow(
            row.id
        ):
            raise ConflictError("This workflow already has requests, so it cannot change its kind.")
        for field, value in _plain(data).items():
            setattr(row, field, value)
        await self._audit(
            auth, client, "Changed approval workflow", row.name, "approval_workflow", row.id
        )
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._workflow_outs(org, project_id, [row]))[0]

    async def delete_workflow(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        workflow_id: uuid.UUID,
    ) -> None:
        org = auth.organization_id
        row = await self._workflow(org, project_id, workflow_id)
        if await self.repo.requests_of_workflow(row.id):
            raise ConflictError(
                "This workflow has requests, which are kept as the record. Set it to draft instead."
            )
        await self._audit(
            auth, client, "Removed approval workflow", row.name, "approval_workflow", row.id
        )
        await self.repo.delete(row)
        await self.session.commit()

    # --- levels ------------------------------------------------------------------------------

    async def _level_outs(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, rows: Sequence[m.ApprovalLevel]
    ) -> list[s.LevelOut]:
        workflows = {w.id: w for w in await self.repo.workflows(organization_id, project_id)}
        names = await team_role_names(self.session, organization_id, project_id)
        people = await employee_briefs(
            self.session,
            organization_id,
            {r.alternate_employee_id for r in rows if r.alternate_employee_id},
        )
        outs: list[s.LevelOut] = []
        for row in rows:
            out = s.LevelOut.model_validate(row)
            flow = workflows.get(row.workflow_id)
            if flow is not None:
                out.workflow_name = flow.name
                out.workflow_code = s.WorkflowOut.model_validate(flow).code
                out.status = c.WorkflowStatus(flow.status)
            out.approver_name = names.get(row.approver_role_id)
            if row.alternate_role_id:
                out.alternate_name = names.get(row.alternate_role_id)
            elif row.alternate_employee_id and row.alternate_employee_id in people:
                out.alternate_name = people[row.alternate_employee_id].name
            outs.append(out)
        return outs

    async def list_levels(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        text: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[s.LevelOut], int]:
        await self._check_project(organization_id, project_id)
        flows = {w.id: w for w in await self.repo.workflows(organization_id, project_id)}

        def position(level: m.ApprovalLevel) -> tuple[int, int]:
            flow = flows.get(level.workflow_id)
            return (flow.number if flow else 0, level.level_order)

        rows = sorted(await self.repo.levels(organization_id, project_id), key=position)
        outs = await self._level_outs(organization_id, project_id, rows)
        if text and text.strip():
            needle = text.strip().lower()
            outs = [
                o
                for o in outs
                if needle
                in " ".join(
                    [o.name, o.workflow_name or "", o.approver_name or "", o.condition or ""]
                ).lower()
            ]
        return outs[offset : offset + limit], len(outs)

    async def _check_level(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        data: s.LevelIn,
        *,
        row: m.ApprovalLevel | None,
    ) -> None:
        flow = await self.repo.workflow(organization_id, project_id, data.workflow_id)
        if flow is None:
            raise UnprocessableError("That workflow is not part of this project.")
        if await self.repo.open_request_of(organization_id, project_id, flow.id):
            raise ConflictError("Finish or cancel the open request first: its route is in use.")
        for role_id in (data.approver_role_id, data.alternate_role_id):
            if role_id is not None and not await team_role_exists(
                self.session, organization_id, project_id, role_id
            ):
                raise UnprocessableError("A role you chose is not part of this project's team.")
        if data.alternate_role_id == data.approver_role_id:
            raise UnprocessableError("The alternate approver must be a different role.")
        if data.alternate_employee_id is not None:
            await self._check_alternate_person(organization_id, data)
        if await self.repo.level_taken(
            data.workflow_id, data.level_order, except_id=row.id if row else None
        ):
            raise UnprocessableError(f"This workflow already has a level {data.level_order}.")

    async def _check_alternate_person(self, organization_id: uuid.UUID, data: s.LevelIn) -> None:
        """A named alternate must be a current employee with a login, and replaces the alternate
        role rather than adding to it."""
        employee_id = data.alternate_employee_id
        if employee_id is None:
            return
        if data.alternate_role_id is not None:
            raise UnprocessableError("Choose an alternate role or a person, not both.")
        person = (await employee_briefs(self.session, organization_id, {employee_id})).get(
            employee_id
        )
        if person is None or not person.active:
            raise UnprocessableError("That employee was not found, or has left.")
        if employee_id not in await employee_user_ids(self.session, organization_id, {employee_id}):
            raise UnprocessableError(f"{person.name} has no login, so cannot approve requests.")

    async def create_level(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        data: s.LevelIn,
    ) -> s.LevelOut:
        org = auth.organization_id
        await self._check_project(org, project_id)
        await self._check_level(org, project_id, data, row=None)
        row = m.ApprovalLevel(organization_id=org, project_id=project_id, **_plain(data))
        await self.repo.add(row)
        await self._audit(auth, client, "Added approval level", row.name, "approval_level", row.id)
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._level_outs(org, project_id, [row]))[0]

    async def _level(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, level_id: uuid.UUID
    ) -> m.ApprovalLevel:
        row = await self.repo.level(organization_id, project_id, level_id)
        if row is None:
            raise NotFoundError("This level was not found.")
        return row

    async def replace_level(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        level_id: uuid.UUID,
        data: s.LevelIn,
    ) -> s.LevelOut:
        org = auth.organization_id
        row = await self._level(org, project_id, level_id)
        if data.workflow_id != row.workflow_id:
            raise UnprocessableError("A level cannot move to another workflow.")
        await self._check_level(org, project_id, data, row=row)
        for field, value in _plain(data).items():
            setattr(row, field, value)
        await self._audit(
            auth, client, "Changed approval level", row.name, "approval_level", row.id
        )
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._level_outs(org, project_id, [row]))[0]

    async def delete_level(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        level_id: uuid.UUID,
    ) -> None:
        org = auth.organization_id
        row = await self._level(org, project_id, level_id)
        flow = await self._workflow(org, project_id, row.workflow_id)
        # Planning records (plans, billing batches, refunds) are approved one by one, so several
        # requests of their workflow can be open at once. Everything else keeps one at a time.
        if flow.subject_type not in c.PLANNING_SUBJECTS and await self.repo.open_request_of(
            org, project_id, flow.id
        ):
            raise ConflictError("Finish or cancel the open request first: its route is in use.")
        others = [
            lv
            for lv in await self.repo.levels(org, project_id)
            if lv.workflow_id == flow.id and lv.id != row.id
        ]
        if flow.status == c.WorkflowStatus.ACTIVE.value and not others:
            raise ConflictError(
                "An active workflow needs at least one level. Set the workflow to draft first."
            )
        await self._audit(
            auth, client, "Removed approval level", row.name, "approval_level", row.id
        )
        await self.repo.delete(row)
        await self.session.commit()

    # --- requests ----------------------------------------------------------------------------

    async def _request_outs(
        self,
        user_id: uuid.UUID,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        rows: Sequence[m.ApprovalRequest],
    ) -> list[s.RequestOut]:
        flows = {w.id: w for w in await self.repo.workflows(organization_id, project_id)}
        levels: dict[tuple[uuid.UUID, int], m.ApprovalLevel] = {
            (lv.workflow_id, lv.level_order): lv
            for lv in await self.repo.levels(organization_id, project_id)
        }
        names = await team_role_names(self.session, organization_id, project_id)
        roles: set[uuid.UUID] = set()
        for row in rows:
            level = levels.get((row.workflow_id, row.current_level or 0))
            if row.status == c.RequestStatus.PENDING.value and level is not None:
                roles.add(level.approver_role_id)
                if level.alternate_role_id:
                    roles.add(level.alternate_role_id)
        users = await team_role_users(self.session, organization_id, project_id, roles)
        alternates = {
            lv.alternate_employee_id
            for lv in levels.values()
            if lv.alternate_employee_id is not None
        }
        alternate_names = await employee_briefs(self.session, organization_id, alternates)
        alternate_logins = await employee_user_ids(self.session, organization_id, alternates)
        now = _now()
        outs: list[s.RequestOut] = []
        for row in rows:
            out = s.RequestOut.model_validate(row)
            flow = flows.get(row.workflow_id)
            out.workflow_name = flow.name if flow else None
            level = levels.get((row.workflow_id, row.current_level or 0))
            if row.status == c.RequestStatus.PENDING.value and level is not None:
                out.level_name = f"L{level.level_order} • {level.name}"
                held = [level.approver_role_id]
                if level.alternate_role_id:
                    held.append(level.alternate_role_id)
                out.approvers = [names.get(role_id, "?") for role_id in held]
                eligible: set[uuid.UUID] = set()
                for role_id in held:
                    eligible |= users.get(role_id, set())
                person = level.alternate_employee_id
                if person is not None:
                    if person in alternate_names:
                        out.approvers.append(alternate_names[person].name)
                    if person in alternate_logins:
                        eligible.add(alternate_logins[person])
                out.can_decide = user_id in eligible and user_id != row.submitted_by
                out.overdue = row.due_at is not None and row.due_at < now
            mine = row.submitted_by == user_id
            out.can_resubmit = mine and row.status == c.RequestStatus.RETURNED.value
            out.can_cancel = mine and row.status in OPEN
            outs.append(out)
        return outs

    async def list_requests(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        everyone: bool,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[s.RequestOut], int]:
        org = auth.organization_id
        await self._check_project(org, project_id)
        rows = await self.repo.requests(org, project_id, status)
        outs = await self._request_outs(auth.actor_id, org, project_id, rows)
        if not everyone:
            sent = {r.id for r in rows if r.submitted_by == auth.actor_id}
            outs = [o for o in outs if o.can_decide or o.id in sent]
        return outs[offset : offset + limit], len(outs)

    async def _request(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, request_id: uuid.UUID
    ) -> m.ApprovalRequest:
        row = await self.repo.request(organization_id, project_id, request_id)
        if row is None:
            raise NotFoundError("This request was not found.")
        return row

    async def _levels_of(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, workflow_id: uuid.UUID
    ) -> list[m.ApprovalLevel]:
        return sorted(
            (
                lv
                for lv in await self.repo.levels(organization_id, project_id)
                if lv.workflow_id == workflow_id
            ),
            key=lambda lv: lv.level_order,
        )

    async def _level_users(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, level: m.ApprovalLevel
    ) -> set[uuid.UUID]:
        held = {level.approver_role_id}
        if level.alternate_role_id:
            held.add(level.alternate_role_id)
        users = await team_role_users(self.session, organization_id, project_id, held)
        found: set[uuid.UUID] = set().union(*users.values()) if users else set()
        if level.alternate_employee_id is not None:
            logins = await employee_user_ids(
                self.session, organization_id, {level.alternate_employee_id}
            )
            found |= set(logins.values())
        return found

    def _action(
        self,
        row: m.ApprovalRequest,
        kind: c.ActionKind,
        auth: AuthContext | None,
        level: int | None,
        comment: str | None,
    ) -> m.ApprovalAction:
        return m.ApprovalAction(
            organization_id=row.organization_id,
            request_id=row.id,
            kind=kind.value,
            level_order=level,
            actor_id=auth.actor_id if auth else None,
            actor_name=auth.actor_label if auth else "System",
            comment=comment,
        )

    async def _enter_level(
        self,
        row: m.ApprovalRequest,
        flow: m.ApprovalWorkflow,
        level: m.ApprovalLevel,
        actor_id: uuid.UUID | None,
    ) -> None:
        """Put the request in front of a level: start its clock and tell the people who decide."""
        hours = level.escalation_hours or flow.sla_hours
        row.current_level = level.level_order
        row.due_at = _now() + timedelta(hours=hours)
        row.escalated_at = None
        users = await self._level_users(row.organization_id, row.project_id, level)
        await self._tell(
            row.organization_id,
            row.project_id,
            users,
            title=f"Approval needed: {flow.name}",
            body=f"{row.reference} · {level.name}",
            key=f"approval:{row.id}:{level.level_order}:{int(_now().timestamp())}",
            actor_id=actor_id,
        )

    async def submit(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        data: s.RequestIn,
        *,
        commit: bool = True,
        by_hand: bool = False,
    ) -> s.RequestOut:
        """``commit=False`` leaves the transaction to the caller, who saves the request together
        with what it approves (planning records). ``by_hand`` is a request sent from Workflow &
        Approvals rather than by the module that owns the subject."""
        org = auth.organization_id
        await self._check_project(org, project_id)
        flow = await self._workflow(org, project_id, data.workflow_id)
        if by_hand and flow.subject_type == c.SubjectType.PROJECT_ACTIVATION.value:
            # Readiness checks every mandatory gate before it asks; a request sent by hand would
            # skip that check and let the project be approved before it is ready.
            raise UnprocessableError(
                "Request the project's activation from Readiness & Activation. It checks that "
                "every mandatory gate is clear before it asks for approval."
            )
        if flow.status != c.WorkflowStatus.ACTIVE.value:
            raise UnprocessableError("This workflow is a draft. Make it active before using it.")
        levels = await self._levels_of(org, project_id, flow.id)
        if not levels:
            raise UnprocessableError("This workflow has no approval levels.")
        # Planning records are approved one by one: several requests of their workflow may be open.
        if flow.subject_type not in c.PLANNING_SUBJECTS and await self.repo.open_request_of(
            org, project_id, flow.id
        ):
            raise ConflictError(f"There is already an open request for {flow.name}.")
        if not await self._level_users(org, project_id, levels[0]):
            raise UnprocessableError(
                f"Nobody with a login holds the approver role of level 1 ({levels[0].name}) yet. "
                "Assign someone to it in Project Team first."
            )
        for _ in range(NUMBER_ATTEMPTS):
            row = m.ApprovalRequest(
                organization_id=org,
                project_id=project_id,
                number=await self.repo.next_number(m.ApprovalRequest, org, project_id),
                workflow_id=flow.id,
                subject_type=flow.subject_type,
                reference=data.reference,
                note=data.note,
                status=c.RequestStatus.PENDING.value,
                submitted_by=auth.actor_id,
                submitted_by_name=auth.actor_label,
                submitted_at=_now(),
            )
            try:
                await self.repo.add(row)
            except IntegrityError:
                await self.session.rollback()
                continue
            await self.repo.add(self._action(row, c.ActionKind.SUBMITTED, auth, None, data.note))
            await self._enter_level(row, flow, levels[0], auth.actor_id)
            await self._audit(
                auth,
                client,
                "Submitted for approval",
                f"{flow.name}: {row.reference}",
                "approval_request",
                row.id,
            )
            if commit:
                await self.session.commit()
            else:
                await self.session.flush()
            await self.session.refresh(row)
            return (await self._request_outs(auth.actor_id, org, project_id, [row]))[0]
        raise ConflictError("The request could not be added. Try again.")

    async def decide(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        request_id: uuid.UUID,
        kind: c.ActionKind,
        comment: str | None,
        *,
        commit: bool = True,
    ) -> s.RequestOut:
        """Approve, return for correction or reject the request at its current level."""
        org = auth.organization_id
        row = await self._request(org, project_id, request_id)
        if row.status != c.RequestStatus.PENDING.value or row.current_level is None:
            raise ConflictError("This request is not waiting for a decision.")
        flow = await self._workflow(org, project_id, row.workflow_id)
        levels = await self._levels_of(org, project_id, flow.id)
        level = next((lv for lv in levels if lv.level_order == row.current_level), None)
        if level is None:
            raise ConflictError("The level this request is at no longer exists.")
        if row.submitted_by == auth.actor_id:
            raise ForbiddenError("You cannot decide your own request.")
        if auth.actor_id not in await self._level_users(org, project_id, level):
            raise ForbiddenError(f"Only the people holding the role for {level.name} can decide.")
        needs_comment = kind != c.ActionKind.APPROVED or level.comment_required
        if needs_comment and not comment:
            raise UnprocessableError("Add a comment to go with this decision.")
        if kind == c.ActionKind.RETURNED and not flow.return_for_correction:
            raise UnprocessableError("This workflow does not allow returning a request.")

        self.session.add(self._action(row, kind, auth, level.level_order, comment))
        title = f"{flow.name}: {row.reference}"
        if kind == c.ActionKind.APPROVED:
            later = next((lv for lv in levels if lv.level_order > level.level_order), None)
            if later is not None:
                await self._enter_level(row, flow, later, auth.actor_id)
            else:
                row.status = c.RequestStatus.APPROVED.value
                row.current_level = None
                row.due_at = None
                row.decided_at = _now()
        else:
            row.status = (
                c.RequestStatus.RETURNED.value
                if kind == c.ActionKind.RETURNED
                else c.RequestStatus.REJECTED.value
            )
            row.current_level = None
            row.due_at = None
            if kind == c.ActionKind.REJECTED:
                row.decided_at = _now()
        if row.submitted_by is not None and row.status != c.RequestStatus.PENDING.value:
            words = {"approved": "approved", "returned": "returned for correction"}
            await self._tell(
                org,
                project_id,
                {row.submitted_by},
                title=f"Your request was {words.get(row.status, 'rejected')}",
                body=title,
                key=f"approval-result:{row.id}:{row.status}:{int(_now().timestamp())}",
                actor_id=auth.actor_id,
            )
        await self._audit(
            auth,
            client,
            f"{kind.value.capitalize()} approval request",
            title,
            "approval_request",
            row.id,
        )
        await fire_decision(
            self.session,
            auth,
            client,
            Decision(
                organization_id=org,
                project_id=project_id,
                request_id=row.id,
                subject_type=row.subject_type,
                status=row.status,
                comment=comment,
            ),
        )
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        await self.session.refresh(row)
        return (await self._request_outs(auth.actor_id, org, project_id, [row]))[0]

    async def resubmit(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        request_id: uuid.UUID,
        comment: str | None,
    ) -> s.RequestOut:
        org = auth.organization_id
        row = await self._request(org, project_id, request_id)
        if row.submitted_by != auth.actor_id:
            raise ForbiddenError("Only the person who sent the request can send it again.")
        if row.status != c.RequestStatus.RETURNED.value:
            raise ConflictError("Only a request that was returned can be sent again.")
        flow = await self._workflow(org, project_id, row.workflow_id)
        levels = await self._levels_of(org, project_id, flow.id)
        if flow.status != c.WorkflowStatus.ACTIVE.value or not levels:
            raise UnprocessableError("This workflow is not active any more.")
        if not await self._level_users(org, project_id, levels[0]):
            raise UnprocessableError("Nobody with a login holds the approver role of level 1 yet.")
        row.status = c.RequestStatus.PENDING.value
        self.session.add(self._action(row, c.ActionKind.RESUBMITTED, auth, None, comment))
        await self._enter_level(row, flow, levels[0], auth.actor_id)
        await self._audit(
            auth,
            client,
            "Sent approval request again",
            f"{flow.name}: {row.reference}",
            "approval_request",
            row.id,
        )
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._request_outs(auth.actor_id, org, project_id, [row]))[0]

    async def cancel(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        request_id: uuid.UUID,
        comment: str | None,
    ) -> s.RequestOut:
        org = auth.organization_id
        row = await self._request(org, project_id, request_id)
        if row.submitted_by != auth.actor_id:
            raise ForbiddenError("Only the person who sent the request can cancel it.")
        if row.status not in OPEN:
            raise ConflictError("This request is already closed.")
        row.status = c.RequestStatus.CANCELLED.value
        row.current_level = None
        row.due_at = None
        row.decided_at = _now()
        self.session.add(self._action(row, c.ActionKind.CANCELLED, auth, None, comment))
        await self._audit(
            auth, client, "Cancelled approval request", row.reference, "approval_request", row.id
        )
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._request_outs(auth.actor_id, org, project_id, [row]))[0]

    async def actions(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        request_id: uuid.UUID,
        *,
        everyone: bool,
    ) -> list[s.ActionOut]:
        org = auth.organization_id
        row = await self._request(org, project_id, request_id)
        history = await self.repo.actions(org, row.id)
        shown = everyone or row.submitted_by == auth.actor_id
        if not shown:
            out = (await self._request_outs(auth.actor_id, org, project_id, [row]))[0]
            shown = out.can_decide or any(a.actor_id == auth.actor_id for a in history)
        if not shown:
            raise ForbiddenError
        return [s.ActionOut.model_validate(a) for a in history]

    # --- the summary -------------------------------------------------------------------------

    async def summary(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.WorkflowSummary:
        await self._check_project(organization_id, project_id)
        flows = await self.repo.workflows(organization_id, project_id)
        with_levels = {lv.workflow_id for lv in await self.repo.levels(organization_id, project_id)}
        ready = {w.subject_type for w in flows if w.status == "active" and w.id in with_levels}
        missing = [c.SUBJECT_LABELS[kind] for kind in c.SETUP_SUBJECTS if kind.value not in ready]
        pending = [
            r
            for r in await self.repo.requests(organization_id, project_id)
            if r.status == c.RequestStatus.PENDING.value
        ]
        now = _now()
        status: s.PageStatus = (
            "not_started" if not flows else "complete" if not missing else "in_progress"
        )
        return s.WorkflowSummary(
            status=status,
            workflows=len(flows),
            active_workflows=sum(1 for w in flows if w.status == "active"),
            draft_workflows=sum(1 for w in flows if w.status == "draft"),
            escalation_sla_hours=min((w.sla_hours for w in flows), default=None),
            required_workflows=len(c.SETUP_SUBJECTS),
            missing=missing,
            pending_requests=len(pending),
            overdue_requests=sum(1 for r in pending if r.due_at is not None and r.due_at < now),
        )


async def escalate_overdue(session: AsyncSession) -> int:
    """For the scheduled job: tell the escalation role (or, with none, the approvers again) about
    each request that has waited past its time, once per level. Returns how many were escalated."""
    service = WorkflowService(session)
    repo = service.repo
    count = 0
    for row in await repo.overdue(_now()):
        flow = await repo.workflow(row.organization_id, row.project_id, row.workflow_id)
        if flow is None or row.current_level is None:
            continue
        levels = await service._levels_of(row.organization_id, row.project_id, flow.id)
        level = next((lv for lv in levels if lv.level_order == row.current_level), None)
        if level is None:
            continue
        if flow.escalation_role_id is not None:
            held = await team_role_users(
                session, row.organization_id, row.project_id, {flow.escalation_role_id}
            )
            users = held.get(flow.escalation_role_id, set())
        else:
            users = await service._level_users(row.organization_id, row.project_id, level)
        await service._tell(
            row.organization_id,
            row.project_id,
            users,
            title=f"Approval overdue: {flow.name}",
            body=f"{row.reference} has waited past {flow.sla_hours} hours at {level.name}",
            key=f"approval-overdue:{row.id}:{level.level_order}",
            actor_id=None,
        )
        row.escalated_at = _now()
        session.add(service._action(row, c.ActionKind.ESCALATED, None, level.level_order, None))
        count += 1
    await session.commit()
    return count
