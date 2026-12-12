"""HTTP only: parameters in, schemas out. The rules live in the service.

Everything is under ``/api/v1/projects/{project_id}/marketing`` and scoped to the caller's
organization; another organization's ids return 404. Each endpoint keeps its own schema,
permission and limit.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import date
from tempfile import SpooledTemporaryFile
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, UnprocessableError
from app.core.file_links import FileLinkOut
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_any_permission,
    require_module_permission,
)
from app.modules.marketing.errors import PayloadTooLargeError, UnsupportedMediaTypeError
from app.modules.marketing.models import CONTENT_TYPES, MAX_FILE_BYTES
from app.modules.marketing.repository import SpendFilters
from app.modules.marketing.schemas import (
    AttachmentOut,
    GroupBy,
    MarketingAssetOut,
    MarketingAssetPage,
    Origin,
    SpendCreate,
    SpendDetail,
    SpendPage,
    SpendUpdate,
    SpendVoid,
    SummaryOut,
)
from app.modules.marketing.service import MarketingService
from app.modules.marketing.storage import marketing_storage

router = APIRouter(
    prefix="/projects/{project_id}/marketing",
    tags=["marketing"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
Viewer = require_module_permission("crm", "marketing:view")
Spender = require_module_permission("crm", "marketing:spend")
AssetManager = require_module_permission("crm", "marketing:campaign")
SPEND_LIMIT = 100
CHUNK = 64 * 1024


def get_service(session: SessionDep, settings: SettingsDep) -> MarketingService:
    return MarketingService(
        session,
        marketing_storage(settings),
        low_volume=settings.marketing_low_volume_leads,
        max_age_days=settings.marketing_max_spend_age_days,
    )


ServiceDep = Annotated[MarketingService, Depends(get_service)]


def spend_filters(
    source_id: uuid.UUID | None = None,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    campaign: Annotated[str | None, Query(max_length=200)] = None,
    origin: Origin | None = None,
    voided: bool | None = None,
) -> SpendFilters:
    return SpendFilters(
        source_id=source_id,
        date_from=date_from,
        date_to=date_to,
        campaign=(campaign or "").strip() or None,
        origin=origin,
        voided=voided,
    )


FiltersDep = Annotated[SpendFilters, Depends(spend_filters)]
FinanceOrConnector = require_any_permission("finance:expenses", "marketing:connect")


# --- reads (marketing:view) -------------------------------------------------------------------


@router.get("/summary", response_model=SummaryOut, dependencies=[Viewer])
async def summary(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    compare: Literal["previous"] | None = None,
    group_by: GroupBy = "source",
    campaign: Annotated[str | None, Query(max_length=200)] = None,
    source_id: uuid.UUID | None = None,
) -> SummaryOut:
    """The channel cards, the total, the ranking and the funnel: one response, so every number on
    the page agrees. ``to`` is exclusive and the range is at most 366 days. ``source_id`` narrows
    everything (rows, total, funnel, comparison) to one channel, for the channel's own page."""
    return await service.summary(
        auth,
        project_id,
        date_from=date_from,
        date_to=date_to,
        group_by=group_by,
        compare=compare == "previous",
        campaign=(campaign or "").strip() or None,
        source_id=source_id,
    )


@router.get("/spend/export", dependencies=[Viewer])
async def export_spend(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    filters: FiltersDep,
) -> StreamingResponse:
    """The filtered spend log as CSV (at most 50,000 rows), exactly what the log showed."""
    file, _count, truncated = await service.export_csv(auth, project_id, filters, client)
    headers = {
        "Content-Disposition": 'attachment; filename="spend.csv"',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "X-Export-Truncated": "true" if truncated else "false",
    }
    return StreamingResponse(_read(file), media_type="text/csv; charset=utf-8", headers=headers)


async def _read(file: SpooledTemporaryFile[bytes]) -> AsyncIterator[bytes]:
    try:
        while chunk := file.read(CHUNK):
            yield chunk
    finally:
        file.close()


@router.get("/spend", response_model=SpendPage, dependencies=[Viewer])
async def list_spend(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: FiltersDep,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=SPEND_LIMIT)] = 20,
) -> SpendPage:
    """The spend log, newest first, with keyset pagination and the total of the filtered entries
    that are not voided."""
    return await service.list_spend(auth, project_id, filters, cursor=cursor, limit=limit)


