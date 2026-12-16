"""The demand letter: the printed request for one instalment of the payment schedule.

It follows the company's demand format: the date, the buyers, the flat, the stage reached, the
instalment with its GST and the total (in figures and in words), the project's collection account
and the due date. Pure text; the router turns it into a PDF.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from html import escape

from app.core.amounts import group, in_words
from app.core.textpdf import COLUMNS

SUBJECT = "Sub: Demand letter for Disbursement-Reg."
# The room to sign by hand. The screen puts the organization's signature in its place when asked.
SIGNATURE_GAP = '<!--SIGNATURE--><div style="line-height:34px;">&nbsp;</div><!--/SIGNATURE-->'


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


def letter_html(
    d: Demand,
    *,
    company_name: str = "",
    logo_data_url: str | None = None,
) -> str:
    """Attractive, structured HTML demand letter for preview, email, and Word export."""
    if d.stage and d.construction_stage:
        reached = (
            f"We are happy to inform you that we have completed <strong>{escape(d.stage)}</strong> "
            "in the construction schedule. Hence, we"
        )
    elif d.stage:
        reached = f"The instalment for <strong>{escape(d.stage)}</strong> has fallen due. Hence, we"
    else:
        reached = "Hence, we"

    a = d.account
    buyers_html = escape(" & ".join(d.buyers))
    org_title = escape(company_name or d.project)
    logo_html = (
        f'<img src="{escape(logo_data_url)}" height="42" alt="{org_title}" '
        'style="height:42px;width:auto;display:block;" />'
        if logo_data_url
        else "<!--COMPANY_LOGO-->"
    )
    gst_row = (
        f'<tr><td style="padding:8px 12px;border-bottom:1px solid #e5e7eb;color:#4b5563;">GST</td>'
        f'<td style="padding:8px 12px;border-bottom:1px solid #e5e7eb;text-align:right;'
        f'font-weight:600;color:#111827;">{escape(rupees(d.gst))}</td></tr>'
        if d.gst
        else ""
    )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en" xmlns:o="urn:schemas-microsoft-com:office:office" '
        'xmlns:w="urn:schemas-microsoft-com:office:word">\n'
        f'<head><meta charset="utf-8" /><title>{escape(SUBJECT)}</title></head>\n'
        '<body style="margin:0;padding:24px;background:#f8fafc;'
        "font-family:'Segoe UI',Arial,sans-serif;color:#1f2937;line-height:1.55;\">\n"
        '  <div style="max-width:720px;margin:0 auto;background:#ffffff;'
        'border:1px solid #e5e7eb;border-radius:10px;padding:32px 36px;">\n'
        '    <table style="width:100%;border-collapse:collapse;'
        'border-bottom:2px solid #0f766e;padding-bottom:14px;margin-bottom:20px;">\n'
        "      <tr>\n"
        '        <td style="vertical-align:middle;">\n'
        f"          {logo_html}\n"
        '          <div style="font-size:18px;font-weight:700;color:#0f172a;margin-top:4px;">'
        f"{org_title}</div>\n"
        '          <div style="font-size:12px;color:#64748b;">'
        f"Project: {escape(d.project)}</div>\n"
        "        </td>\n"
        '        <td style="vertical-align:top;text-align:right;font-size:13px;color:#475569;">\n'
        '          <div style="font-weight:700;color:#0f766e;text-transform:uppercase;'
        'letter-spacing:0.06em;font-size:11px;">Demand Letter</div>\n'
        '          <div style="margin-top:4px;"><strong>Date:</strong> '
        f"{d.issued_on:%d/%m/%Y}</div>\n"
        f"          <div><strong>Flat:</strong> {escape(d.unit)} "
        f"({escape(floor_name(d.floor))})</div>\n"
        "        </td>\n"
        "      </tr>\n"
        "    </table>\n"
        '    <div style="margin-bottom:18px;font-size:14px;">\n'
        '      <div style="color:#64748b;font-size:12px;text-transform:uppercase;'
        'letter-spacing:0.04em;">To,</div>\n'
        '      <div style="font-weight:700;color:#0f172a;font-size:15px;margin-top:2px;">'
        f"{buyers_html}</div>\n"
        "    </div>\n"
        '    <div style="background:#f0fdfa;border-left:4px solid #0f766e;'
        'padding:10px 14px;margin:16px 0 20px;font-weight:700;color:#0f172a;font-size:14px;">\n'
        f"      {escape(SUBJECT)}\n"
        "    </div>\n"
        '    <p style="font-size:14px;margin:0 0 14px;">Dear Sir / Madam,</p>\n'
        '    <p style="font-size:14px;margin:0 0 18px;text-align:justify;">\n'
        f"      With reference to the booking of <strong>Flat No. {escape(d.unit)}, "
        f"{escape(floor_name(d.floor))}</strong> at "
        f"<strong>&ldquo;{escape(d.project.upper())}&rdquo;</strong>, {reached} request you to "
        f"arrange the payment of <strong>{escape(rupees(d.total))}</strong> "
        f"(<em>{escape(in_words(d.total))}</em>) as per the agreement of sale payment schedule "
        "towards bank disbursement for further progress of construction.\n"
        "    </p>\n"
        '    <table style="width:100%;border-collapse:collapse;border:1px solid #e5e7eb;'
        'margin:0 0 20px;font-size:13px;">\n'
        "      <thead>\n"
        '        <tr style="background:#f8fafc;">\n'
        '          <th style="padding:9px 12px;text-align:left;border-bottom:1px solid #e5e7eb;'
        'color:#475569;text-transform:uppercase;font-size:11px;">Particulars</th>\n'
        '          <th style="padding:9px 12px;text-align:right;border-bottom:1px solid #e5e7eb;'
        'color:#475569;text-transform:uppercase;font-size:11px;">Amount</th>\n'
        "        </tr>\n"
        "      </thead>\n"
        "      <tbody>\n"
        "        <tr>\n"
        '          <td style="padding:8px 12px;border-bottom:1px solid #e5e7eb;color:#111827;">'
        f"{escape(d.stage or 'Instalment Amount')}</td>\n"
        '          <td style="padding:8px 12px;border-bottom:1px solid #e5e7eb;'
        'text-align:right;font-weight:600;color:#111827;">'
        f"{escape(rupees(d.base))}</td>\n"
        "        </tr>\n"
        f"        {gst_row}\n"
        '        <tr style="background:#f0fdfa;">\n'
        '          <td style="padding:10px 12px;font-weight:700;color:#0f172a;">'
        f"Total Payable ({escape(in_words(d.total))})</td>\n"
        '          <td style="padding:10px 12px;text-align:right;font-weight:700;'
        f'font-size:15px;color:#0f766e;">{escape(rupees(d.total))}</td>\n'
        "        </tr>\n"
        "      </tbody>\n"
        "    </table>\n"
        '    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;'
        'padding:14px 16px;margin-bottom:18px;font-size:13px;">\n'
        '      <div style="font-weight:700;color:#0f172a;margin-bottom:8px;">'
        "Please release the payment to the following bank account favouring:</div>\n"
        '      <table style="width:100%;border-collapse:collapse;font-size:13px;">\n'
        '        <tr><td style="padding:3px 0;color:#64748b;width:150px;">Name of the A/c:</td>'
        f'<td style="padding:3px 0;font-weight:600;color:#0f172a;">{escape(a.name)}</td></tr>\n'
        '        <tr><td style="padding:3px 0;color:#64748b;">Account No:</td>'
        '<td style="padding:3px 0;font-weight:600;color:#0f172a;">'
        f"{escape(a.number)}</td></tr>\n"
        '        <tr><td style="padding:3px 0;color:#64748b;">IFSC:</td>'
        '<td style="padding:3px 0;font-weight:600;color:#0f172a;">'
        f"{escape(a.ifsc)}</td></tr>\n"
        '        <tr><td style="padding:3px 0;color:#64748b;">Bank:</td>'
        '<td style="padding:3px 0;font-weight:600;color:#0f172a;">'
        f"{escape(a.bank)}</td></tr>\n"
        '        <tr><td style="padding:3px 0;color:#64748b;">Branch:</td>'
        '<td style="padding:3px 0;font-weight:600;color:#0f172a;">'
        f"{escape(a.branch)}</td></tr>\n"
        "      </table>\n"
        "    </div>\n"
        '    <div style="display:inline-block;background:#fef3c7;border:1px solid #f59e0b;'
        "border-radius:6px;padding:8px 14px;font-size:13px;font-weight:700;"
        'color:#92400e;margin-bottom:8px;">\n'
        f"      DUE DATE FOR PAYMENT: {d.due_date:%d/%m/%Y}\n"
        "    </div>\n"
        '    <p style="font-size:13px;font-style:italic;color:#475569;margin:6px 0 28px;">'
        "Please take action as soon as possible.</p>\n"
        '    <div style="font-size:14px;color:#0f172a;">\n'
        "      <div>Thanking you,</div>\n"
        f"      {SIGNATURE_GAP}\n"
        '      <div style="font-weight:700;">Authorized Signatory</div>\n'
        f'      <div style="font-size:12px;color:#64748b;">For {org_title}</div>\n'
        "    </div>\n"
        "  </div>\n"
        "</body>\n"
        "</html>"
    )
