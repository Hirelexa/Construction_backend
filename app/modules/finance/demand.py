"""The demand letter: the printed request for one instalment of the payment schedule.

It follows the company's demand format: the date, the buyers, the flat, the stage reached, the
instalment with its GST and the total (in figures and in words), the project's collection account
and the due date. Pure text; the router turns it into a PDF.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.core.amounts import group, in_words
from app.core.textpdf import COLUMNS

SUBJECT = "Sub: Demand letter for Disbursement-Reg."


@dataclass(frozen=True)
class Account:
    name: str
    number: str
    ifsc: str
    bank: str
    branch: str


@dataclass(frozen=True)
class Demand:
    issued_on: date
    due_date: date
    buyers: list[str]  # "Mr. B. SURESH KUMAR", the primary first
    unit: str
    floor: int
    project: str
    stage: str | None  # the milestone; None for an invoice raised by hand
    construction_stage: bool  # the milestone waits for construction (rather than a date)
    base: Decimal
    gst: Decimal
    total: Decimal
    account: Account


def rupees(amount: Decimal) -> str:
    """``Rs. 11,90,000/-`` (paise only when there are some)."""
    whole = amount == amount.to_integral_value()
    return f"Rs. {group(amount, decimals=not whole)}/-"


def floor_name(floor: int) -> str:
    if floor == 0:
        return "Ground Floor"
    suffix = "th" if 10 <= floor % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(floor % 10, "th")
    return f"{floor}{suffix} Floor"


def letter(d: Demand) -> str:
    if d.stage and d.construction_stage:
        reached = (
            f"We are happy to inform you that we have completed {d.stage} in construction "
            "schedule. Hence, we"
        )
    elif d.stage:
        reached = f"The instalment for {d.stage} has fallen due. Hence, we"
    else:
        reached = "Hence, we"
    money = f"{rupees(d.base)} and GST of {rupees(d.gst)} totally" if d.gst else ""
    body = (
        f"With reference to the booking of the Flat No. {d.unit}, {floor_name(d.floor)} at "
        f'"{d.project.upper()}". {reached} request you to arrange the payment of '
        + (f"{money} " if money else "")
        + f"{rupees(d.total)} ({in_words(d.total)}) as per the agreement of sale payment "
        "schedule towards bank disbursement for further progress of the construction. So "
        "please request to you release the said payment to the following bank account "
        "favouring:"
    )
    a = d.account
    dated = f"Date: {d.issued_on:%d/%m/%Y}"
    return "\n".join(
        [
            dated.rjust(COLUMNS),
            "",
            "To,",
            " & ".join(d.buyers),
            "",
            SUBJECT.center(COLUMNS).rstrip(),
            "",
            "Dear Sir/Madam,",
            body,
            "",
            f"Name of the A/c: {a.name},",
            f"Account No: {a.number},",
            f"IFSC: {a.ifsc},",
            f"Bank: {a.bank},",
            f"Branch: {a.branch}.",
            "",
            f"DUE DATE FOR PAYMENT: {d.due_date:%d/%m/%Y}",
            "Please take action as soon as possible.",
            "",
            "Thanking you,",
            "",
            "",
            "",
            "Authorized Signatory",
        ]
    )
