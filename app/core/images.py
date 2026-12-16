"""Read an image's pixel size from its header, without decoding any pixels.

Only PNG and JPEG are understood. The bytes are untrusted, so every read is bounds-checked and a
file whose header cannot be parsed raises ``UnprocessableError``.
"""

import struct

from app.core.errors import UnprocessableError

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# JPEG markers that carry no length (and so no payload): TEM, RSTn, SOI.
_JPEG_STANDALONE = frozenset({0x01, 0xD8, *range(0xD0, 0xD8)})
# Start-of-frame markers hold the size. 0xC4 (DHT), 0xC8 (JPG) and 0xCC (DAC) are not frames.
_JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_EOI, _SOS = 0xD9, 0xDA


def _unreadable() -> UnprocessableError:
    return UnprocessableError("The image is damaged or its header cannot be read.")


def _png_size(data: bytes) -> tuple[int, int]:
    # signature, then the first chunk, which must be IHDR: length (13), "IHDR", width, height.
    if len(data) < 24 or data[:8] != _PNG_SIGNATURE or data[12:16] != b"IHDR":
        raise _unreadable()
    if struct.unpack(">I", data[8:12])[0] != 13:
        raise _unreadable()
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _jpeg_frame(data: bytes) -> tuple[int, int, int]:
    """(width, height, colour components) from the frame header."""
    end = len(data)
    pos = 2  # after the SOI marker
    while pos < end:
        if data[pos] != 0xFF:
            raise _unreadable()
        while pos < end and data[pos] == 0xFF:  # any number of 0xFF fill bytes may precede a marker
            pos += 1
        if pos >= end:
            break
        marker = data[pos]
        pos += 1
        if marker in _JPEG_STANDALONE:
            continue
        if marker in (_EOI, _SOS):  # the image data starts, and no frame header came first
            raise _unreadable()
        if pos + 2 > end:
            break
        length = struct.unpack(">H", data[pos : pos + 2])[0]
        if length < 2:
            raise _unreadable()
        if marker in _JPEG_FRAMES:
            # length, precision (1), height (2), width (2)
            if length < 7 or pos + 7 > end:
                raise _unreadable()
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            colours = data[pos + 7] if length >= 8 and pos + 7 < end else 3
            return int(width), int(height), colours
        pos += length
    raise _unreadable()


def jpeg_components(data: bytes) -> int:
    """How many colour components a JPEG has: 1 is grey, 3 is colour, 4 is CMYK."""
    return _jpeg_frame(data)[2]


def image_size(data: bytes, content_type: str) -> tuple[int, int]:
    """(width, height) in pixels of a PNG or JPEG, from its header."""
    if content_type == "image/png":
        return _png_size(data)
    if content_type == "image/jpeg":
        return _jpeg_frame(data)[:2]
    raise _unreadable()
