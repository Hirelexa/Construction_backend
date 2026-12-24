"""Owners: customers, KYC, PAN, buyers, extended details, documents, contracts and exports.

Follows docs/OWNERS_REQUIREMENTS.md section 12. Each test runs as the superuser and as a plain role,
where row level security really applies. Bookings and leads have no API yet (Sales owns them), so
tests insert them directly.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.core.config import get_settings
from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import superuser

ADMIN, PM, SALES, VIEWER, BETA = inv.ADMIN, inv.PM, inv.SALES, inv.VIEWER, inv.BETA
PAN = "ABCPE1234K"
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
call, ok, tamper = inv.call, inv.ok, inv.tamper


@pytest.fixture
async def world(identity: IdentityService) -> None:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", ADMIN),
        (acme, "Project manager", PM),
        (acme, "Sales executive", SALES),
        (acme, "Viewer", VIEWER),
        (beta, "Administrator", BETA),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    inv._TOKENS.clear()
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


@pytest.fixture
async def site(api: AsyncClient) -> inv.Site:
    return await inv.build_site(api)


class Seq:
    n = 0


async def add_booking(
    session: AsyncSession,
    app_role: AppRole,
    site: inv.Site,
    unit: str,
    *,
    status: str = "booked",
    buyer: str = "Walk In Buyer",
) -> str:
    """A booking as Sales will create it, inserted directly."""
    Seq.n += 1
    booking_id, lead_id = uuid.uuid4(), uuid.uuid4()
    async with tamper(session, app_role):
        org = await session.scalar(
            text("select organization_id from projects where id = :p"), {"p": site.project}
        )
        await session.execute(
            text(
                "insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) "
                "values (:id, :org, :p, :n, 'Lead', :phone)"
            ),
            {
                "id": lead_id,
                "org": org,
                "p": site.project,
                "n": Seq.n,
                "phone": f"+9190000{Seq.n:05d}",
            },
        )
        await session.execute(
            text(
                "insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, "
                "status, booked_on, buyer_name, base_price, registered_on, cancelled_at, cancel_reason) "
                "values (:id, :org, :p, :n, :u, :l, :s, current_date, :b, 5000000, :reg, :cat, :why)"
            ),
            {
                "id": booking_id, "org": org, "p": site.project, "n": Seq.n, "u": site.units[unit],
                "l": lead_id, "s": status, "b": buyer,
                # Each value is computed here: one bound value used both as varchar and in a CASE
                # makes asyncpg infer two types for it.
                "reg": today_in("Asia/Kolkata") if status == "registered" else None,
                "cat": datetime.now(UTC) if status == "cancelled" else None,
                "why": "x" if status == "cancelled" else None,
            },
        )  # fmt: skip
    return str(booking_id)


async def new_customer(
    api: AsyncClient, name: str, phone: str, who: str = ADMIN, **extra: Any
) -> dict[str, Any]:
    body = {"full_name": name, "phone": phone, **extra}
    return dict(await ok(await call(api, "POST", "/customers", who, json=body), 201))


async def set_buyers(
    api: AsyncClient, site: inv.Site, booking: str, parties: list[dict[str, Any]], who: str = ADMIN
) -> Response:
    return await call(
        api, "PUT", site.path(f"/bookings/{booking}/parties"), who, json={"parties": parties}
    )


async def upload(
    api: AsyncClient, who: str = ADMIN, content: bytes = PDF, name: str = "scan.pdf", **form: str
) -> Response:
    return await call(
        api,
        "POST",
        "/documents",
        who,
        files={"file": (name, content, "application/pdf")},
        data=form,
    )


async def mark_clean(session: AsyncSession, app_role: AppRole, document_id: str) -> None:
    async with tamper(session, app_role):
        await session.execute(
            text("update documents set scan_status = 'clean' where id = :d"), {"d": document_id}
        )


async def audit_details(session: AsyncSession, app_role: AppRole) -> list[str]:
    async with tamper(session, app_role):
        rows = await session.execute(
            text(
                "select action || ' ' || detail || ' [by ' || actor_label || ']' "
                "from audit_log where category = 'Owners'"
            )
        )
        return [r[0] for r in rows]


@pytest.fixture
async def sold(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site
) -> dict[str, str]:
    """Two bookings with buyers and extended details on the first."""
    asha = await new_customer(api, "Asha Rao", "9876500001", pan=PAN)
    ravi = await new_customer(api, "Ravi Rao", "9876500002")
    first = await add_booking(session, app_role, site, "A-0101")
    second = await add_booking(session, app_role, site, "B-0101")
    await ok(await set_buyers(api, site, first, [
        {"customer_id": asha["id"], "role": "primary", "share_percent": "60"},
        {"customer_id": ravi["id"], "role": "co_owner", "share_percent": "40"},
    ]))  # fmt: skip
    await ok(await set_buyers(api, site, second, [{"customer_id": ravi["id"], "role": "primary"}]))
    await ok(
        await call(api, "PATCH", site.path(f"/bookings/{first}/details"), PM, json={
            "version": 0, "agreement_no": "AG-1", "agreement_date": "2026-11-01",
            "loan_status": "sanctioned", "loan_bank": "HDFC", "loan_sanctioned_amount": "4000000.00",
        })
    )  # fmt: skip
    return {"first": first, "second": second, "asha": asha["id"], "ravi": ravi["id"]}


EXTENDED_KEYS = {
    "agreement_no",
    "loan_status",
    "loan_bank",
    "stamp_duty",
    "parking_slots",
    "parking_type",
    "parking_level",
    "parking_size",
    "parking_bays",
    "parking_amount",
    "possession_date",
}


# --- permission projection --------------------------------------------------------------------


async def test_without_view_extended_the_fields_are_absent(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    listing = await ok(await call(api, "GET", site.path("/owner-bookings"), SALES))
    assert len(listing["items"]) == 2
    for item in listing["items"]:
        assert not EXTENDED_KEYS & item.keys()
    detail = await ok(
        await call(api, "GET", site.path(f"/bookings/{sold['first']}/owner-details"), SALES)
    )
    assert "details" not in detail
    assert not EXTENDED_KEYS & detail["booking"].keys()
    stats = await ok(await call(api, "GET", site.path("/owner-bookings/stats"), SALES))
    assert "by_loan_status" not in stats
    export = await call(api, "GET", site.path("/owner-bookings/export"), SALES)
    assert export.status_code == 200
    assert "Loan status" not in export.text
    assert "HDFC" not in export.text


@pytest.mark.parametrize(
    "query", ["loan_status=sanctioned", "sort=agreement_date", "sort=-loan_status"]
)
async def test_filtering_or_sorting_by_an_extended_field_is_403(
    api: AsyncClient, site: inv.Site, sold: dict[str, str], query: str
) -> None:
    for path in ("/owner-bookings", "/owner-bookings/stats", "/owner-bookings/export"):
        assert (await call(api, "GET", site.path(f"{path}?{query}"), SALES)).status_code == 403
    assert (await call(api, "GET", site.path(f"/owner-bookings?{query}"), PM)).status_code == 200


async def test_with_view_extended_every_field_is_there(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    listing = await ok(
        await call(api, "GET", site.path("/owner-bookings?loan_status=sanctioned"), PM)
    )
    (item,) = listing["items"]
    assert item.keys() >= EXTENDED_KEYS
    assert item["unit"]["tower_id"] == site.towers["A"]
    assert item["loan_bank"] == "HDFC"
    assert item["co_owners"] == ["Ravi Rao"]
    assert item["buyer_name"] == "Asha Rao"
    detail = await ok(
        await call(api, "GET", site.path(f"/bookings/{sold['first']}/owner-details"), PM)
    )
    assert detail["details"]["agreement_no"] == "AG-1"
    assert detail["details"]["version"] == 1
    stats = await ok(await call(api, "GET", site.path("/owner-bookings/stats"), PM))
    assert stats["by_loan_status"] == {"sanctioned": 1, "not_applied": 1}
    export = await call(api, "GET", site.path("/owner-bookings/export"), PM)
    assert "HDFC" in export.text


async def test_parking_sold_shows_even_before_any_bay_is_allotted(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    site: inv.Site,
    sold: dict[str, str],
) -> None:
    # A flat sold with a parking entitlement: the bays are allotted later in Inventory.
    async with tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set parking_type = 'covered', parking_level = 'B1',"
                " parking_size = '9 x 18 ft', parking_slots = 2, parking_amount = 400000"
                " where id = :b"
            ),
            {"b": sold["first"]},
        )
    listing = await ok(await call(api, "GET", site.path("/owner-bookings"), PM))
    rows = {item["id"]: item for item in listing["items"]}
    bought, plain = rows[sold["first"]], rows[sold["second"]]
    assert bought["parking_type"] == "covered"
    assert bought["parking_level"] == "B1"
    assert bought["parking_size"] == "9 x 18 ft"
    assert bought["parking_bays"] == 2
    assert Decimal(bought["parking_amount"]) == Decimal("400000")
    assert bought["parking_slots"] == []  # sold, but no bay allotted yet
    assert plain["parking_type"] is None
    assert plain["parking_bays"] is None
    detail = await ok(
        await call(api, "GET", site.path(f"/bookings/{sold['first']}/owner-details"), PM)
    )
    assert detail["details"]["parking_type"] == "covered"
    assert detail["details"]["parking_bays"] == 2


async def test_bookings_show_the_sales_person_and_the_money_paid_and_filter_by_floor(
    api: AsyncClient,
    site: inv.Site,
    sold: dict[str, str],
    session: AsyncSession,
    app_role: AppRole,
) -> None:
    async with tamper(session, app_role):
        org = await session.scalar(
            text("select organization_id::text from projects where id = :p"), {"p": site.project}
        )
        await session.execute(
            text(
                "update bookings set sales_executive_id = "
                "(select id from users where email = :e and organization_id = :o) where id = :b"
            ),
            {"e": SALES, "o": org, "b": sold["first"]},
        )
        for status, amount in (("recorded", "2500.00"), ("recorded", "500.00"), ("void", "900.00")):
            await session.execute(
                text(
                    "insert into payments (organization_id, project_id, booking_id, receipt_series, "
                    "receipt_seq, receipt_number, payer_name, amount, mode, received_on, status, "
                    "status_reason) select :o, :p, :b, 'R', coalesce(max(receipt_seq), 0) + 1, "
                    "'R-' || (coalesce(max(receipt_seq), 0) + 1), 'Asha Rao', :a, 'cash', "
                    "current_date, :s, :why from payments where project_id = :p"
                ),
                {
                    "o": org,
                    "p": site.project,
                    "b": sold["first"],
                    "a": amount,
                    "s": status,
                    "why": None if status == "recorded" else "returned",
                },
            )
        name = await session.scalar(
            text("select name from users where email = :e and organization_id = :o"),
            {"e": SALES, "o": org},
        )

    listing = await ok(await call(api, "GET", site.path("/owner-bookings"), SALES))
    items = {i["id"]: i for i in listing["items"]}
    first, second = items[sold["first"]], items[sold["second"]]
    # Only recorded payments count: the void one does not.
    assert first["amount_paid"] == "3000.00"
    assert first["sales_person"] == name
    assert second["amount_paid"] == "0.00"
    assert second["sales_person"] is None

    floor = first["unit"]["floor"]
    on_floor = {i["id"] for i in items.values() if i["unit"]["floor"] == floor}
    filtered = await ok(await call(api, "GET", site.path(f"/owner-bookings?floor={floor}"), SALES))
    assert {i["id"] for i in filtered["items"]} == on_floor
    nowhere = await ok(await call(api, "GET", site.path("/owner-bookings?floor=99"), SALES))
    assert nowhere["items"] == []

    export = await call(api, "GET", site.path("/owner-bookings/export"), SALES)
    assert "Amount paid" in export.text
    assert "Sales person" in export.text


async def test_filtering_by_crm_executive_needs_view_extended(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    someone = str(uuid.uuid4())
    for path in ("/owner-bookings", "/owner-bookings/stats", "/owner-bookings/export"):
        denied = await call(api, "GET", site.path(f"{path}?crm_executive_id={someone}"), SALES)
        assert denied.status_code == 403
    allowed = await ok(
        await call(api, "GET", site.path(f"/owner-bookings?crm_executive_id={someone}"), PM)
    )
    assert allowed["items"] == []


async def test_editing_details_needs_view_extended(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    response = await call(
        api,
        "PATCH",
        site.path(f"/bookings/{sold['second']}/details"),
        SALES,
        json={"version": 0, "stamp_duty": "1.00"},
    )
    assert response.status_code == 403


# --- PAN --------------------------------------------------------------------------------------


async def test_pan_is_stored_encrypted_and_never_returned(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    created = await new_customer(api, "Asha Rao", "9876500001", pan=PAN.lower())
    assert created["pan_last4"] == "234K"
    assert created["has_pan"] is True
    assert PAN not in str(created)
    for path in (f"/customers/{created['id']}", "/customers", "/customers/export"):
        assert PAN not in (await call(api, "GET", path)).text
    async with tamper(session, app_role):
        row = (await session.execute(
            text("select pan_encrypted, pan_hash from customers where id = :c"), {"c": created["id"]}
        )).one()  # fmt: skip
    assert PAN.encode() not in bytes(row.pan_encrypted)
    assert PAN not in row.pan_hash
    assert not [d for d in await audit_details(session, app_role) if PAN in d]


async def test_duplicate_pan_is_409_with_the_existing_customer(api: AsyncClient) -> None:
    first = await new_customer(api, "Asha Rao", "9876500001", pan=PAN)
    response = await call(
        api, "POST", "/customers", json={"full_name": "A Rao", "phone": "9876500009", "pan": PAN}
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "duplicate_pan"
    assert error["details"][0]["customer_id"] == first["id"]
    assert PAN not in response.text
    other = await new_customer(api, "B Rao", "9876500010")
    clash = await call(api, "PATCH", f"/customers/{other['id']}", json={"version": 1, "pan": PAN})
    assert clash.json()["error"]["code"] == "duplicate_pan"


async def test_reveal_pan_is_permissioned_audited_and_rate_limited(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    created = await new_customer(api, "Asha Rao", "9876500001", pan=PAN)
    path = f"/customers/{created['id']}/actions"
    assert (await call(api, "POST", path, SALES, json={"action": "reveal_pan"})).status_code == 403
    revealed = await ok(await call(api, "POST", path, PM, json={"action": "reveal_pan"}))
    assert revealed["pan"] == PAN
    assert any(
        d.startswith("PAN revealed") and d.endswith("[by Pm Person]")
        for d in await audit_details(session, app_role)
    )
    limit = get_settings().owners_pan_reveals_per_hour
    codes = [
        (await call(api, "POST", path, PM, json={"action": "reveal_pan"})).status_code
        for _ in range(limit)
    ]
    assert codes[-1] == 429


# --- duplicates and idempotency -----------------------------------------------------------------


async def test_phone_match_returns_possible_duplicates_then_create_anyway(api: AsyncClient) -> None:
    first = await new_customer(api, "Asha Rao", "9876500001")
    body = {"full_name": "Ravi Rao", "phone": "+91 98765 00001"}
    response = await call(api, "POST", "/customers", json=body)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "possible_duplicates"
    assert error["details"][0]["customer_id"] == first["id"]
    assert error["details"][0]["matched_on"] == ["phone"]
    await ok(await call(api, "POST", "/customers", json={**body, "allow_duplicates": True}), 201)


async def test_create_is_idempotent_by_key(api: AsyncClient) -> None:
    body = {"full_name": "Asha Rao", "phone": "9876500001"}
    headers = {"Idempotency-Key": "customer-key-0001"}
    one = await ok(await call(api, "POST", "/customers", json=body, headers=headers), 201)
    two = await ok(await call(api, "POST", "/customers", json=body, headers=headers), 201)
    assert one["id"] == two["id"]
    other = await call(api, "POST", "/customers", json={**body, "full_name": "X"}, headers=headers)
    assert other.status_code == 422


async def test_patch_needs_the_current_version_and_never_touches_kyc(api: AsyncClient) -> None:
    created = await new_customer(api, "Asha Rao", "9876500001")
    path = f"/customers/{created['id']}"
    assert (await call(api, "PATCH", path, json={"version": 9, "city": "Pune"})).status_code == 409
    assert (
        await call(api, "PATCH", path, json={"version": 1, "kyc_status": "verified"})
    ).status_code == 422
    edited = await ok(await call(api, "PATCH", path, json={"version": 1, "city": "Pune"}))
    assert edited["version"] == 2
    assert edited["kyc_status"] == "pending"


# --- KYC --------------------------------------------------------------------------------------


async def act(
    api: AsyncClient, customer: str, action: str, who: str = ADMIN, **extra: Any
) -> Response:
    return await call(
        api, "POST", f"/customers/{customer}/actions", who, json={"action": action, **extra}
    )


async def test_kyc_transitions(api: AsyncClient) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    assert (await act(api, c, "verify_kyc")).status_code == 409  # pending
    assert (await act(api, c, "reject_kyc", note="x")).status_code == 409
    assert (await act(api, c, "submit_kyc", VIEWER)).status_code == 403
    assert (await ok(await act(api, c, "submit_kyc", SALES)))["customer"][
        "kyc_status"
    ] == "submitted"
    assert (await act(api, c, "submit_kyc")).status_code == 409
    assert (await act(api, c, "verify_kyc", SALES)).status_code == 403
    assert (await act(api, c, "reject_kyc")).status_code == 422  # needs a note
    rejected = (await ok(await act(api, c, "reject_kyc", note="Blurred PAN")))["customer"]
    assert rejected["kyc_status"] == "rejected"
    assert rejected["kyc_note"] == "Blurred PAN"
    assert rejected["kyc_reviewed_at"]
    await ok(await act(api, c, "submit_kyc"))
    verified = (await ok(await act(api, c, "verify_kyc", PM)))["customer"]
    assert verified["kyc_status"] == "verified"


async def test_the_uploader_cannot_verify(api: AsyncClient) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    await ok(await upload(api, PM, doc_type="kyc_pan", customer_id=c), 201)
    await ok(await act(api, c, "submit_kyc", PM))
    assert (await act(api, c, "verify_kyc", PM)).status_code == 403
    await ok(await act(api, c, "verify_kyc", ADMIN))


@pytest.mark.parametrize(
    "change", [{"full_name": "Asha R"}, {"pan": PAN}, {"date_of_birth": "1990-01-01"}]
)
async def test_identity_edit_resets_a_verified_customer(
    api: AsyncClient, change: dict[str, str]
) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    await ok(await act(api, c, "submit_kyc"))
    verified = (await ok(await act(api, c, "verify_kyc", PM)))["customer"]
    edited = await ok(
        await call(api, "PATCH", f"/customers/{c}", json={"version": verified["version"], **change})
    )
    assert edited["kyc_status"] == "pending"
    assert edited["kyc_reviewed_at"] is None


async def test_booking_kyc_is_the_least_complete_buyer(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    await ok(await act(api, sold["asha"], "submit_kyc"))
    await ok(await act(api, sold["asha"], "verify_kyc", PM))
    rows = {
        i["id"]: i
        for i in (await ok(await call(api, "GET", site.path("/owner-bookings"))))["items"]
    }
    assert rows[sold["first"]]["kyc_status"] == "pending"  # Ravi is still pending
    await ok(await act(api, sold["ravi"], "submit_kyc"))
    await ok(await act(api, sold["ravi"], "verify_kyc", PM))
    rows = {
        i["id"]: i
        for i in (await ok(await call(api, "GET", site.path("/owner-bookings"))))["items"]
    }
    assert rows[sold["first"]]["kyc_status"] == "verified"
    filtered = await ok(await call(api, "GET", site.path("/owner-bookings?kyc_status=verified")))
    assert {i["id"] for i in filtered["items"]} == {sold["first"], sold["second"]}


async def test_archive_needs_no_live_booking(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, sold: dict[str, str]
) -> None:
    assert (await act(api, sold["asha"], "archive")).status_code == 409
    lonely = (await new_customer(api, "Solo", "9876500020"))["id"]
    archived = (await ok(await act(api, lonely, "archive")))["customer"]
    assert archived["archived"] is True
    assert lonely not in {
        c["id"] for c in (await ok(await call(api, "GET", "/customers")))["items"]
    }
    await ok(await act(api, lonely, "restore"))


# --- buyers -----------------------------------------------------------------------------------


async def test_buyers_rules(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    booking = await add_booking(session, app_role, site, "A-0201")
    a, r = sold["asha"], sold["ravi"]
    bad = [
        [{"customer_id": a, "role": "co_owner"}],
        [{"customer_id": a, "role": "primary"}, {"customer_id": r, "role": "primary"}],
        [{"customer_id": a, "role": "primary"}, {"customer_id": a, "role": "co_owner"}],
        [
            {"customer_id": a, "role": "primary", "share_percent": "60"},
            {"customer_id": r, "role": "co_owner", "share_percent": "50"},
        ],
        [{"customer_id": str(uuid.uuid4()), "role": "primary"}],
    ]
    for parties in bad:
        assert (await set_buyers(api, site, booking, parties)).status_code == 422, parties
    good = await ok(await set_buyers(api, site, booking, [{"customer_id": r, "role": "primary"}]))
    assert [p["full_name"] for p in good] == ["Ravi Rao"]
    # A failed replace leaves the previous set untouched (all or nothing).
    assert (await set_buyers(api, site, booking, bad[3])).status_code == 422
    detail = await ok(await call(api, "GET", site.path(f"/bookings/{booking}/owner-details")))
    assert [p["customer_id"] for p in detail["parties"]] == [r]


async def test_share_total_is_also_a_database_rule(
    session: AsyncSession, api: AsyncClient, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    async with superuser(session, app_role):
        nested = await session.begin_nested()
        # Saving buyers (the sold fixture) set this check to IMMEDIATE for the rest of the
        # transaction, and here a whole test is one transaction. Start from what a new
        # transaction has: checked at commit, so the update below is accepted for now.
        await session.execute(text("set constraints booking_parties_share_total deferred"))
        await session.execute(
            text("update booking_parties set share_percent = 90 where booking_id = :b"),
            {"b": sold["first"]},
        )
        with pytest.raises(DBAPIError, match="more than 100"):
            await session.execute(text("set constraints booking_parties_share_total immediate"))
        await nested.rollback()


async def test_changing_the_primary_after_agreement_needs_a_manager(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    swap = [
        {"customer_id": sold["ravi"], "role": "primary"},
        {"customer_id": sold["asha"], "role": "co_owner"},
    ]
    assert (await set_buyers(api, site, sold["first"], swap, SALES)).status_code == 403
    await ok(await set_buyers(api, site, sold["first"], swap, ADMIN))


async def test_cancelled_booking_keeps_buyers_and_units_owned_ignores_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    ravi = await ok(await call(api, "GET", f"/customers/{sold['ravi']}"))
    assert ravi["units_owned"] == 2
    edited = await ok(
        await call(api, "PATCH", f"/customers/{sold['ravi']}", json={"version": 1, "city": "Pune"})
    )
    assert edited["units_owned"] == 2  # write responses carry the count too
    async with tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' where id = :b"
            ),
            {"b": sold["second"]},
        )
    ravi = await ok(await call(api, "GET", f"/customers/{sold['ravi']}"))
    assert ravi["units_owned"] == 1
    assert len(ravi["units"]) == 2  # history stays
    assert (
        await set_buyers(
            api, site, sold["second"], [{"customer_id": sold["asha"], "role": "primary"}]
        )
    ).status_code == 409
    multi = await ok(await call(api, "GET", "/customers?min_units=2"))
    assert multi["items"] == []


# --- extended details ---------------------------------------------------------------------------


async def details(api: AsyncClient, site: inv.Site, booking: str, **body: Any) -> Response:
    return await call(api, "PATCH", site.path(f"/bookings/{booking}/details"), PM, json=body)


async def test_details_rules(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    b = sold["second"]
    assert (await details(api, site, b, version=0, agreement_no="AG-9")).status_code == 422
    assert (await details(api, site, b, version=0, registration_no="R-1")).status_code == 422
    assert (await details(api, site, b, version=0, loan_status="applied")).status_code == 422
    assert (
        await details(api, site, b, version=0, loan_status="sanctioned", loan_bank="SBI")
    ).status_code == 422
    assert (
        await details(
            api,
            site,
            b,
            version=0,
            loan_status="applied",
            loan_bank="SBI",
            loan_sanctioned_amount="1.00",
        )
    ).status_code == 422
    duplicate = await details(
        api, site, b, version=0, agreement_no="AG-1", agreement_date="2026-11-02"
    )
    assert duplicate.status_code == 409
    saved = await ok(await details(api, site, b, version=0, loan_status="applied", loan_bank="SBI"))
    assert saved["version"] == 1
    assert (await details(api, site, b, version=0, stamp_duty="10.00")).status_code == 409
    registered = await add_booking(session, app_role, site, "B-0201", status="registered")
    await ok(await details(api, site, registered, version=0, registration_no="R-1"))


async def test_details_are_database_constraints_too(
    session: AsyncSession, api: AsyncClient, app_role: AppRole, sold: dict[str, str]
) -> None:
    async with superuser(session, app_role):
        for sql in (
            "update booking_details set loan_sanctioned_amount = null where booking_id = :b",
            "update booking_details set loan_bank = null where booking_id = :b",
            "update booking_details set agreement_date = null where booking_id = :b",
        ):
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    await session.execute(text(sql), {"b": sold["first"]})


# --- documents --------------------------------------------------------------------------------


async def test_upload_checks_the_bytes_not_the_header(api: AsyncClient) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    fake = await upload(
        api,
        content=b"<html><script>alert(1)</script>",
        name="x.pdf",
        doc_type="kyc_pan",
        customer_id=c,
    )
    assert fake.status_code == 415
    big = await upload(
        api, content=PDF + b"0" * (10 * 1024 * 1024), doc_type="kyc_pan", customer_id=c
    )
    assert big.status_code == 413
    png = await ok(
        await upload(api, content=PNG, name="../../photo.pdf", doc_type="kyc_photo", customer_id=c),
        201,
    )
    assert png["content_type"] == "image/png"
    assert png["file_name"] == "photo.pdf"
    assert png["scan_status"] == "pending"


async def test_other_inventory_media_needs_a_description(api: AsyncClient, site: inv.Site) -> None:
    path = site.path("/inventory-media")

    async def add(**form: str) -> Response:
        return await call(
            api, "POST", path, ADMIN, files={"file": ("gate.png", PNG, "image/png")}, data=form
        )

    made = await ok(
        await add(doc_type="media_other", description="  Clubhouse entrance, east side "), 201
    )
    assert made["doc_type"] == "media_other"
    assert made["description"] == "Clubhouse entrance, east side"
    assert made["unit_id"] is None
    assert (await add(doc_type="media_other")).status_code == 422
    assert (await add(doc_type="media_other", description="   ")).status_code == 422
    assert (await add(doc_type="media_other", description="x" * 501)).status_code == 422
    assert (await add(doc_type="site_layout", description="not here")).status_code == 422

    listed = await ok(await call(api, "GET", f"{path}?kind=media_other", ADMIN))
    assert [d["description"] for d in listed["items"]] == ["Clubhouse entrance, east side"]
    layouts = await ok(await call(api, "GET", f"{path}?kind=site_layout", ADMIN))
    assert layouts["items"] == []
    # It is an Inventory file, not one of the sales team's documents.
    sales = await ok(await call(api, "GET", site.path("/documents"), ADMIN))
    assert sales["items"] == []


async def test_kyc_file_cannot_belong_to_a_booking_only(
    api: AsyncClient, sold: dict[str, str]
) -> None:
    response = await upload(api, doc_type="kyc_pan", booking_id=sold["first"])
    assert response.status_code == 422
    agreement = await upload(api, doc_type="agreement_signed", customer_id=sold["asha"])
    assert agreement.status_code == 422


async def test_download_only_after_a_clean_scan(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    doc = await ok(await upload(api, doc_type="kyc_pan", customer_id=c), 201)
    path = f"/documents/{doc['id']}/download"
    pending = await call(api, "GET", path)
    assert pending.status_code == 409
    assert pending.json()["error"]["code"] == "document_not_ready"
    await mark_clean(session, app_role, doc["id"])
    got = await call(api, "GET", path, VIEWER)
    assert got.status_code == 200
    assert got.content == PDF
    assert got.headers["content-disposition"].startswith("attachment;")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert any(
        d.startswith("KYC document downloaded") for d in await audit_details(session, app_role)
    )


async def test_replace_keeps_history_and_delete_is_soft(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    old = await ok(await upload(api, doc_type="kyc_address_proof", customer_id=c), 201)
    new = await ok(
        await call(
            api,
            "POST",
            f"/documents/{old['id']}/replace",
            files={"file": ("b.png", PNG, "image/png")},
        ),
        201,
    )
    assert (
        await call(
            api,
            "POST",
            f"/documents/{old['id']}/replace",
            files={"file": ("b.png", PNG, "image/png")},
        )
    ).status_code == 409
    current = await ok(await call(api, "GET", f"/documents?customer_id={c}"))
    assert [d["id"] for d in current["items"]] == [new["id"]]
    history = await ok(await call(api, "GET", f"/documents?customer_id={c}&history=true"))
    assert {d["id"] for d in history["items"]} == {old["id"], new["id"]}
    first = await ok(await call(api, "GET", f"/documents?customer_id={c}&history=true&limit=1"))
    assert len(first["items"]) == 1
    rest = await ok(
        await call(
            api,
            "GET",
            f"/documents?customer_id={c}&history=true&limit=1&cursor={first['next_cursor']}",
        )
    )
    assert {first["items"][0]["id"], rest["items"][0]["id"]} == {old["id"], new["id"]}
    assert rest["next_cursor"] is None
    assert (await call(api, "DELETE", f"/documents/{new['id']}", SALES)).status_code == 204
    assert (await ok(await call(api, "GET", f"/documents?customer_id={c}")))["items"] == []
    async with tamper(session, app_role):
        deleted = await session.scalar(
            text("select deleted_at from documents where id = :d"), {"d": new["id"]}
        )
    assert deleted is not None


# --- contracts --------------------------------------------------------------------------------


async def template(api: AsyncClient, site: inv.Site, body: str, who: str = ADMIN) -> Response:
    return await call(
        api,
        "POST",
        "/contract-templates",
        who,
        json={"project_id": site.project, "name": "Sale agreement", "body": body},
    )


async def test_unknown_placeholder_is_rejected_and_template_text_is_not_executed(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    listed = await ok(await call(api, "GET", "/contract-templates/placeholders", VIEWER))
    assert "customer_name" in listed["placeholders"]
    unknown = await template(api, site, "Hello {{customer_name}} {{password_hash}}")
    assert unknown.status_code == 422
    assert unknown.json()["error"]["details"][0]["unknown"] == ["password_hash"]
    assert (await template(api, site, "x", SALES)).status_code == 403
    body = "Buyer {{customer_name}} {{co_owner}}; unit {{unit}}. {{ 7*7 }} {% for x in y %}{{ x.__class__ }}{% endfor %}"
    await ok(await template(api, site, body), 201)
    contract = await ok(
        await call(api, "POST", site.path(f"/bookings/{sold['first']}/contracts"), PM, json={}), 201
    )
    assert contract["rendered_body"] == (
        "Buyer Asha Rao and Ravi Rao; unit A-0101. {{ 7*7 }} {% for x in y %}{{ x.__class__ }}{% endfor %}"
    )


async def test_contract_is_frozen_and_signed_copy_is_set_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    v1 = await ok(await template(api, site, "Agreement for {{customer_name}}"), 201)
    path = site.path(f"/bookings/{sold['first']}/contracts")
    first = await ok(await call(api, "POST", path, PM, json={}), 201)
    v2 = await ok(await template(api, site, "Changed text for {{customer_name}}"), 201)
    assert v2["version"] == v1["version"] + 1
    await ok(
        await call(
            api,
            "PATCH",
            f"/customers/{sold['asha']}",
            json={"version": 1, "full_name": "Asha Renamed"},
        )
    )
    again = await ok(await call(api, "GET", f"/contracts/{first['id']}"))
    assert again["rendered_body"] == "Agreement for Asha Rao"
    pdf = await call(api, "GET", f"/contracts/{first['id']}/document?copies=2")
    assert pdf.content.startswith(b"%PDF")
    assert pdf.headers["content-disposition"].startswith("attachment;")

    second = await ok(await call(api, "POST", path, PM, json={}), 201)
    assert second["generation"] == 2
    assert second["rendered_body"] == "Changed text for Asha Renamed"
    signed_path = f"/contracts/{second['id']}/signed-copy"
    stale = await call(
        api,
        "POST",
        f"/contracts/{first['id']}/signed-copy",
        PM,
        files={"file": ("s.pdf", PDF, "application/pdf")},
    )
    assert stale.status_code == 409  # only the latest generation
    await ok(
        await call(api, "POST", signed_path, PM, files={"file": ("s.pdf", PDF, "application/pdf")}),
        201,
    )
    twice = await call(
        api, "POST", signed_path, PM, files={"file": ("s.pdf", PDF, "application/pdf")}
    )
    assert twice.status_code == 409
    async with superuser(session, app_role):
        with pytest.raises(DBAPIError, match="cannot be edited"):
            async with session.begin_nested():
                await session.execute(
                    text("update contracts set rendered_body = 'x' where id = :c"),
                    {"c": first["id"]},
                )
        with pytest.raises(DBAPIError, match="cannot be edited"):
            async with session.begin_nested():
                await session.execute(
                    text("update contract_templates set body = 'x' where id = :t"), {"t": v1["id"]}
                )


async def test_contract_needs_a_primary_buyer_and_a_live_booking(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site
) -> None:
    await ok(await template(api, site, "Agreement for {{customer_name}}"), 201)
    empty = await add_booking(session, app_role, site, "A-0202")
    assert (
        await call(api, "POST", site.path(f"/bookings/{empty}/contracts"), ADMIN, json={})
    ).status_code == 422
    cancelled = await add_booking(session, app_role, site, "B-0201", status="cancelled")
    assert (
        await call(api, "POST", site.path(f"/bookings/{cancelled}/contracts"), ADMIN, json={})
    ).status_code == 409


# --- exports ----------------------------------------------------------------------------------


async def test_export_neutralises_formulas_and_is_audited(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    await new_customer(api, '=HYPERLINK("http://evil")', "9876500001")
    export = await call(api, "GET", "/customers/export")
    assert export.status_code == 200
    assert "'=HYPERLINK" in export.text
    assert "\n=HYPERLINK" not in export.text
    assert any(
        d.startswith("Customers exported 1 rows") for d in await audit_details(session, app_role)
    )


# --- tenancy ----------------------------------------------------------------------------------


async def test_other_organizations_ids_are_404(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    doc = await ok(await upload(api, doc_type="kyc_pan", customer_id=sold["asha"]), 201)
    for path in (
        f"/customers/{sold['asha']}",
        site.path(f"/bookings/{sold['first']}/owner-details"),
        site.path("/owner-bookings"),
        f"/documents/{doc['id']}/download",
    ):
        assert (await call(api, "GET", path, BETA)).status_code == 404, path
    assert (await call(api, "DELETE", f"/documents/{doc['id']}", BETA)).status_code == 404
    listed = await ok(await call(api, "GET", f"/documents?customer_id={sold['asha']}", BETA))
    assert listed["items"] == []


async def test_database_rejects_a_cross_organization_link(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, sold: dict[str, str]
) -> None:
    beta = await new_customer(api, "Beta Buyer", "9876500030", who=BETA)
    async with superuser(session, app_role):
        org = await session.scalar(
            text("select organization_id from bookings where id = :b"), {"b": sold["second"]}
        )
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "insert into booking_parties (organization_id, booking_id, customer_id, role) "
                        "values (:o, :b, :c, 'co_owner')"
                    ),
                    {"o": org, "b": sold["second"], "c": beta["id"]},
                )


# --- query count ------------------------------------------------------------------------------


async def count_queries(session: AsyncSession, api: AsyncClient, path: str) -> int:
    counted: list[str] = []

    def record(*args: Any) -> None:
        counted.append(str(args[2]))

    engine = session.bind.engine if hasattr(session.bind, "engine") else session.bind  # type: ignore[union-attr]
    sync_engine = engine.sync_engine  # type: ignore[union-attr]
    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        await ok(await call(api, "GET", path))
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)
    return len(counted)


async def test_lists_run_a_fixed_number_of_queries(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    await call(api, "GET", "/customers", PM)  # log in first, so token queries are not counted
    few = (
        await count_queries(session, api, "/customers?limit=100"),
        await count_queries(session, api, site.path("/owner-bookings?limit=100")),
    )
    for n, unit in enumerate(("A-0102", "A-0201", "A-0202", "B-0201")):
        booking = await add_booking(session, app_role, site, unit)
        buyer = await new_customer(api, f"Buyer {unit}", f"987650010{n}")
        await ok(await set_buyers(api, site, booking, [
            {"customer_id": buyer["id"], "role": "primary"},
            {"customer_id": sold["ravi"], "role": "co_owner"},
        ]))  # fmt: skip
    many = (
        await count_queries(session, api, "/customers?limit=100"),
        await count_queries(session, api, site.path("/owner-bookings?limit=100")),
    )
    assert few == many


# --- sections added with the second pass (paging, links, XLSX, erasure, lead source, audit) ----


async def test_bookings_page_by_keyset_for_every_sort(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    for unit in ("A-0102", "A-0201", "B-0201"):
        await add_booking(session, app_role, site, unit)
    for sort in (
        "-booked_on",
        "unit",
        "-agreement_value",
        "buyer",
        "agreement_date",
        "-loan_status",
    ):
        seen: list[str] = []
        cursor = None
        while True:
            query = f"/owner-bookings?limit=2&sort={sort}" + (f"&cursor={cursor}" if cursor else "")
            page = await ok(await call(api, "GET", site.path(query), PM))
            seen += [i["id"] for i in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len(seen) == len(set(seen)) == 5, sort
    units = await ok(await call(api, "GET", site.path("/owner-bookings?sort=unit&limit=100"), PM))
    numbers = [i["unit"]["number"] for i in units["items"]]
    assert numbers == sorted(numbers)
    bad = await call(api, "GET", site.path("/owner-bookings?sort=unit&cursor=bm9wZQ"), PM)
    assert bad.status_code == 422


async def test_signed_link_downloads_without_the_token(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    doc = await ok(await upload(api, doc_type="kyc_pan", customer_id=c), 201)
    assert (await call(api, "POST", f"/documents/{doc['id']}/link", VIEWER)).status_code == 409
    await mark_clean(session, app_role, doc["id"])
    link = await ok(await call(api, "POST", f"/documents/{doc['id']}/link", VIEWER))
    assert link["path"].startswith("/api/v1/document-links/")
    api.cookies.clear()
    got = await api.get(link["path"])  # no Authorization header
    assert got.status_code == 200
    assert got.content == PDF
    assert got.headers["content-disposition"].startswith("attachment;")
    edited = link["path"][:-2] + ("AA" if not link["path"].endswith("AA") else "BB")
    assert (await api.get(edited)).status_code == 404
    assert any(
        d.startswith("KYC document link created") for d in await audit_details(session, app_role)
    )
    beta = await call(api, "POST", f"/documents/{doc['id']}/link", BETA)
    assert beta.status_code == 404


async def test_xlsx_export_has_the_same_projection(
    api: AsyncClient, site: inv.Site, sold: dict[str, str]
) -> None:
    import io
    import zipfile

    for who, has_loan in ((SALES, False), (PM, True)):
        got = await call(api, "GET", site.path("/owner-bookings/export?format=xlsx"), who)
        assert got.status_code == 200
        assert got.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        sheet = zipfile.ZipFile(io.BytesIO(got.content)).read("xl/worksheets/sheet1.xml").decode()
        assert ("Loan status" in sheet) is has_loan
        assert ("HDFC" in sheet) is has_loan
    customers = await call(api, "GET", "/customers/export?format=xlsx")
    assert customers.status_code == 200
    assert (await call(api, "GET", "/customers/export?format=pdf")).status_code == 422


async def test_export_row_cap_is_enforced(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    await new_customer(api, "Seed", "9876500001")
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into customers (organization_id, full_name, phone_e164) "
                "select organization_id, 'Bulk ' || g, '+9170' || lpad(g::text, 8, '0') "
                "from customers, generate_series(1, 50000) g where full_name = 'Seed'"
            )
        )
    export = await call(api, "GET", "/customers/export")
    assert export.status_code == 200
    lines = export.content.decode("utf-8-sig").splitlines()
    assert len(lines) == 1 + 50_000  # header + the cap, though 50,001 customers exist


async def test_erasure_after_the_retention_period(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = (await new_customer(api, "Asha Rao", "9876500001", pan=PAN, city="Pune"))["id"]
    await ok(await upload(api, doc_type="kyc_pan", customer_id=c), 201)
    assert (await act(api, c, "erase")).status_code == 409  # not archived
    await ok(await act(api, c, "archive"))
    assert (await act(api, c, "erase", SALES)).status_code == 403
    early = await act(api, c, "erase")
    assert early.status_code == 409  # the default retention is years
    assert "retention" in early.json()["error"]["message"]
    monkeypatch.setattr(get_settings(), "owners_erasure_retention_days", 0)
    erased = (await ok(await act(api, c, "erase")))["customer"]
    assert erased["erased"] is True
    assert erased["full_name"] == "Erased customer"
    assert erased["phone"] is None
    assert erased["pan_last4"] is None
    assert erased["city"] is None
    docs = await ok(await call(api, "GET", f"/documents?customer_id={c}"))
    assert docs["items"] == []
    assert (await act(api, c, "restore")).status_code == 409
    patch = await call(
        api, "PATCH", f"/customers/{c}", json={"version": erased["version"], "city": "X"}
    )
    assert patch.status_code == 409
    async with tamper(session, app_role):
        row = (
            await session.execute(
                text("select pan_encrypted, anonymized_at from customers where id = :c"), {"c": c}
            )
        ).one()
    assert row.pan_encrypted is None
    assert row.anonymized_at is not None
    assert any(d.startswith("Customer erased") for d in await audit_details(session, app_role))


async def test_lead_source_is_an_extended_field(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, site: inv.Site, sold: dict[str, str]
) -> None:
    async with tamper(session, app_role):
        await session.execute(
            text(
                "with s as (insert into lead_sources (organization_id, name, kind) "
                "select organization_id, 'Google Ads', 'digital' from bookings where id = :b "
                "returning id) "
                "update leads set source_id = (select id from s) "
                "where id = (select lead_id from bookings where id = :b)"
            ),
            {"b": sold["first"]},
        )
    rows = {
        i["id"]: i
        for i in (await ok(await call(api, "GET", site.path("/owner-bookings"), PM)))["items"]
    }
    assert rows[sold["first"]]["lead_source"] == "Google Ads"
    assert rows[sold["second"]]["lead_source"] is None
    for item in (await ok(await call(api, "GET", site.path("/owner-bookings"), SALES)))["items"]:
        assert "lead_source" not in item
    export = await call(api, "GET", site.path("/owner-bookings/export"), PM)
    assert "Google Ads" in export.text


async def test_audit_entries_carry_no_personal_data(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    c = (await new_customer(api, "Zebediah Quill", "9876500001", pan=PAN))["id"]
    await ok(await call(api, "PATCH", f"/customers/{c}", json={"version": 1, "city": "Pune"}))
    await ok(await act(api, c, "submit_kyc"))
    await ok(await act(api, c, "reveal_pan", PM))
    details = await audit_details(session, app_role)
    assert details
    assert not [d for d in details if "Zebediah" in d or PAN in d or "9876500001" in d]


async def test_customer_writes_report_units_owned(api: AsyncClient, sold: dict[str, str]) -> None:
    result = await ok(await act(api, sold["ravi"], "submit_kyc"))
    assert result["customer"]["units_owned"] == 2


async def test_template_placeholders_endpoint(api: AsyncClient) -> None:
    listed = await ok(await call(api, "GET", "/contract-templates/placeholders", VIEWER))
    assert "agreement_value" in listed["placeholders"]


# --- the scan and purge jobs ----------------------------------------------------------------


class _ContentScanner:
    """Infected when the file contains the marker; reads every chunk like the real scanner."""

    async def is_clean(self, chunks: Any) -> bool:
        data = b"".join([c async for c in chunks])
        return b"EICAR-MARKER" not in data


async def test_scan_job_clears_or_quarantines_and_purge_removes_old_deletions(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, tmp_path: Path
) -> None:
    from app.core.files import LocalStorage
    from app.modules.owners.maintenance import purge_deleted, scan_pending

    c = (await new_customer(api, "Asha Rao", "9876500001"))["id"]
    clean = await ok(await upload(api, doc_type="kyc_pan", customer_id=c), 201)
    bad = await ok(
        await upload(api, content=PDF + b"EICAR-MARKER", doc_type="kyc_other", customer_id=c), 201
    )
    storage = LocalStorage(tmp_path)  # the api fixture points STORAGE_DIR here
    async with superuser(session, app_role):  # the job runs outside any tenant, like the CLI
        counts = await scan_pending(session, storage, _ContentScanner())
    assert counts == {"clean": 1, "infected": 1, "missing": 0}
    assert (await call(api, "GET", f"/documents/{clean['id']}/download")).status_code == 200
    quarantined = await call(api, "GET", f"/documents/{bad['id']}/download")
    assert quarantined.status_code == 409
    assert "quarantined" in quarantined.json()["error"]["message"]

    assert (await call(api, "DELETE", f"/documents/{clean['id']}")).status_code == 204
    async with superuser(session, app_role):
        key = await session.scalar(
            text("select storage_key from documents where id = :d"), {"d": clean["id"]}
        )
        assert await purge_deleted(session, storage) == 0  # deleted today: kept for 30 days
        await session.execute(
            text("update documents set deleted_at = now() - interval '31 days' where id = :d"),
            {"d": clean["id"]},
        )
        assert await purge_deleted(session, storage) == 1
        gone = await session.scalar(
            text("select count(*) from documents where id = :d"), {"d": clean["id"]}
        )
    assert gone == 0
    assert not await storage.exists(key)


# --- direct links for files that are not sensitive ------------------------------------------------


async def _put_project_file(api: AsyncClient, site: inv.Site, tail: str, kind: str) -> str:
    made = await ok(
        await call(
            api, "POST", site.path(tail), ADMIN,
            files={"file": (f"{kind}.png", PNG, "image/png")}, data={"doc_type": kind},
        ),
        201,
    )  # fmt: skip
    return str(made["id"])


async def test_normal_project_files_get_a_direct_link_and_sensitive_ones_are_streamed(
    fake_s3: str,
    api: AsyncClient,
    site: inv.Site,
    session: AsyncSession,
    app_role: AppRole,
) -> None:
    brochure = await _put_project_file(api, site, "/documents", "brochure")
    agreement = await _put_project_file(api, site, "/documents", "construction_agreement")
    rera = await _put_project_file(api, site, "/documents", "rera_document")
    layout = await _put_project_file(api, site, "/inventory-media", "site_layout")
    for doc in (brochure, agreement, rera, layout):
        await mark_clean(session, app_role, doc)

    for path in (f"/documents/{brochure}/link", f"/inventory-media/{layout}/link"):
        link = await ok(await call(api, "GET", site.path(path), ADMIN))
        assert fake_s3 in link["url"]
        assert "X-Amz-Expires=120" in link["url"]
        assert "response-content-disposition=inline" in link["url"]
        assert "response-content-disposition=attachment" in link["download_url"]
        assert link["content_type"] == "image/png"
        assert link["expires_at"]

    for doc in (agreement, rera):  # on the project's library, but not on the allow-list
        link = await ok(await call(api, "GET", site.path(f"/documents/{doc}/link"), ADMIN))
        assert link["url"] is None
        assert link["download_url"] is None
        assert link["file_name"].endswith(".png")
        # ... and they still stream through the API after the same checks.
        assert (
            await call(api, "GET", site.path(f"/documents/{doc}/download"), ADMIN)
        ).status_code == 200


async def test_a_link_is_only_given_after_the_virus_scan_and_the_same_checks(
    fake_s3: str, api: AsyncClient, site: inv.Site, session: AsyncSession, app_role: AppRole
) -> None:
    waiting = await _put_project_file(api, site, "/documents", "brochure")
    link_path = site.path(f"/documents/{waiting}/link")
    assert (await call(api, "GET", link_path, ADMIN)).status_code == 409  # not scanned yet

    await mark_clean(session, app_role, waiting)
    assert (await call(api, "GET", link_path, ADMIN)).status_code == 200
    # A document of the media kind is not reachable through the documents route, nor the reverse.
    layout = await _put_project_file(api, site, "/inventory-media", "site_layout")
    await mark_clean(session, app_role, layout)
    assert (
        await call(api, "GET", site.path(f"/documents/{layout}/link"), ADMIN)
    ).status_code == 404
    assert (
        await call(api, "GET", site.path(f"/inventory-media/{waiting}/link"), ADMIN)
    ).status_code == 404
    # Another organization cannot ask for it, and a deleted file has no link.
    assert (await call(api, "GET", link_path, BETA)).status_code == 404
    assert (await call(api, "DELETE", site.path(f"/documents/{waiting}"), ADMIN)).status_code == 204
    assert (await call(api, "GET", link_path, ADMIN)).status_code == 404


async def test_without_a_bucket_every_file_is_streamed(
    api: AsyncClient, site: inv.Site, session: AsyncSession, app_role: AppRole
) -> None:
    brochure = await _put_project_file(api, site, "/documents", "brochure")
    await mark_clean(session, app_role, brochure)
    link = await ok(await call(api, "GET", site.path(f"/documents/{brochure}/link"), ADMIN))
    assert (link["url"], link["download_url"], link["expires_at"]) == (None, None, None)
    assert (
        await call(api, "GET", site.path(f"/documents/{brochure}/download"), ADMIN)
    ).status_code == 200
