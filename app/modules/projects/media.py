"""A project's logo and cover image: one PNG or JPEG each. This service commits.

The file is untrusted. Its type comes from its first bytes, its size is bounded and its pixel size
is read from the header. It is stored under a key the server makes, never under the uploaded name,
and is always served back with its own type, ``nosniff`` and ``inline``. The version only goes up (a
removal counts too), so a browser can cache by it.
"""

import logging
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, UnprocessableError
from app.core.files import FileStorage, UnsupportedMediaTypeError, Upload, new_key, read_bounded
from app.core.images import image_size
from app.modules.projects.models import Project
from app.modules.projects.repository import ProjectRepository

logger = logging.getLogger(__name__)

Kind = Literal["logo", "cover"]
TYPES = frozenset({"image/png", "image/jpeg"})
MIN_SIDE = 16
# kind -> (largest file in bytes, largest side in pixels)
LIMITS: dict[str, tuple[int, int]] = {
    "logo": (2 * 1024 * 1024, 4000),
    "cover": (5 * 1024 * 1024, 8000),
}


@dataclass(frozen=True)
class MediaInfo:
    key: str
    content_type: str
    version: int


class ProjectMediaService:
    def __init__(self, session: AsyncSession, storage: FileStorage) -> None:
        self.session = session
        self.storage = storage
        self.repo = ProjectRepository(session)

    async def _project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> Project:
        project = await self.repo.get(organization_id, project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        return project

    async def info(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, kind: Kind
    ) -> MediaInfo:
        project = await self._project(organization_id, project_id)
        key = getattr(project, f"{kind}_key")
        content_type = getattr(project, f"{kind}_content_type")
        if key is None or content_type is None:
            raise NotFoundError(f"This project has no {kind} image.")
        return MediaInfo(key, content_type, getattr(project, f"{kind}_version"))

    async def load(self, info: MediaInfo, kind: Kind) -> bytes:
        try:
            return b"".join([chunk async for chunk in self.storage.stream(info.key)])
        except FileNotFoundError:
            logger.warning("A project %s file is missing from the storage", kind)
            raise NotFoundError(f"This project has no {kind} image.") from None

    async def replace(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, kind: Kind, upload: Upload
    ) -> int:
        """Validate and store a new image, replace the old one, and return the new version."""
        project = await self._project(organization_id, project_id)
        max_bytes, max_side = LIMITS[kind]
        try:
            data, content_type, _ = await read_bounded(upload, max_bytes=max_bytes, allowed=TYPES)
        except UnsupportedMediaTypeError:
            raise UnsupportedMediaTypeError("The image must be a PNG or JPEG.") from None
        width, height = image_size(data, content_type)
        if not (MIN_SIDE <= width <= max_side and MIN_SIDE <= height <= max_side):
            raise UnprocessableError(
                f"The image must be between {MIN_SIDE} and {max_side} pixels wide and high."
            )
        key = new_key(organization_id)
        await self.storage.put(key, data)
        old_key = getattr(project, f"{kind}_key")
        version = getattr(project, f"{kind}_version") + 1
        try:
            setattr(project, f"{kind}_key", key)
            setattr(project, f"{kind}_content_type", content_type)
            setattr(project, f"{kind}_version", version)
            await self.session.commit()
        except Exception:
            await self._discard(key)  # nothing points at the new file
            raise
        await self._discard(old_key)  # only after the new image is committed
        return int(version)

    async def remove(self, organization_id: uuid.UUID, project_id: uuid.UUID, kind: Kind) -> None:
        """Remove the image. Removing one that is not there changes nothing."""
        project = await self._project(organization_id, project_id)
        old_key = getattr(project, f"{kind}_key")
        if old_key is None:
            return
        setattr(project, f"{kind}_key", None)
        setattr(project, f"{kind}_content_type", None)
        setattr(project, f"{kind}_version", getattr(project, f"{kind}_version") + 1)
        await self.session.commit()
        await self._discard(old_key)

    async def _discard(self, key: str | None) -> None:
        """Delete a stored file. A failure is logged and ignored: it never fails the request."""
        if key is None:
            return
        try:
            await self.storage.delete(key)
        except Exception:
            logger.warning("A project image could not be deleted from the storage", exc_info=True)