@router.get("/spend/{entry_id}", response_model=SpendDetail, dependencies=[Viewer])
async def get_spend(
    project_id: uuid.UUID, entry_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> SpendDetail:
    return await service.spend_detail(auth, project_id, entry_id)


@router.get("/spend/{entry_id}/attachments/{attachment_id}", dependencies=[Viewer])
async def download_attachment(
    project_id: uuid.UUID,
    entry_id: uuid.UUID,
    attachment_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> StreamingResponse:
    """Always a download, never shown inline from this origin."""
    attachment = await service.attachment_for_download(auth, project_id, entry_id, attachment_id)
    fallback = "".join(
        c if (c.isascii() and c.isalnum()) or c in "._- " else "_" for c in attachment.file_name
    )
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(attachment.file_name)}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Length": str(attachment.size_bytes),
    }
    return StreamingResponse(
        service.storage.open(attachment.storage_key),
        media_type=attachment.content_type,
        headers=headers,
    )


@router.get("/assets", response_model=MarketingAssetPage, dependencies=[Viewer])
async def list_assets(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    source_id: uuid.UUID | None = None,
) -> MarketingAssetPage:
    """The project's assets; pass ``source_id`` for one channel's own."""
    return await service.list_assets(
        auth, project_id, offset=offset, limit=limit, source_id=source_id
    )


@router.get("/assets/{asset_id}/file", dependencies=[Viewer])
async def download_asset(
    project_id: uuid.UUID,
    asset_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> StreamingResponse:
    asset = await service.asset_for_download(auth, project_id, asset_id)
    fallback = "".join(
        c if (c.isascii() and c.isalnum()) or c in "._- " else "_" for c in asset.file_name
    )
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(asset.file_name)}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Length": str(asset.size_bytes),
    }
    return StreamingResponse(
        service.storage.open(asset.storage_key),
        media_type=asset.content_type,
        headers=headers,
    )


