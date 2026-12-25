# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The booking form: one request that saves the booking, its buyers, its deposits and its receipt
together, and the draft that holds a unit while the form is open.

Each API test runs as the superuser and as a plain role, where row level security really applies.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.modules.owners.interface import shares
from app.modules.sales.bookings import _fingerprint, _receipt_key
from app.modules.sales.drafts import scrub
from app.modules.sales.schemas import ApplicantIn, BookingCreate, CostIn
from app.modules.sales.terms import default_terms, rupees
from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    PM,
    SALES,
    SALES2,
    Site,
    api,
    call,
    move,
    ok,
    tamper,
    world,
)
from tests.test_sales_api import (  # noqa: F401  (fixtures)
    action,
    book,
    booked,
    key,
    lead,
    site,
    source,
    unit_status,
)

TODAY = today_in("Asia/Kolkata")
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()
LISTED = Decimal("5000000.00")  # A-0101: 1,000 sq ft at 5,000, no floor rise, no view


def person(name: str = "Asha Rao", phone: str = "+919876543210", **extra: Any) -> dict[str, Any]:
    # PAN is mandatory on the form; each test person gets one from their phone's last digits.
    return {"full_name": name, "phone": phone, "pan": f"ABCDE{phone[-4:]}F", **extra}


def cheque(reference: str = "123456", amount: str = "100000.00") -> dict[str, Any]:
    return {
        "amount": amount,
        "mode": "cheque",
        "reference": reference,
        "instrument_date": YESTERDAY,
        "received_on": YESTERDAY,
        "drawee_bank": "HDFC Bank",
    }


FULL_COST = {
    "unit_cost": "4500000.00",
    "gst_rate": "5",
    "parking": {"type": "covered", "slots": 1, "amount": "200000.00"},
    "corpus_fund": "50000.00",
    "caution_deposit": "25000.00",
}


async def customers(api: AsyncClient) -> list[dict[str, Any]]:
    page = await ok(await call(api, "GET", "/customers?limit=100"))
    return list(page["items"])


async def bookings(api: AsyncClient, site: Site) -> list[dict[str, Any]]:
    return list((await ok(await call(api, "GET", site.path("/bookings"))))["items"])


# --- the pure parts ---------------------------------------------------------------------------


def test_buyer_shares_always_add_up_to_exactly_100() -> None:
    assert shares(1) == [Decimal("100")]
    assert shares(2) == [Decimal("50.00"), Decimal("50.00")]
    three = shares(3)
    assert sum(three) == Decimal("100")
    assert three[0] >= three[1]
    assert sum(shares(4)) == Decimal("100")


def test_the_request_fingerprint_never_carries_a_pan() -> None:
    body = BookingCreate.model_validate(
        {
            "unit_id": "00000000-0000-0000-0000-000000000001",
            "lead_id": "00000000-0000-0000-0000-000000000002",
            "applicants": [person(pan="ABCDE1234F")],
        }
    )
    assert "ABCDE1234F" not in str(_fingerprint(body))
    assert _fingerprint(body)["applicants"][0]["pan"] is True
    assert ApplicantIn.model_validate(person()).pan == "ABCDE3210F"


def test_pan_is_mandatory_unless_an_existing_customer_is_used() -> None:
    no_pan = {"full_name": "Asha Rao", "phone": "+919876543210"}
    with pytest.raises(ValueError, match="PAN is mandatory"):
        ApplicantIn.model_validate(no_pan)
    existing = {"full_name": "Asha Rao", "customer_id": "00000000-0000-0000-0000-000000000003"}
    assert ApplicantIn.model_validate(existing).pan is None


def test_basement_parking_needs_its_level() -> None:
    body = {"unit_cost": "1.00", "parking": {"type": "back_to_back", "amount": "1.00"}}
    with pytest.raises(ValueError, match="basement level"):
        CostIn.model_validate(body)
    body["parking"] = {"type": "back_to_back", "level": "B2", "amount": "1.00"}
    assert CostIn.model_validate(body).parking is not None


