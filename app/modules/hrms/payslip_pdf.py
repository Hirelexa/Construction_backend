"""Employee salary slip PDF rendered with the built-in dependency-free PDF writer.

Prints company branding, pay period & run status, employee and bank/statutory details, net pay
summary in figures and words (using WinAnsi-safe ``app.core.amounts``), and itemized earnings
and deductions breakdowns.
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from app.core.amounts import in_words, inr
from app.core.pdf import PAGE_H, PAGE_W, Document, Picture

_LEFT, _RIGHT, _MIDDLE = 48.0, PAGE_W - 48, 308.0
_SOFT = 0.45
# Every signature is drawn to fit this box, the size it has on a demand letter (140 by 40 pixels).
_SIGN_W, _SIGN_H = 105.0, 30.0


@dataclass(frozen=True)
class Signatory:
    """Who signs the payslip, with the picture of their signature."""

    picture: Picture
    name: str
    title: str | None


@dataclass(frozen=True)
class PayslipDocument:
    company: str
    employee_code: str
    employee_name: str
    pay_month: date | None
    pay_run_status: str | None
    paid_at: datetime | None
    designation: str | None
    department_name: str | None
    employment_type: str | None
    joined_on: date | None
    statutory_uan: str | None
    pf_no: str | None
    esic_no: str | None
    pan_last4: str | None
    bank_name: str | None
    bank_ifsc: str | None
    bank_account_last4: str | None
    basic_pay: Decimal
    allowances: Decimal
    overtime_hours: Decimal
    overtime_pay: Decimal
    gross_pay: Decimal
    unpaid_leave_days: Decimal
    lop_deduction: Decimal
    other_deductions: Decimal
    total_deductions: Decimal
    net_pay: Decimal
    epf_contribution: Decimal = Decimal("0.00")
    professional_tax: Decimal = Decimal("0.00")


def _month_label(pay_month: date | None) -> str:
    return f"{pay_month:%B %Y}" if pay_month is not None else "Salary Period"


def _status_label(status: str | None, paid_at: datetime | None) -> str:
    if paid_at is not None:
        return f"Paid on {paid_at:%d %b %Y}"
    if status:
        return f"Status: {status.title()}"
    return "Generated payslip"


def _bank_account_text(d: PayslipDocument) -> str:
    masked = f"XXXX{d.bank_account_last4}" if d.bank_account_last4 else None
    if d.bank_name and masked:
        return f"{d.bank_name} ({masked})"
    return d.bank_name or masked or "-"


def _table_section(
    doc: Document,
    y: float,
    title: str,
    rows: list[tuple[str, str, Decimal]],
    total_label: str,
    total_amount: Decimal,
) -> float:
    doc.text(_LEFT, y, title, size=9.5, bold=True)
    doc.text(_LEFT + 215, y, "Details", size=9, grey=_SOFT)
    doc.text(_RIGHT, y, "Amount", size=9, grey=_SOFT, align="right")
    doc.line(_LEFT, y + 7, _RIGHT)
    y += 23
    for label, detail, amount in rows:
        doc.text(_LEFT + 215, y, detail, size=9, grey=_SOFT)
        doc.text(_RIGHT, y, inr(amount), size=9.5, align="right")
        y = doc.paragraph(_LEFT, y, label, width=205, size=9.5) + 4
    doc.line(_LEFT, y - 6, _RIGHT)
    y += 10
    doc.text(_LEFT, y, total_label, size=10, bold=True)
    doc.text(_RIGHT, y, inr(total_amount), size=10, bold=True, align="right")
    return y


def _signature(doc: Document, y: float, signatory: Signatory) -> None:
    """The signature from ``y`` down, then who signed, both against the right margin."""
    pic = signatory.picture
    width = pic.width * min(_SIGN_W / pic.width, _SIGN_H / pic.height)
    doc.image(pic, _RIGHT - width, y, width=_SIGN_W, height=_SIGN_H)
    who = f"{signatory.name}, {signatory.title}" if signatory.title else signatory.name
    who = who if len(who) <= 100 else f"{who[:97]}..."
    doc.text(_RIGHT, y + _SIGN_H + 11, who, size=9, align="right")


def payslip_pdf(
    d: PayslipDocument, logo: Picture | None, signatory: Signatory | None = None
) -> bytes:
    """Render one payslip as an A4 PDF byte string. Without a signatory there is room to sign."""
    doc = Document()

    y = 44.0
    if logo is not None:
        y = doc.image(logo, _LEFT, y, width=165, height=48) + 16
    else:
        y += 10
    left_top = doc.paragraph(_LEFT, y, d.company, width=250, size=13, bold=True)
    doc.text(_RIGHT, 58, "SALARY SLIP", size=15, bold=True, align="right")
    doc.text(_RIGHT, 77, _month_label(d.pay_month), size=11, bold=True, align="right")
    doc.text(
        _RIGHT,
        93,
        _status_label(d.pay_run_status, d.paid_at),
        size=9,
        grey=_SOFT,
        align="right",
    )
    y = max(left_top, 102.0) + 4
    doc.line(_LEFT, y, _RIGHT)

    # Employee details on the left, bank and statutory details on the right.
    y += 20
    doc.text(_LEFT, y, "Employee details", size=9, grey=_SOFT)
    doc.text(_MIDDLE, y, "Bank & statutory", size=9, grey=_SOFT)
    ly = doc.paragraph(_LEFT, y + 16, d.employee_name, width=245, size=11, bold=True)
    emp_lines = [f"Code: {d.employee_code}"]
    if d.designation:
        emp_lines.append(f"Designation: {d.designation}")
    if d.department_name:
        emp_lines.append(f"Department: {d.department_name}")
    if d.employment_type:
        emp_lines.append(f"Employment: {d.employment_type.replace('_', ' ').title()}")
    if d.joined_on:
        emp_lines.append(f"Joined on: {d.joined_on:%d %b %Y}")
    for line in emp_lines:
        ly = doc.paragraph(_LEFT, ly, line, width=245, size=9, grey=_SOFT)

    ry = y + 16
    stat_rows = [
        ("Bank", _bank_account_text(d)),
        ("IFSC", d.bank_ifsc or "-"),
        ("PAN", f"XXXXXX{d.pan_last4}" if d.pan_last4 else "-"),
        ("UAN", d.statutory_uan or "-"),
    ]
    if d.pf_no:
        stat_rows.append(("PF No", d.pf_no))
    if d.esic_no:
        stat_rows.append(("ESIC No", d.esic_no))
    stat_rows.append(("Attendance", f"OT {d.overtime_hours:.2f} hrs | LOP {d.unpaid_leave_days} d"))
    for label, val in stat_rows:
        doc.text(_MIDDLE, ry, label, size=9, grey=_SOFT)
        ry = doc.paragraph(_MIDDLE + 62, ry, val, width=_RIGHT - (_MIDDLE + 62), size=9)

    y = max(ly, ry) + 12

    # Net pay highlight box.
    doc.box(_LEFT, y, _RIGHT - _LEFT, 68)
    doc.text(_LEFT + 16, y + 22, "Net Payable", size=9, grey=_SOFT)
    doc.text(_RIGHT - 16, y + 30, inr(d.net_pay), size=18, bold=True, align="right")
    doc.paragraph(_LEFT + 16, y + 48, in_words(d.net_pay), width=_RIGHT - _LEFT - 32, size=9.5)
    y += 68 + 24

    y = _table_section(
        doc,
        y,
        "Earnings",
        [
            ("Basic pay", "Monthly fixed pay", d.basic_pay),
            ("Allowances", "HRA / Special allowances", d.allowances),
            (
                "Overtime pay",
                f"{d.overtime_hours:.2f} approved OT hrs"
                if d.overtime_hours > 0
                else "No overtime hours",
                d.overtime_pay,
            ),
        ],
        "Gross earnings",
        d.gross_pay,
    )

    y = _table_section(
        doc,
        y + 24,
        "Deductions",
        [
            ("EPF contribution", "Employee provident fund", d.epf_contribution),
            ("Professional tax", "Statutory monthly PT", d.professional_tax),
            (
                "Loss of Pay (LOP)",
                f"{d.unpaid_leave_days} unpaid leave day(s)"
                if d.unpaid_leave_days > 0
                else "No unpaid leave",
                d.lop_deduction,
            ),
            ("Other deductions", "Fixed deductions", d.other_deductions),
        ],
        "Total deductions",
        d.total_deductions,
    )

    y += 20
    doc.line(_LEFT, y, _RIGHT, grey=0.45)
    y += 18
    doc.text(_LEFT, y, "Net pay (Gross earnings - Total deductions)", size=10.5, bold=True)
    doc.text(_RIGHT, y, inr(d.net_pay), size=11, bold=True, align="right")

    y = max(y + 30, PAGE_H - 110)
    company = d.company if len(d.company) <= 60 else f"{d.company[:57]}..."
    doc.text(_LEFT, y + 62, "This is a computer-generated payslip.", size=8.5, grey=_SOFT)
    doc.text(_RIGHT, y, f"For {company}", size=9, grey=_SOFT, align="right")
    if signatory is not None:
        _signature(doc, y + 7, signatory)
    doc.text(_RIGHT, y + 62, "Authorised signatory", bold=True, align="right")
    return doc.render()