@router.get("/assets/{asset_id}/link", response_model=FileLinkOut, dependencies=[Viewer])
async def link_asset(
    project_id: uuid.UUID,
    asset_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> FileLinkOut:
    """A short-lived direct link to a marketing asset, so the bytes do not pass through the API."""
    return await service.asset_link(
        auth, project_id, asset_id, ttl_seconds=settings.file_link_ttl_seconds
    )


# --- writes (marketing:spend) -----------------------------------------------------------------


@router.post(
    "/assets",
    response_model=MarketingAssetOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[AssetManager],
)
async def upload_asset(
    project_id: uuid.UUID,
    request: Request,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    x_file_name: Annotated[str | None, Header()] = None,
    source_id: uuid.UUID | None = None,
) -> MarketingAssetOut:
    """Send PDF, PNG or JPEG bytes with the name in X-File-Name.

    Uploads are streamed, up to 10 MB. Pass ``source_id`` to file it under a channel.
    """
    declared = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if declared not in CONTENT_TYPES:
        raise UnsupportedMediaTypeError
    if not x_file_name or not x_file_name.strip():
        raise UnprocessableError("Send the file's name in the X-File-Name header.")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_FILE_BYTES:
        raise PayloadTooLargeError
    return await service.add_asset(
        auth,
        project_id,
        file_name=unquote(x_file_name),
        declared_type=declared,
        chunks=request.stream(),
        client=client,
        source_id=source_id,
    )


@router.delete(
    "/assets/{asset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[AssetManager],
)
async def remove_asset(
    project_id: uuid.UUID,
    asset_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.remove_asset(auth, project_id, asset_id, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/spend",
    response_model=SpendDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[FinanceOrConnector],
    responses=CONFLICT,
)
async def create_spend(
    project_id: uuid.UUID,
    data: SpendCreate,
    response: Response,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> SpendDetail:
    """Needs an ``Idempotency-Key``: a repeated request with the same key returns the first entry
    (200) and creates nothing, so a double click or a retry cannot double the spend."""
    if idempotency_key is None:
        raise UnprocessableError("Send an Idempotency-Key header.")
    detail, created = await service.create_spend(auth, project_id, data, idempotency_key, client)
    if not created:
        response.status_code = status.HTTP_200_OK
    return detail


@router.patch(
    "/spend/{entry_id}", response_model=SpendDetail, dependencies=[Spender], responses=CONFLICT
)
async def edit_spend(
    project_id: uuid.UUID,
    entry_id: uuid.UUID,
    data: SpendUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SpendDetail:
    """The note and the campaign only. Channel, date and amount are a record: void and re-enter."""
    return await service.edit_spend(auth, project_id, entry_id, data, client)


@router.post(
    "/spend/{entry_id}/void", response_model=SpendDetail, dependencies=[Spender], responses=CONFLICT
)
async def void_spend(
    project_id: uuid.UUID,
    entry_id: uuid.UUID,
    data: SpendVoid,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SpendDetail:
    return await service.void_spend(auth, project_id, entry_id, data.reason, client)


@router.post(
    "/spend/{entry_id}/attachments",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Spender],
    responses=CONFLICT,
)
async def add_attachment(
    project_id: uuid.UUID,
    entry_id: uuid.UUID,
    request: Request,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    x_file_name: Annotated[str | None, Header()] = None,
) -> AttachmentOut:
    """Send the file as the request body, with its type in ``Content-Type`` (PDF, PNG or JPEG) and
    its name (percent-encoded) in ``X-File-Name``. It is streamed to storage, up to 10 MB."""
    declared = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if declared not in CONTENT_TYPES:
        raise UnsupportedMediaTypeError
    if not x_file_name or not x_file_name.strip():
        raise UnprocessableError("Send the file's name in the X-File-Name header.")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_FILE_BYTES:
        raise PayloadTooLargeError
    return await service.add_attachment(
        auth,
        project_id,
        entry_id,
        file_name=unquote(x_file_name),
        declared_type=declared,
        chunks=request.stream(),
        client=client,
    )


@router.delete(
    "/spend/{entry_id}/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Spender],
    responses=CONFLICT,
)
async def remove_attachment(
    project_id: uuid.UUID,
    entry_id: uuid.UUID,
    attachment_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.remove_attachment(auth, project_id, entry_id, attachment_id, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/ad-connections", dependencies=[Viewer])
async def list_ad_connections(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[dict[str, object]]:
    from sqlalchemy import select

    from app.modules.marketing.models import AdChannelConnection

    rows = (
        await service.session.scalars(
            select(AdChannelConnection)
            .where(
                AdChannelConnection.project_id == project_id,
                AdChannelConnection.organization_id == auth.organization.id,
            )
            .order_by(AdChannelConnection.created_at.desc())
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "platform": r.platform,
            "account_ref": r.account_ref,
            "status": r.status,
            "last_synced_at": r.last_synced_at.isoformat() if r.last_synced_at else None,
        }
        for r in rows
    ]


@router.post("/ad-connections", status_code=status.HTTP_201_CREATED, dependencies=[AssetManager])
async def create_ad_connection(
    project_id: uuid.UUID,
    body: dict[str, str],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    from app.modules.marketing.models import AdChannelConnection

    conn = AdChannelConnection(
        organization_id=auth.organization.id,
        project_id=project_id,
        platform=(body.get("platform") or "meta")[:40],
        account_ref=(body.get("account_ref") or "default")[:160],
        status="connected",
    )
    service.session.add(conn)
    await service.session.commit()
    return {
        "id": str(conn.id),
        "platform": conn.platform,
        "account_ref": conn.account_ref,
        "status": conn.status,
    }


@router.get("/channels-grouped", dependencies=[Viewer])
async def channels_grouped(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, list[dict[str, object]]]:
    """Group project channels into physical, digital, partner, and other (E3 / S8)."""
    from sqlalchemy import text

    rows = (
        await service.session.execute(
            text(
                "SELECT id, name, kind, is_active FROM lead_sources "
                "WHERE organization_id = :oid ORDER BY lower(name)"
            ),
            {"oid": auth.organization.id},
        )
    ).all()
    grouped: dict[str, list[dict[str, object]]] = {
        "physical": [],
        "digital": [],
        "partner": [],
        "other": [],
    }
    for r in rows:
        kind = str(r[2] or "other").lower()
        bucket = kind if kind in grouped else "other"
        grouped[bucket].append({"id": str(r[0]), "name": r[1], "kind": r[2], "is_active": r[3]})
    return grouped


@router.get("/assets/{asset_id}/versions", dependencies=[Viewer])
async def list_asset_versions(
    project_id: uuid.UUID,
    asset_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[dict[str, object]]:
    from sqlalchemy import select

    from app.modules.marketing.models import MarketingAsset

    asset = await service.session.scalar(
        select(MarketingAsset).where(
            MarketingAsset.id == asset_id,
            MarketingAsset.project_id == project_id,
            MarketingAsset.organization_id == auth.organization.id,
        )
    )
    if asset is None:
        return []
    group_id = asset.asset_group_id or asset.id
    rows = (
        await service.session.scalars(
            select(MarketingAsset)
            .where(
                MarketingAsset.project_id == project_id,
                MarketingAsset.organization_id == auth.organization.id,
                MarketingAsset.asset_group_id == group_id,
                MarketingAsset.deleted_at.is_(None),
            )
            .order_by(MarketingAsset.version_number.desc())
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "file_name": r.file_name,
            "title": r.title,
            "asset_type": r.asset_type,
            "version_number": r.version_number,
            "is_current": r.is_current,
            "approval_status": r.approval_status,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]
