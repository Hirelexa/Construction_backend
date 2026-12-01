"""Operator tools for the S3 file storage (python -m app.cli check-storage / copy-files-to-s3)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from app.core.files import _KEY as DOCUMENT_KEY
from app.core.s3 import _MARKETING_KEY as MARKETING_KEY
from app.core.s3 import S3Bucket, bucket_for

if TYPE_CHECKING:
    from app.core.config import Settings

AREAS = ("documents", "marketing")


def _need_bucket(settings: Settings) -> None:
    if not settings.s3_bucket or not settings.s3_region:
        raise SystemExit("Set S3_BUCKET and S3_REGION (and the credentials) first.")


def _reason(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return f"{error.get('Code', 'error')}: {error.get('Message', '')}".strip()
    return f"{type(exc).__name__}: {exc}"


async def check_storage(settings: Settings) -> str:
    """Write, read back, compare and delete one small object in each area of the bucket.

    Proves the bucket exists, the credentials work and the permissions are enough, before any real
    file depends on them. Raises SystemExit with the reason if anything fails.
    """
    _need_bucket(settings)
    lines = [
        f"Bucket {settings.s3_bucket} in {settings.s3_region}"
        + (f", prefix {settings.s3_prefix}" if settings.s3_prefix else "")
    ]
    payload = b"hirelexa storage check " + uuid.uuid4().hex.encode()
    for area in AREAS:
        bucket = bucket_for(settings, area)
        key = f"_check/{uuid.uuid4().hex}"
        try:
            await bucket.put(key, payload)
            size = await bucket.size(key)
            data = b"".join([chunk async for chunk in bucket.stream(key)])
            await bucket.delete(key)
            gone = await bucket.size(key)
        except (ClientError, BotoCoreError) as exc:
            raise SystemExit(f"{area}: FAILED ({_reason(exc)})") from exc
        if size != len(payload) or data != payload:
            raise SystemExit(f"{area}: FAILED (the object read back differently)")
        if gone is not None:
            raise SystemExit(f"{area}: FAILED (the object was not deleted)")
        lines.append(f"{area}: write, read, delete OK")
    return "\n".join(lines)


def _local_files(root: Path, pattern: object) -> tuple[list[tuple[str, Path]], int]:
    """(key, path) for each file under root whose relative path is a valid storage key."""
    found: list[tuple[str, Path]] = []
    ignored = 0
    if not root.is_dir():
        return found, ignored
    for current, _dirs, names in os.walk(root):
        for name in names:
            path = Path(current) / name
            key = path.relative_to(root).as_posix()
            if pattern.fullmatch(key):  # type: ignore[attr-defined]
                found.append((key, path))
            else:
                ignored += 1  # a half-written .part file, or something that is not ours
    return found, ignored


async def _copy_area(
    bucket: S3Bucket, files: list[tuple[str, Path]], *, dry_run: bool
) -> dict[str, int]:
    counts = {"copied": 0, "already there": 0, "would copy": 0}
    for key, path in files:
        size = path.stat().st_size
        if await bucket.size(key) == size:
            counts["already there"] += 1
            continue
        if dry_run:
            counts["would copy"] += 1
            continue
        await bucket.put(key, path.read_bytes())
        if await bucket.size(key) != size:
            raise SystemExit(f"Copy of {key} did not arrive intact; stopped.")
        counts["copied"] += 1
    return counts


async def copy_files_to_s3(settings: Settings, *, dry_run: bool) -> str:
    """Copy the files on the server's disk to the bucket. Safe to run again: a file already in the
    bucket with the same size is skipped, and nothing is deleted from the disk."""
    _need_bucket(settings)
    sources = {
        "documents": (Path(settings.storage_dir), DOCUMENT_KEY),
        "marketing": (Path(settings.marketing_storage_dir), MARKETING_KEY),
    }
    lines = ["Dry run: nothing is written." if dry_run else "Copying to the bucket."]
    try:
        for area, (root, pattern) in sources.items():
            files, ignored = _local_files(root, pattern)
            counts = await _copy_area(bucket_for(settings, area), files, dry_run=dry_run)
            shown = ", ".join(f"{n} {what}" for what, n in counts.items() if n or what == "copied")
            note = f", {ignored} not a stored file (left alone)" if ignored else ""
            lines.append(f"{area}: {len(files)} file(s) on disk: {shown}{note}")
    except (ClientError, BotoCoreError) as exc:
        raise SystemExit(f"Stopped: {_reason(exc)}") from exc
    return "\n".join(lines)
