"""RC4.3.2: organization-wide department access needs a second person (D-04), and the people register
for access management (D-10).

A department assigned on one project is a direct assignment (``rc43CreateDepartmentScope``). A department
assigned on **every** project widens access everywhere, so it is requested here and decided by someone
who is neither the requester nor the person it is for. The register returns only what access management
needs: identity, code, department, designation, financial roles, assigned projects and access status.
"""

import uuid
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select, text

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.pagination import PageParams
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna.models import FpnaAccessRequest, FpnaDepartmentScope
from app.modules.fpna.rc4_access_impact import (
    Rc432AccessImpactFilter,
    Rc432AccessImpactPage,
    access_impact,
)
from app.modules.fpna.rc432 import PolicyMixin, Rc432, Reason
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Stored


class Rc432AccessRequestInput(Rc432):
    user_id: uuid.UUID
    department_id: uuid.UUID
    project_id: None = None
    reason: Reason


class Rc432AccessRequest(Rc432):
    id: uuid.UUID
    version: int
    user_id: uuid.UUID
    user_name: str
    department_id: uuid.UUID
    department_name: str
    project_id: uuid.UUID | None
    scope: Literal["project", "organization"]
    status: Literal["pending", "approved", "rejected", "cancelled"]
    reason: str
    requested_by: uuid.UUID | None
    requested_at: datetime
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    decision_reason: str | None
    actions: list[Literal["approve", "reject", "cancel"]]


class Rc432AccessRequestPage(Rc432):
    items: list[Rc432AccessRequest]
    next_cursor: str | None


class Rc432AccessDecision(Rc432):
    expected_version: int
    action: Literal["approve", "reject", "cancel"]
    reason: Reason


class Rc432Ref(Rc432):
    id: uuid.UUID
    name: str


class Rc432Person(Rc432):
    user_id: uuid.UUID
    employee_id: uuid.UUID | None
    employee_code: str | None
    display_name: str
    department: Rc432Ref | None
    designation: str | None
    financial_roles: list[str]
    assigned_projects: list[Rc432Ref]
    effective_mode: Literal["all", "departments", "none"]
    access_status: Literal["active", "suspended", "none"]


class Rc432PersonPage(Rc432):
    items: list[Rc432Person]
    next_cursor: str | None


