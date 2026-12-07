"""Shared by the HRMS services: the audit entry, the one place a conflict becomes a message, and
the team a team-only caller may act on."""

import uuid
from dataclasses import dataclass, field

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.hrms.repository import HrmsRepository


@dataclass(frozen=True)
class Member:
    """One direct report, as a new record about them must name them."""

    employee_code: str
    user_id: uuid.UUID | None


@dataclass(frozen=True)
class Team:
    """The people a team-only caller (``hrms:team`` without ``hrms:view``) may act on: the employees
    whose manager is the caller's own employee record, never the caller."""

    own_employee_id: uuid.UUID | None
    own_user_id: uuid.UUID
    members: dict[uuid.UUID, Member] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.members

    @property
    def employee_ids(self) -> frozenset[uuid.UUID]:
        return frozenset(self.members)

    @property
    def user_ids(self) -> frozenset[uuid.UUID]:
        return frozenset(
            m.user_id
            for m in self.members.values()
            if m.user_id is not None and m.user_id != self.own_user_id
        )

    def covers(self, employee_id: uuid.UUID | None, user_id: uuid.UUID | None) -> bool:
        """Whether an existing record about ``employee_id`` / ``user_id`` belongs to someone on the
        team. Anything that names the caller is outside it, so nobody approves their own records."""
        if user_id == self.own_user_id or (
            employee_id is not None and employee_id == self.own_employee_id
        ):
            return False
        return employee_id in self.employee_ids or user_id in self.user_ids

    def admits(
        self, employee_id: uuid.UUID | None, employee_code: str, user_id: uuid.UUID | None
    ) -> bool:
        """Whether a new record may name this person: one report, by their employee id, with their
        own code and (if given) their own login. Payroll reads leave and timesheets by code, so a
        report's id paired with someone else's code would reach that other person's pay."""
        member = self.members.get(employee_id) if employee_id is not None else None
        return (
            member is not None
            and member.employee_code == employee_code
            and user_id in (None, member.user_id)
            and user_id != self.own_user_id
        )


async def team_scope(session: AsyncSession, ctx: AuthContext) -> Team | None:
    """``None`` when the caller acts company-wide (``hrms:view``, or no ``hrms:team``); otherwise
    their direct reports. No employee record of their own, or nobody reporting to it: an empty
    team."""
    if "hrms:view" in ctx.permissions or "hrms:team" not in ctx.permissions:
        return None
    repo = HrmsRepository(session)
    me = await repo.employee_for_user(ctx.organization.id, ctx.user.id)
    if me is None:
        return Team(None, ctx.user.id)
    reports = await repo.direct_reports(ctx.organization.id, me.id)
    return Team(
        own_employee_id=me.id,
        own_user_id=ctx.user.id,
        members={r["id"]: Member(r["employee_code"], r["user_id"]) for r in reports},
    )


class HrmsBase:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = HrmsRepository(session)

    async def _audit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str = "",
        target: uuid.UUID | None = None,
        target_type: str | None = None,
    ) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="HRMS",
            action=action,
            detail=detail,
            target_type=target_type,
            target_id=target,
        )

    async def _commit(self) -> None:
        """Commit. A race that the database's own rules catch (two people adding the same
        department, two check-ins at once) reads as a conflict, not a server error."""
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Someone else changed this at the same moment. Reload and try again."
            ) from exc

    async def _flush(self) -> None:
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Someone else changed this at the same moment. Reload and try again."
            ) from exc
