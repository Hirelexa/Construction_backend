"""The content library: brochures, floor plans, images and price lists (files), and videos or pages
(links), sent in campaign and automation messages as tracked links.

Files go through ``core.files``: at most 10 MB, PDF, PNG or JPEG judged from the first bytes,
stored under a key the server makes, and opened only after the virus scan (``run-campaigns``)
marks them clean. A link is usable at once.

Each message carries its own signed link per asset (``rendering.link_token``: ids only). Opening
it records the first open per message and asset (``outreach_clicks``) and then serves the file or
redirects to the page. Archived assets stop opening; nothing is ever deleted, so old messages keep
their meaning.
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.file_links import FileLinkOut, issue_link
from app.core.files import (
    MAX_FILE_BYTES,
    FileStorage,
    Scanner,
    Upload,
    display_name,
    new_key,
    read_bounded,
)
from app.core.pagination import Page, PageParams
from app.core.rate_limit import Rule, consume, rate_key
from app.db.tenancy import bind_tenant
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.outreach.consents import app_secrets
from app.modules.outreach.models import CampaignAsset
from app.modules.outreach.rendering import read_link_token
from app.modules.outreach.repository import OutreachRepository
from app.modules.outreach.schemas import AssetLinkCreate, AssetOut, AssetUpdate

FILE_TYPES = frozenset({"application/pdf", "image/png", "image/jpeg"})
STALE = "Someone else changed this item meanwhile. Reload it and try again."
DUPLICATE = "An item with this name is already in the library."
# Public endpoint: a lead opening their brochure a few times is fine; a crawler is not.
LINK_RULES = [Rule(limit=60, window_seconds=60), Rule(limit=600, window_seconds=3600)]
SCAN_BATCH = 20


@dataclass(frozen=True)
class Opened:
    """What a link opens: a page to redirect to, or a file to stream."""

    url: str | None
    asset: CampaignAsset
    stream: AsyncIterator[bytes] | None


class AssetService:
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.storage = storage
        self.repo = OutreachRepository(session)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        if await self.repo.project_name(ctx.organization.id, project_id) is None:
            raise NotFoundError("Project not found.")

    async def _asset(
        self, ctx: AuthContext, project_id: uuid.UUID, asset_id: uuid.UUID, *, lock: bool = False
    ) -> CampaignAsset:
        await self._project(ctx, project_id)
        row = await self.repo.asset(ctx.organization.id, project_id, asset_id, lock=lock)
        if row is None:
            raise NotFoundError("Item not found.")
        return row

    async def _out(self, rows: list[CampaignAsset]) -> list[AssetOut]:
        names = await self.repo.user_names(
            rows[0].organization_id if rows else None, [r.created_by for r in rows]
        )
        return [
            AssetOut(
                id=r.id,
                name=r.name,
                kind=r.kind,
                url=r.url,
                file_name=r.file_name,
                content_type=r.content_type,
                size_bytes=r.size_bytes,
                scan_status=r.scan_status,
                archived=r.archived,
                created_by_name=names.get(r.created_by) if r.created_by else None,
                created_at=r.created_at,
                version=r.version,
            )
            for r in rows
        ]

    async def _save(self, new: CampaignAsset | None = None) -> None:
        try:
            async with self.session.begin_nested():
                if new is not None:
                    self.session.add(new)
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_campaign_assets_project_id_name" in str(exc.orig):
                raise ConflictError(DUPLICATE) from exc
            raise

    async def _audit(
        self, ctx: AuthContext, client: ClientInfo, action: str, row: CampaignAsset
    ) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action=action,
            detail=f"{row.name} ({row.kind.replace('_', ' ')})",
            target_type="campaign_asset",
            target_id=row.id,
        )

    async def list(
        self, ctx: AuthContext, project_id: uuid.UUID, archived: bool | None, page: PageParams
    ) -> Page[AssetOut]:
        await self._project(ctx, project_id)
        rows, total = await self.repo.assets(
            ctx.organization.id,
            project_id,
            archived=archived,
            limit=page.limit,
            offset=page.offset,
        )
        return Page[AssetOut](
            items=await self._out(rows), total=total, limit=page.limit, offset=page.offset
        )

    async def add_link(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: AssetLinkCreate
    ) -> AssetOut:
        await self._project(ctx, project_id)
        row = CampaignAsset(
            organization_id=ctx.organization.id,
            project_id=project_id,
            name=data.name,
            kind=data.kind,
            url=data.url,
            scan_status="clean",
            created_by=ctx.user.id,
        )
        await self._save(row)
        await self._audit(ctx, client, "Added content link", row)
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._out([row]))[0]

    async def upload(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        upload: Upload,
        *,
        name: str,
        kind: str,
    ) -> AssetOut:
        await self._project(ctx, project_id)
        if kind == "video":
            raise UnprocessableError("Add a video as a link (YouTube, Vimeo or your website).")
        data, content_type, digest = await read_bounded(
            upload, max_bytes=MAX_FILE_BYTES, allowed=FILE_TYPES
        )
        key = new_key(ctx.organization.id)
        row = CampaignAsset(
            organization_id=ctx.organization.id,
            project_id=project_id,
            name=name,
            kind=kind,
            storage_key=key,
            file_name=display_name(upload.filename),
            content_type=content_type,
            size_bytes=len(data),
            sha256=digest,
            scan_status="pending",
            created_by=ctx.user.id,
        )
        await self._save(row)  # the name is checked before the file is written
        await self.storage.put(key, data)
        await self._audit(ctx, client, "Uploaded content file", row)
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._out([row]))[0]

    async def update(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        asset_id: uuid.UUID,
        data: AssetUpdate,
    ) -> AssetOut:
        row = await self._asset(ctx, project_id, asset_id, lock=True)
        if row.version != data.version:
            raise ConflictError(STALE)
        if data.kind == "video" and row.storage_key is not None:
            raise UnprocessableError("A file cannot be a video. Add the video as a link.")
        if data.name is not None:
            row.name = data.name
        if data.kind is not None:
            row.kind = data.kind
        archiving = data.archived is not None and data.archived != row.archived
        if data.archived is not None:
            row.archived = data.archived
        row.version += 1
        row.updated_at = datetime.now(UTC)
        await self._save()
        if archiving:
            await self._audit(
                ctx, client, "Archived content" if row.archived else "Restored content", row
            )
        else:
            await self._audit(ctx, client, "Changed content", row)
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._out([row]))[0]

    async def link(
        self, ctx: AuthContext, project_id: uuid.UUID, asset_id: uuid.UUID, *, ttl_seconds: int
    ) -> FileLinkOut:
        """A short-lived direct link to the file, once it is scanned clean (as for the download)."""
        row = await self._asset(ctx, project_id, asset_id)
        if row.storage_key is None:
            raise ConflictError("This item is a link, not a file.")
        if row.scan_status != "clean":
            raise ConflictError(
                "This file is waiting for the virus scan."
                if row.scan_status == "pending"
                else "This file failed the virus scan and cannot be opened."
            )
        return await issue_link(
            self.storage,
            row.storage_key,
            file_name=row.file_name or row.name,
            content_type=row.content_type or "application/octet-stream",
            ttl_seconds=ttl_seconds,
        )

    async def download(
        self, ctx: AuthContext, project_id: uuid.UUID, asset_id: uuid.UUID
    ) -> tuple[CampaignAsset, AsyncIterator[bytes]]:
        """The file for the team (``marketing:view``), once it is scanned clean."""
        row = await self._asset(ctx, project_id, asset_id)
        if row.storage_key is None:
            raise ConflictError("This item is a link, not a file.")
        if row.scan_status != "clean":
            raise ConflictError(
                "This file is waiting for the virus scan."
                if row.scan_status == "pending"
                else "This file failed the virus scan and cannot be opened."
            )
        return row, self.storage.stream(row.storage_key)


class LinkService:
    """The public tracked link in a message: ``/api/v1/links/{token}``."""

    def __init__(self, session: AsyncSession, settings: Settings, storage: FileStorage) -> None:
        self.session = session
        self.settings = settings
        self.storage = storage
        self.repo = OutreachRepository(session)

    async def open(self, token: str, ip: str | None) -> Opened:
        await consume(self.session, rate_key("content-link:ip", ip or "unknown"), LINK_RULES)
        target = read_link_token(app_secrets(self.settings), token)
        gone = NotFoundError("This link is not valid any more.")
        if target is None:
            raise gone
        await bind_tenant(self.session, target.organization_id)
        message = await self.repo.message_link(target.organization_id, target.message_id)
        if message is None:
            raise gone
        asset = await self.repo.asset(target.organization_id, message.project_id, target.asset_id)
        if asset is None or asset.archived or asset.scan_status != "clean":
            raise gone
        await self.repo.record_click(
            {
                "organization_id": target.organization_id,
                "project_id": message.project_id,
                "message_id": target.message_id,
                "asset_id": asset.id,
                "lead_id": message.lead_id,
                "campaign_id": message.campaign_id,
                "automation_id": message.automation_id,
            }
        )
        await self.session.commit()
        if asset.url is not None:
            return Opened(url=asset.url, asset=asset, stream=None)
        if asset.storage_key is None:
            raise gone
        return Opened(url=None, asset=asset, stream=self.storage.stream(asset.storage_key))


async def scan_assets(session: AsyncSession, storage: FileStorage, scanner: Scanner) -> int:
    """Virus scan the uploaded files waiting for it (``run-campaigns``). Returns how many."""
    repo = OutreachRepository(session)
    done = 0
    for _ in range(10):
        rows = await repo.pending_assets(SCAN_BATCH)
        if not rows:
            break
        for row in rows:
            if row.storage_key is None or not await storage.exists(row.storage_key):
                row.scan_status = "infected"  # nothing to open: never served
                continue
            clean = await scanner.is_clean(storage.stream(row.storage_key))
            row.scan_status = "clean" if clean else "infected"
            done += 1
        await session.commit()
    return done
