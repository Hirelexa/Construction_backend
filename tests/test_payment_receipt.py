# ruff: noqa: PT018  (compound asserts, as in the finance tests)
"""The buyer's payment receipt: the small PDF writer, what the receipt prints, and the download.

The API parts run as the superuser and as a plain role, where row level security really applies.
"""

import re
import struct
import uuid
import zlib
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.files import LocalStorage
from app.core.pdf import Document, picture, text_width, wrap
from app.modules.finance.receipt import Paid, Receipt, receipt_pdf
from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import (
    ADMIN,
    BETA,
    SALES,
    TODAY,
    booking,
    build,
    call,
    pay,
    raise_invoice,
)
from tests.test_organization_logo import JPEG, PNG, _chunk, png

world = fx.world
accounts = fx.accounts
api = fx.api

# --- the PDF writer -------------------------------------------------------------------------------


def colour_png(kind: int, pixel: bytes, *, interlaced: int = 0, extra: bytes = b"") -> bytes:
    """A 16 by 16 PNG of one colour, of any PNG colour type."""
    header = struct.pack(">IIBBBBB", 16, 16, 8, kind, 0, 0, interlaced)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + extra
        + _chunk(b"IDAT", zlib.compress((b"\x00" + pixel * 16) * 16))
        + _chunk(b"IEND", b"")
    )


def check_offsets(pdf: bytes) -> None:
    """Every entry of the cross-reference table points at its object: readers depend on it."""
    start = int(pdf.rsplit(b"startxref\n", 1)[1].split()[0])
    assert pdf[start : start + 4] == b"xref"
    offsets = [int(m) for m in re.findall(rb"(\d{10}) 00000 n", pdf[start:])]
    assert offsets
    for number, offset in enumerate(offsets, start=1):
        assert pdf[offset:].startswith(b"%d 0 obj" % number)


def run_alpha_program(program: bytes, values: list[float]) -> list[float]:
    """The few PostScript operators the alpha programs use."""
    stack = list(values)
    for word in program.strip(b"{} ").split():
        if word == b"dup":
            stack.append(stack[-1])
        elif word == b"exch":
            stack[-1], stack[-2] = stack[-2], stack[-1]
        elif word == b"pop":
            stack.pop()
        elif word == b"index":
            stack.append(stack[-1 - int(stack.pop())])
        elif word == b"roll":
            by, size = int(stack.pop()), int(stack.pop())
            top = stack[-size:]
            stack[-size:] = top[-by:] + top[:-by]
        elif word in (b"add", b"sub", b"mul"):
            b, a = stack.pop(), stack.pop()
            stack.append({b"add": a + b, b"sub": a - b, b"mul": a * b}[word])
        else:
            stack.append(float(word))
    return stack


@pytest.mark.parametrize(
    ("kind", "pixel", "values"),
    [(4, b"\x40\x80", [0.2, 0.5]), (6, b"\x10\x20\x30\x40", [0.1, 0.5, 0.9, 0.25])],
)
def test_a_transparent_logo_is_shown_over_white(
    kind: int, pixel: bytes, values: list[float]
) -> None:
    pic = picture(colour_png(kind, pixel), "image/png")
    assert pic is not None and pic.function is not None
    program = pic.function.split(b"stream\n")[1].split(b"\nendstream")[0]
    *colours, alpha = values
    expected = [c * alpha + 1 - alpha for c in colours]
    assert run_alpha_program(program, values) == pytest.approx(expected)


