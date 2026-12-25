"""What every financial planning service shares: scope, paging, audit, previews and the record
lifecycle (draft, submitted, returned, approved, active) driven by the existing approval engine."""

import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import Select, and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna import policy as pol
from app.modules.fpna.contract import Rc4Decision, Rc4Source
from app.modules.fpna.errors import (
    InvalidTransitionError,
    LockedPeriodError,
    PolicyMissingError,
    ScopeDeniedError,
    StalePreviewError,
)
from app.modules.fpna.models import FpnaCash, FpnaPeriodLock, FpnaPreview
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.approvals import (
    bound_request,
    decide_bound,
    register_applier,
    request_approval,
)
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Idempotency, Stored
from app.modules.planhub.models import PlanningApprovalBinding, PlanningAudit
from app.modules.planhub.support import project_today, require_project
from app.modules.workflows.choices import SubjectType
from app.modules.workflows.interface import independent_approver_exists

PREVIEW_MINUTES = 15
M = TypeVar("M")
Finish = Callable[[Any, AsyncSession, AuthContext, ClientInfo, str], Awaitable[None]]


def source(
    module: str,
    entity_type: str,
    entity_id: uuid.UUID,
    project_id: uuid.UUID,
    version: int,
    reference: str,
) -> Rc4Source:
    return Rc4Source(
        module=module, entity_type=entity_type, entity_id=entity_id, project_id=project_id,
        version=version, reference=reference[:500] or entity_type,
    )  # fmt: skip


def now() -> datetime:
    return datetime.now(UTC)


