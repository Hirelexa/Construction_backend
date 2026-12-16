"""The payment receipt: what the buyer is given for money received, as a PDF.

It prints the whole payment (one receipt number), the buyer and the flat, how the money came, and
the invoices it paid. What no invoice has used yet is printed as an advance.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.core.amounts import in_words, inr
from app.core.pdf import PAGE_H, PAGE_W, Document, Picture

MODES = {
    "cash": "Cash",
    "cheque": "Cheque",
    "bank_transfer": "Bank transfer (NEFT/RTGS)",
    "upi": "UPI",
    "card": "Card",
    "demand_draft": "Demand draft",
    "home_loan": "Home loan",
}
_LEFT, _RIGHT, _MIDDLE = 48.0, PAGE_W - 48, 320.0
_SOFT = 0.45  # the grey of labels


@dataclass(frozen=True)
class Paid:
    invoice: str
    towards: str
    amount: Decimal


@dataclass(frozen=True)
class Receipt:
    company: str
    project: str
    number: str
    received_on: date
    payer: str
    buyer: str
    address: str | None  # the buyer's
    unit: str
    booking: int
    amount: Decimal
    mode: str
    reference: str | None
    instrument_date: date | None
    drawee_bank: str | None
    paid: list[Paid]
    advance: Decimal


def _details(r: Receipt) -> list[tuple[str, str]]:
    paper = {"cheque": "Cheque", "demand_draft": "Draft"}.get(r.mode)
    rows = [("Payment mode", MODES.get(r.mode, r.mode))]
    if r.reference:
        rows.append((f"{paper} number" if paper else "Reference", r.reference))
    if r.instrument_date and paper:
        rows.append((f"{paper} date", f"{r.instrument_date:%d %b %Y}"))
    if r.drawee_bank:
        rows.append(("Drawn on", r.drawee_bank))
    return rows


def receipt_pdf(r: Receipt, logo: Picture | None) -> bytes:
    doc = Document()

    # The company and the project on the left, the receipt's number and date on the right.
    y = 48.0
    if logo is not None:
        y = doc.image(logo, _LEFT, y, width=170, height=52) + 18
    else:
        y += 12
    y = doc.paragraph(_LEFT, y, r.company, width=250, size=13, bold=True)
    y = doc.paragraph(_LEFT, y, f"Project: {r.project}", width=250, size=9, grey=_SOFT)
    doc.text(_RIGHT, 62, "PAYMENT RECEIPT", size=15, bold=True, align="right")
    doc.text(_RIGHT, 82, r.number, size=11, bold=True, align="right")
    received = f"Received on {r.received_on:%d %b %Y}"
    doc.text(_RIGHT, 98, received, size=9, grey=_SOFT, align="right")
    y = max(y, 108) + 4
    doc.line(_LEFT, y, _RIGHT)

    # Who paid, and for which flat.
    y += 24
    doc.text(_LEFT, y, "Received from", size=9, grey=_SOFT)
    doc.text(_MIDDLE, y, "For", size=9, grey=_SOFT)
    own_money = r.payer.strip().casefold() == r.buyer.strip().casefold()  # not a bank's, say
    left = doc.paragraph(_LEFT, y + 16, r.payer, width=250, size=11, bold=True)
    if r.address and own_money:
        left = doc.paragraph(_LEFT, left, r.address, width=250, size=9, grey=_SOFT)
    right = doc.paragraph(
        _MIDDLE, y + 16, f"Flat {r.unit}", width=_RIGHT - _MIDDLE, size=11, bold=True
    )
    doc.text(_MIDDLE, right, f"Booking {r.booking}", size=9, grey=_SOFT)
    right += 13
    if not own_money:
        buyer = ", ".join(filter(None, (f"Buyer: {r.buyer}", r.address)))
        right = doc.paragraph(_MIDDLE, right, buyer, width=_RIGHT - _MIDDLE, size=9, grey=_SOFT)
    y = max(left, right) + 8

    # The amount, in figures and in words.
    doc.box(_LEFT, y, _RIGHT - _LEFT, 70)
    doc.text(_LEFT + 16, y + 22, "Amount received", size=9, grey=_SOFT)
    doc.text(_RIGHT - 16, y + 30, inr(r.amount), size=19, bold=True, align="right")
    doc.paragraph(_LEFT + 16, y + 48, in_words(r.amount), width=_RIGHT - _LEFT - 32, size=9.5)
    y += 70 + 26

    for label, value in _details(r):
        doc.text(_LEFT, y, label, size=9.5, grey=_SOFT)
        y = doc.paragraph(_LEFT + 120, y, value, width=_RIGHT - _LEFT - 120, size=9.5) + 4

    # What the money paid.
    def heading(top: float) -> float:
        doc.text(_LEFT, top, "Paid towards", size=9, grey=_SOFT)
        doc.text(_LEFT + 230, top, "Invoice", size=9, grey=_SOFT)
        doc.text(_RIGHT, top, "Amount", size=9, grey=_SOFT, align="right")
        doc.line(_LEFT, top + 8, _RIGHT)
        return top + 25

    y = heading(y + 16)
    rows = [(p.towards, p.invoice, p.amount) for p in r.paid]
    if r.advance > 0:
        rows.append(("Advance, to be used on a later invoice", "-", r.advance))
    for towards, invoice, amount in rows:
        if y > PAGE_H - 240:  # leaves room for the total and the signature
            doc.new_page()
            doc.text(_LEFT, 56, f"Receipt {r.number}, continued", size=9, grey=_SOFT)
            y = heading(84)
        doc.text(_LEFT + 230, y, invoice)
        doc.text(_RIGHT, y, inr(amount), align="right")
        y = doc.paragraph(_LEFT, y, towards, width=215) + 5
    doc.line(_LEFT, y - 8, _RIGHT)
    y += 10
    doc.text(_LEFT, y, "Total", size=10.5, bold=True)
    doc.text(_RIGHT, y, inr(r.amount), size=10.5, bold=True, align="right")

    if r.mode in ("cheque", "demand_draft"):
        y += 26
        doc.text(_LEFT, y, "Valid once the payment is realised by the bank.", size=9, grey=_SOFT)
    y = max(y + 64, PAGE_H - 110)
    company = r.company if len(r.company) <= 60 else f"{r.company[:57]}..."
    doc.text(_RIGHT, y, f"For {company}", size=9, grey=_SOFT, align="right")
    doc.text(_RIGHT, y + 46, "Authorised signatory", bold=True, align="right")
    return doc.render()