def test_every_kind_of_logo_goes_into_the_file_undecoded() -> None:
    palette = _chunk(b"PLTE", b"\x00\x00\x00\xff\x00\x00") + _chunk(b"tRNS", b"\x00")
    logos = [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (colour_png(2, b"\x01\x02\x03"), "image/png"),
        (colour_png(3, b"\x01", extra=palette), "image/png"),
        (colour_png(6, b"\x01\x02\x03\x04"), "image/png"),
    ]
    for data, kind in logos:
        pic = picture(data, kind)
        assert pic is not None
        doc = Document()
        doc.image(pic, 48, 48, width=100, height=50)
        pdf = doc.render()
        assert pic.data in pdf and b"%FN%" not in pdf
        check_offsets(pdf)
    indexed = picture(colour_png(3, b"\x01", extra=palette), "image/png")
    assert indexed is not None and b"<ffffffff0000>" in indexed.entries  # see-through is white


def test_a_logo_a_pdf_cannot_hold_is_left_out() -> None:
    assert picture(colour_png(2, b"\x01\x02\x03", interlaced=1), "image/png") is None
    assert picture(PNG[:40], "image/png") is None  # cut short
    assert picture(b"not an image at all, only text", "image/png") is None
    assert picture(b"\xff\xd8\xff\xd9", "image/jpeg") is None


def test_text_is_wrapped_by_its_real_width_and_escaped() -> None:
    lines = wrap("Flat A-101, Anna Nagar, Chennai " + "W" * 60, 120, 10)
    assert all(text_width(line, 10) <= 120 for line in lines)
    assert "".join(lines).replace(" ", "").endswith("W" * 60)
    doc = Document()
    doc.text(48, 48, r"A (B) \ C ₹")
    assert rb"(A \(B\) \\ C ?) Tj" in doc.render()


# --- the receipt ----------------------------------------------------------------------------------


def sample(**over: Any) -> Receipt:
    values: dict[str, Any] = {
        "company": "Acme Homes",
        "project": "Cedar",
        "number": "RC/2026-27/0035",
        "received_on": date(2026, 12, 15),
        "payer": "Asha Rao",
        "buyer": "Asha Rao",
        "address": "12, Lake View Road",
        "unit": "A-0101",
        "booking": 7,
        "amount": Decimal("105000.00"),
        "mode": "bank_transfer",
        "reference": "UTR123",
        "instrument_date": None,
        "drawee_bank": None,
        "paid": [Paid("INV/2026-27/0030", "Parking charges", Decimal("105000.00"))],
        "advance": Decimal(0),
    }
    return Receipt(**(values | over))


def printed(pdf: bytes) -> list[str]:
    return [t.decode("cp1252") for t in re.findall(rb"\((.*)\) Tj", pdf)]


def test_the_receipt_says_who_paid_what_and_for_which_invoice() -> None:
    pdf = receipt_pdf(sample(), None)
    check_offsets(pdf)
    said = printed(pdf)
    for line in (
        "PAYMENT RECEIPT", "RC/2026-27/0035", "Received on 15 Dec 2026", "Acme Homes", "Asha Rao",
        "12, Lake View Road", "Flat A-0101", "Booking 7", "Rupees One Lakh Five Thousand Only",
        "Bank transfer \\(NEFT/RTGS\\)", "UTR123", "Parking charges", "INV/2026-27/0030",
    ):  # fmt: skip
        assert line in said, line
    assert said.count("Rs. 1,05,000.00") == 3  # the amount, its line and the total
    assert not any("realised" in s or "Advance" in s for s in said)


def test_a_cheque_from_a_bank_names_the_buyer_and_says_when_it_is_valid() -> None:
    pdf = receipt_pdf(
        sample(
            payer="HDFC Home Loans", mode="cheque", reference="004512",
            instrument_date=date(2026, 12, 12), drawee_bank="HDFC Bank", advance=Decimal("5000.00"),
            paid=[Paid("INV/2026-27/0030", "Parking charges", Decimal("100000.00"))],
        ),
        None,
    )  # fmt: skip
    said = printed(pdf)
    assert "HDFC Home Loans" in said and "Buyer: Asha Rao, 12, Lake View Road" in said
    assert "12, Lake View Road" not in said  # the buyer's address is not the bank's
    assert {"Cheque number", "004512", "Cheque date", "12 Dec 2026", "HDFC Bank"} <= set(said)
    assert "Valid once the payment is realised by the bank." in said
    assert "Advance, to be used on a later invoice" in " ".join(said) and "Rs. 5,000.00" in said


