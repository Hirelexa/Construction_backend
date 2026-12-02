"""A small, dependency-free text PDF writer: fixed-width Courier on A4, so columns line up.

Used for documents the app prints as plain text (contracts, demand letters).
"""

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


COLUMNS = _COLUMNS  # the characters on one line, for text laid out in columns


def make_pdf(
    text: str, *, copies: int = 1, labels: tuple[str, ...] = (), labelled: bool = True
) -> bytes:
    """A text PDF with ``copies`` copies of ``text``, each starting on a new page. Each copy starts
    with its label ("Copy 1" unless ``labels`` names it), unless ``labelled`` is false."""
    pages: list[list[str]] = []
    body_lines = _wrap(text)
    for number in range(max(1, copies)):
        label = labels[number] if number < len(labels) else f"Copy {number + 1}"
        lines = [label, "", *body_lines] if labelled else body_lines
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
