# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""What every RC5 domain service inherits: keyed writes, previews, references, the document index,
the audit trail, outbox events, paging and the approval lifecycle.

Lifecycle (RC5_Rules wire rules 4 to 6, RC4_Bridge wire rule 3):

* ``submit`` resolves the effective policy and workflow (never approving when none applies), checks
  that someone other than the submitter can decide every level, opens one approval request bound to
  this exact version, and records it in ``procurement_approvals`` (request state is kept apart from
  the document's state).
* ``decide`` (approve, return, reject) needs the request's own ``approval_id``; the engine checks the
  assigned level and the shared applier moves the document; the submitter and the preparer can never
  decide, whatever roles they hold.
* ``request_followup`` / ``decide_followup`` model ``request_cancel`` then ``cancel`` and
  ``request_reversal`` then ``reverse``: a second, independent approval of an already approved or
  posted document. ``deny_followup`` is the ``reject`` of such a pending request.
* ``cancel_draft`` withdraws an unsubmitted (or the submitter's own submitted) document.

Domain services own their effects (earmarks, commitments, stock, payables). Nothing here commits:
``keyed`` stores the change and its answer together.
"""

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.automations.outbox import emit_domain_event
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.interface import (
    ApprovalUnavailableError,
    Idempotency,
    Stored,
    add_audit,
    bound_request,
    decide_bound,
    register_applier,
    request_approval,
)
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.procurement.common import registry
from app.modules.procurement.common.caller import Rc5Caller, today
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    HiddenError,
    InvalidTransitionError,
    PolicyMissingError,
    SelfDecisionError,
    StalePreviewError,
    StaleVersionError,
)
from app.modules.procurement.common.models import (
    ProcurementApproval,
    ProcurementDocument,
    ProcurementPreview,
)
from app.modules.workflows.interface import independent_approver_exists

PREVIEW_MINUTES = 15
APPROVAL_DUE_HOURS = 48
# Never written to an audit diff, a log or an outbox payload.
SECRET_FIELDS = frozenset(
    {
        "account_number",
        "ifsc",
        "account_name",
        "beneficiary_account",
        "bank_account",
        "pan",
        "token",
    }
)
OUTCOME = {"approve": "approved", "return": "returned", "reject": "rejected"}


def now() -> datetime:
    return datetime.now(UTC)


def source_type(kind: str) -> str:
    return f"procurement_{kind}"


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha256(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def dumped(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


def mask(value: Any) -> Any:
    """Secrets out of anything that is stored for reading later (audit, events)."""
    if isinstance(value, dict):
        return {k: ("[masked]" if k in SECRET_FIELDS else mask(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


class Rc5Base:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    # --- keyed writes -----------------------------------------------------------------------------

    async def keyed(
        self,
        rc: Rc5Caller,
        key: str,
        payload: Any,
        work: Callable[[], Awaitable[BaseModel]],
        *,
        status: int = 200,
        resource: uuid.UUID | None = None,
    ) -> Stored:
        """Run ``work`` once per (tenant, project, actor, operation, resource, key). The same key with
        a different body is a conflict; the answer is stored with the change in one commit. A replay
        rechecks the grant (the route did) and returns the original answer."""

        async def run() -> tuple[int, BaseModel]:
            return status, await work()

        scope = f"rc5:{rc.op_id}:{resource or '-'}:{rc.actor_id}"
        return await self.idem.run(
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            actor_id=rc.actor_id,
            scope=scope[:120],
            key=key,
            payload=payload,
            work=run,
        )

    # --- previews ---------------------------------------------------------------------------------

    def _digest(self, rc: Rc5Caller, kind: str, payload: Any, bind: Any, expires: datetime) -> str:
        return sha256(
            {
                "kind": kind,
                "payload": payload,
                "bind": bind,
                "project": str(rc.project_id),
                "actor": str(rc.actor_id),
                "scope": sorted(map(str, rc.departments or ())),
                "all": rc.departments is None,
                "exp": expires.isoformat(),
            }
        )

    async def new_preview(
        self, rc: Rc5Caller, kind: str, payload: Any, bind: Any = None
    ) -> tuple[str, datetime]:
        """A digest bound to the normalized input, the source versions and policy it saw (``bind``),
        the actor, their scope and an expiry. Persisted before anything may be created from it."""
        expires = (now() + timedelta(minutes=PREVIEW_MINUTES)).replace(microsecond=0)
        digest = self._digest(rc, kind, payload, bind, expires)
        await self.session.execute(
            insert(ProcurementPreview)
            .values(
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                kind=kind,
                digest=digest,
                actor_id=rc.actor_id,
                expires_at=expires,
            )
            .on_conflict_do_nothing(constraint="uq_procurement_previews_digest")
        )
        return digest, expires

    async def use_preview(
        self, rc: Rc5Caller, kind: str, payload: Any, digest: str, bind: Any = None
    ) -> None:
        """The digest must be this actor's, for exactly this input and the versions as they are now,
        unexpired and unused. A changed source needs a new, user-confirmed preview."""
        row = await self.session.scalar(
            select(ProcurementPreview)
            .where(
                ProcurementPreview.project_id == rc.project_id,
                ProcurementPreview.digest == digest,
                ProcurementPreview.kind == kind,
            )
            .with_for_update()
        )
        if (
            row is None
            or row.actor_id != rc.actor_id
            or row.expires_at < now()
            or row.consumed_at is not None
        ):
            raise StalePreviewError
        if self._digest(rc, kind, payload, bind, row.expires_at) != digest:
            raise StalePreviewError("The input or its sources changed after the preview.")
        row.consumed_at = now()

    # --- references, index, audit, events ---------------------------------------------------------

    async def next_reference(self, rc: Rc5Caller, kind: str, prefix: str) -> str:
        value = await self.session.scalar(
            text(
                "INSERT INTO procurement_sequences (project_id, kind, organization_id, last_value)"
                " VALUES (:p, :k, :o, 1) ON CONFLICT (project_id, kind)"
                " DO UPDATE SET last_value = procurement_sequences.last_value + 1 RETURNING last_value"
            ),
            {"p": rc.project_id, "k": kind, "o": rc.organization_id},
        )
        return f"{prefix}-{int(value or 0):06d}"

    async def index(
        self,
        rc: Rc5Caller | None,
        *,
        kind: str,
        id: uuid.UUID,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        reference: str,
        label: str,
        status: str,
        version: int,
        event_on: date,
        due_on: date | None = None,
        vendor_id: uuid.UUID | None = None,
        item_ids: Iterable[uuid.UUID] = (),
        store_ids: Iterable[uuid.UUID] = (),
        source_ids: Iterable[uuid.UUID] = (),
        department_ids: Iterable[uuid.UUID | None] = (),
        amount: Decimal | None = None,
        open_amount: Decimal | None = None,
        search: Iterable[str | None] = (),
        created_by: uuid.UUID | None = None,
        submitted_by: uuid.UUID | None = None,
        approval_id: uuid.UUID | None = None,
        previous_id: uuid.UUID | None = None,
    ) -> None:
        """Upsert the index row of a document, in the document's own transaction."""
        values = {
            "organization_id": organization_id,
            "project_id": project_id,
            "kind": kind,
            "reference": reference[:60],
            "label": (label or reference)[:500],
            "status": status,
            "version": version,
            "event_on": event_on,
            "due_on": due_on,
            "vendor_id": vendor_id,
            "item_ids": sorted(set(item_ids)),
            "store_ids": sorted(set(store_ids)),
            "source_ids": sorted(set(source_ids)),
            "department_ids": sorted({d for d in department_ids if d is not None}),
            "amount": amount,
            "open_amount": open_amount,
            "search_text": " ".join(s for s in search if s).lower()[:1000],
            "submitted_by": submitted_by,
            "approval_id": approval_id,
            "previous_id": previous_id,
        }
        stmt = insert(ProcurementDocument).values(id=id, created_by=created_by, **values)
        await self.session.execute(
            stmt.on_conflict_do_update(index_elements=["id"], set_={**values, "updated_at": now()})
        )

    def audit(
        self,
        rc: Rc5Caller,
        kind: str,
        id: uuid.UUID,
        version: int,
        action: str,
        reason: str | None = None,
        changes: list[tuple[str, Any, Any]] | None = None,
        *,
        amount: Decimal | None = None,
        role: str | None = None,
    ) -> None:
        self.write_audit(
            rc.auth,
            rc.client,
            rc.project_id,
            kind,
            id,
            version,
            action,
            reason,
            changes,
            amount=amount,
            role=role,
        )

    def write_audit(
        self,
        auth: AuthContext,
        client: ClientInfo | None,
        project_id: uuid.UUID,
        kind: str,
        id: uuid.UUID,
        version: int,
        action: str,
        reason: str | None = None,
        changes: list[tuple[str, Any, Any]] | None = None,
        *,
        amount: Decimal | None = None,
        role: str | None = None,
    ) -> None:
        """Actor, version, reason, amount, role and the request id; diffs never hold secrets."""
        diff = [
            {
                "field": f,
                "before": None if b is None else ("[masked]" if f in SECRET_FIELDS else str(b)),
                "after": None if a is None else ("[masked]" if f in SECRET_FIELDS else str(a)),
            }
            for f, b, a in (changes or [])
        ]
        add_audit(
            self.session,
            auth,
            client,
            project_id=project_id,
            source_type=source_type(kind),
            source_id=id,
            source_version=version,
            action=action[:40],
            reason=(reason or None) and reason[:300],
            detail={
                "changes": diff,
                "amount": None if amount is None else str(amount),
                "role": role,
            },
        )

    async def emit(
        self,
        rc: Rc5Caller | None,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        event: str,
        kind: str,
        id: uuid.UUID,
        version: int,
        payload: dict[str, Any] | None = None,
        key_suffix: str | None = None,
    ) -> None:
        """A committed outbox event (same transaction as the fact), keyed by project, source, version
        and type so a consumer can deduplicate and order it. Never carries secrets."""
        body = {
            **mask(payload or {}),
            "version": version,
            "event_key": f"{project_id}:{kind}:{id}:{version}:{event}"
            + (f":{key_suffix}" if key_suffix else ""),
            "correlation": getattr(rc.client, "request_id", None) if rc else None,
        }
        await emit_domain_event(
            self.session,
            organization_id=organization_id,
            project_id=project_id,
            event_type=f"procurement.{event}",
            entity_type=source_type(kind),
            entity_id=id,
            payload=body,
        )

    # --- paging -----------------------------------------------------------------------------------

    @staticmethod
    def after(cursor: str | None, rc: Rc5Caller, tag: str) -> tuple[str, uuid.UUID] | None:
        """Decode a cursor this endpoint issued for this project; anything else is refused."""
        parts = decode_cursor(cursor, 4)
        if not parts:
            return None
        if parts[0] != tag or parts[1] != str(rc.project_id):
            raise UnprocessableError("The cursor is not valid here.")
        try:
            return parts[2], uuid.UUID(parts[3])
        except ValueError as exc:
            raise UnprocessableError("The cursor is not valid.") from exc

    @staticmethod
    def cursor(rc: Rc5Caller, tag: str, sort_value: Any, id: uuid.UUID) -> str:
        return encode_cursor(tag, str(rc.project_id), str(sort_value), str(id))

    @staticmethod
    def newest_first(
        stmt: Any, sort_col: Any, id_col: Any, after: tuple[Any, uuid.UUID] | None, limit: int
    ) -> Any:
        if after is not None:
            v, i = after
            stmt = stmt.where(or_(sort_col < v, and_(sort_col == v, id_col < i)))
        return stmt.order_by(sort_col.desc(), id_col.desc()).limit(limit + 1)

    # --- lifecycle --------------------------------------------------------------------------------

    @staticmethod
    def check_version(row: Any, expected: int) -> None:
        if row.version != expected:
            raise StaleVersionError

    @staticmethod
    def check_project(row: Any, rc: Rc5Caller) -> None:
        if (
            row is None
            or row.organization_id != rc.organization_id
            or row.project_id != rc.project_id
        ):
            raise HiddenError

    def actions_for(
        self,
        rc: Rc5Caller,
        kind: str,
        status: str,
        *,
        created_by: uuid.UUID | None,
        submitted_by: uuid.UUID | None,
    ) -> list[str]:
        """Only what this person may do now: allowed by the state, held as the exact key, and never a
        decision on their own work. Assignment to the current level is rechecked on the click."""
        spec = registry.KINDS.get(kind)
        if spec is None:
            return []
        out = []
        for action in spec.transitions.get(status, ()):
            if not rc.may_act(spec.act_op, action):
                continue
            if action in spec.decisions and rc.actor_id in (created_by, submitted_by):
                continue
            out.append(action)
        return out

    async def resolve_policy(
        self, rc: Rc5Caller, kind: str, amount: Decimal | None, department_id: uuid.UUID | None
    ) -> registry.ResolvedPolicy:
        resolver = registry.policy_resolver()
        spec = registry.KINDS[kind]
        on = await today(self.session, rc)
        resolved = (
            await resolver(self.session, rc, kind, amount, department_id, on) if resolver else None
        )
        if resolved is not None:
            return resolved
        if spec.subject is None:
            raise PolicyMissingError
        from app.modules.workflows.interface import workflow_id_for

        workflow = await workflow_id_for(
            self.session, rc.organization_id, rc.project_id, spec.subject
        )
        if workflow is None:
            raise PolicyMissingError
        return registry.ResolvedPolicy(None, None, workflow, None, None)

    async def submit(
        self,
        rc: Rc5Caller,
        row: Any,
        kind: str,
        *,
        reference: str,
        reason: str,
        amount: Decimal | None = None,
        department_id: uuid.UUID | None = None,
        purpose: str = "approve",
        effective_on: date | None = None,
        resolved: registry.ResolvedPolicy | None = None,
    ) -> ProcurementApproval:
        """Send this version for approval. The caller has already checked the state and grant.
        ``purpose`` approve moves the row to ``submitted``; cancel and reversal leave its state."""
        spec = registry.KINDS[kind]
        if spec.subject is None:
            raise PolicyMissingError
        policy = resolved or await self.resolve_policy(rc, kind, amount, department_id)
        if purpose == "approve":
            row.status, row.submitted_by = "submitted", rc.actor_id
            row.version += 1
        await self.session.flush()
        if not await independent_approver_exists(
            self.session, rc.organization_id, rc.project_id, spec.subject, rc.actor_id
        ):
            raise PolicyMissingError(
                "Nobody other than you could approve this under the project's workflow."
            )
        try:
            approval_id = await request_approval(
                self.session,
                rc.auth,
                rc.client,
                rc.project_id,
                subject=spec.subject,
                source_type=source_type(kind),
                source_id=row.id,
                source_version=row.version,
                reference=reference,
                note=reason,
                workflow_id=policy.workflow_id,
            )
        except ApprovalUnavailableError as exc:
            raise PolicyMissingError from exc
        approval = ProcurementApproval(
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            approval_id=approval_id,
            kind=kind,
            subject_id=row.id,
            subject_version=row.version,
            workflow_id=policy.workflow_id,
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            amount=amount,
            department_id=department_id,
            requested_by=rc.actor_id,
            purpose=purpose,
            due_at=now() + timedelta(hours=APPROVAL_DUE_HOURS),
            reason=reason[:1000],
            effective_on=effective_on,
        )
        self.session.add(approval)
        if purpose == "approve":
            row.approval_id = approval_id
        await open_action(
            self.session,
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            kind="procurement_review",
            source_type=source_type(kind),
            source_id=row.id,
            message=f"{reference}: {reason}"[:280],
            requested_by=rc.actor_id,
        )
        await self.session.flush()
        return approval

    async def pending_approval(
        self, rc: Rc5Caller, row: Any, approval_id: uuid.UUID | None, purpose: str
    ) -> ProcurementApproval:
        if approval_id is None:
            raise UnprocessableError("Send the approval_id of this record's pending request.")
        found = await self.session.scalar(
            select(ProcurementApproval)
            .where(
                ProcurementApproval.organization_id == rc.organization_id,
                ProcurementApproval.project_id == rc.project_id,
                ProcurementApproval.approval_id == approval_id,
            )
            .with_for_update()
        )
        if (
            found is None
            or found.subject_id != row.id
            or found.state != "pending"
            or found.purpose != purpose
        ):
            raise InvalidTransitionError("That approval is not this record's pending request.")
        if found.subject_version != row.version:
            raise StaleVersionError("That approval is for an earlier version of this record.")
        return found

    async def decide(
        self,
        rc: Rc5Caller,
        row: Any,
        kind: str,
        action: str,
        approval_id: uuid.UUID | None,
        reason: str,
        *,
        purpose: str = "approve",
    ) -> str:
        """Approve, return or reject one pending request through the engine. Returns the outcome
        (``pending`` when a further level must still decide)."""
        if action not in OUTCOME:
            raise InvalidTransitionError
        if purpose == "approve" and row.status != "submitted":
            raise InvalidTransitionError(f"A {row.status} record cannot be decided.")
        approval = await self.pending_approval(rc, row, approval_id, purpose)
        if rc.actor_id in (
            approval.requested_by,
            getattr(row, "submitted_by", None),
            getattr(row, "created_by", None),
        ):
            raise SelfDecisionError
        await bound_request(
            self.session,
            rc.organization_id,
            rc.project_id,
            approval.approval_id,
            source_type=source_type(kind),
            source_id=row.id,
            source_version=row.version,
        )
        facts = await decide_bound(
            self.session,
            rc.auth,
            rc.client,
            rc.project_id,
            approval.approval_id,
            OUTCOME[action],
            reason,
        )
        if facts.status == "pending":  # an intermediate level: the request and record wait
            self.audit(rc, kind, row.id, row.version, f"level_{action}", reason)
            return "pending"
        approval.state = (
            facts.status
            if facts.status in ("approved", "returned", "rejected")
            else OUTCOME[action]
        )
        approval.decided_by, approval.decided_at = rc.actor_id, now()
        await self.session.refresh(row)
        await close_action(
            self.session,
            organization_id=rc.organization_id,
            project_id=rc.project_id,
            kind="procurement_review",
            source_id=row.id,
            actor_id=rc.actor_id,
        )
        return approval.state

    async def cancel_draft(self, rc: Rc5Caller, row: Any, kind: str, reason: str) -> None:
        """Withdraw before any downstream effect. A submitted record only by its submitter; its
        pending request is withdrawn with it."""
        if row.status not in ("draft", "returned", "submitted"):
            raise InvalidTransitionError(f"A {row.status} record cannot be cancelled; request it.")
        owner = (
            getattr(row, "submitted_by", None)
            if row.status == "submitted"
            else getattr(row, "created_by", None)
        )
        if owner is not None and owner != rc.actor_id:
            raise ActionForbiddenError("Only the person who prepared or sent it can cancel it.")
        if row.status == "submitted":
            open_rows = await self.session.scalars(
                select(ProcurementApproval).where(
                    ProcurementApproval.subject_id == row.id, ProcurementApproval.state == "pending"
                )
            )
            for a in open_rows:
                a.state, a.decided_by, a.decided_at = "withdrawn", rc.actor_id, now()
            await close_action(
                self.session,
                organization_id=rc.organization_id,
                project_id=rc.project_id,
                kind="procurement_review",
                source_id=row.id,
                actor_id=rc.actor_id,
            )
        before = row.status
        row.status = "cancelled"
        row.version += 1
        self.audit(
            rc, kind, row.id, row.version, "cancel", reason, [("status", before, "cancelled")]
        )

    async def request_followup(
        self,
        rc: Rc5Caller,
        row: Any,
        kind: str,
        purpose: str,
        *,
        reference: str,
        reason: str,
        amount: Decimal | None = None,
        department_id: uuid.UUID | None = None,
        effective_on: date | None = None,
    ) -> ProcurementApproval:
        """``request_cancel`` / ``request_reversal``: the original stays in effect until decided."""
        if purpose not in ("cancel", "reversal"):
            raise InvalidTransitionError
        existing = await self.session.scalar(
            select(ProcurementApproval.id).where(
                ProcurementApproval.subject_id == row.id,
                ProcurementApproval.state == "pending",
            )
        )
        if existing is not None:
            raise InvalidTransitionError("A request for this record is already pending.")
        approval = await self.submit(
            rc,
            row,
            kind,
            reference=reference,
            reason=reason,
            amount=amount,
            department_id=department_id,
            purpose=purpose,
            effective_on=effective_on,
        )
        self.audit(rc, kind, row.id, row.version, f"request_{purpose}", reason)
        return approval

    async def decide_followup(
        self,
        rc: Rc5Caller,
        row: Any,
        kind: str,
        purpose: str,
        approval_id: uuid.UUID | None,
        reason: str,
    ) -> ProcurementApproval:
        """``cancel`` / ``reverse`` with the pending request's approval_id: an independent person
        approves it through the engine. Returns the request; the domain applies the compensation
        only when its state is ``approved`` (a further level may still be pending)."""
        approval = await self.pending_approval(rc, row, approval_id, purpose)
        await self.decide(rc, row, kind, "approve", approval_id, reason, purpose=purpose)
        return approval

    async def deny_followup(
        self, rc: Rc5Caller, row: Any, kind: str, approval_id: uuid.UUID | None, reason: str
    ) -> ProcurementApproval:
        """The ``reject`` of a pending cancel or reversal request: the document stays as it was."""
        approval = await self.session.scalar(
            select(ProcurementApproval).where(
                ProcurementApproval.approval_id == approval_id,
                ProcurementApproval.subject_id == row.id,
                ProcurementApproval.state == "pending",
            )
        )
        if approval is None or approval.purpose == "approve":
            raise InvalidTransitionError(
                "There is no pending cancel or reversal request to reject."
            )
        await self.decide(rc, row, kind, "reject", approval_id, reason, purpose=approval.purpose)
        return approval


# --- the shared approval applier ------------------------------------------------------------------


async def _apply(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    """The engine decided the final level of an RC5 request: move the document (approve purpose
    only), then let the owning domain apply its effect in the same transaction."""
    kind = binding.source_type.removeprefix("procurement_")
    spec = registry.KINDS.get(kind)
    if spec is None:
        raise InvalidTransitionError("Nothing is registered to apply this approval.")
    row = await spec.load(session, binding.organization_id, binding.project_id, binding.source_id)
    if row is None or row.version != binding.source_version:
        raise StaleVersionError("The record changed after it was sent for approval.")
    approval = await session.scalar(
        select(ProcurementApproval).where(
            ProcurementApproval.approval_id == binding.approval_request_id
        )
    )
    purpose = approval.purpose if approval is not None else "approve"
    if purpose == "approve":
        if row.status != "submitted":
            raise InvalidTransitionError("Only a submitted record can be decided.")
        row.status = outcome
        row.version += 1
    if approval is not None:
        approval.state = outcome
        approval.decided_by, approval.decided_at = auth.actor_id, now()
        approval.reason = (comment or approval.reason or "")[:1000] or None
    await session.flush()
    if spec.on_outcome is not None:
        await spec.on_outcome(session, auth, client, row, f"{purpose}:{outcome}", comment)


def register_applier_for(kind: str) -> None:
    register_applier(source_type(kind), _apply)


__all__ = [
    "Rc5Base",
    "Stored",
    "canonical",
    "dumped",
    "mask",
    "now",
    "register_applier_for",
    "sha256",
    "source_type",
]
