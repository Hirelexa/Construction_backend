"""Communication with owners: the emails, WhatsApp messages and calls to the owner of a booking,
and the reports on them (sent, not replied, reply rate, response time, open rate, bounced).

Every number is worked out from the rows of ``owner_communications``; nothing is stored as a
total. A row starts as "sent" and moves forward once: sent -> opened -> replied, or sent -> bounced.
Only this module commits.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.errors import ConflictError, ErrorResponse, NotFoundError
from app.modules.auth.dependencies import (
    AuthContext,
    ClientDep,
    ClientInfo,
    CurrentAuth,
    require_permission,
)
from app.modules.owners.common import audit
from app.modules.owners.export import MAX_EXPORT_ROWS, MEDIA_TYPES, ExportFormat, export_stream
from app.modules.owners.models import OwnerCommunication
from app.modules.sales.models import Booking

Channel = Literal["email", "whatsapp", "call"]
Tab = Literal["all", "not_replied", "not_opened", "opened", "replied", "bounced"]
_TABS = ("all", "not_replied", "not_opened", "opened", "replied", "bounced")
_RATE = Decimal("0.1")

# --- shapes ---------------------------------------------------------------------------------


class CommunicationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Channel
    subject: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    # When it went out; now when left out. It cannot be in the future.
    sent_at: datetime | None = None


class CommunicationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["opened", "replied", "bounced"]


class CommunicationOut(BaseModel):
    id: uuid.UUID
    booking_id: uuid.UUID
    booking_number: int
    unit_number: str
    tower: str
    owner_name: str
    channel: Channel
    subject: str
    status: Literal["sent", "opened", "replied", "bounced"]
    sent_by_name: str | None
    sent_at: datetime
    opened_at: datetime | None
    replied_at: datetime | None
    bounced_at: datetime | None


class CommunicationStats(BaseModel):
    sent: int
    not_replied: int
    replied: int
    opened: int
    bounced: int
    reply_rate: Decimal | None  # percent of what was sent; null when nothing was sent
    open_rate: Decimal | None
    bounce_rate: Decimal | None
    avg_response_seconds: int | None  # from sent to replied; null until something is replied to


class CommunicationReport(BaseModel):
    stats: CommunicationStats
    counts: dict[str, int]  # the number on each tab
    items: list[CommunicationOut]
    total: int  # of the tab shown
    page: int
    rows: int


class SenderOut(BaseModel):
    id: uuid.UUID
    name: str


# --- reads and writes -----------------------------------------------------------------------

_OWNER = (
    "coalesce((SELECT c.full_name FROM booking_parties bp JOIN customers c ON c.id = bp.customer_id"
    " WHERE bp.booking_id = b.id AND bp.role = 'primary' LIMIT 1), b.buyer_name)"
)
_TODAY = "(now() AT TIME ZONE (SELECT p.timezone FROM projects p WHERE p.id = :project))"
_TAB_SQL = {
    "all": "true",
    "not_replied": "c.status IN ('sent', 'opened')",
    "not_opened": "c.status = 'sent'",
    "opened": "c.opened_at IS NOT NULL",
    "replied": "c.status = 'replied'",
    "bounced": "c.status = 'bounced'",
}
_FROM = (
    "FROM owner_communications c "
    "JOIN bookings b ON b.id = c.booking_id AND b.organization_id = c.organization_id "
    "JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id "
    "JOIN towers t ON t.id = u.tower_id "
    "LEFT JOIN users s ON s.id = c.sent_by"
)


def _like(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    escaped = value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _rate(part: int, whole: int) -> Decimal | None:
    if whole == 0:
        return None
    return (Decimal(part) * 100 / Decimal(whole)).quantize(_RATE, ROUND_HALF_UP)


def _out(r: Any) -> CommunicationOut:
    return CommunicationOut(
        id=r.id,
        booking_id=r.booking_id,
        booking_number=r.booking_number,
        unit_number=r.unit_number,
        tower=r.tower,
        owner_name=r.owner_name,
        channel=r.channel,
        subject=r.subject,
        status=r.status,
        sent_by_name=r.sent_by_name,
        sent_at=r.sent_at,
        opened_at=r.opened_at,
        replied_at=r.replied_at,
        bounced_at=r.bounced_at,
    )


_COLUMNS = (
    "c.id, c.booking_id, b.booking_number, u.number AS unit_number, t.name AS tower, "
    f"{_OWNER} AS owner_name, c.channel, c.subject, c.status, s.name AS sent_by_name, "
    "c.sent_at, c.opened_at, c.replied_at, c.bounced_at"
)


class CommunicationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": project_id, "o": ctx.organization.id},
        )
        if found is None:
            raise NotFoundError("Project not found.")

    @staticmethod
    def _where(
        *,
        channel: str,
        q: str | None,
        tower_ids: tuple[uuid.UUID, ...],
        sent_by: uuid.UUID | None,
        date_from: date | None,
        date_to: date | None,
    ) -> tuple[str, dict[str, Any]]:
        sql = (
            "c.organization_id = :org AND c.project_id = :project AND c.channel = :channel "
            "AND (CAST(:q AS text) IS NULL OR u.number ILIKE CAST(:q AS text) ESCAPE '\\' "
            f"OR {_OWNER} ILIKE CAST(:q AS text) ESCAPE '\\' "
            "OR c.subject ILIKE CAST(:q AS text) ESCAPE '\\') "
            "AND (cardinality(CAST(:towers AS uuid[])) = 0 "
            "OR u.tower_id = ANY(CAST(:towers AS uuid[]))) "
            "AND (CAST(:sent_by AS uuid) IS NULL OR c.sent_by = CAST(:sent_by AS uuid)) "
            f"AND (CAST(:date_from AS date) IS NULL "
            f"OR ({_TODAY} - (now() - c.sent_at))::date >= CAST(:date_from AS date)) "
            f"AND (CAST(:date_to AS date) IS NULL "
            f"OR ({_TODAY} - (now() - c.sent_at))::date <= CAST(:date_to AS date))"
        )
        return sql, {
            "channel": channel,
            "q": _like(q),
            "towers": list(tower_ids),
            "sent_by": sent_by,
            "date_from": date_from,
            "date_to": date_to,
        }

    async def report(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        channel: str,
        tab: str,
        q: str | None,
        tower_ids: tuple[uuid.UUID, ...],
        sent_by: uuid.UUID | None,
        date_from: date | None,
        date_to: date | None,
        page: int,
        rows: int,
    ) -> CommunicationReport:
        await self._project(ctx, project_id)
        where, params = self._where(
            channel=channel,
            q=q,
            tower_ids=tower_ids,
            sent_by=sent_by,
            date_from=date_from,
            date_to=date_to,
        )
        params |= {"org": ctx.organization.id, "project": project_id}
        s = (
            await self.session.execute(
                text(
                    "SELECT count(*) AS sent, "  # noqa: S608  (fixed fragments, bound values)
                    "count(*) FILTER (WHERE c.status IN ('sent', 'opened')) AS not_replied, "
                    "count(*) FILTER (WHERE c.status = 'sent') AS not_opened, "
                    "count(*) FILTER (WHERE c.opened_at IS NOT NULL) AS opened, "
                    "count(*) FILTER (WHERE c.status = 'replied') AS replied, "
                    "count(*) FILTER (WHERE c.status = 'bounced') AS bounced, "
                    "avg(extract(epoch FROM (c.replied_at - c.sent_at))) "
                    "FILTER (WHERE c.status = 'replied') AS avg_response "
                    f"{_FROM} WHERE {where}"
                ),
                params,
            )
        ).one()
        counts = {
            "all": s.sent,
            "not_replied": s.not_replied,
            "not_opened": s.not_opened,
            "opened": s.opened,
            "replied": s.replied,
            "bounced": s.bounced,
        }
        found = await self.session.execute(
            text(
                f"SELECT {_COLUMNS} {_FROM} WHERE {where} AND {_TAB_SQL[tab]} "
                "ORDER BY c.sent_at DESC, c.id DESC LIMIT :limit OFFSET :offset"
            ),
            params | {"limit": rows, "offset": (page - 1) * rows},
        )
        return CommunicationReport(
            stats=CommunicationStats(
                sent=s.sent,
                not_replied=s.not_replied,
                replied=s.replied,
                opened=s.opened,
                bounced=s.bounced,
                reply_rate=_rate(s.replied, s.sent),
                open_rate=_rate(s.opened, s.sent),
                bounce_rate=_rate(s.bounced, s.sent),
                avg_response_seconds=None if s.avg_response is None else round(s.avg_response),
            ),
            counts=counts,
            items=[_out(r) for r in found],
            total=counts[tab],
            page=page,
            rows=rows,
        )

    async def senders(self, ctx: AuthContext, project_id: uuid.UUID) -> list[SenderOut]:
        await self._project(ctx, project_id)
        found = await self.session.execute(
            text(
                "SELECT DISTINCT s.id, s.name FROM owner_communications c "
                "JOIN users s ON s.id = c.sent_by "
                "WHERE c.organization_id = :org AND c.project_id = :project ORDER BY s.name"
            ),
            {"org": ctx.organization.id, "project": project_id},
        )
        return [SenderOut(id=r.id, name=r.name) for r in found]

    async def _one(self, org: uuid.UUID, communication_id: uuid.UUID) -> CommunicationOut:
        row = (
            await self.session.execute(
                text(f"SELECT {_COLUMNS} {_FROM} WHERE c.organization_id = :org AND c.id = :id"),
                {"org": org, "id": communication_id},
            )
        ).first()
        if row is None:
            raise NotFoundError("Communication not found.")
        return _out(row)

    async def log(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: CommunicationCreate,
    ) -> CommunicationOut:
        await self._project(ctx, project_id)
        booking = await self.session.scalar(
            select(Booking.id).where(
                Booking.id == booking_id,
                Booking.project_id == project_id,
                Booking.organization_id == ctx.organization.id,
            )
        )
        if booking is None:
            raise NotFoundError("Booking not found.")
        now = datetime.now(UTC)
        sent_at = data.sent_at or now
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=UTC)
        if sent_at > now:
            raise ConflictError("A communication cannot be dated in the future.")
        row = OwnerCommunication(
            organization_id=ctx.organization.id,
            project_id=project_id,
            booking_id=booking_id,
            channel=data.channel,
            subject=data.subject,
            sent_by=ctx.user.id,
            sent_at=sent_at,
        )
        self.session.add(row)
        await self.session.flush()
        await audit(
            self.session,
            ctx,
            client,
            "Logged owner communication",
            target_type="booking",
            target_id=booking_id,
            detail=f"{data.channel}: {data.subject}",
        )
        await self.session.commit()
        return await self._one(ctx.organization.id, row.id)

    async def record(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        communication_id: uuid.UUID,
        data: CommunicationUpdate,
    ) -> CommunicationOut:
        """Move a communication forward: opened, replied or bounced. It moves once, never back."""
        await self._project(ctx, project_id)
        row = await self.session.scalar(
            select(OwnerCommunication)
            .where(
                OwnerCommunication.id == communication_id,
                OwnerCommunication.project_id == project_id,
                OwnerCommunication.organization_id == ctx.organization.id,
            )
            .with_for_update()
        )
        if row is None:
            raise NotFoundError("Communication not found.")
        allowed = {"sent": ("opened", "replied", "bounced"), "opened": ("replied",)}
        if data.status not in allowed.get(row.status, ()):
            raise ConflictError(
                f"A communication that is {row.status} cannot become {data.status}."
            )
        now = datetime.now(UTC)
        row.status = data.status
        if data.status == "opened":
            row.opened_at = now
        elif data.status == "replied":
            row.opened_at = row.opened_at or now
            row.replied_at = now
        else:
            row.bounced_at = now
        await audit(
            self.session,
            ctx,
            client,
            f"Owner communication {data.status}",
            target_type="booking",
            target_id=row.booking_id,
            detail=row.subject,
        )
        await self.session.commit()
        return await self._one(ctx.organization.id, communication_id)

    async def export(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        fmt: ExportFormat,
        **filters: Any,
    ) -> AsyncIterator[bytes]:
        report = await self.report(ctx, project_id, page=1, rows=1, **filters)
        await audit(
            self.session,
            ctx,
            client,
            "Owner communications exported",
            target_type="project",
            target_id=project_id,
            detail=f"{min(report.total, MAX_EXPORT_ROWS)} rows, {fmt}",
        )
        await self.session.commit()
        header = [
            "Unit",
            "Tower",
            "Owner",
            "Booking",
            "Channel",
            "Subject",
            "Status",
            "Sent by",
            "Sent at",
            "Opened at",
            "Replied at",
            "Bounced at",
        ]

        async def rows() -> AsyncIterator[list[Any]]:
            page = 1
            while True:
                chunk = await self.report(ctx, project_id, page=page, rows=100, **filters)
                for r in chunk.items:
                    yield [
                        r.unit_number,
                        r.tower,
                        r.owner_name,
                        r.booking_number,
                        r.channel,
                        r.subject,
                        r.status,
                        r.sent_by_name,
                        r.sent_at,
                        r.opened_at,
                        r.replied_at,
                        r.bounced_at,
                    ]
                if page * 100 >= min(chunk.total, MAX_EXPORT_ROWS):
                    return
                page += 1

        return export_stream(fmt, header, rows())


# --- routes ---------------------------------------------------------------------------------

router = APIRouter(
    tags=["owners"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
Reader = require_permission("owners:view")
Editor = require_permission("owners:edit")
projects = "/projects/{project_id}"


def _service(session: SessionDep) -> CommunicationService:
    return CommunicationService(session)


ServiceDep = Annotated[CommunicationService, Depends(_service)]


@router.get(
    f"{projects}/owner-communications", response_model=CommunicationReport, dependencies=[Reader]
)
async def communications_report(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    channel: Annotated[Channel, Query()] = "email",
    tab: Annotated[Tab, Query()] = "all",
    q: Annotated[str | None, Query(max_length=60)] = None,
    tower_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    sent_by: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    rows: Annotated[Literal[20, 50, 100], Query()] = 20,
) -> CommunicationReport:
    """The reports and the list for one channel. The numbers follow the filters (not the tab)."""
    return await service.report(
        auth,
        project_id,
        channel=channel,
        tab=tab,
        q=q,
        tower_ids=tuple(tower_id or ()),
        sent_by=sent_by,
        date_from=date_from,
        date_to=date_to,
        page=page,
        rows=rows,
    )


@router.get(
    f"{projects}/owner-communications/senders",
    response_model=list[SenderOut],
    dependencies=[Reader],
)
async def communication_senders(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> list[SenderOut]:
    """The people who sent something: the choices of the "Sent by" filter."""
    return await service.senders(auth, project_id)


@router.get(f"{projects}/owner-communications/export", dependencies=[Reader])
async def export_communications(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    channel: Annotated[Channel, Query()] = "email",
    tab: Annotated[Tab, Query()] = "all",
    q: Annotated[str | None, Query(max_length=60)] = None,
    tower_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    sent_by: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    fmt: Annotated[ExportFormat, Query(alias="format")] = "csv",
) -> StreamingResponse:
    stream = await service.export(
        auth,
        client,
        project_id,
        fmt,
        channel=channel,
        tab=tab,
        q=q,
        tower_ids=tuple(tower_id or ()),
        sent_by=sent_by,
        date_from=date_from,
        date_to=date_to,
    )
    return StreamingResponse(
        stream,
        headers={
            "Content-Disposition": f'attachment; filename="owner-communications.{fmt}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Type": MEDIA_TYPES[fmt],
        },
    )


@router.post(
    f"{projects}/bookings/{{booking_id}}/communications",
    response_model=CommunicationOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
)
async def log_communication(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    data: CommunicationCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CommunicationOut:
    """Record an email, WhatsApp message or call to the owner of a booking."""
    return await service.log(auth, client, project_id, booking_id, data)


@router.patch(
    f"{projects}/owner-communications/{{communication_id}}",
    response_model=CommunicationOut,
    dependencies=[Editor],
)
async def record_communication(
    project_id: uuid.UUID,
    communication_id: uuid.UUID,
    data: CommunicationUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CommunicationOut:
    """Record what came of it: opened, replied or bounced."""
    return await service.record(auth, client, project_id, communication_id, data)
