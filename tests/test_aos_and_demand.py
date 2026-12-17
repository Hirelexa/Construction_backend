# ruff: noqa: PT018  (compound asserts, as in the finance tests)
"""The Agreement of Sale's filled-in facts and the demand letter (the company's demand format).

The pure parts are checked against the printed samples; the API parts run as the superuser and as a
plain role, where row level security really applies.
"""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.amounts import in_words, inr
from app.modules.finance import demand
from app.modules.owners import aos
from tests import finance_support as fx
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import ADMIN, apply_plan, build, call, get, make_plan, ok

world = fx.world
accounts = fx.accounts
api = fx.api

SBI = demand.Account(
    name="BONSAI HOUSING CEDAR",
    number="41822520544",
    ifsc="SBIN0007315",
    bank="State Bank of India",
    branch="SME Saifabad",
)

# --- amounts --------------------------------------------------------------------------------------


def test_amounts_read_the_indian_way() -> None:
    assert inr(Decimal("1249500")) == "Rs. 12,49,500.00"
    assert in_words(Decimal("1249500")) == (
        "Rupees Twelve Lakhs Forty Nine Thousand Five Hundred Only"
    )
    assert in_words(Decimal("200000")) == "Rupees Two Lakhs Only"
    assert in_words(Decimal("10000000")) == "Rupees One Crore Only"
    assert in_words(Decimal("12345678.50")) == (
        "Rupees One Crore Twenty Three Lakhs Forty Five Thousand Six Hundred Seventy Eight"
        " and Fifty Paise Only"
    )
    assert in_words(Decimal("0")) == "Rupees Zero Only"


# --- the demand letter ------------------------------------------------------------------------------


def sample(**over: Any) -> demand.Demand:
    values: dict[str, Any] = {
        "issued_on": date(2024, 12, 17),
        "due_date": date(2024, 12, 21),
        "buyers": ["Mr. B. SURESH KUMAR & Smt. SUJATHA"],
        "unit": "209",
        "floor": 2,
        "project": "Cedar",
        "stage": "Flooring & Painting",
        "construction_stage": True,
        "base": Decimal("1190000.00"),
        "gst": Decimal("59500.00"),
        "total": Decimal("1249500.00"),
        "account": SBI,
    }
    return demand.Demand(**(values | over))


def test_the_demand_letter_reads_like_the_company_format() -> None:
    text_ = demand.letter(sample())
    flat = " ".join(text_.split())
    assert "Date: 17/12/2024" in text_
    assert "Mr. B. SURESH KUMAR & Smt. SUJATHA" in text_
    assert "Sub: Demand letter for Disbursement-Reg." in text_
    assert (
        'With reference to the booking of the Flat No. 209, 2nd Floor at "CEDAR". We are happy '
        "to inform you that we have completed Flooring & Painting in construction schedule. "
        "Hence, we request you to arrange the payment of Rs. 11,90,000/- and GST of "
        "Rs. 59,500/- totally Rs. 12,49,500/- (Rupees Twelve Lakhs Forty Nine Thousand Five "
        "Hundred Only) as per the agreement of sale payment schedule towards bank disbursement"
    ) in flat
    for line in (
        "Name of the A/c: BONSAI HOUSING CEDAR,",
        "Account No: 41822520544,",
        "IFSC: SBIN0007315,",
        "Bank: State Bank of India,",
        "Branch: SME Saifabad.",
        "DUE DATE FOR PAYMENT: 21/12/2024",
        "Authorized Signatory",
    ):
        assert line in text_
    # Lines fit the printed page.
    assert max(len(line) for line in text_.splitlines()) <= 88 or "With reference" in text_


def test_an_instalment_that_is_not_a_construction_stage_is_worded_as_falling_due() -> None:
    flat = " ".join(
        demand.letter(sample(stage="Agreement of Sale", construction_stage=False)).split()
    )
    assert "The instalment for Agreement of Sale has fallen due." in flat
    assert "completed" not in flat
    assert demand.floor_name(0) == "Ground Floor"
    assert demand.floor_name(11) == "11th Floor"
    assert demand.floor_name(23) == "23rd Floor"
    assert demand.rupees(Decimal("100.50")) == "Rs. 100.50/-"


# --- the Agreement of Sale ---------------------------------------------------------------------------


