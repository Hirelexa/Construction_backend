"""Shared helpers for the sales services: the project check, who may see what, the audit entry and
the lead lookup. The lead is read through the leads module's public interface, never its tables."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.interface import LeadSummary, get_lead
from app.modules.sales.repository import SalesRepository, Viewer


class SalesBase:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = SalesRepository(session)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.repo.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    @staticmethod
    def viewer(ctx: AuthContext) -> Viewer:
        return Viewer(user_id=ctx.user.id, see_all="sales:view_all" in ctx.permissions)

    @staticmethod
    def viewer_all(ctx: AuthContext) -> Viewer:
        """For system steps (cancelling a booking puts its opportunity back) that must reach rows
        the caller might not list."""
        return Viewer(user_id=ctx.user.id, see_all=True)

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
            category="Sales",
            action=action,
            detail=detail,
            target_type=target_type,
            target_id=target,
        )

    async def _lead(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> LeadSummary:
        """A lead the caller may see, in this project, that is still in play."""
        lead = await get_lead(
            self.session,
            ctx.organization.id,
            project_id,
            lead_id,
            viewer_id=ctx.user.id,
            see_all="sales:view_all" in ctx.permissions,
        )
        if lead is None:
            raise NotFoundError("Lead not found.")
        if not lead.usable:
            raise ConflictError("The lead is archived, merged or anonymised.")
        return lead
