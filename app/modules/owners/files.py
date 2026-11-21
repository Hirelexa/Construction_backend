"""Upload checks: the file type comes from the first bytes, never from the header or the name."""

import re

from app.modules.owners.models import MAX_FILE_BYTES

_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._ ()\-]+")

__all__ = ["MAX_FILE_BYTES", "detect_content_type", "display_name"]


def detect_content_type(head: bytes) -> str | None:
    """The real type of a file from its leading bytes, or None if it is not PDF, PNG or JPEG."""
    for signature, content_type in _SIGNATURES:
        if head.startswith(signature):
            return content_type
    return None


def display_name(original: str | None) -> str:
    """A name for showing in the screen only. It is never used as a path."""
    name = (original or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _UNSAFE_NAME.sub("_", name).strip(" .")
    return (name or "document")[:255]