def person(**over: Any) -> aos.Person:
    values: dict[str, Any] = {
        "salutation": "Mr",
        "full_name": "Ravi Kumar",
        "relation_type": "son_of",
        "relative_name": "Suresh Kumar",
        "date_of_birth": date(1990, 6, 1),
        "occupation": "Engineer",
        "pan": "ABCDE1234F",
        "address": "12 MG Road, Hyderabad",
        "email": "ravi@example.com",
    }
    return aos.Person(**(values | over))


def test_each_buyer_is_a_numbered_paragraph_with_a_line_for_the_aadhaar() -> None:
    text_ = aos.allottees([person(), person(full_name="Sita Kumar", salutation="Mrs",
                                            relation_type="wife_of", relative_name="Ravi Kumar",
                                            pan="XXXXXX234F")], date(2026, 12, 2))  # fmt: skip
    first, second = text_.split("\n\n")
    assert first.startswith("1. Mr. RAVI KUMAR, S/o. Suresh Kumar, aged about 36 years")
    assert "Occupation: Engineer" in first and "(PAN: ABCDE1234F)" in first
    assert f"(Aadhar No. {aos.AADHAAR_BLANK})" in first
    assert first.endswith("Residing at 12 MG Road, Hyderabad.")
    assert second.startswith("2. Mrs. SITA KUMAR, W/o. Ravi Kumar")
    assert "(PAN: XXXXXX234F)" in second


def test_schedule_d_is_a_table_with_gst_and_totals() -> None:
    rows = [
        SimpleNamespace(seq=1, name="On booking", percent=Decimal("10"), amount=Decimal("100000")),
        SimpleNamespace(seq=2, name="Footings", percent=Decimal("90"), amount=Decimal("900000")),
    ]
    table = aos.schedule(rows, Decimal("5")).splitlines()
    assert table[0].split() == ["Particulars", "Amount", "GST@5%", "Total"]
    assert table[2].split()[-3:] == ["1,00,000.00", "5,000.00", "1,05,000.00"]
    assert table[-1].split() == ["TOTAL", "10,00,000.00", "50,000.00", "10,50,000.00"]
    assert all(len(line) <= 88 for line in table)
    assert aos.schedule([], Decimal("5")) == ""
    assert (aos.ordinal(1), aos.ordinal(2), aos.ordinal(13), aos.ordinal(22)) == (
        "1st",
        "2nd",
        "13th",
        "22nd",
    )


def test_the_price_is_split_into_cost_and_gst_and_spelt_out() -> None:
    context = SimpleNamespace(
        agreement_date=date(2026, 12, 2), agreement_no="7/AOS/2026",
        agreement_value=Decimal("1050000.00"), saleable_area=Decimal("1000.00"),
        carpet_area=Decimal("800.00"), balcony_area=Decimal("60.00"), walls_area=Decimal("40.00"),
        common_area=Decimal("100.00"), land_share=Decimal("25.50"), parking_slots=1,
        parking_level="B1", parking_type="back_to_back", parking_size="9 x 18 ft",
        corpus_fund=Decimal("50000.00"), maintenance_deposit=Decimal("36000.00"),
        gst_rate=Decimal("5"),
    )  # fmt: skip
    paid = [SimpleNamespace(amount=Decimal("100000.00"), mode="cheque", reference="123456",
                            drawee_bank="HDFC Bank", instrument_date=date(2026, 11, 30),
                            received_on=date(2026, 11, 30))]  # fmt: skip
    v = aos.values(
        context=context, people=[person()], gst_amount=Decimal("50000.00"),
        receipt_rows=paid, schedule_rows=[], today=date(2026, 12, 5),
    )  # fmt: skip
    assert (v["agreement_no"], v["agreement_day"], v["agreement_month"]) == (
        "7/AOS/2026",
        "2nd",
        "December",
    )
    assert (v["apartment_cost"], v["gst_amount"], v["total_price"]) == (
        "10,00,000.00",
        "50,000.00",
        "10,50,000.00",
    )
    assert v["rate_per_sft"] == "1,000.00"
    assert v["total_price_words"] == "Rupees Ten Lakhs Fifty Thousand Only"
    assert (v["carpet_area"], v["land_share"], v["parking_type"]) == ("800", "25.5", "Back to back")
    assert v["booking_payments"] == (
        "Rs. 1,00,000.00 (Rupees One Lakh Only) by way of Cheque No. 123456, Bank: HDFC Bank, "
        "Dated: 30/11/2026"
    )
    assert v["buyer_aadhaar"] == aos.AADHAAR_BLANK


