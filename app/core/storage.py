"""Which file storage the application uses, chosen by STORAGE_BACKEND (local disk or S3)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from app.core.files import FileStorage, LocalStorage

if TYPE_CHECKING:
    from app.core.config import Settings


def document_storage(settings: Settings) -> FileStorage:
    """Owner documents, Inventory media, logos and outreach assets."""
    if settings.storage_backend == "s3":
        from app.core.s3 import S3Storage

        return S3Storage.from_settings(settings)
    return LocalStorage(Path(settings.storage_dir))
