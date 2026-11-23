"""Booking drafts: one unfinished "New booking" form per person and project. Commits happen here.

Saving a draft that names a unit **holds** the unit for that person through the inventory module's
interface (the same rules and limits as the inventory ``hold`` action), so nobody else can book it
while the form is open. Changing the unit gives the old one back; discarding the draft gives the
unit back; making the booking converts the hold. A hold expires like any other, so a draft reports
whether its unit is still held.

The form is stored as the screen sent it, except that PAN and Aadhaar numbers are removed wherever
they appear: a draft is never a place to keep an identity number.
"""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ForbiddenError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.inventory.booking import hold_unit, live_hold, release_hold
from app.modules.sales.base import SalesBase
from app.modules.sales.models import BookingDraft
from app.modules.sales.schemas import DraftIn, DraftOut

_SECRET_KEYS = frozenset({"pan", "aadhaar", "aadhaar_no", "aadhaar_number"})
_HOLDERS = frozenset({"inventory:hold", "inventory:open", "inventory:manage"})
_NOTE = "Booking draft"


def scrub(value: Any) -> Any:
    """The form without any identity number, at any depth."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if str(k).lower() not in _SECRET_KEYS}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


class DraftService(SalesBase):
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        super().__init__(session)
        self.settings = settings

    async def _out(self, ctx: AuthContext, draft: BookingDraft) -> DraftOut:
        hold = await live_hold(self.session, draft.unit_id) if draft.unit_id else None
        mine = hold is not None and hold.held_by == ctx.user.id
        return DraftOut(
            lead_id=draft.lead_id,
            unit_id=draft.unit_id,
            form=draft.payload,
            unit_held=mine,
            hold_expires_at=hold.expires_at if mine and hold is not None else None,
            updated_at=draft.updated_at,
        )

    async def get(self, ctx: AuthContext, project_id: uuid.UUID) -> DraftOut | None:
        org = await self._project(ctx, project_id)
        draft = await self.repo.get_draft(org, project_id, ctx.user.id)
        return None if draft is None else await self._out(ctx, draft)

    async def save(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, body: DraftIn
    ) -> DraftOut:
        org = await self._project(ctx, project_id)
        if body.lead_id is not None:
            await self._lead(ctx, project_id, body.lead_id)
        current = await self.repo.get_draft(org, project_id, ctx.user.id)
        old_unit = current.unit_id if current is not None else None

        if body.unit_id is not None:
            if not _HOLDERS & ctx.permissions:
                raise ForbiddenError("Holding a unit for a draft needs permission to hold units.")
            # Hold the new unit first: if it cannot be held, the old hold and the draft stay as
            # they were.
            await hold_unit(
                self.session,
                org=org,
                project=project_id,
                unit_id=body.unit_id,
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
                hours=self.settings.inventory_hold_hours,
                max_holds=self.settings.inventory_max_active_holds_per_user,
                note=_NOTE,
            )
        if old_unit is not None and old_unit != body.unit_id:
            await release_hold(
                self.session,
                org=org,
                project=project_id,
                unit_id=old_unit,
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
                note=f"{_NOTE} changed",
            )

        form = scrub(body.form)
        if current is None:
            current = BookingDraft(
                organization_id=org,
                project_id=project_id,
                user_id=ctx.user.id,
                lead_id=body.lead_id,
                unit_id=body.unit_id,
                payload=form,
            )
            await self.repo.add_draft(current)
        else:
            current.lead_id = body.lead_id
            current.unit_id = body.unit_id
            current.payload = form
            await self.session.flush()
        await self.session.commit()
        await self.session.refresh(current)
        return await self._out(ctx, current)

    async def discard(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        org = await self._project(ctx, project_id)
        current = await self.repo.get_draft(org, project_id, ctx.user.id)
        if current is None:
            return
        if current.unit_id is not None:
            await release_hold(
                self.session,
                org=org,
                project=project_id,
                unit_id=current.unit_id,
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
                note=f"{_NOTE} discarded",
            )
        await self.repo.delete_draft(org, project_id, ctx.user.id)
        await self.session.commit()
