"""A small, dependency-free PDF writer for laid-out A4 documents: text in Helvetica, lines, filled
boxes and a PNG or JPEG image. (``textpdf`` is for plain text in fixed-width columns.)

Positions are in points from the top left of the page. Text is WinAnsi (cp1252), so a character it
does not have, such as the rupee sign, prints as "?": write amounts with ``app.core.amounts``.
An image is put in the file as it was uploaded and is never decoded here.
"""

import struct
from dataclasses import dataclass, field
from typing import Literal

from app.core.errors import UnprocessableError
from app.core.images import image_size, jpeg_components

PAGE_W, PAGE_H = 595.0, 842.0
Grey = float  # 0 is black, 1 is white
Align = Literal["left", "right"]

# Advance widths of the characters 32 to 126, in thousandths of the font size (Adobe's metrics).
_REGULAR = (
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
)  # fmt: skip
_BOLD = (
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
)  # fmt: skip


def text_width(text: str, size: float, *, bold: bool = False) -> float:
    widths = _BOLD if bold else _REGULAR
    total = sum(widths[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in text)
    return total * size / 1000


def wrap(text: str, width: float, size: float, *, bold: bool = False) -> list[str]:
    """The text in lines no wider than ``width``; a word longer than a line is broken."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        rest = word
        joined = f"{line} {rest}" if line else rest
        if text_width(joined, size, bold=bold) <= width:
            line = joined
            continue
        if line:
            lines.append(line)
        while len(rest) > 1 and text_width(rest, size, bold=bold) > width:
            cut = len(rest) - 1
            while cut > 1 and text_width(rest[:cut], size, bold=bold) > width:
                cut -= 1
            lines.append(rest[:cut])
            rest = rest[cut:]
        line = rest
    return [*lines, line] if line or not lines else lines


# --- images ---------------------------------------------------------------------------------------

# The PNG's alpha channel is shown over white. A PDF cannot read colour and alpha mixed together, so
# the pixel is declared as a colour of 2 or 4 inks and these programs turn it into grey or RGB:
# each channel becomes channel * alpha + (1 - alpha).
_OVER_WHITE = {
    2: b"{ dup 1 exch sub 3 1 roll mul add }",
    4: b"{ dup 1 exch sub 5 1 roll dup 4 1 roll mul 3 1 roll 1 index mul 4 -1 roll 2 index mul "
    b"3 -1 roll pop 4 -1 roll dup 3 -1 roll add 4 1 roll dup 3 -1 roll add 3 1 roll add }",
}


@dataclass(frozen=True)
class Picture:
    width: int
    height: int
    entries: bytes  # of the image dictionary; %FN% stands for the number of the alpha function
    data: bytes
    function: bytes | None = None


def _jpeg(data: bytes) -> Picture:
    width, height = image_size(data, "image/jpeg")
    space = {1: b"/DeviceGray", 4: b"/DeviceCMYK"}.get(jpeg_components(data), b"/DeviceRGB")
    entries = b"/ColorSpace " + space + b" /BitsPerComponent 8 /Filter /DCTDecode"
    if space == b"/DeviceCMYK":  # cameras and Photoshop store the inks inverted
        entries += b" /Decode [1 0 1 0 1 0 1 0]"
    return Picture(width, height, entries, data)


def _palette(colours: bytes, alphas: bytes) -> bytes:
    out = bytearray()
    for i in range(len(colours) // 3):
        a = alphas[i] if i < len(alphas) else 255
        out += bytes((c * a + 255 * (255 - a)) // 255 for c in colours[3 * i : 3 * i + 3])
    return bytes(out)


def _png(data: bytes) -> Picture | None:
    width, height = image_size(data, "image/png")
    if len(data) < 33:
        return None
    depth, kind, _, _, interlaced = data[24:29]
    if interlaced:
        return None  # its rows are not in the order a PDF reads
    chunks: dict[bytes, bytearray] = {}
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        name = data[pos + 4 : pos + 8]
        if pos + 12 + length > len(data):
            return None
        if name in (b"PLTE", b"tRNS", b"IDAT"):
            chunks.setdefault(name, bytearray()).extend(data[pos + 8 : pos + 8 + length])
        pos += 12 + length
    pixels = bytes(chunks.get(b"IDAT", b""))
    function: bytes | None = None
    if kind == 0:
        channels, space = 1, b"/DeviceGray"
    elif kind == 2:
        channels, space = 3, b"/DeviceRGB"
    elif kind == 3 and len(chunks.get(b"PLTE", b"")) >= 3:
        table = _palette(bytes(chunks[b"PLTE"]), bytes(chunks.get(b"tRNS", b"")))
        channels = 1
        space = b"[/Indexed /DeviceRGB %d <%s>]" % (len(table) // 3 - 1, table.hex().encode())
    elif kind == 4:
        channels, space = 2, b"[/DeviceN [/PxL /PxA] /DeviceGray %FN% 0 R]"
    elif kind == 6:
        channels, space = 4, b"[/DeviceN [/PxR /PxG /PxB /PxA] /DeviceRGB %FN% 0 R]"
    else:
        return None
    if not pixels:
        return None
    if channels in _OVER_WHITE:
        program = _OVER_WHITE[channels]
        function = b"<< /FunctionType 4 /Domain [%s] /Range [%s] /Length %d >>\nstream\n%s\n" % (
            b" ".join([b"0 1"] * channels),
            b" ".join([b"0 1"] * (channels - 1)),
            len(program),
            program,
        )
        function += b"endstream"
    entries = (
        b"/ColorSpace " + space + b" /BitsPerComponent %d /Filter /FlateDecode "
        b"/DecodeParms << /Predictor 15 /Colors %d /BitsPerComponent %d /Columns %d >>"
        % (depth, channels, depth, width)
    )
    return Picture(width, height, entries, pixels, function)


def picture(data: bytes, content_type: str) -> Picture | None:
    """The image ready to draw, or None when it is damaged or of a kind a PDF cannot hold."""
    try:
        return _jpeg(data) if content_type == "image/jpeg" else _png(data)
    except UnprocessableError:
        return None


# --- the document ---------------------------------------------------------------------------------


def _literal(text: str) -> bytes:
    safe = text.encode("cp1252", "replace")
    for char in (b"\\", b"(", b")"):
        safe = safe.replace(char, b"\\" + char)
    return safe


@dataclass
class Document:
    """Draw on the current page (the last one); ``new_page`` starts another."""

    _pages: list[bytearray] = field(default_factory=lambda: [bytearray()])
    _pictures: list[Picture] = field(default_factory=list)

    def new_page(self) -> None:
        self._pages.append(bytearray())

    def text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        size: float = 10,
        bold: bool = False,
        grey: Grey = 0.1,
        align: Align = "left",
    ) -> None:
        """One line of text. ``y`` is its baseline; with ``align="right"`` it ends at ``x``."""
        if align == "right":
            x -= text_width(text, size, bold=bold)
        self._pages[-1] += b"BT /%s %.1f Tf %.2f g %.2f %.2f Td (%s) Tj ET\n" % (
            b"F2" if bold else b"F1",
            size,
            grey,
            x,
            PAGE_H - y,
            _literal(text),
        )

    def paragraph(
        self,
        x: float,
        y: float,
        text: str,
        *,
        width: float,
        size: float = 10,
        bold: bool = False,
        grey: Grey = 0.1,
    ) -> float:
        """Wrapped text from baseline ``y``. Returns the baseline of the line after it."""
        for line in wrap(text, width, size, bold=bold):
            self.text(x, y, line, size=size, bold=bold, grey=grey)
            y += size * 1.4
        return y

    def line(self, x1: float, y: float, x2: float, *, grey: Grey = 0.85) -> None:
        self._pages[-1] += b"%.2f G 0.8 w %.2f %.2f m %.2f %.2f l S\n" % (
            grey, x1, PAGE_H - y, x2, PAGE_H - y,
        )  # fmt: skip

    def box(self, x: float, y: float, width: float, height: float, *, grey: Grey = 0.96) -> None:
        self._pages[-1] += b"%.2f g %.2f %.2f %.2f %.2f re f\n" % (
            grey, x, PAGE_H - y - height, width, height,
        )  # fmt: skip

    def image(self, pic: Picture, x: float, y: float, *, width: float, height: float) -> float:
        """The picture inside ``width`` by ``height``, its shape kept. Returns its bottom edge."""
        scale = min(width / pic.width, height / pic.height)
        w, h = pic.width * scale, pic.height * scale
        self._pictures.append(pic)
        self._pages[-1] += b"q %.2f 0 0 %.2f %.2f %.2f cm /Im%d Do Q\n" % (
            w, h, x, PAGE_H - y - h, len(self._pictures),
        )  # fmt: skip
        return y + h

    def render(self) -> bytes:
        objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]  # 2 is filled in below
        for name in (b"Helvetica", b"Helvetica-Bold"):
            objects.append(
                b"<< /Type /Font /Subtype /Type1 /BaseFont /%s /Encoding /WinAnsiEncoding >>" % name
            )
        images = b""
        for number, pic in enumerate(self._pictures, start=1):
            entries = pic.entries
            if pic.function is not None:
                objects.append(pic.function)
                entries = entries.replace(b"%FN%", b"%d" % len(objects))
            objects.append(
                b"<< /Type /XObject /Subtype /Image /Width %d /Height %d %s /Length %d >>\nstream\n"
                % (pic.width, pic.height, entries, len(pic.data))
                + pic.data
                + b"\nendstream"
            )
            images += b"/Im%d %d 0 R " % (number, len(objects))
        kids: list[bytes] = []
        for page in self._pages:
            content = bytes(page)
            objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream")
            objects.append(
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R /Resources "
                b"<< /Font << /F1 3 0 R /F2 4 0 R >> /XObject << %s>> >> >>"
                % (PAGE_W, PAGE_H, len(objects), images)
            )
            kids.append(b"%d 0 R" % len(objects))
        objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(kids), len(kids))

        out = bytearray(b"%PDF-1.5\n")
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
