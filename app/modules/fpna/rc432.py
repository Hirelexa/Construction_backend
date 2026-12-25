"""RC4.3.2: approval policies (D-13). The checks and the gate live in ``policy.py``; this is the
administration of the policies themselves, with their versions, validation, simulation and activation.

An active policy is never edited: a change is a new draft version of the same policy, activated by a
person other than the one who edited it. A request already sent keeps the version it was sent under.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna import policy as pol
from app.modules.fpna.models import FpnaApprovalPolicy
from app.modules.fpna.rc43 import VersionMixin
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Stored

Reason = Annotated[str, StringConstraints(min_length=3, max_length=1000, strip_whitespace=True)]
Money = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,15})\.[0-9]{2}$")]
TxType = Literal[
    "budget_create", "budget_revise", "budget_movement", "carry_forward", "redistribution",
    "interdepartmental_transfer", "inter_project_transfer", "bank_reconciliation_exception",
    "loan_facility", "loan_drawdown", "prepayment", "financing_adjustment",
]  # fmt: skip


class Rc432(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class Rc432Level(Rc432):
    order: int = Field(ge=1, le=10)
    name: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    approver_role_id: uuid.UUID | None = None
    approver_user_id: uuid.UUID | None = None
    delegates: list[uuid.UUID] = Field(default_factory=list, max_length=20)


class Rc432Escalation(Rc432):
    after_hours: int = Field(ge=1, le=24 * 30)
    to_role_id: uuid.UUID | None = None
    to_user_id: uuid.UUID | None = None


class Rc432PolicyInput(Rc432):
    name: Annotated[str, StringConstraints(min_length=3, max_length=120)]
    transaction_type: TxType
    project_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    currency: Literal["INR"] = "INR"
    min_amount: Money
    max_amount: Money | None = None
    mode: Literal["sequential", "parallel"]
    required_count: int = Field(ge=1, le=10)
    levels: Annotated[list[Rc432Level], Field(min_length=1, max_length=10)]
    escalation: Rc432Escalation | None = None
    delegation_allowed: bool = False
    effective_from: date
    expires_on: date | None = None
    reason: Reason


class Rc432Policy(Rc432):
    id: uuid.UUID
    version: int
    status: Literal["draft", "active", "retired", "superseded"]
    policy_key: uuid.UUID
    name: str
    transaction_type: TxType
    project_id: uuid.UUID | None
    department_id: uuid.UUID | None
    currency: str
    min_amount: str
    max_amount: str | None
    mode: Literal["sequential", "parallel"]
    required_count: int
    levels: list[Rc432Level]
    escalation: Rc432Escalation | None
    delegation_allowed: bool
    effective_from: date
    expires_on: date | None
    created_by: uuid.UUID | None
    activated_by: uuid.UUID | None
    created_at: datetime
    actions: list[Literal["activate", "retire"]]


class Rc432ApproverOption(Rc432):
    """Names only: an id and a label. Nothing else about a person or a role is offered."""

    id: uuid.UUID
    label: str
    kind: Literal["user", "role"]


class Rc432ApproverPage(Rc432):
    items: list[Rc432ApproverOption]
    next_cursor: str | None


class Rc432PolicyPage(Rc432):
    items: list[Rc432Policy]
    next_cursor: str | None


class Rc432PolicyAction(Rc432):
    expected_version: int = Field(ge=1)
    action: Literal["activate", "retire"]
    reason: Reason


class Rc432Validation(Rc432):
    valid: bool
    conflicts: list[str]
    gaps: list[str]
    circular: list[str]
    deadlocks: list[str]
    notes: list[str]


class Rc432SimulationInput(Rc432):
    transaction_type: TxType
    amount: Money
    currency: Literal["INR"] = "INR"
    project_id: uuid.UUID
    department_id: uuid.UUID | None = None
    as_of: date
    requested_by: uuid.UUID | None = None


class Rc432SimApprover(Rc432):
    user_id: uuid.UUID
    name: str
    eligible: bool
    reason: str | None


class Rc432SimLevel(Rc432):
    order: int
    name: str
    approvers: list[Rc432SimApprover]


class Rc432Simulation(Rc432):
    coverage: Literal["covered", "gap", "conflict"]
    policy_id: uuid.UUID | None
    policy_version: int | None
    mode: Literal["sequential", "parallel", "none"]
    required_count: int
    levels: list[Rc432SimLevel]
    blockers: list[str]
    explanation: str


def _data(body: Rc432PolicyInput) -> dict[str, Any]:
    d = body.model_dump(mode="python")
    d["levels"] = [
        {
            **lv,
            "approver_role_id": lv["approver_role_id"],
            "delegates": [str(x) for x in lv["delegates"]],
        }
        for lv in d["levels"]
    ]
    d["min_amount"] = Decimal(d["min_amount"])
    d["max_amount"] = None if d["max_amount"] is None else Decimal(d["max_amount"])
    return d


def _json_levels(body: Rc432PolicyInput) -> list[dict[str, Any]]:
    return [
        {"order": lv.order, "name": lv.name, "approver_role_id": str(lv.approver_role_id) if lv.approver_role_id else None,
         "approver_user_id": str(lv.approver_user_id) if lv.approver_user_id else None, "delegates": [str(x) for x in lv.delegates]}
        for lv in sorted(body.levels, key=lambda x: x.order)
    ]  # fmt: skip


class PolicyMixin(VersionMixin):
    def policy_dto(self, caller: ModuleCaller, p: FpnaApprovalPolicy) -> Rc432Policy:
        editor = p.edited_by or p.created_by
        acts: list[Literal["activate", "retire"]] = []
        if caller.can("fpna_policy:manage"):
            if p.status == "draft" and editor != caller.context.actor_id:
                acts.append("activate")
            if p.status in ("draft", "active"):
                acts.append("retire")  # on a draft this is a rejection (or the editor's withdrawal)
        return Rc432Policy(
            id=p.id, version=p.version, status=p.status, policy_key=p.policy_key, name=p.name,
            transaction_type=p.transaction_type, project_id=p.project_id, department_id=p.department_id,
            currency=p.currency, min_amount=calc.text(p.min_amount),
            max_amount=None if p.max_amount is None else calc.text(p.max_amount), mode=p.mode,
            required_count=p.required_count, levels=[Rc432Level.model_validate(x) for x in p.levels],
            escalation=None if not p.escalation else Rc432Escalation.model_validate(p.escalation),
            delegation_allowed=p.delegation_allowed, effective_from=p.effective_from, expires_on=p.expires_on,
            created_by=p.created_by, activated_by=p.activated_by, created_at=p.created_at, actions=acts,
        )  # fmt: skip

    async def _policy(
        self, caller: ModuleCaller, pid: uuid.UUID, *, lock: bool = False
    ) -> FpnaApprovalPolicy:
        stmt = select(FpnaApprovalPolicy).where(
            FpnaApprovalPolicy.id == pid,
            FpnaApprovalPolicy.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Approval policy not found.")
        return row

    async def rc432_validate(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: Rc432PolicyInput,
        *,
        exclude: uuid.UUID | None = None,
    ) -> Rc432Validation:
        await self.project(caller, project_id)
        await self._refuse_foreign_project(caller, project_id, body.project_id)
        d = _data(body)
        d["levels"] = _json_levels(body)
        issues = await pol.validate(self.session, caller.organization_id, d, exclude_key=exclude)
        ok = not (issues["conflicts"] or issues["circular"] or issues["deadlocks"])
        return Rc432Validation(valid=ok, **issues)

    async def rc432_list_policy_approvers(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, transaction_type: str, kind: str,
        search: str | None, cursor: str | None, limit: int,
    ) -> Rc432ApproverPage:  # fmt: skip
        """Who could be named as an approver of this kind of transaction: only people (or roles) who hold the
        decision grant for it, so a policy manager cannot pick someone who could never decide. Names only; it is not
        the employee directory and needs the policy-management grant."""
        from sqlalchemy import text

        from app.core.cursor import decode_cursor, encode_cursor

        await self.project(caller, project_id)
        key = pol.DECIDE_KEY.get(transaction_type)
        if key is None:
            raise UnprocessableError("Unknown transaction type.")
        if kind == "role":
            sql = (
                "SELECT r.id, r.name AS label FROM module_roles r WHERE r.organization_id = :o AND r.module_id = 'crm' "
                "AND EXISTS (SELECT 1 FROM module_role_permissions p WHERE p.role_id = r.id AND p.permission = :k)"
            )
        else:
            sql = (
                "SELECT DISTINCT u.id, u.name AS label FROM users u JOIN module_memberships m ON m.account_id = u.account_id "
                "AND m.organization_id = u.organization_id AND m.module_id = 'crm' AND m.status = 'active' "
                "WHERE u.organization_id = :o AND u.status = 'active' AND EXISTS (SELECT 1 FROM module_role_permissions p "
                "WHERE p.role_id = m.role_id AND p.permission = :k)"
            )
        after = decode_cursor(cursor, 1)
        rows = (
            await self.session.execute(
                text(
                    f"SELECT * FROM ({sql}) x WHERE (CAST(:q AS text) IS NULL OR label ILIKE CAST(:q AS text)) "
                    "AND (CAST(:a AS uuid) IS NULL OR id > CAST(:a AS uuid)) ORDER BY id LIMIT :n"
                ),
                {
                    "o": caller.organization_id, "k": key, "n": limit + 1,
                    "q": f"%{search}%" if search else None, "a": uuid.UUID(after[0]) if after else None,
                },
            )
        ).all()  # fmt: skip
        page = rows[:limit]
        return Rc432ApproverPage(
            items=[
                Rc432ApproverOption(
                    id=r.id, label=r.label, kind="role" if kind == "role" else "user"
                )
                for r in page
            ],
            next_cursor=encode_cursor(str(page[-1].id)) if len(rows) > limit else None,
        )

    async def rc432_list_policies(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, transaction_type: str | None, status: str | None,
        cursor: str | None, limit: int,
    ) -> Rc432PolicyPage:  # fmt: skip
        await self.project(caller, project_id)
        stmt = select(FpnaApprovalPolicy).where(
            FpnaApprovalPolicy.organization_id == caller.organization_id
        )
        if transaction_type:
            stmt = stmt.where(FpnaApprovalPolicy.transaction_type == transaction_type)
        if status:
            stmt = stmt.where(FpnaApprovalPolicy.status == status)
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaApprovalPolicy.created_at,
                    FpnaApprovalPolicy.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        return Rc432PolicyPage(
            items=[self.policy_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc432_get_policy(
        self, caller: ModuleCaller, project_id: uuid.UUID, pid: uuid.UUID
    ) -> Rc432Policy:
        await self.project(caller, project_id)
        return self.policy_dto(caller, await self._policy(caller, pid))

    async def rc432_policy_versions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        pid: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
    ) -> Rc432PolicyPage:
        await self.project(caller, project_id)
        base = await self._policy(caller, pid)
        stmt = select(FpnaApprovalPolicy).where(
            FpnaApprovalPolicy.organization_id == caller.organization_id,
            FpnaApprovalPolicy.policy_key == base.policy_key,
        )
        rows = list(
            await self.session.scalars(stmt.order_by(FpnaApprovalPolicy.version.desc()).limit(100))
        )  # a policy has few versions: newest first, no paging needed
        return Rc432PolicyPage(items=[self.policy_dto(caller, r) for r in rows], next_cursor=None)

    async def _refuse_foreign_project(
        self, caller: ModuleCaller, project_id: uuid.UUID, scope: uuid.UUID | None
    ) -> None:
        """A policy scoped to a project binds only a project of the caller's own organization; another
        organization's project gets the same answer as one that does not exist, so nothing leaks. Policies are
        administered for the whole organization from any of its projects (the list is not filtered by the
        route's project), so a scope other than the route's project is allowed, behind the same project check
        the route itself passes (the project in the caller's organization, under the caller's grants)."""
        if scope is None or scope == project_id:
            return
        try:
            await self.project(caller, scope)
        except NotFoundError:
            raise UnprocessableError("That project is not in this organization.") from None

    async def _refuse_if_invalid(
        self, caller: ModuleCaller, body: Rc432PolicyInput, exclude: uuid.UUID | None
    ) -> None:
        d = _data(body)
        d["levels"] = _json_levels(body)
        issues = await pol.validate(self.session, caller.organization_id, d, exclude_key=exclude)
        bad = [*issues["conflicts"], *issues["circular"], *issues["deadlocks"]]
        if bad:
            raise UnprocessableError("; ".join(bad)[:900])

    def _fill(
        self, row: FpnaApprovalPolicy, body: Rc432PolicyInput, actor: uuid.UUID | None
    ) -> None:
        row.name, row.transaction_type, row.project_id, row.department_id = (
            body.name,
            body.transaction_type,
            body.project_id,
            body.department_id,
        )
        row.currency, row.min_amount = body.currency, Decimal(body.min_amount)
        row.max_amount = None if body.max_amount is None else Decimal(body.max_amount)
        row.mode, row.required_count = body.mode, body.required_count
        row.levels, row.escalation = (
            _json_levels(body),
            None
            if body.escalation is None
            else {
                k: (str(v) if isinstance(v, uuid.UUID) else v)
                for k, v in body.escalation.model_dump().items()
            },
        )
        row.delegation_allowed, row.effective_from, row.expires_on, row.reason = (
            body.delegation_allowed,
            body.effective_from,
            body.expires_on,
            body.reason,
        )
        row.edited_by = actor

    async def rc432_create_policy(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432PolicyInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432Policy]:
            await self._refuse_foreign_project(caller, project_id, body.project_id)
            await self._refuse_if_invalid(caller, body, None)
            row = FpnaApprovalPolicy(
                organization_id=caller.organization_id, policy_key=uuid.uuid4(), version=1, status="draft",
                created_by=caller.context.actor_id,
            )  # fmt: skip
            self._fill(row, body, caller.context.actor_id)
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_policy",
                row.id,
                1,
                "created",
                body.reason,
                [("name", None, body.name)],
            )
            return 201, self.policy_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.policy.create", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_update_policy(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        pid: uuid.UUID,
        body: Rc432PolicyInput,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432Policy]:
            row = await self._policy(caller, pid, lock=True)
            await self._refuse_foreign_project(caller, project_id, body.project_id)
            await self._refuse_if_invalid(caller, body, row.policy_key)
            if row.status == "draft":
                self._fill(row, body, caller.context.actor_id)
                await self.session.flush()
                self.audit(
                    caller,
                    project_id,
                    "fpna_policy",
                    row.id,
                    row.version,
                    "edited",
                    body.reason,
                    [("name", row.name, body.name)],
                )
                return 200, self.policy_dto(caller, row)
            latest = await self.session.scalar(
                select(FpnaApprovalPolicy.version)
                .where(FpnaApprovalPolicy.policy_key == row.policy_key)
                .order_by(FpnaApprovalPolicy.version.desc())
                .limit(1)
            )
            if (latest or 0) != row.version and row.status != "active":
                raise ConflictError("A newer version of this policy exists; change that one.")
            draft = await self.session.scalar(
                select(FpnaApprovalPolicy).where(
                    FpnaApprovalPolicy.policy_key == row.policy_key,
                    FpnaApprovalPolicy.status == "draft",
                )
            )
            if draft is not None:
                raise ConflictError(
                    "This policy already has a draft version; change or activate that one."
                )
            new = FpnaApprovalPolicy(
                organization_id=caller.organization_id, policy_key=row.policy_key, version=(latest or row.version) + 1,
                status="draft", created_by=caller.context.actor_id,
            )  # fmt: skip
            self._fill(new, body, caller.context.actor_id)
            self.session.add(new)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_policy",
                new.id,
                new.version,
                "new_version",
                body.reason,
                [("version", str(row.version), str(new.version))],
            )
            return 200, self.policy_dto(caller, new)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.policy.update.{pid}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_act_policy(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        pid: uuid.UUID,
        body: Rc432PolicyAction,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432Policy]:
            row = await self._policy(caller, pid, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            who = caller.context.actor_id
            if body.action == "activate":
                if row.status != "draft":
                    raise ConflictError(f"A {row.status} policy cannot be activated.")
                if (row.edited_by or row.created_by) == who:
                    raise ForbiddenError(
                        "A policy is activated by someone other than the person who last changed it."
                    )
                inp = Rc432PolicyInput(
                    name=row.name, transaction_type=row.transaction_type, project_id=row.project_id, department_id=row.department_id,
                    currency="INR", min_amount=calc.text(row.min_amount), max_amount=None if row.max_amount is None else calc.text(row.max_amount),
                    mode=row.mode, required_count=row.required_count, levels=[Rc432Level.model_validate(x) for x in row.levels],
                    escalation=None if not row.escalation else Rc432Escalation.model_validate(row.escalation),
                    delegation_allowed=row.delegation_allowed, effective_from=row.effective_from, expires_on=row.expires_on, reason=row.reason,
                )  # fmt: skip
                # a draft saved before the project check existed is checked again before it can bind anything
                await self._refuse_foreign_project(caller, project_id, row.project_id)
                await self._refuse_if_invalid(caller, inp, row.policy_key)
                for old in await self.session.scalars(
                    select(FpnaApprovalPolicy).where(
                        FpnaApprovalPolicy.policy_key == row.policy_key,
                        FpnaApprovalPolicy.status == "active",
                    )
                ):
                    old.status = "superseded"
                row.status, row.activated_by = "active", who
            else:
                if row.status not in ("draft", "active"):
                    raise ConflictError(f"A {row.status} policy cannot be retired.")
                row.status = "retired"
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_policy",
                row.id,
                row.version,
                body.action,
                body.reason,
                [("status", "", row.status)],
            )
            return 200, self.policy_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.policy.act.{pid}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_simulate(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432SimulationInput
    ) -> Rc432Simulation:
        await self.project(caller, project_id)
        res = await pol.resolve(
            self.session, caller.organization_id, transaction_type=body.transaction_type, project_id=body.project_id,
            department_id=body.department_id, amount=Decimal(body.amount), currency=body.currency, as_of=body.as_of,
        )  # fmt: skip
        if res.conflict:
            return Rc432Simulation(
                coverage="conflict", policy_id=None, policy_version=None, mode="none", required_count=0, levels=[],
                blockers=[f"'{p.name}' (version {p.version}) fits equally" for p in res.conflict],
                explanation="More than one policy of the same specificity covers this amount.",
            )  # fmt: skip
        if res.policy is None and res.uncovered:
            return Rc432Simulation(
                coverage="gap", policy_id=None, policy_version=None, mode="none", required_count=0, levels=[],
                blockers=["Policies are configured for this kind of transaction but no band covers this amount: the request would be refused."],
                explanation="A band must cover this amount (a maximum is inclusive, the next band begins above it); close the gap.",
            )  # fmt: skip
        if res.policy is None:
            return Rc432Simulation(
                coverage="gap", policy_id=None, policy_version=None, mode="none", required_count=0, levels=[], blockers=[],
                explanation="No approval policy is configured for this transaction: the project's approval workflow decides it as before.",
            )  # fmt: skip
        p = res.policy
        key = pol.DECIDE_KEY[body.transaction_type]
        levels: list[Rc432SimLevel] = []
        blockers: list[str] = []
        independent: set[uuid.UUID] = set()
        for lv in sorted(p.levels, key=lambda x: x["order"]):
            who = await pol.eligible(
                self.session, caller.organization_id, lv, key, p.delegation_allowed
            )
            apps = []
            for uid, name in sorted(who.items(), key=lambda kv: kv[1]):
                prepared = body.requested_by is not None and uid == body.requested_by
                apps.append(
                    Rc432SimApprover(
                        user_id=uid,
                        name=name,
                        eligible=not prepared,
                        reason="prepared the request" if prepared else None,
                    )
                )
                if not prepared:
                    independent.add(uid)
            if not any(a.eligible for a in apps):
                blockers.append(f"Level {lv['order']} has no independent eligible approver.")
            levels.append(Rc432SimLevel(order=lv["order"], name=lv["name"], approvers=apps))
        if p.mode == "parallel" and len(independent) < p.required_count:
            blockers.append(
                f"{p.required_count} approvals are required but only {len(independent)} independent approvers exist."
            )
        return Rc432Simulation(
            coverage="covered", policy_id=p.id, policy_version=p.version, mode=p.mode,
            required_count=len(levels) if p.mode == "sequential" else p.required_count, levels=levels, blockers=blockers,
            explanation=f"'{p.name}' version {p.version} applies ({p.mode}).",
        )  # fmt: skip