def test_a_payment_of_many_invoices_goes_on_to_a_second_page() -> None:
    paid = [Paid(f"INV/2026-27/{i:04}", f"Stage {i}", Decimal("100.00")) for i in range(50)]
    pdf = receipt_pdf(sample(paid=paid, amount=Decimal("5000.00")), None)
    check_offsets(pdf)
    assert pdf.count(b"/Type /Page ") >= 2
    said = printed(pdf)
    assert "Receipt RC/2026-27/0035, continued" in said
    assert all(p.invoice in said for p in paid) and said[-1] == "Authorised signatory"
    heights = [float(h) for h in re.findall(rb"([\d.]+) Td \(", pdf)]
    assert min(heights) >= 30  # nothing is printed off the page


# --- the download ---------------------------------------------------------------------------------


async def receipt(api: AsyncClient, fin: fx.Fin, payment_id: str, who: str = ADMIN) -> Any:
    return await call(api, "GET", fin.path(f"/payments/{payment_id}/receipt"), who)


async def test_a_payment_has_a_receipt_with_the_invoices_it_paid(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b, "40000.00")
    payment = await pay(
        api, fin, b, "50000.00", reference="UTR777",
        allocations=[{"invoice_id": invoice["id"], "amount": "40000.00"}],
    )  # fmt: skip
    answer = await receipt(api, fin, payment["id"])
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == "application/pdf"
    name = f"Receipt {payment['receipt_number'].replace('/', '-')}.pdf"
    assert answer.headers["content-disposition"] == f'attachment; filename="{name}"'
    check_offsets(answer.content)
    said = printed(answer.content)
    assert payment["receipt_number"] in said and invoice["invoice_number"] in said
    assert f"Received on {TODAY:%d %b %Y}" in said and "UTR777" in said
    assert {"Rs. 50,000.00", "Rs. 40,000.00", "Rs. 10,000.00"} <= set(said)  # 10,000 is advance
    assert b"/XObject /Subtype /Image" not in answer.content  # no logo yet


async def test_the_receipt_carries_the_company_logo_and_never_fails_for_it(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fin = await build(api, session, app_role)
    payment = await pay(api, fin, await booking(session, app_role, fin), "1000.00")
    logo = png(64, 32, shade=7)
    put = await call(
        api, "PUT", "/organization/logo", ADMIN, files={"file": ("logo.png", logo, "image/png")}
    )
    assert put.status_code == 200, put.text
    answer = await receipt(api, fin, payment["id"])
    assert answer.status_code == 200 and b"/Width 64 /Height 32" in answer.content

    def gone(self: LocalStorage, key: str) -> Any:
        raise OSError("the storage is down")

    monkeypatch.setattr(LocalStorage, "stream", gone)
    answer = await receipt(api, fin, payment["id"])
    assert answer.status_code == 200 and b"/Width 64" not in answer.content


async def test_who_and_what_has_no_receipt(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    for action in ("bounce", "void"):
        dead = await pay(api, fin, b, "5000.00")
        body = {"action": action, "payment_id": dead["id"], "reason": "Not good"}
        assert (
            await call(api, "POST", fin.path("/payments/actions"), ADMIN, json=body)
        ).status_code == 200
        assert (await receipt(api, fin, dead["id"])).status_code == 409
    good = await pay(api, fin, b, "6000.00")
    assert (await receipt(api, fin, str(uuid.uuid4()))).status_code == 404
    assert (await receipt(api, fin, good["id"], SALES)).status_code == 403
    beta = await build(api, session, app_role, BETA, "birch")
    assert (await receipt(api, beta, good["id"], BETA)).status_code == 404