def test_the_default_terms_carry_the_company_and_the_charge() -> None:
    terms = default_terms("Bonsai Housing", Decimal("200000.00"))
    assert len(terms) == 8
    assert all("{" not in t for t in terms)
    assert "Rs. 2,00,000/-" in terms[5]
    assert "within 15 days" in terms[5]
    assert "Bonsai Housing" in terms[0]
    assert rupees(Decimal("12345678.00")) == "Rs. 1,23,45,678/-"
    assert rupees(Decimal("999.00")) == "Rs. 999/-"


def test_the_receipt_key_is_derived_and_safe() -> None:
    derived = _receipt_key("any key with / odd characters !")
    assert derived == _receipt_key("any key with / odd characters !")
    assert derived != _receipt_key("another key")
    assert derived.startswith("bk-")
    assert 8 <= len(derived) <= 100
    assert derived.replace("-", "").replace("_", "").isalnum()


def test_a_draft_never_keeps_an_identity_number() -> None:
    cleaned = scrub(
        {
            "applicants": [{"name": "A", "pan": "ABCDE1234F", "aadhaar": "123412341234"}],
            "pan": "X",
            "keep": [1, {"Aadhaar_No": "9", "ok": True}],
        }
    )
    assert cleaned == {"applicants": [{"name": "A"}], "keep": [1, {"ok": True}]}


# --- the booking form in one request ----------------------------------------------------------