class AccessMixin(PolicyMixin):
    async def _access_dto(self, caller: ModuleCaller, r: FpnaAccessRequest) -> Rc432AccessRequest:
        names = (
            await self.session.execute(
                text(
                    "SELECT u.name AS uname, d.name AS dname FROM users u, departments d "
                    "WHERE u.id = :u AND d.id = :d"
                ),
                {"u": r.user_id, "d": r.department_id},
            )
        ).first()
        acts: list[Literal["approve", "reject", "cancel"]] = []
        if r.status == "pending":
            who = caller.context.actor_id
            if caller.can("fpna_setup:manage") and who not in (r.requested_by, r.user_id):
                acts += ["approve", "reject"]
            if who == r.requested_by:
                acts.append("cancel")
        return Rc432AccessRequest(
            id=r.id, version=r.version, user_id=r.user_id, user_name=names.uname if names else "",
            department_id=r.department_id, department_name=names.dname if names else "",
            project_id=r.project_id, scope="project" if r.project_id else "organization",
            status=r.status,
            reason=r.reason, requested_by=r.requested_by, requested_at=r.created_at, decided_by=r.decided_by,
            decided_at=r.decided_at, decision_reason=r.decision_reason, actions=acts,
        )  # fmt: skip

    async def rc432_request_access(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432AccessRequestInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)
        org = caller.organization_id

        async def work() -> tuple[int, Rc432AccessRequest]:
            if body.user_id == caller.context.actor_id:
                raise ForbiddenError("You cannot request access for yourself.")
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
            if await self.session.scalar(
                select(FpnaDepartmentScope.id).where(
                    FpnaDepartmentScope.organization_id == org,
                    FpnaDepartmentScope.user_id == body.user_id,
                    FpnaDepartmentScope.department_id == body.department_id,
                    FpnaDepartmentScope.project_id.is_(None),
                )
            ):
                raise ConflictError("That person already has that department on every project.")
            if await self.session.scalar(
                select(FpnaAccessRequest.id).where(
                    FpnaAccessRequest.organization_id == org,
                    FpnaAccessRequest.user_id == body.user_id,
                    FpnaAccessRequest.department_id == body.department_id,
                    FpnaAccessRequest.status == "pending",
                )
            ):
                raise ConflictError("A request for that person and department is already waiting.")
            row = FpnaAccessRequest(
                organization_id=org, user_id=body.user_id, department_id=body.department_id,
                reason=body.reason, requested_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_access_request", row.id, 1, "requested", body.reason,
                [("department_id", None, str(body.department_id)), ("user_id", None, str(body.user_id))],
            )  # fmt: skip
            return 201, await self._access_dto(caller, row)

        return await self.idem.run(
            organization_id=org, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.access.request", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_list_access_requests(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, status: str | None, user_id: uuid.UUID | None,
        cursor: str | None, limit: int,
    ) -> Rc432AccessRequestPage:  # fmt: skip
        await self.project(caller, project_id)
        stmt = select(FpnaAccessRequest).where(
            FpnaAccessRequest.organization_id == caller.organization_id
        )
        if status:
            stmt = stmt.where(FpnaAccessRequest.status == status)
        if user_id:
            stmt = stmt.where(FpnaAccessRequest.user_id == user_id)
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaAccessRequest.created_at,
                    FpnaAccessRequest.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        return Rc432AccessRequestPage(
            items=[await self._access_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc432_decide_access(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        rid: uuid.UUID,
        body: Rc432AccessDecision,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)
        org = caller.organization_id

        async def work() -> tuple[int, Rc432AccessRequest]:
            r = await self.session.scalar(
                select(FpnaAccessRequest)
                .where(FpnaAccessRequest.id == rid, FpnaAccessRequest.organization_id == org)
                .with_for_update()
            )
            if r is None:
                raise NotFoundError("Access request not found.")
            if r.version != body.expected_version:
                raise StaleVersionError
            if r.status != "pending":
                raise ConflictError(f"A {r.status} request cannot be decided.")
            who = caller.context.actor_id
            if body.action == "cancel":
                if who != r.requested_by:
                    raise ForbiddenError("Only the person who asked can withdraw the request.")
                r.status = "cancelled"
            else:
                if who in (r.requested_by, r.user_id):
                    raise ForbiddenError(
                        "The request is decided by someone other than the requester and the person it is for."
                    )
                if body.action == "approve":
                    # the request gives a department on every project: only an all-departments holder grants it
                    # (the route gate already refuses limited people; this keeps the rule next to the write)
                    if not caller.can("fpna_access:all_departments"):
                        raise ForbiddenError(
                            "Only a person with access to all departments can give a department on every project."
                        )
                    if not await self.session.scalar(
                        text(
                            "SELECT 1 FROM departments WHERE id = :d AND organization_id = :o AND is_active"
                        ),
                        {"d": r.department_id, "o": org},
                    ):
                        raise UnprocessableError("That department is no longer active.")
                    self.session.add(
                        FpnaDepartmentScope(
                            organization_id=org,
                            user_id=r.user_id,
                            department_id=r.department_id,
                            project_id=None,
                            created_by=who,
                        )
                    )
                    r.status = "approved"
                else:
                    r.status = "rejected"
                r.decided_by, r.decided_at = who, datetime.now(UTC)
            r.decision_reason = body.reason
            r.version += 1
            await self.session.flush()
            self.audit(
                caller, project_id, "fpna_access_request", r.id, r.version, body.action, body.reason,
                [("status", "pending", r.status), ("department_id", None, str(r.department_id)), ("user_id", None, str(r.user_id))],
            )  # fmt: skip
            return 200, await self._access_dto(caller, r)

        return await self.idem.run(
            organization_id=org, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.access.decide.{rid}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_search_people(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, search: str | None, department_id: uuid.UUID | None,
        user_id: uuid.UUID | None, cursor: str | None, limit: int,
    ) -> Rc432PersonPage:  # fmt: skip
        await self.project(caller, project_id)
        org = caller.organization_id
        from app.core.cursor import decode_cursor, encode_cursor

        after = decode_cursor(cursor, 1)
        q = (
            "SELECT u.id AS user_id, u.name AS uname, u.status AS ustatus, e.id AS employee_id, e.employee_code,"
            " e.designation, d.id AS dep_id, d.name AS dep_name FROM users u"
            " LEFT JOIN employees e ON e.user_id = u.id AND e.organization_id = u.organization_id"
            " LEFT JOIN departments d ON d.id = e.department_id AND d.organization_id = u.organization_id"
            " WHERE u.organization_id = :o AND (CAST(:q AS text) IS NULL OR u.name ILIKE CAST(:q AS text)"
            " OR e.employee_code ILIKE CAST(:q AS text))"
            " AND (CAST(:d AS uuid) IS NULL OR e.department_id = CAST(:d AS uuid))"
            " AND (CAST(:u AS uuid) IS NULL OR u.id = CAST(:u AS uuid))"
            " AND (CAST(:a AS uuid) IS NULL OR u.id > CAST(:a AS uuid)) ORDER BY u.id LIMIT :n"
        )
        rows = (
            await self.session.execute(
                text(q),
                {"o": org, "q": f"%{search}%" if search else None, "d": department_id, "u": user_id,
                 "a": uuid.UUID(after[0]) if after else None, "n": limit + 1},
            )
        ).all()  # fmt: skip
        page = rows[:limit]
        out: list[Rc432Person] = []
        for r in page:
            roles = list(
                await self.session.scalars(
                    text(
                        "SELECT mr.name FROM module_memberships m JOIN module_roles mr ON mr.id = m.role_id "
                        "JOIN users u ON u.account_id = m.account_id AND u.organization_id = m.organization_id "
                        "WHERE u.id = :u AND m.module_id = 'crm' AND m.status = 'active'"
                    ).bindparams(u=r.user_id)
                )
            )
            grant = bool(
                await self.session.scalar(
                    text(
                        "SELECT 1 FROM users u JOIN module_memberships m ON m.account_id = u.account_id "
                        "AND m.organization_id = u.organization_id AND m.module_id = 'crm' AND m.status = 'active' "
                        "JOIN module_role_permissions p ON p.role_id = m.role_id "
                        "WHERE u.id = :u AND p.permission = 'fpna_access:all_departments' LIMIT 1"
                    ),
                    {"u": r.user_id},
                )
            )
            has_rows = bool(
                await self.session.scalar(
                    select(FpnaDepartmentScope.id)
                    .where(
                        FpnaDepartmentScope.organization_id == org,
                        FpnaDepartmentScope.user_id == r.user_id,
                    )
                    .limit(1)
                )
            )
            projects = (
                (
                    await self.session.execute(
                        text(
                            "SELECT DISTINCT p.id, p.name FROM team_members t JOIN projects p ON p.id = t.project_id "
                            "WHERE t.employee_id = :e AND t.status = 'active' AND t.organization_id = :o ORDER BY p.name"
                        ),
                        {"e": r.employee_id, "o": org},
                    )
                ).all()
                if r.employee_id
                else []
            )
            out.append(
                Rc432Person(
                    user_id=r.user_id,
                    employee_id=r.employee_id,
                    employee_code=r.employee_code,
                    display_name=r.uname,
                    department=Rc432Ref(id=r.dep_id, name=r.dep_name) if r.dep_id else None,
                    designation=r.designation,
                    financial_roles=roles,
                    assigned_projects=[Rc432Ref(id=p.id, name=p.name) for p in projects],
                    effective_mode="all" if grant else ("departments" if has_rows else "none"),
                    access_status="none"
                    if not roles
                    else ("active" if r.ustatus == "active" else "suspended"),
                )  # fmt: skip
            )
        return Rc432PersonPage(
            items=out,
            next_cursor=encode_cursor(str(page[-1].user_id)) if len(rows) > limit else None,
        )

    async def rc432_access_impact(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        page: PageParams,
        flt: Rc432AccessImpactFilter,
    ) -> Rc432AccessImpactPage:
        """D-11, read only: which roles keep every department, which are limited, and what a rollback
        would remove. Role names and counts only."""
        await self.project(caller, project_id)
        return await access_impact(self.session, caller.organization_id, project_id, page, flt)