class Rc4Base:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    # --- scope ------------------------------------------------------------------------------------

    async def project(self, caller: ModuleCaller, project_id: uuid.UUID) -> None:
        await require_project(self.session, caller.organization_id, project_id)

    async def internal_transfer_legs(self, project_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        """The cash entries that are both legs of one transfer between two projects of the view.

        Money moved between two projects of the same group adds nothing to the group: an out leg and
        an in leg of the same amount, both in the view, are left out of every consolidated total
        (the organization register, the organization forecast, the dashboard, exports). Both stay in
        each project's own register, in the bank rows and in the transfer's history, so the audit
        trail is whole. A transfer with only one leg in the view is external to that view and stays.
        """
        ids = list(project_ids)
        if len(ids) < 2:
            return set()
        legs: dict[str, list[FpnaCash]] = {}
        for c in await self.session.scalars(
            select(FpnaCash).where(
                FpnaCash.project_id.in_(ids),
                FpnaCash.obligation_key.like("transfer:%"),
                FpnaCash.stage != "reversed",
            )
        ):
            legs.setdefault(c.obligation_key, []).append(c)
        return {
            c.id
            for rows in legs.values()
            if {r.direction for r in rows} == {"in", "out"}
            and len({r.project_id for r in rows}) > 1
            and len({r.amount for r in rows}) == 1
            for c in rows
        }

    async def today(self, org: uuid.UUID, project_id: uuid.UUID) -> date:
        """Today on the project's own calendar (its timezone): the date every business rule uses."""
        return await project_today(self.session, org, project_id)

    async def scope_projects(
        self, caller: ModuleCaller, project_id: uuid.UUID, scope: str
    ) -> list[uuid.UUID]:
        """The projects a view covers. An organization view needs the organization-wide grant."""
        await self.project(caller, project_id)
        if scope == "project":
            return [project_id]
        if not caller.can("fpna_access:organization"):
            raise ScopeDeniedError("Organization totals need the organization-wide grant.")
        rows = await self.session.execute(
            text("SELECT id FROM projects WHERE organization_id = :o ORDER BY id LIMIT 200"),
            {"o": caller.organization_id},
        )
        return [r.id for r in rows]

    # --- department scope -------------------------------------------------------------------------

    async def dept_scope(
        self, caller: ModuleCaller, project_id: uuid.UUID | None
    ) -> frozenset[uuid.UUID] | None:
        """The departments the caller may see here, or None when not limited (see ``scope.py``)."""
        from app.modules.fpna.scope import scope_of

        return await scope_of(self.session, caller, project_id)

    async def guard_departments(
        self, caller: ModuleCaller, project_id: uuid.UUID, departments: Iterable[uuid.UUID]
    ) -> None:
        """Refuse input that names a department the caller may not use."""
        allowed = await self.dept_scope(caller, project_id)
        if allowed is not None and not set(departments) <= allowed:
            raise ForbiddenError("That budget line is for a department you do not manage.")

    # --- paging -----------------------------------------------------------------------------------

    def keyset(
        self,
        stmt: Select[Any],
        created: Any,
        ident: Any,
        cursor: str | None,
        limit: int,
        *,
        newest_first: bool = False,
    ) -> Select[Any]:
        """Oldest first (or newest first) with the id as tie-breaker; the cursor carries both values."""
        after = decode_cursor(cursor, 2)
        if after:
            try:
                t, i = datetime.fromisoformat(after[0]), uuid.UUID(after[1])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            if newest_first:
                stmt = stmt.where(or_(created < t, and_(created == t, ident < i)))
            else:
                stmt = stmt.where(or_(created > t, and_(created == t, ident > i)))
        if newest_first:
            return stmt.order_by(created.desc(), ident.desc()).limit(limit + 1)
        return stmt.order_by(created, ident).limit(limit + 1)

    @staticmethod
    def next_cursor(rows: list[Any], limit: int) -> str | None:
        if len(rows) <= limit:
            return None
        last = rows[limit - 1]
        return encode_cursor(last.created_at.isoformat(), last.id)

    # --- audit ------------------------------------------------------------------------------------

    def audit(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        source_type: str,
        source_id: uuid.UUID,
        version: int,
        action: str,
        reason: str | None = None,
        changes: list[tuple[str, Any, Any]] | None = None,
    ) -> None:
        self.write_audit(
            caller.context,
            caller.client,
            project_id,
            source_type,
            source_id,
            version,
            action,
            reason,
            changes,
        )

    def write_audit(
        self,
        auth: AuthContext,
        client: ClientInfo | None,
        project_id: uuid.UUID,
        source_type: str,
        source_id: uuid.UUID,
        version: int,
        action: str,
        reason: str | None = None,
        changes: list[tuple[str, Any, Any]] | None = None,
    ) -> None:
        self.session.add(
            PlanningAudit(
                organization_id=auth.organization_id,
                project_id=project_id,
                actor_id=auth.actor_id,
                source_type=source_type,
                source_id=source_id,
                source_version=max(1, version),
                action=action,
                reason=(reason or None) and reason[:300],
                request_id=getattr(client, "request_id", None),
                detail={
                    "changes": [
                        {
                            "field": f,
                            "before": None if b is None else str(b),
                            "after": None if a is None else str(a),
                        }
                        for f, b, a in (changes or [])
                    ]
                },
            )
        )

    # --- periods ----------------------------------------------------------------------------------

    async def assert_open(self, project_id: uuid.UUID, months: list[date]) -> None:
        """A closed month accepts no new plan, movement or match."""
        if not months:
            return
        locked = await self.session.scalar(
            select(FpnaPeriodLock.month)
            .where(
                FpnaPeriodLock.project_id == project_id,
                FpnaPeriodLock.month.in_({date(m.year, m.month, 1) for m in months}),
                FpnaPeriodLock.locked.is_(True),
            )
            .limit(1)
        )
        if locked is not None:
            raise LockedPeriodError(f"{calc.month_key(locked)} is closed.")

    # --- previews ---------------------------------------------------------------------------------

    def _digest(
        self,
        kind: str,
        payload: Any,
        project_id: uuid.UUID,
        actor: uuid.UUID | None,
        expires: datetime,
        extra: Any,
    ) -> str:
        return calc.digest(
            {
                "k": kind,
                "p": payload,
                "project": str(project_id),
                "actor": str(actor),
                "exp": expires.isoformat(),
                "x": extra,
            }
        )

    async def new_preview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        kind: str,
        payload: Any,
        extra: Any = None,
    ) -> tuple[str, datetime]:
        expires = (now() + timedelta(minutes=PREVIEW_MINUTES)).replace(microsecond=0)
        digest = self._digest(kind, payload, project_id, caller.context.actor_id, expires, extra)
        await self.session.execute(
            text(
                "INSERT INTO fpna_previews (id, organization_id, project_id, digest, kind, actor_id, expires_at)"
                " VALUES (gen_random_uuid(), :o, :p, :d, :k, :a, :e) ON CONFLICT (project_id, digest) DO NOTHING"
            ),
            {
                "o": caller.organization_id,
                "p": project_id,
                "d": digest,
                "k": kind,
                "a": caller.context.actor_id,
                "e": expires,
            },
        )
        return digest, expires

    async def use_preview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        kind: str,
        payload: Any,
        digest: str,
        extra: Any = None,
    ) -> None:
        """The digest must be one this actor was given for exactly this input and still be in date."""
        row = await self.session.scalar(
            select(FpnaPreview).where(
                FpnaPreview.project_id == project_id,
                FpnaPreview.digest == digest,
                FpnaPreview.kind == kind,
            )
        )
        if row is None or row.actor_id != caller.context.actor_id or row.expires_at < now():
            raise StalePreviewError
        if (
            self._digest(kind, payload, project_id, caller.context.actor_id, row.expires_at, extra)
            != digest
        ):
            raise StalePreviewError("The input changed after it was previewed. Preview again.")

    # --- lifecycle --------------------------------------------------------------------------------

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        row: Any,
        body: Rc4Decision,
        *,
        source_type: str,
        subject: SubjectType,
        action_kind: str,
        reference: str,
        needs_activation: bool,
        locked_months: Callable[[Any], Awaitable[list[date]]] | None = None,
        submit_keys: tuple[str, ...] = (),
        decide_key: str | None = None,
        policy: tuple[str, Decimal, uuid.UUID | None] | None = None,
    ) -> None:
        """One transition of a record, through the approval engine. Never matches by text: the
        approval is the one bound to this record's id and version."""
        if row.version != body.expected_version:
            raise StaleVersionError
        action = body.action
        status = row.status
        who = caller.context.actor_id
        # Preparing, sending and deciding are three grants. The route lets in the holder of any of them;
        # what each may do is settled here, so someone who can only edit cannot send, and someone who
        # can only send cannot decide.
        if action in ("submit", "cancel") and submit_keys and not any(map(caller.can, submit_keys)):
            raise ForbiddenError
        if (
            action in ("return", "reject", "approve", "activate")
            and decide_key
            and not caller.can(decide_key)
        ):
            raise ForbiddenError
        before = status
        if locked_months is not None and action in ("submit", "approve", "activate"):
            await self.assert_open(project_id, await locked_months(row))
        if action == "submit":
            if status not in ("draft", "returned"):
                raise InvalidTransitionError(f"A {status} record cannot be submitted.")
            row.status, row.submitted_by = "submitted", who
            row.version += 1
            await self.session.flush()
            if not await independent_approver_exists(
                self.session, caller.organization_id, project_id, subject, who
            ):
                raise PolicyMissingError(
                    "Nobody other than you could approve this under the project's approval workflow. "
                    "An administrator must give the approval level another approver before it is sent."
                )
            if policy is not None:  # the approval policy that fits, pinned by version, or none
                await pol.bind_on_submit(
                    self.session, caller.organization_id, project_id=project_id, source_type=source_type,
                    source_id=row.id, source_version=row.version, transaction_type=policy[0],
                    department_id=policy[2], amount=policy[1], submitter=who,
                    today=await self.today(caller.organization_id, project_id),
                )  # fmt: skip
            row.approval_id = await request_approval(
                self.session, caller.context, caller.client, project_id, subject=subject,
                source_type=source_type, source_id=row.id, source_version=row.version,
                reference=reference, note=body.reason,
            )  # fmt: skip
            await open_action(
                self.session, organization_id=caller.organization_id, project_id=project_id,
                kind=action_kind, source_type=source_type, source_id=row.id,
                message=f"{reference}: {body.reason}"[:280], requested_by=who,
            )  # fmt: skip
        elif action in ("return", "reject", "approve"):
            if status != "submitted":
                raise InvalidTransitionError(f"A {status} record cannot be decided.")
            if body.approval_id is None:
                raise UnprocessableError("Send the approval_id of this record's approval.")
            if row.approval_id != body.approval_id:
                raise InvalidTransitionError("That approval is not this record's.")
            if row.submitted_by == who:
                raise ForbiddenError("You cannot decide something you submitted.")
            await bound_request(
                self.session, caller.organization_id, project_id, body.approval_id,
                source_type=source_type, source_id=row.id, source_version=row.version,
            )  # fmt: skip
            outcome = {"approve": "approved", "return": "returned", "reject": "rejected"}[action]
            bound = await pol.binding_for(self.session, source_type, row.id, row.version)
            counted = False
            if action == "approve" and bound is not None and not pol.satisfied(bound):
                # The pinned approval policy still needs approvals: count this one, and wait if short.
                counted = True
                if not await pol.record_approval(
                    self.session, caller.organization_id, bound, who, row.submitted_by
                ):
                    self.audit(
                        caller, project_id, source_type, row.id, row.version, "policy_approval", body.reason,
                        [("approvals", str(len(bound.approvals) - 1), str(len(bound.approvals)))],
                    )  # fmt: skip
                    return
            try:
                # The engine checks the assigned level; its hook (the applier below) changes the record.
                async with self.session.begin_nested():
                    await decide_bound(
                        self.session, caller.context, caller.client, project_id, body.approval_id,
                        outcome, body.reason,
                    )  # fmt: skip
            except ForbiddenError:
                if not counted:
                    raise
                # The policy is now satisfied by someone who is not the workflow's own approver: their
                # approval stays recorded and the workflow's approver completes the decision.
                self.audit(
                    caller, project_id, source_type, row.id, row.version, "policy_approval", body.reason,
                    [("approvals", str(len(bound.approvals) - 1), str(len(bound.approvals)))] if bound else None,
                )  # fmt: skip
                return
            await self.session.refresh(row)
        elif action == "activate":
            if not needs_activation or status != "approved":
                raise InvalidTransitionError(
                    "Only an approved record that needs activation can be activated."
                )
            row.status = "active"
            row.version += 1
        elif action == "cancel":
            if status not in ("draft", "returned", "submitted"):
                raise InvalidTransitionError(f"A {status} record cannot be cancelled.")
            if (
                status == "submitted"
                and row.submitted_by != who
                and not caller.can("fpna_close:act")
            ):
                raise ForbiddenError("Only the person who submitted it can withdraw it.")
            row.status = "cancelled"
            row.version += 1
            await close_action(
                self.session, organization_id=caller.organization_id, project_id=project_id,
                kind=action_kind, source_id=row.id, actor_id=who,
            )  # fmt: skip
        else:
            raise InvalidTransitionError("That action is not available.")
        await self.session.flush()
        self.audit(
            caller,
            project_id,
            source_type,
            row.id,
            row.version,
            action,
            body.reason,
            [("status", before, row.status)],
        )


async def bound(
    session: AsyncSession, organization_id: uuid.UUID, request_id: uuid.UUID
) -> PlanningApprovalBinding | None:
    return await session.scalar(
        select(PlanningApprovalBinding).where(
            PlanningApprovalBinding.organization_id == organization_id,
            PlanningApprovalBinding.approval_request_id == request_id,
        )
    )


def register(source_type: str, apply: Callable[..., Awaitable[None]]) -> None:
    register_applier(source_type, apply)


def money(value: Decimal | None) -> str | None:
    return None if value is None else calc.text(value)


def need(value: M | None, what: str) -> M:
    if value is None:
        raise NotFoundError(f"{what} not found.")
    return value


__all__ = ["Rc4Base", "Stored", "money", "need", "register", "source"]
