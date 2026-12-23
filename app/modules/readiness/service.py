"""Business rules and transaction boundaries (commit happens here, once per use case).

A gate is read from the project every time, so it can never say something the records do not. The
project is activated only when every mandatory gate passes AND the activation workflow has been
approved; the approval itself is the workflow engine's, this module applies its outcome.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.foundation.interface import foundation_summary
from app.modules.foundation.schemas import FoundationSummary
from app.modules.projects.interface import (
    activate_project,
    project_created_at,
    project_status,
)
from app.modules.readiness import choices as c
from app.modules.readiness import models as m
from app.modules.readiness import schemas as s
from app.modules.readiness.gates import BY_KEY, GATES, Gate
from app.modules.workflows.choices import SUBJECT_LABELS, SubjectType
from app.modules.workflows.interface import (
    RequestFacts,
    latest_request,
    submit_request,
    usable_workflow_id_for,
    workflow_id_for,
)

ACTIVATION = SubjectType.PROJECT_ACTIVATION


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class ReadinessService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _status(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> tuple[str, str]:
        found = await project_status(self.session, organization_id, project_id)
        if found is None:
            raise NotFoundError("Project not found.")
        return found

    async def _states(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> dict[str, m.GateState]:
        rows = await self.session.scalars(
            select(m.GateState).where(
                m.GateState.organization_id == organization_id, m.GateState.project_id == project_id
            )
        )
        return {row.gate_key: row for row in rows}

    # --- the gates ---------------------------------------------------------------------------

    def _computed(self, gate: Gate, f: FoundationSummary) -> tuple[bool, str]:
        match gate.key:
            case "general":
                if f.general.missing:
                    return False, "Still to fill in: " + ", ".join(f.general.missing[:3]) + "."
                return True, "All the required details are filled in."
            case "land":
                if f.land.parcels == 0:
                    return False, "Add the land parcels."
                if f.land.unreconciled_parcels > 0:
                    n = _plural(f.land.unreconciled_parcels, "parcel", "parcels")
                    return False, f"{n} whose owners' shares do not add up to 100%."
                return f.land.status == "complete", f"{f.land.parcels} parcels, owners reconciled."
            case "approvals":
                done = f"{f.approvals.approved} of {f.approvals.applicable} approved."
                if f.approvals.applicable == 0:
                    return False, "Add the approvals this project needs."
                return f.approvals.status == "complete", done
            case "inventory":
                a = f.area
                if a.towers == 0:
                    return False, "Add the towers of the project."
                if a.flats == 0:
                    return False, "No flats set up yet."
                if a.approved_towers < a.towers:
                    n = _plural(a.towers - a.approved_towers, "tower", "towers")
                    return False, f"{n} still in draft."
                return True, f"{_plural(a.towers, 'tower', 'towers')} · {a.flats} flats."
            case "team":
                t = f.team
                if t.status == "complete":
                    return True, f"{t.filled_roles} of {t.required_roles} required roles filled."
                if t.roles == 0:
                    return False, "Add the roles the project needs."
                if t.vacant_roles:
                    return False, "Still to fill: " + ", ".join(t.vacant_roles[:3]) + "."
                return False, "The responsibility matrix is not covered by people yet."
        return False, ""

    async def _approval(
        self, gate: Gate, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> tuple[bool, str, str | None, bool]:
        """(cleared, detail, evidence, under review) of a gate that an approval clears."""
        if gate.subject is None:
            raise UnprocessableError("This gate is not cleared by an approval.")
        label = SUBJECT_LABELS[gate.subject]
        latest: RequestFacts | None = await latest_request(
            self.session, organization_id, project_id, gate.subject
        )
        if latest is None:
            here = (self.session, organization_id, project_id, gate.subject)
            if await usable_workflow_id_for(*here):
                return False, "Send it for approval in Workflow & Approvals.", None, False
            if await workflow_id_for(*here):
                draft = f"Make the {label} workflow active, with at least one approval level."
                return False, draft, None, False
            return False, f"Set up the {label} workflow first.", None, False
        words = {
            "approved": f"Approved ({latest.code}).",
            "pending": f"Waiting for approval ({latest.code}).",
            "returned": f"Returned for correction ({latest.code}).",
            "rejected": f"Rejected ({latest.code}). Send it again.",
            "cancelled": f"Cancelled ({latest.code}). Send it again.",
        }
        return (
            latest.status == "approved",
            words.get(latest.status, latest.status),
            latest.code,
            latest.status == "pending",
        )

    async def _gates(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> list[s.GateOut]:
        found = await foundation_summary(self.session, organization_id, project_id)
        states = await self._states(organization_id, project_id)
        added = sorted(
            (st for st in states.values() if st.custom), key=lambda st: (st.created_at, st.id)
        )
        entries: list[tuple[Gate, m.GateState | None]] = [(g, states.get(g.key)) for g in GATES]
        for position, st in enumerate(added, start=len(GATES) + 1):
            gate = Gate(st.gate_key, position, st.title or "Gate", "Unassigned", c.GateKind.MANUAL)
            entries.append((gate, st))
        out: list[s.GateOut] = []
        for gate, state in entries:
            evidence = state.evidence if state else None
            review = False
            if gate.kind == c.GateKind.COMPUTED:
                cleared, detail = self._computed(gate, found)
            elif gate.kind == c.GateKind.APPROVAL:
                cleared, detail, code, review = await self._approval(
                    gate, organization_id, project_id
                )
                evidence = evidence or code
            else:
                cleared = bool(state and state.attested)
                detail = (
                    f"Attested by {state.attested_by_name}."
                    if state and state.attested
                    else "Not attested yet."
                )
            out.append(
                s.GateOut(
                    key=gate.key,
                    code=f"GATE-{gate.number:02d}",
                    title=gate.title,
                    kind=gate.kind,
                    responsible=(state.responsible if state and state.responsible else None)
                    or gate.responsible,
                    verifier=state.verifier if state else None,
                    custom=bool(state and state.custom),
                    mandatory=state.mandatory if state else True,
                    status="complete" if cleared else "under_review" if review else "pending",
                    cleared=cleared,
                    detail=detail,
                    evidence=evidence,
                    due_date=state.due_date if state else None,
                    notes=state.notes if state else None,
                    attested=bool(state and state.attested),
                    can_attest=gate.kind == c.GateKind.MANUAL,
                )
            )
        return out

    # --- the whole picture -------------------------------------------------------------------

    async def readiness(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> s.ReadinessOut:
        name, status = await self._status(organization_id, project_id)
        gates = await self._gates(organization_id, project_id)
        mandatory = [g for g in gates if g.mandatory]
        cleared = [g for g in mandatory if g.cleared]
        ready = len(cleared) == len(mandatory)
        latest = await latest_request(self.session, organization_id, project_id, ACTIVATION)
        workflow = await usable_workflow_id_for(
            self.session, organization_id, project_id, ACTIVATION
        )
        planning = status == "planning"

        blocked: str | None = None
        if not planning:
            blocked = f"{name} is {status}."
        elif not ready:
            open_gates = _plural(len(mandatory) - len(cleared), "mandatory gate", "mandatory gates")
            blocked = f"{open_gates} still open."
        elif latest is not None and latest.status == "pending":
            blocked = f"Waiting for the activation approval ({latest.code})."
        elif latest is not None and latest.status == "returned":
            blocked = (
                f"Returned for correction ({latest.code}). Send it again from Workflow & Approvals."
            )
        elif (latest is None or latest.status in ("rejected", "cancelled")) and workflow is None:
            blocked = (
                f"Set up the {SUBJECT_LABELS[ACTIVATION]} workflow, with a level and an "
                "active status, in Workflow & Approvals."
            )
        can_activate = planning and ready and latest is not None and latest.status == "approved"
        can_request = (
            planning
            and ready
            and workflow is not None
            and (latest is None or latest.status in ("rejected", "cancelled"))
        )
        return s.ReadinessOut(
            gates=gates,
            mandatory=len(mandatory),
            cleared=len(cleared),
            activation=s.ActivationOut(
                project_status=status,
                blocked_by=blocked,
                request_code=latest.code if latest else None,
                request_status=latest.status if latest else None,
                can_request=can_request,
                can_activate=can_activate,
                activated=status == "active",
            ),
        )

    async def summary(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> s.ReadinessSummary:
        _, status = await self._status(organization_id, project_id)
        gates = await self._gates(organization_id, project_id)
        mandatory = [g for g in gates if g.mandatory]
        cleared = [g for g in mandatory if g.cleared]
        activated = status == "active"
        page: s.PageStatus = (
            "complete"
            if activated
            else "in_progress"
            if any(g.cleared for g in gates)
            else "not_started"
        )
        return s.ReadinessSummary(
            status=page,
            gates=len(gates),
            mandatory=len(mandatory),
            cleared=len(cleared),
            open_gates=[g.title for g in mandatory if not g.cleared],
            activated=activated,
        )

    # --- changes -----------------------------------------------------------------------------

    def _event(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        kind: c.EventKind,
        summary: str,
        *,
        decision: str | None = None,
        status: c.EventStatus | None = None,
        notes: str | None = None,
        evidence: str | None = None,
    ) -> m.ActivationEvent:
        return m.ActivationEvent(
            organization_id=auth.organization_id,
            project_id=project_id,
            kind=kind.value,
            summary=summary[:300],
            decision=decision,
            status=status.value if status else None,
            notes=notes,
            evidence=evidence,
            actor_id=auth.actor_id,
            actor_name=auth.actor_label,
        )

    async def _audit(
        self,
        auth: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str,
        target_type: str,
        target_id: uuid.UUID | None,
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

    def _apply(self, state: m.GateState, data: s.GateStateIn) -> None:
        state.mandatory = data.mandatory
        state.responsible = data.responsible
        state.verifier = data.verifier
        state.due_date = data.due_date
        state.evidence = data.evidence
        state.notes = data.notes

    def _attest(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        state: m.GateState,
        title: str,
        want: bool,
    ) -> None:
        """Attest or withdraw a manual gate, writing the change into the history."""
        if want and not state.attested:
            state.attested, state.attested_by_name = True, auth.actor_label
            state.attested_at = datetime.now(UTC)
            self.session.add(
                self._event(
                    auth,
                    project_id,
                    c.EventKind.ATTESTED,
                    f"{title}: attested",
                    decision="Attested",
                    status=c.EventStatus.COMPLETE,
                    evidence=state.evidence,
                )
            )
        elif not want and state.attested:
            state.attested, state.attested_by_name, state.attested_at = False, None, None
            self.session.add(
                self._event(
                    auth,
                    project_id,
                    c.EventKind.WITHDRAWN,
                    f"{title}: withdrawn",
                    decision="Withdrawn",
                    status=c.EventStatus.PENDING,
                )
            )

    async def set_gate(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        key: str,
        data: s.GateStateIn,
    ) -> s.GateOut:
        org = auth.organization_id
        await self._status(org, project_id)
        state = (await self._states(org, project_id)).get(key)
        gate = BY_KEY.get(key)
        if gate is None and not (state and state.custom):
            raise NotFoundError("This gate was not found.")
        manual = gate is None or gate.kind == c.GateKind.MANUAL
        title = gate.title if gate else str((state.title if state else None) or "Gate")
        if data.attested and not manual:
            raise UnprocessableError("This gate clears itself from the project's records.")
        if data.attested and not data.evidence:
            raise UnprocessableError("Add the evidence before attesting this gate.")
        if state is None:
            state = m.GateState(organization_id=org, project_id=project_id, gate_key=key)
            self.session.add(state)
        if gate is None and data.title:
            state.title = title = data.title
        self._apply(state, data)
        self._attest(auth, project_id, state, title, data.attested)
        await self._audit(auth, client, "Changed readiness gate", title, "readiness_gate", None)
        await self.session.commit()
        return next(g for g in await self._gates(org, project_id) if g.key == key)

    async def create_gate(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        data: s.GateCreateIn,
    ) -> s.GateOut:
        """Add a gate of the project's own: a manual one, attested with its evidence."""
        org = auth.organization_id
        await self._status(org, project_id)
        if data.attested and not data.evidence:
            raise UnprocessableError("Add the evidence before attesting this gate.")
        state = m.GateState(
            organization_id=org,
            project_id=project_id,
            gate_key=f"custom-{uuid.uuid4().hex[:8]}",
            custom=True,
            title=data.title,
        )
        self.session.add(state)
        self._apply(state, data)
        self._attest(auth, project_id, state, data.title, data.attested)
        await self._audit(auth, client, "Added readiness gate", data.title, "readiness_gate", None)
        await self.session.commit()
        return next(g for g in await self._gates(org, project_id) if g.key == state.gate_key)

    async def delete_gate(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID, key: str
    ) -> None:
        org = auth.organization_id
        await self._status(org, project_id)
        state = (await self._states(org, project_id)).get(key)
        if state is None or not state.custom:
            raise UnprocessableError(
                "Only a gate someone added can be removed. Set a built-in gate to not mandatory."
            )
        await self._audit(
            auth, client, "Removed readiness gate", state.title or "Gate", "readiness_gate", None
        )
        await self.session.delete(state)
        await self.session.commit()

    async def assess(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID
    ) -> s.ReadinessOut:
        """Evaluate the readiness now and write the result into the history."""
        org = auth.organization_id
        now = await self.readiness(org, project_id)
        open_gates = now.mandatory - now.cleared
        blocked = open_gates > 0
        self.session.add(
            self._event(
                auth,
                project_id,
                c.EventKind.ASSESSED,
                "Readiness assessment",
                decision=(
                    f"{_plural(open_gates, 'mandatory gate', 'mandatory gates')} still open"
                    if blocked
                    else "Every mandatory gate is clear"
                ),
                status=c.EventStatus.BLOCKED if blocked else c.EventStatus.READY,
            )
        )
        await self._audit(
            auth,
            client,
            "Evaluated readiness",
            f"{now.cleared} of {now.mandatory}",
            "project",
            project_id,
        )
        await self.session.commit()
        return now

    async def add_review(
        self,
        auth: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        data: s.ReviewIn,
    ) -> s.EventOut:
        org = auth.organization_id
        await self._status(org, project_id)
        event = self._event(
            auth,
            project_id,
            c.EventKind.REVIEW,
            data.summary,
            decision=data.decision,
            status=data.status,
            notes=data.notes,
            evidence=data.evidence,
        )
        self.session.add(event)
        await self._audit(
            auth, client, "Added activation review", data.summary, "project", project_id
        )
        await self.session.commit()
        await self.session.refresh(event)
        return s.EventOut.model_validate(event)

    async def history(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> list[s.EventOut]:
        """The project's creation, then every attestation, assessment, review and activation,
        newest first. The codes (ACTV-001...) count from the oldest."""
        await self._status(organization_id, project_id)
        rows = await self.session.scalars(
            select(m.ActivationEvent)
            .where(
                m.ActivationEvent.organization_id == organization_id,
                m.ActivationEvent.project_id == project_id,
            )
            .order_by(m.ActivationEvent.created_at, m.ActivationEvent.id)
            .limit(500)
        )
        events = [s.EventOut.model_validate(r) for r in rows]
        made = await project_created_at(self.session, organization_id, project_id)
        if made is not None:
            events.insert(
                0,
                s.EventOut(
                    id=project_id,
                    kind=c.EventKind.CREATED,
                    summary="Project created",
                    decision="Draft project",
                    status=c.EventStatus.COMPLETE,
                    actor_name="System",
                    created_at=made,
                ),
            )
        for number, event in enumerate(events, start=1):
            event.code = f"ACTV-{number:03d}"
        events.reverse()
        return events

    async def request_activation(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID
    ) -> s.ReadinessOut:
        org = auth.organization_id
        now = await self.readiness(org, project_id)
        if not now.activation.can_request:
            raise UnprocessableError(
                now.activation.blocked_by or "The activation cannot be requested right now."
            )
        workflow = await usable_workflow_id_for(self.session, org, project_id, ACTIVATION)
        if workflow is None:
            raise UnprocessableError("The activation workflow is not set up.")
        name, _ = await self._status(org, project_id)
        request = await submit_request(
            self.session, auth, client, project_id, workflow, f"Activate {name}", None
        )
        self.session.add(
            self._event(
                auth,
                project_id,
                c.EventKind.REQUESTED,
                f"Activation requested ({request.code})",
                decision="Sent for approval",
                status=c.EventStatus.PENDING,
            )
        )
        await self.session.commit()
        return await self.readiness(org, project_id)

    async def activate(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID
    ) -> s.ReadinessOut:
        org = auth.organization_id
        now = await self.readiness(org, project_id)
        if not now.activation.can_activate:
            raise UnprocessableError(
                now.activation.blocked_by or "The project cannot be activated right now."
            )
        if not await activate_project(self.session, org, project_id):
            raise UnprocessableError("The project is no longer in planning.")
        self.session.add(
            self._event(
                auth,
                project_id,
                c.EventKind.ACTIVATED,
                f"Project activated ({now.activation.request_code})",
                decision="Project active",
                status=c.EventStatus.COMPLETE,
            )
        )
        await record_audit(
            self.session,
            auth,
            client,
            category="Organization",
            action="Activated project",
            detail=now.activation.request_code or "",
            target_type="project",
            target_id=project_id,
        )
        await self.session.commit()
        return await self.readiness(org, project_id)