async def test_the_form_saves_everything_in_one_transaction(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500101", ADMIN, email="asha@example.com")
    terms = {"accepted": True, "signed": True, "notes": "Wants an east view"}
    created = await booked(
        api, site, lead_id, "A-0101", who=ADMIN,
        applicants=[
            person(
                "Asha Rao", "+919876500101", salutation="Ms", relation_type="daughter_of",
                relative_name="Ravi Rao", landmark="Near the park", city="Pune",
                pan="ABCDE1234F", aadhaar_last4="4321", date_of_birth="1990-05-01",
            ),
            person("Karan Rao", "+919876500102", salutation="Mr"),
        ],
        cost=FULL_COST, payment=cheque(), terms=terms,
    )  # fmt: skip

    # The server worked the totals out: 4,500,000 + 200,000 parking, then 5% GST on that.
    subtotal = Decimal("4700000.00")
    gst = Decimal("235000.00")
    assert created["agreement_value"] == f"{subtotal + gst:.2f}"
    assert created["discount_amount"] == "500000.00"
    assert created["other_charges_amount"] == f"{Decimal('200000.00') + gst:.2f}"
    assert [(ln["name"], ln["amount"]) for ln in created["charge_lines"]] == [
        ("Car parking (covered, 1 slot)", "200000.00"),
        ("GST (5%)", "235000.00"),
    ]
    assert Decimal(created["gst_rate"]) == 5
    assert (created["parking_type"], created["parking_slots"]) == ("covered", 1)
    assert created["token_amount"] == "100000.00"
    assert created["form_signed"] is True
    assert created["internal_notes"] == "Wants an east view"
    assert created["terms_accepted_at"] is not None
    due = date.fromisoformat(created["booked_on"]) + timedelta(days=15)
    assert created["aos_due_on"] == due.isoformat()
    assert [e["event"] for e in created["events"]] == ["created"]
    assert created["events"][0]["detail"]["receipt_number"].startswith("RC/")

    # The buyers: the first applicant is primary, shares add up, the new fields were kept.
    owner = await ok(await call(api, "GET", site.path(f"/bookings/{created['id']}/owner-details")))
    parties = owner["parties"]
    assert [(p["role"], p["full_name"]) for p in parties] == [
        ("primary", "Asha Rao"),
        ("co_owner", "Karan Rao"),
    ]
    assert sum(Decimal(p["share_percent"]) for p in parties) == 100
    primary = await ok(await call(api, "GET", f"/customers/{parties[0]['customer_id']}"))
    assert (primary["salutation"], primary["relation_type"]) == ("Ms", "daughter_of")
    assert (primary["relative_name"], primary["landmark"]) == ("Ravi Rao", "Near the park")
    assert (primary["has_pan"], primary["pan_last4"], primary["aadhaar_last4"]) == (
        True,
        "234F",
        "4321",
    )
    assert primary["source_lead_id"] == lead_id
    # The deposits went to the booking's details.
    assert owner["details"]["corpus_fund"] == "50000.00"
    assert owner["details"]["caution_deposit"] == "25000.00"

    # The booking amount is a real receipt, with the buyer's bank.
    payments = (await ok(await call(api, "GET", site.path("/payments"))))["items"]
    mine = [p for p in payments if p["booking_id"] == created["id"]]
    assert len(mine) == 1
    receipt = mine[0]
    assert (receipt["mode"], receipt["reference"], receipt["drawee_bank"]) == (
        "cheque",
        "123456",
        "HDFC Bank",
    )
    assert Decimal(receipt["amount"]) == Decimal("100000.00")
    finance = await ok(await call(api, "GET", site.path(f"/bookings/{created['id']}/finance")))
    assert Decimal(finance["advance"]) == Decimal("100000.00")
    assert await unit_status(api, site) == "booked"


async def test_the_exact_body_the_frontend_form_sends_is_accepted(
    api: AsyncClient, site: Site, source: str, session: AsyncSession
) -> None:
    """The New booking screen builds this body (see bookingRequest in the frontend's bookingForm.ts
    and its test): the same keys and formats, the unit cost lowered below the listed price. If the
    two sides drift apart, this fails."""
    lead_id = await lead(api, site, source, "+919811122233", ADMIN, email="meera@example.com")
    body = {
        "unit_id": site.units["A-0102"],
        "lead_id": lead_id,
        "booked_on": TODAY.isoformat(),
        "applicants": [
            {
                "full_name": "Meera Iyer",
                "salutation": "Ms",
                "relation_type": "daughter_of",
                "relative_name": "Ravi Iyer",
                "date_of_birth": "1990-05-01",
                "pan": "ABCDE1234F",
                "aadhaar_last4": "9012",
                "phone": "+919811122233",
                "email": "meera@example.com",
                "address_line": "12 MG Road",
                "landmark": "Near the park",
                "city": "Pune",
                "state": "MH",
                "postal_code": "411001",
            },
            {
                "full_name": "Karan Iyer",
                "relation_type": "husband_of",
                "phone": "+919811122244",
                "pan": "FGHIJ5678K",
            },
        ],
        "cost": {
            "unit_cost": "6900000.00",
            "gst_rate": "5.00",
            "parking": {"type": "back_to_back", "level": "B2", "slots": 2, "amount": "200000.00"},
            "corpus_fund": "50000.00",
            "caution_deposit": "25000.00",
        },
        "payment": {
            "amount": "100000.00",
            "mode": "cheque",
            "reference": "123456",
            "instrument_date": YESTERDAY,
            "received_on": YESTERDAY,
            "drawee_bank": "HDFC Bank",
        },
        "terms": {
            "accepted": True,
            "signed": True,
            "signatures": ["applicant_1", "applicant_2", "sales"],
            "notes": "Wants an east view",
        },
    }
    response = await call(api, "POST", site.path("/bookings"), ADMIN, json=body, headers=key())
    created = await ok(response, 201)
    # 6,900,000 + 200,000 parking, then 5% GST on that.
    assert created["agreement_value"] == "7455000.00"
    assert created["charge_lines"][0]["name"] == "Car parking (B2, back to back, 2 slots)"
    assert [
        p["role"]
        for p in (
            await ok(await call(api, "GET", site.path(f"/bookings/{created['id']}/owner-details")))
        )["parties"]
    ] == ["primary", "co_owner"]

    # A second applicant with no phone and no email cannot become a customer: the form asks for one.
    other = await lead(api, site, source, "+919811122255", ADMIN)
    thin = {
        "unit_id": site.units["A-0101"],
        "lead_id": other,
        "applicants": [
            person("Solo Buyer", "+919811122255"),
            {"full_name": "No Contact", "pan": "NOCON1234T"},
        ],
    }
    refused = await call(api, "POST", site.path("/bookings"), ADMIN, json=thin, headers=key())
    assert refused.status_code == 422
    assert "phone number or an email" in refused.text
    await session.rollback()  # what closing the request's session does in production
    assert await unit_status(api, site, "A-0101") == "open"


async def test_a_plain_request_behaves_as_before(api: AsyncClient, site: Site, source: str) -> None:
    lead_id = await lead(api, site, source, "+919876500111")
    created = await booked(api, site, lead_id, "A-0101", token_amount="1000.00")
    assert created["gst_rate"] is None
    assert created["parking_type"] is None
    assert created["form_signed"] is False
    assert created["terms_accepted_at"] is None
    assert created["aos_due_on"] is not None  # every new booking has its AOS due date
    assert await customers(api) == []
    assert (await ok(await call(api, "GET", site.path("/payments"))))["items"] == []


async def test_the_server_refuses_what_the_screen_would_not_send(
    api: AsyncClient, site: Site, source: str, session: AsyncSession
) -> None:
    lead_id = await lead(api, site, source, "+919876500121")

    async def refused(code: int = 422, **extra: Any) -> str:
        response = await book(api, site, lead_id, "A-0101", **extra)
        assert response.status_code == code, response.text
        await session.rollback()  # what closing the request's session does in production
        assert await unit_status(api, site) == "open"  # nothing was booked
        assert await bookings(api, site) == []
        return str(response.text)

    above = await refused(cost={"unit_cost": "5000000.01"})
    assert "listed price" in above
    assert "not both" in await refused(cost={"unit_cost": "4000000.00"}, discount_amount="1000.00")
    slots = ["00000000-0000-0000-0000-0000000000aa"]
    assert "not both" in await refused(
        cost={"parking": {"type": "open", "slots": 1, "amount": "1000.00"}},
        parking_slot_ids=slots,
    )
    assert "must match" in await refused(token_amount="5.00", payment=cheque(amount="9.00"))
    assert "agreement value" in await refused(payment=cheque(amount="9000000.00"))
    assert "future" in await refused(
        payment={**cheque(), "received_on": (TODAY + timedelta(days=30)).isoformat()}
    )
    await refused(payment={"amount": "10.00", "mode": "cheque", "received_on": YESTERDAY})
    await refused(applicants=[person(phone="12345")])  # a bad phone, found after the booking
    await refused(applicants=[person(aadhaar_last4="12")])
    await refused(applicants=[person(relation_type="uncle_of")])
    await refused(applicants=[{"full_name": "No Pan", "phone": "+919876500129"}])
    await refused(cost={"parking": {"type": "side_by_side", "slots": 1, "amount": "1000.00"}})


async def test_each_section_needs_its_own_permission(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500131", SALES)
    # A sales executive may book and save the applicants, but may not record a payment.
    refused = await book(api, site, lead_id, "A-0101", who=SALES, payment=cheque())
    assert refused.status_code == 403
    assert "record payments" in refused.text
    assert await unit_status(api, site) == "open"
    allowed = await book(
        api, site, lead_id, "A-0101", who=SALES, applicants=[person()],
        cost={"corpus_fund": "1000.00"},
    )  # fmt: skip
    assert allowed.status_code == 201, allowed.text
    assert len(await customers(api)) == 1


async def test_a_failing_section_undoes_the_whole_booking(
    api: AsyncClient, site: Site, source: str, session: AsyncSession
) -> None:
    first = await lead(api, site, source, "+919876500141")
    second = await lead(api, site, source, "+919876500142")
    await booked(
        api, site, first, "A-0101", who=PM,
        applicants=[person("First Buyer", "+919876500141")], payment=cheque("555111"),
    )  # fmt: skip
    assert len(await customers(api)) == 1

    # The same cheque cannot be recorded twice. The booking, the new customer and the lead's
    # rating all go back to how they were.
    clash = await book(
        api, site, second, "A-0102", who=PM,
        applicants=[person("Second Buyer", "+919876500142")], payment=cheque("555111"),
    )  # fmt: skip
    assert clash.status_code in (409, 422), clash.text
    await session.rollback()  # what closing the request's session does in production
    assert await unit_status(api, site, "A-0102") == "open"
    assert len(await bookings(api, site)) == 1
    assert [c["full_name"] for c in await customers(api)] == ["First Buyer"]
    row = await ok(await call(api, "GET", site.path(f"/leads/{second}")))
    assert row["rating"] != "Booked"
    payments = (await ok(await call(api, "GET", site.path("/payments"))))["items"]
    assert len(payments) == 1


async def test_a_matching_customer_is_offered_and_can_be_chosen(
    api: AsyncClient, site: Site, source: str, session: AsyncSession
) -> None:
    first = await lead(api, site, source, "+919876500151")
    second = await lead(api, site, source, "+919876500152")
    await booked(api, site, first, "A-0101", applicants=[person("Meera Iyer", "+919876500151")])
    [existing] = await customers(api)

    again = await book(
        api,
        site,
        second,
        "A-0102",
        applicants=[person("Meera I.", "+919876500151", pan="MEERA9999I")],
    )
    assert again.status_code == 409, again.text
    await session.rollback()  # what closing the request's session does in production
    assert again.json()["error"]["code"] == "possible_duplicates"
    assert await unit_status(api, site, "A-0102") == "open"

    chosen = await book(
        api, site, second, "A-0102", applicants=[{"full_name": "Meera Iyer", "customer_id": existing["id"]}]
    )  # fmt: skip
    assert chosen.status_code == 201, chosen.text
    owner = await ok(
        await call(api, "GET", site.path(f"/bookings/{chosen.json()['id']}/owner-details"))
    )
    assert [p["customer_id"] for p in owner["parties"]] == [existing["id"]]
    assert len(await customers(api)) == 1  # nobody was duplicated


async def test_a_retry_makes_one_booking_one_receipt_one_customer(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500161")
    headers = key()
    extra: dict[str, Any] = {
        "applicants": [person("One Buyer", "+919876500161")],
        "payment": cheque("777001"),
    }
    first = await book(api, site, lead_id, "A-0101", headers=headers, **extra)
    again = await book(api, site, lead_id, "A-0101", headers=headers, **extra)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"]
    assert len(await customers(api)) == 1
    assert len((await ok(await call(api, "GET", site.path("/payments"))))["items"]) == 1
    changed = await book(
        api, site, lead_id, "A-0101", headers=headers, **{**extra, "payment": cheque("777002")}
    )
    assert changed.status_code == 409


async def test_the_key_table_never_holds_a_pan(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source, "+919876500171")
    await booked(api, site, lead_id, "A-0101", applicants=[person(pan="ABCDE1234F")])
    async with tamper(session, app_role):
        stored = (
            (await session.execute(text("select request_hash from idempotency_keys")))
            .scalars()
            .all()
        )
    assert stored
    assert all("ABCDE1234F" not in (h or "") for h in stored)


# --- drafts -----------------------------------------------------------------------------------


def draft_path(site: Site) -> str:
    return site.path("/booking-drafts/mine")


async def test_a_draft_holds_its_unit_and_gives_it_back(
    api: AsyncClient, site: Site, source: str
) -> None:
    assert (await call(api, "GET", draft_path(site), SALES)).json() is None
    lead_id = await lead(api, site, source, "+919876500181", SALES)
    form = {"step": 2, "applicants": [{"name": "Asha", "pan": "ABCDE1234F", "aadhaar": "1234"}]}
    saved = await ok(
        await call(
            api, "PUT", draft_path(site), SALES,
            json={"lead_id": lead_id, "unit_id": site.units["A-0101"], "form": form},
        )
    )  # fmt: skip
    assert saved["unit_held"] is True
    assert saved["hold_expires_at"] is not None
    assert saved["form"] == {"step": 2, "applicants": [{"name": "Asha"}]}  # no identity numbers
    assert await unit_status(api, site, "A-0101") == "hold"
    again = await ok(await call(api, "GET", draft_path(site), SALES))
    assert again["unit_id"] == site.units["A-0101"]
    assert again["unit_held"] is True

    # Saving twice holds nothing twice; choosing another unit gives the first one back.
    await ok(
        await call(api, "PUT", draft_path(site), SALES, json={"unit_id": site.units["A-0101"]})
    )
    moved = await ok(
        await call(api, "PUT", draft_path(site), SALES, json={"unit_id": site.units["A-0102"]})
    )
    assert moved["unit_held"] is True
    assert await unit_status(api, site, "A-0101") == "open"
    assert await unit_status(api, site, "A-0102") == "hold"

    # Somebody else's draft is their own.
    assert (await call(api, "GET", draft_path(site), SALES2)).json() is None

    discarded = await call(api, "DELETE", draft_path(site), SALES)
    assert discarded.status_code == 204
    assert await unit_status(api, site, "A-0102") == "open"
    assert (await call(api, "GET", draft_path(site), SALES)).json() is None
    assert (await call(api, "DELETE", draft_path(site), SALES)).status_code == 204


async def test_a_draft_cannot_hold_what_is_not_free(
    api: AsyncClient, site: Site, source: str, session: AsyncSession
) -> None:
    await ok(await move(api, site, "hold", ["A-0101"], SALES2))
    taken = await call(api, "PUT", draft_path(site), SALES, json={"unit_id": site.units["A-0101"]})
    assert taken.status_code == 409
    await session.rollback()
    assert "someone else" in taken.text
    assert (await call(api, "GET", draft_path(site), SALES)).json() is None  # nothing was saved

    lead_id = await lead(api, site, source, "+919876500191", SALES)
    booked_unit = await booked(api, site, lead_id, "A-0102", who=SALES)
    assert booked_unit["status"] == "booked"
    not_open = await call(
        api, "PUT", draft_path(site), SALES, json={"unit_id": site.units["A-0102"]}
    )
    assert not_open.status_code == 409
    await session.rollback()

    huge = await call(api, "PUT", draft_path(site), SALES, json={"form": {"x": "y" * 30_000}})
    assert huge.status_code == 422
    missing = await call(
        api,
        "PUT",
        draft_path(site),
        SALES,
        json={"unit_id": "00000000-0000-0000-0000-0000000000bb"},
    )
    assert missing.status_code == 404
    await session.rollback()


async def test_booking_the_drafted_unit_converts_the_hold_and_clears_the_draft(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500201", SALES)
    await ok(
        await call(
            api, "PUT", draft_path(site), SALES,
            json={"lead_id": lead_id, "unit_id": site.units["A-0101"], "form": {"step": 4}},
        )
    )  # fmt: skip
    assert await unit_status(api, site, "A-0101") == "hold"
    created = await booked(api, site, lead_id, "A-0101", who=SALES)
    assert created["status"] == "booked"
    assert (await call(api, "GET", draft_path(site), SALES)).json() is None


async def test_drafts_are_closed_to_those_who_cannot_book(api: AsyncClient, site: Site) -> None:
    for method in ("GET", "PUT", "DELETE"):
        response = await call(api, method, draft_path(site), None, json={})
        assert response.status_code == 401
    viewer = await call(api, "GET", draft_path(site), "viewer@acme.test")
    assert viewer.status_code == 403
    other = await call(api, "GET", draft_path(site), "admin@beta.test")
    assert other.status_code == 404  # another organization's project


# --- the printed form: basement parking, sign-offs, terms, the missed AOS ---------------------


async def test_the_form_as_printed_keeps_parking_level_signatures_and_terms(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500171")
    terms = await ok(await call(api, "GET", site.path("/bookings/terms")))
    assert terms["custom"] is False
    assert (terms["aos_days"], terms["aos_share_percent"]) == (15, 20)
    assert terms["cancellation_charge"] == "200000.00"
    assert len(terms["terms"]) == 8

    created = await booked(
        api, site, lead_id, "A-0101",
        applicants=[person("Asha Rao", "+919876500171")],
        cost={
            "unit_cost": "4500000.00",
            "parking": {"type": "back_to_back", "level": "B1", "slots": 1, "amount": "300000.00"},
        },
        terms={"accepted": True, "signatures": ["applicant_1", "sales"]},
    )  # fmt: skip
    assert (created["parking_type"], created["parking_level"]) == ("back_to_back", "B1")
    assert created["charge_lines"][0]["name"] == "Car parking (B1, back to back, 1 slot)"
    assert sorted(created["signatures"]) == ["applicant_1", "sales"]
    assert created["signatures"]["sales"]["name"]
    assert created["form_signed"] is True  # the first applicant signed
    assert created["terms_snapshot"] == terms["terms"]

    # Finance signs later; a box can be cleared again. Each change needs the current version.
    signed = await ok(
        await action(
            api, site, action="sign", booking_id=created["id"], version=created["version"],
            role="finance", signed=True,
        )
    )  # fmt: skip
    assert sorted(signed["signatures"]) == ["applicant_1", "finance", "sales"]
    cleared = await ok(
        await action(
            api, site, action="sign", booking_id=created["id"], version=signed["version"],
            role="applicant_1", signed=False,
        )
    )  # fmt: skip
    assert sorted(cleared["signatures"]) == ["finance", "sales"]
    assert cleared["form_signed"] is False
    stale = await action(
        api, site, action="sign", booking_id=created["id"], version=created["version"],
        role="management", signed=True,
    )  # fmt: skip
    assert stale.status_code == 409


async def test_a_project_keeps_its_own_terms_and_charge(
    api: AsyncClient, site: Site, source: str
) -> None:
    own = ["Term one of this project.", "Term two, naming HMDA permit 0346."]
    project = await ok(
        await call(
            api, "PATCH", f"/projects/{site.project}", ADMIN,
            json={"booking_terms": own, "aos_cancellation_charge": "150000.00"},
        )
    )  # fmt: skip
    assert project["booking_terms"] == own
    terms = await ok(await call(api, "GET", site.path("/bookings/terms")))
    assert (terms["custom"], terms["terms"]) == (True, own)
    assert terms["cancellation_charge"] == "150000.00"
    # Back to the default terms.
    await ok(
        await call(api, "PATCH", f"/projects/{site.project}", ADMIN, json={"booking_terms": None})
    )
    assert (await ok(await call(api, "GET", site.path("/bookings/terms"))))["custom"] is False


async def test_a_new_project_takes_its_terms_charge_and_account(api: AsyncClient) -> None:
    own = ["Term one of the new project."]
    project = await ok(
        await call(
            api, "POST", "/projects", ADMIN,
            json={
                "name": "Terms On Create", "booking_terms": own,
                "aos_cancellation_charge": "250000.00", "collection_ifsc": "hdfc0001234",
                "collection_bank": "HDFC Bank",
            },
        ),
        201,
    )  # fmt: skip
    assert project["booking_terms"] == own
    assert project["aos_cancellation_charge"] == "250000.00"
    assert (project["collection_ifsc"], project["collection_bank"]) == ("HDFC0001234", "HDFC Bank")


async def test_a_missed_aos_is_flagged_and_cancelled_with_the_charge(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500181")
    late = (TODAY - timedelta(days=20)).isoformat()
    created = await booked(api, site, lead_id, "A-0101", booked_on=late, token_amount="1000.00")
    rows = (await ok(await call(api, "GET", site.path("/owner-bookings"))))["items"]
    [row] = [r for r in rows if r["id"] == created["id"]]
    assert row["aos_overdue"] is True
    assert row["aos_due_on"] == (TODAY - timedelta(days=5)).isoformat()

    cancelled = await ok(
        await action(
            api, site, action="cancel", booking_id=created["id"], version=created["version"],
            reason="AOS not signed within 15 days", cancellation_charge="200000.00",
        )
    )  # fmt: skip
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancellation_charge"] == "200000.00"
    assert cancelled["events"][0]["detail"]["cancellation_charge"] == "200000.00"
    # The charge belongs to a cancel only.
    other = await action(
        api, site, action="register", booking_id=created["id"], version=cancelled["version"],
        registered_on=TODAY.isoformat(), cancellation_charge="1.00",
    )  # fmt: skip
    assert other.status_code == 422