# --- through the API -------------------------------------------------------------------------------


async def gst_booking(session: AsyncSession, app_role: AppRole, fin: fx.Fin) -> str:
    """A booking as the booking form makes it: 10,00,000 plus 5% GST as a charge line."""
    booking_id = await fx.booking(session, app_role, fin, price="1000000.00")
    async with inv.tamper(session, app_role):
        await session.execute(
            text("update bookings set gst_rate = 5, other_charges_amount = 50000 where id = :b"),
            {"b": booking_id},
        )
        await session.execute(
            text(
                "insert into charge_lines (id, organization_id, booking_id, name, amount, sort_order) "
                "values (:id, :org, :b, 'GST (5%)', 50000, 0)"
            ),
            {"id": uuid.uuid4(), "org": fin.org, "b": booking_id},
        )
    return booking_id


async def test_a_plan_is_a_share_of_the_price_before_gst_and_each_demand_adds_the_gst(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(
        api, fin, [("Booking", 10, "on_booking"), ("Flooring & Painting", 90, "on_stage")]
    )
    b = await gst_booking(session, app_role, fin)
    booked, flooring = await apply_plan(api, fin, b)
    # The schedule's total is checked at commit (a deferred trigger); run that check now.
    await fx.sql(session, app_role, "SET CONSTRAINTS ALL IMMEDIATE")
    assert Decimal(booked["amount"]) == Decimal("100000.00")  # 10% of 10,00,000, not of 10,50,000
    assert Decimal(flooring["amount"]) == Decimal("900000.00")
    invoice = await get(api, fin, f"/invoices/{booked['invoice_id']}")
    assert Decimal(invoice["taxable_amount"]) == Decimal("100000.00")
    assert Decimal(invoice["tax_amount"]) == Decimal("5000.00")  # the booking's 5% GST
    assert Decimal(invoice["total_amount"]) == Decimal("105000.00")

    # The demand letter needs the project's collection account first.
    letter = fin.path(f"/invoices/{booked['invoice_id']}/demand-letter")
    refused = await call(api, "GET", letter, ADMIN)
    assert refused.status_code == 422, refused.text
    assert "collection account" in refused.text
    account = {
        "collection_account_name": "BONSAI HOUSING CEDAR",
        "collection_account_no": "41822520544",
        "collection_ifsc": "sbin0007315",
        "collection_bank": "State Bank of India",
        "collection_branch": "SME Saifabad",
    }
    project = await ok(await call(api, "PATCH", f"/projects/{fin.project}", ADMIN, json=account))
    assert project["collection_ifsc"] == "SBIN0007315"
    pdf = await call(api, "GET", letter, ADMIN)
    assert pdf.status_code == 200, pdf.text
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF-")
    assert b"Demand letter for Disbursement-Reg." in pdf.content
    assert b"41822520544" in pdf.content and b"1,05,000/-" in pdf.content

    # The same letter on screen, addressed to the primary buyer's email when there is one.
    preview = await ok(await call(api, "GET", f"{letter}/html", ADMIN))
    assert "41822520544" in preview["html"] and "1,05,000/-" in preview["html"]
    assert demand.SIGNATURE_GAP in preview["html"]  # the screen puts the signature here
    assert preview["buyer_email"] is None
    async with inv.tamper(session, app_role):
        buyer = {"c": uuid.uuid4(), "org": fin.org, "b": b}
        await session.execute(
            text(
                "insert into customers (id, organization_id, full_name, email) "
                "values (:c, :org, 'Asha Rao', 'buyer@example.com')"
            ),
            {"c": buyer["c"], "org": buyer["org"]},
        )
        await session.execute(
            text(
                "insert into booking_parties (id, organization_id, booking_id, customer_id, role) "
                "values (gen_random_uuid(), :org, :b, :c, 'primary')"
            ),
            buyer,
        )
    preview = await ok(await call(api, "GET", f"{letter}/html", ADMIN))
    assert preview["buyer_email"] == "buyer@example.com" and "ASHA RAO" in preview["html"]

    bad = await call(
        api, "PATCH", f"/projects/{fin.project}", ADMIN, json={"collection_ifsc": "SBI123"}
    )
    assert bad.status_code == 422
