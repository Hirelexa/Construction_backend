# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""What the Sales lists send to the screens: the buyer and total of a cost sheet, the money received
and the approval of a booking, and no negotiations of deactivated leads."""

import uuid
from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    SALES,
    Site,
    api,
    call,
    ok,
    world,
)
from tests.test_sales_api import (  # noqa: F401  (fixtures)
    action,
    booked,
    convert,
    lead,
    sheet,
    site,
    source,
)


async def get(api: AsyncClient, site: Site, tail: str, who: str = ADMIN) -> Any:
    return await ok(await call(api, "GET", site.path(tail), who))


async def test_the_cost_sheet_list_names_the_buyer_and_the_total(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    opportunity = await convert(api, site, lead_id)
    first = await ok(await sheet(api, site, lead_id), 201)
    second = await ok(await sheet(api, site, lead_id, "A-0101"), 201)
    page = await get(api, site, "/cost-sheets?limit=1")
    rest = await get(api, site, f"/cost-sheets?limit=1&cursor={page['next_cursor']}")
    # Both sheets can carry the same timestamp inside one test transaction, so which comes first is
    # not defined; the pages must still hold each sheet exactly once.
    got = sorted(
        (r["id"], r["lead_name"], r["total_amount"]) for r in page["items"] + rest["items"]
    )
    assert got == sorted(
        [
            (second["id"], "Asha Rao", second["total_amount"]),
            (first["id"], "Asha Rao", first["total_amount"]),
        ]
    )
    assert rest["next_cursor"] is None
    detail = await get(api, site, f"/opportunities/{opportunity['id']}")
    assert {s["lead_name"] for s in detail["cost_sheets"]} == {"Asha Rao"}


async def test_a_booking_row_has_the_recorded_payments(
    api: AsyncClient, site: Site, source: str
) -> None:
    async def pay(booking_id: str, amount: str) -> str:
        body = {
            "booking_id": booking_id,
            "amount": amount,
            "mode": "bank_transfer",
            "reference": uuid.uuid4().hex[:12],
            "received_on": "2026-12-01",
        }
        key = {"Idempotency-Key": uuid.uuid4().hex}
        paid = await call(api, "POST", site.path("/payments"), ADMIN, json=body, headers=key)
        return str((await ok(paid, 201))["id"])

    lead_id = await lead(api, site, source, who=SALES)
    paid = await booked(api, site, lead_id, "A-0101", who=SALES)
    unpaid = await booked(api, site, lead_id, "A-0102", who=SALES)
    assert paid["amount_paid"] == "0.00"
    await pay(paid["id"], "200000.00")
    await pay(paid["id"], "50000.50")
    dead = {
        "action": "void",
        "payment_id": await pay(paid["id"], "999.00"),
        "reason": "Typed twice",
    }
    await ok(await call(api, "POST", site.path("/payments/actions"), ADMIN, json=dead))

    rows = (await get(api, site, "/bookings", SALES))["items"]
    amounts = {r["id"]: r["amount_paid"] for r in rows}
    assert amounts == {paid["id"]: "250000.50", unpaid["id"]: "0.00"}
    assert (await get(api, site, f"/bookings/{paid['id']}", SALES))["amount_paid"] == "250000.50"
    owners = (await get(api, site, "/owner-bookings"))["items"]
    assert {r["id"]: r["amount_paid"] for r in owners} == amounts


async def test_a_booking_row_has_its_approval_status(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    units = ("A-0101", "A-0102", "A-0201", "A-0202")
    waiting, approved, rejected, registered = [await booked(api, site, lead_id, u) for u in units]
    for booking, answer in ((approved, True), (rejected, False)):
        body = {"target_step": "booking_approval", "approve_booking": answer}
        path = site.path(f"/bookings/{booking['id']}/advance-step")
        await ok(await call(api, "POST", path, ADMIN, json=body))
    which = {"booking_id": registered["id"], "version": registered["version"]}
    done = await action(api, site, action="register", registered_on="2026-12-01", **which)
    assert done.status_code == 200, done.text

    rows = (await get(api, site, "/bookings"))["items"]
    assert {r["id"]: (r["status"], r["booking_approval_status"]) for r in rows} == {
        waiting["id"]: ("booked", "pending"),
        approved["id"]: ("booked", "approved"),
        rejected["id"]: ("booked", "rejected"),
        registered["id"]: ("registered", "pending"),  # registering does not set it
    }


async def ask_discount(api: AsyncClient, site: Site, opportunity_id: str, who: str) -> Any:
    path = site.path(f"/opportunities/{opportunity_id}/negotiations")
    return await call(api, "POST", path, who, json={"requested_discount": 100000})


async def test_a_deactivated_lead_takes_its_negotiations_off_the_list(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    opportunity = await convert(api, site, lead_id)
    asked = await ok(await ask_discount(api, site, opportunity["id"], ADMIN), 201)
    assert [n["id"] for n in await get(api, site, "/negotiations")] == [asked["id"]]
    for step, expected in (("archive", []), ("restore", [asked["id"]])):
        body = {"action": step, "lead_ids": [lead_id]}
        await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=body))
        assert [n["id"] for n in await get(api, site, "/negotiations")] == expected
