"""Exports as CSV or XLSX: the same rows, a formula injection guard and a hard row cap.

Both formats stream. CSV goes out row by row. XLSX is a zip, so it is written in batches to a
temporary file on disk (never held in memory) and then streamed out. The XLSX writer is the
smallest valid workbook (one sheet, inline strings), so no spreadsheet library is needed.
"""

import asyncio
import csv
import io
import re
import tempfile
import zipfile
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from xml.sax.saxutils import escape

MAX_EXPORT_ROWS = 50_000
ExportFormat = Literal["csv", "xlsx"]
MEDIA_TYPES: dict[str, str] = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_BATCH = 500
_CHUNK = 64 * 1024
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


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


def export_stream(
    fmt: ExportFormat,
    header: Sequence[str],
    rows: AsyncIterator[Sequence[Any]],
    *,
    limit: int = MAX_EXPORT_ROWS,
) -> AsyncIterator[bytes]:
    if fmt == "xlsx":
        return xlsx_stream(header, rows, limit=limit)
    return csv_stream(header, rows, limit=limit)


# --- CSV ----------------------------------------------------------------------------------------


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


# --- XLSX ---------------------------------------------------------------------------------------

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_PARTS = {
    "[Content_Types].xml": _HEAD
    + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
    'officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-'
    'officedocument.spreadsheetml.worksheet+xml"/>'
    "</Types>",
    "_rels/.rels": _HEAD
    + f'<Relationships xmlns="{_PKG}"><Relationship Id="rId1" Type="{_REL}/officeDocument" '
    'Target="xl/workbook.xml"/></Relationships>',
    "xl/workbook.xml": _HEAD + f'<workbook xmlns="{_NS}" xmlns:r="{_REL}"><sheets>'
    '<sheet name="Export" sheetId="1" r:id="rId1"/></sheets></workbook>',
    "xl/_rels/workbook.xml.rels": _HEAD
    + f'<Relationships xmlns="{_PKG}"><Relationship Id="rId1" Type="{_REL}/worksheet" '
    'Target="worksheets/sheet1.xml"/></Relationships>',
}
_SHEET_OPEN = _HEAD + f'<worksheet xmlns="{_NS}"><sheetData>'
_SHEET_CLOSE = "</sheetData></worksheet>"


def column_name(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _cell(ref: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return f'<c r="{ref}"><v>{value}</v></c>'
    # Inline strings are never formulas in XLSX, but the same guard keeps the two formats equal.
    text = escape(_XML_ILLEGAL.sub("", safe_cell(value)))
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def _row(number: int, cells: Sequence[Any]) -> str:
    inner = "".join(_cell(f"{column_name(i)}{number}", v) for i, v in enumerate(cells))
    return f'<row r="{number}">{inner}</row>'


async def xlsx_stream(
    header: Sequence[str], rows: AsyncIterator[Sequence[Any]], *, limit: int = MAX_EXPORT_ROWS
) -> AsyncIterator[bytes]:
    spool = await asyncio.to_thread(tempfile.TemporaryFile)
    try:
        book = zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED)
        for name, content in _PARTS.items():
            await asyncio.to_thread(book.writestr, name, content)
        sheet = await asyncio.to_thread(
            lambda: book.open("xl/worksheets/sheet1.xml", "w", force_zip64=True)
        )
        batch = [_SHEET_OPEN, _row(1, header)]
        count = 0
        async for row in rows:
            if count >= limit:
                break
            count += 1
            batch.append(_row(count + 1, row))
            if len(batch) >= _BATCH:
                await asyncio.to_thread(sheet.write, "".join(batch).encode())
                batch.clear()
        batch.append(_SHEET_CLOSE)
        await asyncio.to_thread(sheet.write, "".join(batch).encode())
        await asyncio.to_thread(sheet.close)
        await asyncio.to_thread(book.close)
        await asyncio.to_thread(spool.seek, 0)
        while chunk := await asyncio.to_thread(spool.read, _CHUNK):
            yield chunk
    finally:
        await asyncio.to_thread(spool.close)
