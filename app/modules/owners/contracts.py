"""Contract text: fixed placeholders, a safe fill-in, and a plain PDF.

The template is **never run as a template language**. Only ``{{name}}`` tokens whose name is in
``PLACEHOLDERS`` are replaced, in a single pass, so a value can never be expanded again and nobody
can run code or read other data through a template. Anything else (``{{ 7*7 }}``, ``{% x %}``)
stays as plain text.
"""

import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal

# The fixed list. Keep in step with the frontend's PLACEHOLDERS in modules/crm/owners/contract.ts.
PLACEHOLDERS: tuple[str, ...] = (
    "customer_name",
    "co_owner",
    "phone",
    "unit",
    "tower",
    "floor",
    "type",
    "area",
    "agreement_value",
    "booking_id",
    "date",
    "booking_date",
    "agreement_date",
    "project_name",
)
_TOKEN = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_MAX_VALUE = 500
MAX_COPIES = 5


def unknown_placeholders(body: str) -> list[str]:
    """Names used in ``{{name}}`` form that are not on the fixed list (sorted, no repeats)."""
    return sorted({name for name in _TOKEN.findall(body) if name not in PLACEHOLDERS})


def render(body: str, values: Mapping[str, str]) -> str:
    """Single-pass replacement of known placeholders. Unknown tokens are left as they are."""

    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        return values.get(name, match.group(0)) if name in PLACEHOLDERS else match.group(0)

    return _TOKEN.sub(swap, body)


def clean_value(value: str) -> str:
    """A value goes into a legal document and a stored JSON: single line, bounded, printable."""
    return " ".join(value.split())[:_MAX_VALUE]


def inr(amount: Decimal) -> str:
    """Indian digit grouping, for example ``Rs. 1,23,45,678.00``."""
    whole, _, frac = f"{amount:.2f}".partition(".")
    sign = "-" if whole.startswith("-") else ""
    digits = whole.lstrip("-")
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups: list[str] = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join([*groups, tail])
    return f"Rs. {sign}{digits}.{frac}"


def day(value: date | None) -> str:
    return f"{value.day} {value:%B %Y}" if value else ""


# --- a small, dependency-free PDF writer ------------------------------------------------------

_PAGE_W, _PAGE_H, _MARGIN, _LEADING, _FONT = 595, 842, 56, 15, 11
_LINES_PER_PAGE = (_PAGE_H - 2 * _MARGIN) // _LEADING
_COLUMNS = 88


def _wrap(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.expandtabs(4)
        if not line.strip():
            lines.append("")
            continue
        while len(line) > _COLUMNS:
            cut = line.rfind(" ", 0, _COLUMNS)
            cut = cut if cut > 0 else _COLUMNS
            lines.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        lines.append(line)
    return lines


def _escape(line: str) -> bytes:
    safe = line.encode("latin-1", "replace").decode("latin-1")
    backslash = chr(92)
    for char in (backslash, "(", ")"):
        safe = safe.replace(char, backslash + char)
    return safe.encode("latin-1")


def make_pdf(text: str, *, copies: int = 1, labels: tuple[str, ...] = ()) -> bytes:
    """A text PDF with ``copies`` copies of ``text``, each starting on a new page."""
    pages: list[list[str]] = []
    body_lines = _wrap(text)
    for number in range(max(1, copies)):
        label = labels[number] if number < len(labels) else f"Copy {number + 1}"
        lines = [label, "", *body_lines]
        for start in range(0, len(lines), _LINES_PER_PAGE):
            pages.append(lines[start : start + _LINES_PER_PAGE])

    objects: list[bytes] = []  # object n is objects[n - 1]
    page_ids = [4 + 2 * i for i in range(len(pages))]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = b" ".join(f"{pid} 0 R".encode() for pid in page_ids)
    objects.append(b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % len(pages))
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>"
    )
    for index, lines in enumerate(pages):
        stream = b"BT /F1 %d Tf %d TL %d %d Td\n" % (_FONT, _LEADING, _MARGIN, _PAGE_H - _MARGIN)
        for line in lines:
            stream += b"(" + _escape(line) + b") '\n"
        stream += b"ET"
        content_id = page_ids[index] + 1
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>"
            % (_PAGE_W, _PAGE_H, content_id)
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)
