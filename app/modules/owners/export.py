"""CSV export helpers: formula injection guard and a hard row cap."""

import csv
import io
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

MAX_EXPORT_ROWS = 50_000
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: Any) -> str:
    """Text for one cell. A string a spreadsheet could read as a formula gets a leading quote."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, Decimal):
        return f"{value:f}"
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _line(cells: Iterable[Any]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow([safe_cell(c) for c in cells])
    return buffer.getvalue()


async def csv_stream(
    header: Sequence[str], rows: AsyncIterator[Sequence[Any]], *, limit: int = MAX_EXPORT_ROWS
) -> AsyncIterator[bytes]:
    """The CSV in small pieces, so memory does not grow with the row count. Stops at ``limit``."""
    yield b"\xef\xbb\xbf" + _line(header).encode()  # BOM so Excel reads UTF-8
    count = 0
    async for row in rows:
        if count >= limit:
            break
        count += 1
        yield _line(row).encode()
