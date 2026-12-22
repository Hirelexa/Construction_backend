# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""RC3 additions: allocations, excluded flats, revision history, latest forecast, refund links,
dispute documents and the notification deep links."""

import io
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.tenancy import clear_bindings
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import ADMIN, PM, VIEWER, call, first_of_month, key, ok, user_id
from tests.test_forecast_api import TODAY, rig, run
from tests.test_sales_plans_api import act, create, draft, setup

PDF = b"%PDF-1.4\n" + b"dispute" * 40


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    accounts: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    inv._TOKENS.clear()
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def put(
    api: AsyncClient, fin: fs.Fin, plan_id: str, what: str, body: dict[str, Any], who: str = ADMIN
) -> Any:
    return await call(
        api, "PUT", fin.path(f"/sales-plans/{plan_id}/{what}"), who, json=body, headers=key()
    )


async def test_allocations_split_a_draft_target_and_never_exceed_the_plan(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    sales = await create(api, fin, draft(fin, plan, owner))
    month = str(first_of_month(TODAY))
    pm = await user_id(session, app_role, PM)
    base = {"expected_version": sales["version"]}
    one = {
        "month": month,
        "party_kind": "salesperson",
        "party_id": owner,
        "units": 1,
        "value": "5000000.00",
    }
    two = {**one, "party_id": pm, "units": 1, "value": "5000000.00"}
    done = await ok(
        await put(api, fin, sales["id"], "allocations", {**base, "allocations": [one, two]})
    )
    assert done["version"] == sales["version"] + 1
    assert done["editable"] is True
    cover = next(m for m in done["months"] if m["month"] == month)
    assert (cover["planned_units"], cover["salesperson_units"]) == (2, 2)
    assert cover["unallocated_salesperson_units"] == 0
    assert cover["unallocated_channel_partner_units"] == 2
    assert {i["party_name"] is not None for i in done["items"]} == {True}
    # More than the plan sells in the month is refused; so is a stale version and an unknown party.
    over = {**one, "units": 3}
    assert (
        await put(
            api,
            fin,
            sales["id"],
            "allocations",
            {"expected_version": done["version"], "allocations": [over]},
        )
    ).status_code == 422
    assert (
        await put(api, fin, sales["id"], "allocations", {**base, "allocations": [one]})
    ).status_code == 409
    ghost = {**one, "party_kind": "channel_partner", "party_id": str(uuid.uuid4())}
    assert (
        await put(
            api,
            fin,
            sales["id"],
            "allocations",
            {"expected_version": done["version"], "allocations": [ghost]},
        )
    ).status_code == 422
    got = await ok(
        await call(api, "GET", fin.path(f"/sales-plans/{sales['id']}/allocations"), VIEWER)
    )
    assert len(got["items"]) == 2
    # A viewer cannot change them.
    denied = await put(
        api,
        fin,
        sales["id"],
        "allocations",
        {"expected_version": got["version"], "allocations": []},
        VIEWER,
    )
    assert denied.status_code == 403


async def test_excluded_flats_carry_a_reason_and_block_a_line_that_names_them(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    sales = await create(api, fin, draft(fin, plan, owner))
    units = (await ok(await call(api, "GET", fin.path("/units"), ADMIN, params={"limit": 5})))[
        "items"
    ]
    unit = units[0]
    body = {
        "expected_version": sales["version"],
        "exclusions": [{"unit_id": unit["id"], "reason": "litigation", "note": None}],
    }
    done = await ok(await put(api, fin, sales["id"], "inventory-exclusions", body))
    assert [(i["unit_id"], i["reason"]) for i in done["items"]] == [(unit["id"], "litigation")]
    assert "owner_reserved" in done["reasons"]
    other = {
        "expected_version": done["version"],
        "exclusions": [{"unit_id": unit["id"], "reason": "other"}],
    }
    assert (
        await put(api, fin, sales["id"], "inventory-exclusions", other)
    ).status_code == 422  # 'other' needs a note
    # A line that names the excluded flat is a blocking conflict.
    line = {
        "month": str(first_of_month(TODAY)),
        "tower_id": unit["tower_id"],
        "unit_id": unit["id"],
        "quantity": 1,
        "area_per_unit_sqft": "1000",
        "rate_per_sqft": "5000",
        "premium_per_unit": "0.00",
        "discount_per_unit": "0.00",
        "payment_plan_id": plan["id"],
    }
    refused = await call(
        api,
        "PATCH",
        fin.path(f"/sales-plans/{sales['id']}"),
        ADMIN,
        json={"lines": [line], "expected_version": done["version"]},
        headers=key(),
    )
    assert refused.status_code == 422
    assert "unit_excluded" in refused.text


async def test_the_revision_history_names_every_change_and_its_reason(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    first = await create(api, fin, draft(fin, plan, owner))
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        first = await ok(await act(api, fin, first, action, who=who))
    assert (await act(api, fin, first, "revise", who=ADMIN)).status_code == 422
    revision = await ok(
        await act(api, fin, first, "revise", who=ADMIN, reason="Price list revised")
    )
    history = await ok(
        await call(api, "GET", fin.path(f"/sales-plans/{revision['id']}/revisions"), VIEWER)
    )
    assert history["family_id"] == first["id"]
    assert set(history["plan_ids"]) == {first["id"], revision["id"]}
    started = [i for i in history["items"] if i["action"] == "revision_started"]
    assert [(s["plan_id"], s["reason"]) for s in started] == [(first["id"], "Price list revised")]
    assert [i["action"] for i in history["items"] if i["plan_id"] == first["id"]][:2] == [
        "created",
        "submitted",
    ]
    assert all(i["actor_id"] for i in history["items"])


async def test_the_latest_forecast_is_found_by_project_and_scenario(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    none = await call(api, "GET", fin.path("/cashflow-forecasts/latest"), VIEWER)
    assert none.status_code == 404
    first = await run(api, session, app_role, r)
    again = await run(api, session, app_role, r, reserve="1.00")
    latest = await ok(
        await call(
            api,
            "GET",
            fin.path("/cashflow-forecasts/latest"),
            VIEWER,
            params={"scenario_id": r["scenario"]["id"]},
        )
    )
    assert latest["id"] in {again["id"], first["id"]}
    assert latest["id"] == again["id"] or again["id"] == first["id"]
    anywhere = await ok(await call(api, "GET", fin.path("/cashflow-forecasts/latest"), VIEWER))
    assert anywhere["id"] == latest["id"]
    other = await call(
        api,
        "GET",
        fin.path("/cashflow-forecasts/latest"),
        VIEWER,
        params={"scenario_id": str(uuid.uuid4())},
    )
    assert other.status_code == 404


async def test_a_refund_names_its_customer_booking_flat_and_receipt_and_disputes_hold_documents(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    invoice = await fs.raise_invoice(api, fin, booking, "100000.00")
    paid = await fs.pay(api, fin, booking, "40000.00", auto_allocate=True)
    # A dispute on the unpaid part carries documents.
    follow = await ok(
        await call(
            api,
            "POST",
            fin.path("/collection-followups"),
            ADMIN,
            json={
                "invoice_id": invoice["id"],
                "owner_id": await user_id(session, app_role, ADMIN),
                "next_on": str(TODAY),
                "reason": "Customer disputes the demand",
            },
            headers=key(),
        ),
        201,
    )
    upload = await call(
        api,
        "POST",
        fin.path(f"/collection-followups/{follow['id']}/documents"),
        ADMIN,
        files={"file": ("letter.pdf", io.BytesIO(PDF), "application/pdf")},
        headers=key(),
    )
    assert upload.status_code == 201, upload.text
    doc = upload.json()["document_id"]
    listed = await ok(
        await call(api, "GET", fin.path(f"/collection-followups/{follow['id']}/documents"), VIEWER)
    )
    assert [(d["document_id"], d["scan_status"]) for d in listed["items"]] == [(doc, "pending")]
    bad = await call(
        api,
        "POST",
        fin.path(f"/collection-followups/{follow['id']}/documents"),
        ADMIN,
        files={"file": ("x.pdf", io.BytesIO(b"not a pdf at all"), "application/pdf")},
        headers=key(),
    )
    assert bad.status_code == 415
    denied = await call(
        api,
        "POST",
        fin.path(f"/collection-followups/{follow['id']}/documents"),
        VIEWER,
        files={"file": ("l.pdf", io.BytesIO(PDF + b"2"), "application/pdf")},
        headers=key(),
    )
    assert denied.status_code == 403
    # An unscanned document cannot be downloaded.
    early = await call(api, "GET", fin.path(f"/planning-files/{doc}/download"), ADMIN)
    assert early.status_code == 409
    # Refund linkage.
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x'"
                " where id = :b"
            ),
            {"b": booking},
        )
    settlement = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/bookings/{booking}/settlement"),
            ADMIN,
            json={"forfeited_amount": "10000.00", "reason": "Cancellation charge"},
        ),
        201,
    )
    refund = await ok(
        await call(
            api,
            "POST",
            fin.path("/refund-requests"),
            ADMIN,
            json={
                "settlement_id": settlement["id"],
                "payment_id": paid["id"],
                "currency": "INR",
                "amount": "30000.00",
                "reason": "Refund after cancellation",
            },
            headers=key(),
        ),
        201,
    )
    links = await ok(
        await call(api, "GET", fin.path("/refund-links"), VIEWER, params={"booking_id": booking})
    )
    assert len(links["items"]) == 1
    link = links["items"][0]
    assert (link["refund_id"], link["booking_id"], link["payment_id"]) == (
        refund["id"],
        booking,
        paid["id"],
    )
    assert link["customer_name"]
    assert link["receipt_number"]
    assert link["amount"] == "30000.00"
    assert link["payment_amount"] == "40000.00"
    assert (
        await call(
            api, "GET", fin.path("/refund-links"), VIEWER, params={"refund_id": str(uuid.uuid4())}
        )
    ).json()["items"] == []
