"""RC4.3: bank-match drafts that can be corrected, department scope, and forecast calculation versions.

* A match is prepared and corrected by one person (``fpna_bank:match``), sent by the maker
  (``fpna_bank:submit``) and decided by someone else (``fpna_bank:act``).
* A person can be limited to some departments (see ``scope.py``); this module manages those limits.
* Every new forecast snapshot keeps how it was made; a snapshot made before that says so.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.forecast.models import CashflowForecast, ForecastVersion
from app.modules.fpna import calc
from app.modules.fpna.contract import Rc4Match, Rc4MatchInput, Rc4MatchPart
from app.modules.fpna.errors import ApprovalRequiredError, InvalidTransitionError
from app.modules.fpna.models import (
    FpnaDepartmentScope,
    FpnaForecast,
    FpnaJob,
    FpnaMatch,
    FpnaMatchHistory,
    FpnaMatchPart,
)
from app.modules.fpna.rc42 import TransferMixin
from app.modules.fpna.scope import scope_coverage, scope_of
from app.modules.planhub.actions import open_action
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Stored
from app.modules.planhub.models import PlanningAudit

Reason = Annotated[str, StringConstraints(min_length=3, max_length=1000, strip_whitespace=True)]


class Rc43(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rc43MatchEdit(Rc43):
    expected_version: int = Field(ge=1)
    reason: Reason
    allocations: Annotated[list[Rc4MatchPart], Field(min_length=1)]


class Rc43ScopeInput(Rc43):
    user_id: uuid.UUID
    department_id: uuid.UUID
    project_id: uuid.UUID | None = None


class Rc43Scope(Rc43):
    id: uuid.UUID
    user_id: uuid.UUID
    department_id: uuid.UUID
    project_id: uuid.UUID | None


class Rc43ScopePage(Rc43):
    items: list[Rc43Scope]


class Rc43Department(Rc43):
    id: uuid.UUID
    name: str


class Rc431Reassign(Rc43):
    expected_version: int = Field(ge=1)
    to_user_id: uuid.UUID
    reason: Reason


class Rc431Entry(Rc43):
    version: int
    action: str
    actor_id: uuid.UUID | None
    to_owner_id: uuid.UUID | None
    reason: str | None
    at: datetime


class Rc431History(Rc43):
    match_id: uuid.UUID
    status: str
    version: int
    owner_id: uuid.UUID | None
    created_by: uuid.UUID | None
    submitted_by: uuid.UUID | None
    entries: list[Rc431Entry]


class Rc431Assignment(Rc43):
    scope_id: uuid.UUID
    department_id: uuid.UUID
    department_name: str
    project_id: uuid.UUID | None


class Rc431Access(Rc43):
    """What one person can reach on this project: ``all`` (the role grant), ``departments`` or ``none``."""

    user_id: uuid.UUID
    user_name: str
    mode: Literal["all", "departments", "none"]
    all_departments_grant: bool
    departments: list[Rc43Department]
    assignments: list[Rc431Assignment]
    note: str


class Rc431Change(Rc43):
    id: uuid.UUID
    at: datetime
    actor_id: uuid.UUID | None
    action: Literal["granted", "revoked"]
    scope_id: uuid.UUID
    user_id: uuid.UUID | None
    department_id: uuid.UUID | None
    project_id: uuid.UUID | None


class Rc431ChangePage(Rc43):
    items: list[Rc431Change]


class Rc43MyAssignment(Rc43):
    department_id: uuid.UUID
    department_name: str
    coverage: Literal["organization", "project"]


class Rc43MyScope(Rc43):
    limited: bool
    # the role grant fpna_access:all_departments (every department); an organization-wide department
    # (an approved access request) is NOT this: it is one department on every project, in assignments
    all_departments_grant: bool
    departments: list[Rc43Department]
    assignments: list[Rc43MyAssignment] = Field(default_factory=list)
    note: str


class Rc43Version(Rc43):
    forecast_id: uuid.UUID
    kind: Literal["planning", "collections"]
    version_known: bool
    engine_version: str | None
    calculated_at: datetime
    as_of: date
    pinned: bool | None
    scenario_id: uuid.UUID | None
    source_fingerprint: str | None
    source_versions: dict[str, Any] | None
    assumptions: dict[str, Any] | None
    trigger: str | None
    parent_id: uuid.UUID | None
    note: str | None
    # RC4 final.2, only from what the snapshot recorded (null when it did not record it, never guessed):
    # whether financing was asked for, and whether the calculation applied it (a scenario can turn it off).
    include_financing: bool | None = None
    financing_effective: bool | None = None


class Rc43VersionPage(Rc43):
    items: list[Rc43Version]
    next_cursor: str | None


class Rc43Difference(Rc43):
    key: str
    left: str
    right: str


class Rc43Comparison(Rc43):
    kind: Literal["planning", "collections"]
    left: Rc43Version
    right: Rc43Version
    same_engine: bool | None
    same_cutoff: bool
    same_scenario: bool
    same_source_fingerprint: bool | None
    # both versions recorded the financing they applied and it is the same (null: one did not record it)
    same_financing: bool | None = None
    identical: bool
    differences: list[Rc43Difference]


class Rc43Recalculation(Rc43):
    queued: bool
    kind: Literal["planning", "collections"]
    parent_id: uuid.UUID
    as_of: date
    note: str


LEGACY = "Made before calculation versions were kept: the engine version is unknown."


def _financing(kind: str, f: Any, v: ForecastVersion | None) -> tuple[bool | None, bool | None]:
    """(asked for, applied) from what the snapshot itself recorded; None where it recorded nothing.
    The request is in every planning snapshot's run; what was applied is kept from RC4 final.2 on."""
    if kind != "planning":
        return None, None
    recorded = ((v.assumptions or {}).get("financing") if v is not None else None) or {}
    run = f.run or {}
    requested = recorded.get("requested", run.get("include_financing"))
    effective = recorded.get("effective")
    return (
        None if requested is None else bool(requested),
        None if effective is None else bool(effective),
    )


