"""Short-lived direct links to files in the bucket, for files that are not sensitive.

A file can reach the browser in two ways:

- **Streamed through the API** (always possible): the API checks who is asking, then sends the
  bytes. Every request is checked and the bucket never needs to be reachable. Used for sensitive
  files (customer and booking documents, KYC, agreements, invoices and payment proofs, contracts).
- **A direct link** (this module): after the same checks, the API gives the browser a link that S3
  itself will honour for a minute or two, so the bytes do not pass through the API. Used only for
  files on the allow-list of each feature (brochures, drawings, site layouts, marketing assets,
  campaign content). Anyone holding the link can open that file until it expires, which is why the
  list is short and the lifetime is short.

Local storage has no links, so in development everything streams.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol

from pydantic import BaseModel


class LinkableStorage(Protocol):
    async def link(
        self, key: str, *, file_name: str, content_type: str, disposition: str, ttl_seconds: int
    ) -> str | None: ...


class FileLinkOut(BaseModel):
    """How the browser may fetch one file. ``url`` is None when it must be streamed through the API
    (a sensitive file, or storage without links): use the file's download route instead."""

    url: str | None
    """Opens the file in the page (an image or a PDF frame)."""
    download_url: str | None
    """Saves the file with its own name."""
    content_type: str
    file_name: str
    expires_at: datetime | None


def streamed(file_name: str, content_type: str) -> FileLinkOut:
    return FileLinkOut(
        url=None, download_url=None, content_type=content_type, file_name=file_name, expires_at=None
    )


async def issue_link(
    storage: LinkableStorage,
    key: str,
    *,
    file_name: str,
    content_type: str,
    ttl_seconds: int,
) -> FileLinkOut:
    """A direct link for the file, or the "stream it" answer when the storage has no links."""
    view = await storage.link(
        key,
        file_name=file_name,
        content_type=content_type,
        disposition="inline",
        ttl_seconds=ttl_seconds,
    )
    if view is None:
        return streamed(file_name, content_type)
    save = await storage.link(
        key,
        file_name=file_name,
        content_type=content_type,
        disposition="attachment",
        ttl_seconds=ttl_seconds,
    )
    return FileLinkOut(
        url=view,
        download_url=save,
        content_type=content_type,
        file_name=file_name,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
    )
