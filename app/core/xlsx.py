"""Read the first worksheet of an Excel (.xlsx) file as rows of text, with the standard library.

An .xlsx file is a zip of XML parts. Only the shared strings and the first sheet are read, every
part is size-checked before it is parsed (so a small zip cannot expand into a huge one), formulas
are not evaluated (the value Excel saved is used) and nothing in the file is ever executed.
"""

import io
import re
import zipfile
from datetime import date, timedelta
from xml.etree import ElementTree as ET

from app.core.errors import UnprocessableError

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_MAX_PART = 30_000_000  # bytes of one uncompressed XML part
_CELL = re.compile(r"([A-Z]+)(\d+)")
_EPOCH = date(1899, 12, 30)  # Excel's day 0 (with its 1900 leap-year quirk folded in)


def is_xlsx(raw: bytes) -> bool:
    return raw[:4] == b"PK\x03\x04"


def _part(z: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = z.getinfo(name)
    except KeyError as exc:
        raise UnprocessableError("The Excel file is incomplete.") from exc
    if info.file_size > _MAX_PART:
        raise UnprocessableError("The Excel file is too large to read.")
    return z.read(name)


def _parse(data: bytes) -> ET.Element:
    if b"<!DOCTYPE" in data[:2000] or b"<!ENTITY" in data:
        raise UnprocessableError("The Excel file is not a plain spreadsheet.")
    try:
        return ET.fromstring(data)  # noqa: S314 - no DTD or entities, and the size is bounded
    except ET.ParseError as exc:
        raise UnprocessableError("The Excel file could not be read.") from exc


def _column(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _number(text: str) -> str:
    """A cell number as Excel shows it: ``2285`` not ``2285.0``; ``0.1`` stays ``0.1``."""
    try:
        value = float(text)
    except ValueError:
        return text
    return str(int(value)) if value.is_integer() else repr(value)


def excel_date(text: str) -> date | None:
    """An Excel day number (``46143``) as a date, or None when it is not one."""
    try:
        days = float(text)
    except ValueError:
        return None
    return _EPOCH + timedelta(days=int(days)) if 20_000 < days < 80_000 else None


def read_rows(
    raw: bytes, *, max_rows: int, stop_after: int | None = None
) -> list[tuple[int, list[str]]]:
    """The first sheet's non-empty rows as (row number, cell texts by column). ``stop_after``
    reads only that many rows (the header), without counting the rest."""
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise UnprocessableError("The file is not a valid Excel (.xlsx) file.") from exc
    with z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in _parse(_part(z, "xl/sharedStrings.xml")).iter(f"{_MAIN}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_MAIN}t")))
        workbook = _parse(_part(z, "xl/workbook.xml"))
        sheets = workbook.find(f"{_MAIN}sheets")
        first = sheets[0] if sheets is not None and len(sheets) else None
        if first is None:
            raise UnprocessableError("The Excel file has no sheet.")
        rels = _parse(_part(z, "xl/_rels/workbook.xml.rels"))
        target = next(
            (r.get("Target", "") for r in rels if r.get("Id") == first.get(f"{_REL}id")), ""
        ).lstrip("/")
        sheet = _parse(_part(z, target if target.startswith("xl/") else f"xl/{target}"))
    rows: list[tuple[int, list[str]]] = []
    for row in sheet.iter(f"{_MAIN}row"):
        cells: dict[int, str] = {}
        for c in row.findall(f"{_MAIN}c"):
            match = _CELL.fullmatch(c.get("r", ""))
            if match is None:
                continue
            kind, value = c.get("t"), c.find(f"{_MAIN}v")
            if kind == "inlineStr":
                text = "".join(t.text or "" for t in c.iter(f"{_MAIN}t"))
            elif value is None or value.text is None:
                continue
            elif kind == "s":
                index = int(value.text)
                text = shared[index] if 0 <= index < len(shared) else ""
            elif kind in ("str", "b", "e"):
                text = value.text
            else:
                text = _number(value.text)
            text = " ".join(text.split())
            if text:
                cells[_column(match.group(1))] = text
        if not cells:
            continue
        if stop_after is not None and len(rows) >= stop_after:
            break
        if len(rows) >= max_rows:
            raise UnprocessableError(f"The file has more than {max_rows} rows.")
        width = max(cells) + 1
        rows.append((int(row.get("r", len(rows) + 1)), [cells.get(i, "") for i in range(width)]))
    return rows