class VersionMixin(TransferMixin):
    # --- bank matches that can be corrected -------------------------------------------------------

    async def rc43_update_match(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc43MatchEdit,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Match]:
            m = await self._match_row(caller, project_id, id, lock=True)
            if m.version != body.expected_version:
                raise StaleVersionError
            if m.status not in ("draft", "returned"):
                raise InvalidTransitionError(f"A {m.status} match cannot be corrected.")
            if m.owner_id != caller.context.actor_id:
                raise ForbiddenError(
                    "This match is held by someone else; ask a supervisor to assign it to you."
                )
            data = Rc4MatchInput(
                bank_row_id=m.bank_row_id, bank_version=m.bank_version, reason=body.reason,
                reversal_of=m.reversal_of, allocations=body.allocations,
            )  # fmt: skip
            await self._check_match(caller, project_id, data, self_id=m.id)
            old = list(
                await self.session.scalars(
                    select(FpnaMatchPart).where(FpnaMatchPart.match_id == m.id)
                )
            )
            for part in old:
                await self.session.delete(part)
            await self.session.flush()
            for p in body.allocations:
                self.session.add(
                    FpnaMatchPart(
                        organization_id=caller.organization_id, project_id=project_id, match_id=m.id,
                        cash_id=p.cash_id, cash_version=p.version, amount=calc.dec(p.amount),
                    )
                )  # fmt: skip
            before = calc.text(sum((x.amount for x in old), Decimal(0)))
            m.reason = body.reason
            m.version += 1
            await self.session.flush()
            await self.match_history(caller, m, "corrected", body.reason)
            self.audit(
                caller, project_id, "fpna_match", m.id, m.version, "corrected", body.reason,
                [("amount", before, calc.text(sum((calc.dec(p.amount) for p in body.allocations), Decimal(0))))],
            )  # fmt: skip
            return 200, await self.match_dto(caller, m)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.match.edit.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc431_reassign_match(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc431Reassign,
        key: str,
    ) -> Stored:
        """A supervisor hands a draft or returned match to another preparer, with a reason. The history
        keeps every holder, and none of them can later decide the match."""
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc431History]:
            m = await self._match_row(caller, project_id, id, lock=True)
            if m.version != body.expected_version:
                raise StaleVersionError
            if m.status not in ("draft", "returned"):
                raise InvalidTransitionError(f"A {m.status} match cannot be reassigned.")
            if body.to_user_id == m.owner_id:
                raise ConflictError("That person already holds this match.")
            if body.to_user_id == caller.context.actor_id:
                raise ForbiddenError("You cannot assign a match to yourself.")
            if not await self.user_can(caller.organization_id, body.to_user_id, "fpna_bank:match"):
                raise UnprocessableError("That person cannot prepare bank matches.")
            before = m.owner_id
            m.owner_id = body.to_user_id
            m.version += 1
            await self.session.flush()
            await self.match_history(caller, m, "assigned", body.reason, body.to_user_id)
            await open_action(
                self.session, organization_id=caller.organization_id, project_id=project_id,
                kind="fpna_match_assigned", source_type="fpna_match", source_id=m.id,
                message=f"Bank match {m.id} was assigned to you: {body.reason}"[:280],
                requested_by=caller.context.actor_id, owner_id=body.to_user_id,
            )  # fmt: skip
            self.audit(
                caller, project_id, "fpna_match", m.id, m.version, "assigned", body.reason,
                [("owner_id", str(before) if before else None, str(body.to_user_id))],
            )  # fmt: skip
            return 200, await self._match_history_dto(m)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.match.assign.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def _match_history_dto(self, m: FpnaMatch) -> Rc431History:
        rows = await self.session.scalars(
            select(FpnaMatchHistory)
            .where(FpnaMatchHistory.match_id == m.id)
            .order_by(
                FpnaMatchHistory.match_version, FpnaMatchHistory.created_at, FpnaMatchHistory.id
            )
            .limit(500)
        )
        return Rc431History(
            match_id=m.id, status=m.status, version=m.version, owner_id=m.owner_id,
            created_by=m.created_by, submitted_by=m.submitted_by,
            entries=[
                Rc431Entry(
                    version=r.match_version, action=r.action, actor_id=r.actor_id,
                    to_owner_id=r.to_owner_id, reason=r.reason, at=r.created_at,
                )
                for r in rows
            ],
        )  # fmt: skip

    async def rc431_match_history(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc431History:
        await self.project(caller, project_id)
        return await self._match_history_dto(await self._match_row(caller, project_id, id))

    async def user_can(self, org: uuid.UUID, user_id: uuid.UUID, key: str) -> bool:
        """Whether the person's roles grant the key (a read of the role grants, nothing is changed)."""
        return bool(
            await self.session.scalar(
                text(
                    "SELECT 1 FROM users u JOIN module_memberships m ON m.account_id = u.account_id "
                    "AND m.organization_id = u.organization_id AND m.module_id = 'crm' AND m.status = 'active' "
                    "JOIN module_role_permissions p ON p.role_id = m.role_id "
                    "WHERE u.id = :u AND u.organization_id = :o AND p.permission = :k LIMIT 1"
                ),
                {"u": user_id, "o": org, "k": key},
            )
        )

    async def rc431_effective_access(
        self, caller: ModuleCaller, project_id: uuid.UUID, user_id: uuid.UUID
    ) -> Rc431Access:
        """Review one person's access on this project, as the server applies it (read only)."""
        await self.project(caller, project_id)
        org = caller.organization_id
        who = await self.session.scalar(
            text("SELECT name FROM users WHERE id = :u AND organization_id = :o"),
            {"u": user_id, "o": org},
        )
        if who is None:
            raise NotFoundError("That person is not found.")
        grant = await self.user_can(org, user_id, "fpna_access:all_departments")
        rows = (
            await self.session.execute(
                text(
                    "SELECT s.id, s.department_id, d.name, s.project_id FROM fpna_department_scopes s "
                    "JOIN departments d ON d.id = s.department_id WHERE s.organization_id = :o "
                    "AND s.user_id = :u ORDER BY d.name, s.created_at"
                ),
                {"o": org, "u": user_id},
            )
        ).all()
        assignments = [
            Rc431Assignment(scope_id=r.id, department_id=r.department_id, department_name=r.name, project_id=r.project_id)
            for r in rows
        ]  # fmt: skip
        here = {r.department_id: r.name for r in rows if r.project_id in (None, project_id)}
        names = [Rc43Department(id=i, name=n) for i, n in sorted(here.items(), key=lambda x: x[1])]
        if grant:
            mode, note = "all", "All departments, by the role's explicit all-departments grant."
        elif names:
            mode, note = "departments", "Only the assigned departments on this project."
        else:
            mode, note = "none", "No departmental access on this project: nothing is assigned."
        return Rc431Access(
            user_id=user_id, user_name=who, mode=mode, all_departments_grant=grant,
            departments=[] if grant else names, assignments=assignments, note=note,
        )  # fmt: skip

    async def rc431_access_changes(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, user_id: uuid.UUID | None, limit: int
    ) -> Rc431ChangePage:
        """Who granted or revoked department access, newest first (from the audit trail)."""
        await self.project(caller, project_id)
        stmt = select(PlanningAudit).where(
            PlanningAudit.organization_id == caller.organization_id,
            PlanningAudit.source_type == "fpna_department_scope",
        )
        rows = list(
            await self.session.scalars(
                stmt.order_by(PlanningAudit.occurred_at.desc(), PlanningAudit.id.desc()).limit(500)
            )
        )
        items: list[Rc431Change] = []
        for r in rows:
            fields = {
                c["field"]: (c["after"] if r.action == "granted" else c["before"])
                for c in (r.detail or {}).get("changes", [])
            }
            who = uuid.UUID(fields["user_id"]) if fields.get("user_id") else None
            if user_id is not None and who != user_id:
                continue
            items.append(
                Rc431Change(
                    id=r.id,
                    at=r.occurred_at,
                    actor_id=r.actor_id,
                    action="granted" if r.action == "granted" else "revoked",
                    scope_id=r.source_id,
                    user_id=who,
                    department_id=uuid.UUID(fields["department_id"])
                    if fields.get("department_id")
                    else None,
                    project_id=uuid.UUID(fields["project_id"])
                    if fields.get("project_id")
                    else None,
                )  # fmt: skip
            )
        return Rc431ChangePage(items=items[:limit])

    # --- department scope -------------------------------------------------------------------------

    async def rc43_list_scopes(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, user_id: uuid.UUID | None
    ) -> Rc43ScopePage:
        await self.project(caller, project_id)
        stmt = select(FpnaDepartmentScope).where(
            FpnaDepartmentScope.organization_id == caller.organization_id
        )
        if user_id:
            stmt = stmt.where(FpnaDepartmentScope.user_id == user_id)
        rows = await self.session.scalars(
            stmt.order_by(FpnaDepartmentScope.user_id, FpnaDepartmentScope.created_at).limit(200)
        )
        return Rc43ScopePage(
            items=[
                Rc43Scope(id=r.id, user_id=r.user_id, department_id=r.department_id, project_id=r.project_id)
                for r in rows
            ]
        )  # fmt: skip

    async def _guard_scope_change(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        user_id: uuid.UUID,
        department_id: uuid.UUID,
        on_project: uuid.UUID | None,
    ) -> None:
        """No escalation through this API: nobody changes their own limits, and a person who is limited
        can only give or take departments they can see themselves (a row for every project needs the
        all-departments grant). The all-departments grant itself is a role grant, never given here."""
        if user_id == caller.context.actor_id:
            raise ForbiddenError("You cannot change your own department access.")
        mine = await scope_of(self.session, caller, project_id)
        if mine is not None and (department_id not in mine or on_project is None):
            raise ForbiddenError("You can only manage departments you can access yourself.")

    async def rc43_create_scope(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc43ScopeInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)
        org = caller.organization_id

        async def work() -> tuple[int, Rc43Scope]:
            await self._guard_scope_change(
                caller, project_id, body.user_id, body.department_id, body.project_id
            )
            if not await self.session.scalar(
                text("SELECT 1 FROM users WHERE id = :u AND organization_id = :o"),
                {"u": body.user_id, "o": org},
            ):
                raise UnprocessableError("That person is not in this organization.")
            if not await self.session.scalar(
                text(
                    "SELECT 1 FROM departments WHERE id = :d AND organization_id = :o AND is_active"
                ),
                {"d": body.department_id, "o": org},
            ):
                raise UnprocessableError(
                    "That department is not an active department of this organization."
                )
            if body.project_id is not None and not await self.session.scalar(
                text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
                {"p": body.project_id, "o": org},
            ):
                raise UnprocessableError("That project is not in this organization.")
            if body.project_id is None:
                raise ApprovalRequiredError(
                    "A department on every project needs a second person's approval: "
                    "send an access request (rc432RequestAccess)."
                )
            dup = await self.session.scalar(
                select(FpnaDepartmentScope.id).where(
                    FpnaDepartmentScope.organization_id == org,
                    FpnaDepartmentScope.user_id == body.user_id,
                    FpnaDepartmentScope.department_id == body.department_id,
                    FpnaDepartmentScope.project_id.is_(None)
                    if body.project_id is None
                    else FpnaDepartmentScope.project_id == body.project_id,
                )
            )
            if dup is not None:
                raise ConflictError("That person already has that department on that project.")
            row = FpnaDepartmentScope(
                organization_id=org, user_id=body.user_id, department_id=body.department_id,
                project_id=body.project_id, created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_department_scope", row.id, 1, "granted", None,
                [
                    ("department_id", None, str(body.department_id)),
                    ("user_id", None, str(body.user_id)),
                    ("project_id", None, str(body.project_id) if body.project_id else None),
                ],
            )  # fmt: skip
            return 201, Rc43Scope(
                id=row.id,
                user_id=row.user_id,
                department_id=row.department_id,
                project_id=row.project_id,
            )

        return await self.idem.run(
            organization_id=org, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.scope.create", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc43_delete_scope(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc43Scope]:
            row = await self.session.scalar(
                select(FpnaDepartmentScope)
                .where(
                    FpnaDepartmentScope.id == id,
                    FpnaDepartmentScope.organization_id == caller.organization_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("That scope is not found.")
            await self._guard_scope_change(
                caller, project_id, row.user_id, row.department_id, row.project_id
            )
            dto = Rc43Scope(
                id=row.id,
                user_id=row.user_id,
                department_id=row.department_id,
                project_id=row.project_id,
            )
            await self.session.delete(row)
            self.audit(
                caller,
                project_id,
                "fpna_department_scope",
                id,
                1,
                "revoked",
                None,
                [
                    ("department_id", str(dto.department_id), None),
                    ("user_id", str(dto.user_id), None),
                    ("project_id", str(dto.project_id) if dto.project_id else None, None),
                ],
            )
            await self.session.flush()
            return 200, dto

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.scope.delete.{id}", key=key, payload={"id": str(id)}, work=work,
        )  # fmt: skip

    async def rc43_my_scope(self, caller: ModuleCaller, project_id: uuid.UUID) -> Rc43MyScope:
        await self.project(caller, project_id)
        allowed = await scope_of(self.session, caller, project_id)
        grant = caller.can("fpna_access:all_departments")
        if allowed is None:
            return Rc43MyScope(
                limited=False, all_departments_grant=grant, departments=[],
                note="All departments.",
            )  # fmt: skip
        names = []
        if allowed:
            rows = await self.session.execute(
                text(
                    "SELECT id, name FROM departments WHERE organization_id = :o AND id = ANY(CAST(:d AS uuid[])) ORDER BY name"
                ),
                {"o": caller.organization_id, "d": list(allowed)},
            )
            names = [Rc43Department(id=r.id, name=r.name) for r in rows]
        coverage = await scope_coverage(self.session, caller, project_id)
        assigned = [
            Rc43MyAssignment(department_id=d.id, department_name=d.name, coverage=coverage[d.id])
            for d in names
            if d.id in coverage
        ]
        return Rc43MyScope(
            limited=True, all_departments_grant=False, departments=names, assignments=assigned,
            note="You see and prepare only these departments on this project."
            if names
            else "No department is assigned to you on this project: you have no departmental access.",
        )  # fmt: skip

    # --- forecast versions ------------------------------------------------------------------------

    async def _version_dto(self, kind: str, f: Any, v: ForecastVersion | None) -> Rc43Version:
        requested, effective = _financing(kind, f, v)
        if v is not None:
            return Rc43Version(
                forecast_id=f.id, kind=kind,
                version_known=True, engine_version=v.engine_version, calculated_at=v.calculated_at,
                as_of=v.as_of, pinned=v.pinned, scenario_id=v.scenario_id,
                source_fingerprint=v.source_fingerprint, source_versions=v.source_versions,
                assumptions=v.assumptions, trigger=v.trigger, parent_id=v.parent_id, note=None,
                include_financing=requested, financing_effective=effective,
            )  # fmt: skip
        as_of = date.fromisoformat(str(f.run["as_of"])) if kind == "planning" else f.as_of
        fingerprint = f.fingerprint if kind == "planning" else (f.summary or {}).get("fingerprint")
        return Rc43Version(
            forecast_id=f.id, kind=kind,
            version_known=False, engine_version=None,
            calculated_at=f.generated_at if kind == "planning" else f.computed_at, as_of=as_of, pinned=None,
            scenario_id=f.scenario_id, source_fingerprint=fingerprint, source_versions=None,
            assumptions=None, trigger=None, parent_id=None, note=LEGACY,
            include_financing=requested, financing_effective=effective,
        )  # fmt: skip

    async def _snapshot(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID
    ) -> tuple[str, Any, ForecastVersion | None]:
        org = caller.organization_id
        for kind, model in (("collections", CashflowForecast), ("planning", FpnaForecast)):
            f = await self.session.scalar(
                select(model).where(
                    model.id == fid, model.project_id == project_id, model.organization_id == org
                )
            )
            if f is not None:
                v = await self.session.scalar(
                    select(ForecastVersion).where(
                        ForecastVersion.kind == kind, ForecastVersion.forecast_id == fid
                    )
                )
                return kind, f, v
        raise NotFoundError("Forecast not found.")

    async def rc43_get_forecast_version(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc43Version:
        await self.project(caller, project_id)
        kind, f, v = await self._snapshot(caller, project_id, id)
        return await self._version_dto(kind, f, v)

    async def rc43_list_forecast_versions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        kind: str,
        cursor: str | None,
        limit: int,
    ) -> Rc43VersionPage:
        await self.project(caller, project_id)
        model: Any = CashflowForecast if kind == "collections" else FpnaForecast
        stamp = model.computed_at if kind == "collections" else model.generated_at
        stmt = select(model).where(
            model.project_id == project_id, model.organization_id == caller.organization_id
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, stamp, model.id, cursor, limit, newest_first=True)
            )
        )
        versions = {
            v.forecast_id: v
            for v in await self.session.scalars(
                select(ForecastVersion).where(
                    ForecastVersion.kind == kind,
                    ForecastVersion.forecast_id.in_([r.id for r in rows]),
                )
            )
        }
        last = rows[limit - 1] if len(rows) > limit else None
        from app.core.cursor import encode_cursor

        return Rc43VersionPage(
            items=[await self._version_dto(kind, r, versions.get(r.id)) for r in rows[:limit]],
            next_cursor=None if last is None else encode_cursor((last.computed_at if kind == "collections" else last.generated_at).isoformat(), last.id),
        )  # fmt: skip

    async def rc43_recalculate_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, key: str
    ) -> Stored:
        """The same cutoff, scenario and settings worked out again as a new snapshot that follows this one."""
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc43Recalculation]:
            kind, f, _ = await self._snapshot(caller, project_id, id)
            if kind == "collections":
                from app.modules.forecast.interface import queue_forecast_job

                queued = await queue_forecast_job(
                    self.session,
                    f,
                    as_of=f.as_of,
                    trigger="recalculation",
                    requested_by=caller.context.actor_id,
                )
                as_of = f.as_of
            else:
                from app.modules.fpna.contract import Rc4Run

                run = Rc4Run.model_validate(f.run)
                params = run.model_dump(mode="json", exclude_none=True)
                coalesce = calc.digest([str(project_id), params])
                waiting = await self.session.scalar(
                    select(FpnaJob.id).where(
                        FpnaJob.project_id == project_id,
                        FpnaJob.coalesce_key == coalesce,
                        FpnaJob.state.in_(("queued", "running")),
                    )
                )
                queued = waiting is None
                if queued:
                    try:
                        async with self.session.begin_nested():
                            self.session.add(
                                FpnaJob(
                                    organization_id=caller.organization_id, project_id=project_id, params=params,
                                    coalesce_key=coalesce, requested_by=caller.context.actor_id,
                                    trigger="recalculation", parent_id=f.id,
                                )
                            )  # fmt: skip
                            await self.session.flush()
                    except IntegrityError:
                        queued = False  # a simultaneous request queued the same run first
                as_of = run.as_of
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_forecast_job",
                f.id,
                1,
                "recalculation_asked",
                None,
                [("as_of", None, as_of.isoformat())],
            )
            return 202, Rc43Recalculation(
                queued=queued, kind=kind, parent_id=f.id, as_of=as_of,
                note="A new snapshot follows the worker's next pass; the original is never changed."
                if queued else "The same run is already waiting.",
            )  # fmt: skip

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.forecast.recalc.{id}", key=key, payload={"id": str(id)}, work=work,
        )  # fmt: skip

    async def _figures(self, kind: str, f: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        if kind == "planning":
            for p in f.periods:
                for field in (
                    "opening",
                    "collected",
                    "other_in",
                    "financing_in",
                    "operating_out",
                    "investing_out",
                    "principal",
                    "interest",
                    "fees",
                    "closing",
                ):
                    out[f"{p['start']}:{field}"] = str(p[field])
        else:
            rows = await self.session.execute(
                text(
                    "SELECT to_char(date_trunc('month', coalesce(expected_on, contract_due_on, actual_on)), 'YYYY-MM') AS m,"
                    " stage, sum(amount) AS total FROM forecast_entries WHERE forecast_id = :f AND direction = 'in'"
                    " AND coalesce(expected_on, contract_due_on, actual_on) IS NOT NULL GROUP BY 1, 2"
                ),
                {"f": f.id},
            )
            for r in rows:
                out[f"{r.m}:{r.stage}"] = calc.text(Decimal(r.total))
        return out

    async def rc43_compare_forecasts(
        self, caller: ModuleCaller, project_id: uuid.UUID, left: uuid.UUID, right: uuid.UUID
    ) -> Rc43Comparison:
        await self.project(caller, project_id)
        kl, fl, vl = await self._snapshot(caller, project_id, left)
        kr, fr, vr = await self._snapshot(caller, project_id, right)
        if kl != kr:
            raise UnprocessableError("Compare two forecasts of the same kind.")
        a, b = await self._version_dto(kl, fl, vl), await self._version_dto(kr, fr, vr)
        la, lb = await self._figures(kl, fl), await self._figures(kr, fr)
        diffs = [
            Rc43Difference(key=k, left=la.get(k, "-"), right=lb.get(k, "-"))
            for k in sorted(la.keys() | lb.keys())
            if la.get(k) != lb.get(k)
        ]
        same_engine = (
            a.engine_version == b.engine_version if a.version_known and b.version_known else None
        )
        return Rc43Comparison(
            kind=kl,
            left=a, right=b, same_engine=same_engine, same_cutoff=a.as_of == b.as_of,
            same_scenario=a.scenario_id == b.scenario_id,
            same_source_fingerprint=a.source_fingerprint == b.source_fingerprint
            if a.source_fingerprint and b.source_fingerprint else None,
            same_financing=a.financing_effective == b.financing_effective
            if a.financing_effective is not None and b.financing_effective is not None else None,
            identical=not diffs, differences=diffs,
        )  # fmt: skip


__all__ = ["ForbiddenError", "VersionMixin"]
