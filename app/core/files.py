"""The shared file service: storage, upload checks and the virus scanner.

Any feature that takes attachments uses this module, never the disk directly
(docs/OWNERS_REQUIREMENTS.md sections 6 and 9). Uploaded files are untrusted:

- The size is limited, and an upload is read in small pieces that stop at the limit.
- The type comes from the file's first bytes, never from the header or the name.
- The file is stored under a key the server generates (``<organization>/<random hex>``); the
  original name is kept only for display and never used as a path.
- A file is served only after the virus scan marks it clean, always as an attachment.

``LocalStorage`` keeps files under ``STORAGE_DIR``; an object store can replace it by implementing
``FileStorage``. ``ClamdScanner`` talks to ClamAV; the scan runs from the job runner, not in a
request.
"""

import asyncio
import hashlib
import re
import struct
import uuid
from collections.abc import AsyncIterator, Collection
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

from app.core.errors import AppError, UnprocessableError

CHUNK = 64 * 1024
MAX_FILE_BYTES = 10 * 1024 * 1024
# The largest multipart request accepted at all: one file at the limit plus the form around it.
MAX_MULTIPART_BYTES = MAX_FILE_BYTES + 64 * 1024
_KEY = re.compile(r"^[0-9a-f-]{36}/[0-9a-f]{32}$")
_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._ ()\-]+")


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The file is too large."


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"
    message = "Only PDF, PNG and JPEG files are accepted."


# --- upload checks ------------------------------------------------------------------------------


class Upload(Protocol):
    """The part of an uploaded file this module needs (Starlette's ``UploadFile`` fits)."""

    filename: str | None

    async def read(self, size: int = -1, /) -> bytes: ...


def detect_content_type(head: bytes) -> str | None:
    """The real type of a file from its leading bytes, or None if it is not PDF, PNG or JPEG."""
    for signature, content_type in _SIGNATURES:
        if head.startswith(signature):
            return content_type
    return None


def display_name(original: str | None) -> str:
    """A name for showing on screen only. It is never used as a path."""
    name = (original or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _UNSAFE_NAME.sub("_", name).strip(" .")
    return (name or "document")[:255]


async def read_bounded(
    upload: Upload, *, max_bytes: int, allowed: Collection[str]
) -> tuple[bytes, str, str]:
    """The whole file, its type from its first bytes, and its SHA-256.

    Reads in small pieces and stops as soon as ``max_bytes`` is passed, so an oversized upload is
    never held in memory beyond the limit.
    """
    buffer = bytearray()
    digest = hashlib.sha256()
    while chunk := await upload.read(CHUNK):
        buffer += chunk
        if len(buffer) > max_bytes:
            raise PayloadTooLargeError
        digest.update(chunk)
    if not buffer:
        raise UnprocessableError("The file is empty.")
    content_type = detect_content_type(bytes(buffer[:16]))
    if content_type is None or content_type not in allowed:
        raise UnsupportedMediaTypeError
    return bytes(buffer), content_type, digest.hexdigest()


# --- storage ------------------------------------------------------------------------------------


def new_key(organization_id: uuid.UUID) -> str:
    return f"{organization_id}/{uuid.uuid4().hex}"


def content_disposition(disposition: str, name: str) -> str:
    """``inline`` or ``attachment`` with the file name, safe for any name (RFC 6266)."""
    fallback = _UNSAFE_NAME.sub("_", name).strip(" .") or "download"
    return f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"


class FileStorage(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...
    def stream(self, key: str) -> AsyncIterator[bytes]: ...
    async def exists(self, key: str) -> bool: ...
    async def delete(self, key: str) -> None: ...
    async def link(
        self, key: str, *, file_name: str, content_type: str, disposition: str, ttl_seconds: int
    ) -> str | None:
        """A short-lived direct link to the file, or None when there is none (stream it)."""


class LocalStorage:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        if not _KEY.match(key):
            raise ValueError("invalid storage key")
        return self.root / key

    async def put(self, key: str, data: bytes) -> None:
        path = self._path(key)

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(path)

        await asyncio.to_thread(write)

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).is_file)

    async def stream(self, key: str) -> AsyncIterator[bytes]:
        path = self._path(key)
        handle = await asyncio.to_thread(path.open, "rb")
        try:
            while chunk := await asyncio.to_thread(handle.read, CHUNK):
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    async def delete(self, key: str) -> None:
        path = self._path(key)
        await asyncio.to_thread(path.unlink, missing_ok=True)

    async def link(
        self, key: str, *, file_name: str, content_type: str, disposition: str, ttl_seconds: int
    ) -> str | None:
        return None  # a file on disk has no address of its own: it is streamed


# --- virus scan ---------------------------------------------------------------------------------


class Scanner(Protocol):
    async def is_clean(self, chunks: AsyncIterator[bytes]) -> bool: ...


class ClamdScanner:
    """ClamAV over TCP using the INSTREAM command. The verdict ends in ``OK`` or ``FOUND``."""

    def __init__(self, host: str, port: int, timeout: float = 60.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    async def is_clean(self, chunks: AsyncIterator[bytes]) -> bool:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timeout
        )
        try:
            writer.write(b"zINSTREAM\0")
            async for chunk in chunks:
                for start in range(0, len(chunk), CHUNK):
                    piece = chunk[start : start + CHUNK]
                    writer.write(struct.pack("!L", len(piece)) + piece)
                    await writer.drain()
            writer.write(struct.pack("!L", 0))
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(4096), self.timeout)
        finally:
            writer.close()
            await writer.wait_closed()
        verdict = reply.rstrip(b"\0").strip()
        if verdict.endswith(b"OK"):
            return True
        if verdict.endswith(b"FOUND"):
            return False
        raise RuntimeError("Unexpected reply from clamd")


class LocalSignatureScanner:
    """Local development and tests, with no ClamAV: really reads every byte and refuses a file that
    holds the standard EICAR antivirus test string, so an upload goes pending, then clean or
    infected on its content. It knows no other malware; the CLI refuses it outside local/test."""

    # built from two halves so this source file is not itself flagged by a desktop antivirus
    SIGNATURES = (b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*",)

    async def is_clean(self, chunks: AsyncIterator[bytes]) -> bool:
        keep = max(len(s) for s in self.SIGNATURES) - 1
        tail = b""
        async for chunk in chunks:
            window = tail + chunk
            if any(s in window for s in self.SIGNATURES):
                return False
            tail = window[-keep:]
        return True


class TrustAllScanner:
    """Local development only: marks every file clean. The CLI refuses it outside local/test."""

    async def is_clean(self, chunks: AsyncIterator[bytes]) -> bool:
        async for _ in chunks:
            pass
        return True
