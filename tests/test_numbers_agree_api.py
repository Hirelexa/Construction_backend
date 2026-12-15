# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The same data gives the same numbers on every page: Leads (and Pre-Sales, which lists the same
leads), Marketing, the Command Centre on the Dashboard and Reports, Bookings and Inventory."""

from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import ADMIN, Site, api, call, ok, world  # noqa: F401  (fixtures)
from tests.test_sales_api import action, booked, lead, site, source  # noqa: F401  (fixtures)


async def get(api: AsyncClient, site: Site, tail: str) -> dict[str, Any]:
    return dict(await ok(await call(api, "GET", site.path(tail))))


async def leads_page(api: AsyncClient, site: Site, query: str = "") -> list[dict[str, Any]]:
    return list((await get(api, site, f"/leads?limit=100{query}"))["items"])


async def rate(api: AsyncClient, site: Site, lead_id: str, rating: str) -> None:
    version = (await get(api, site, f"/leads/{lead_id}"))["version"]
    body = {"version": version, "rating": rating}
    await ok(await call(api, "PATCH", site.path(f"/leads/{lead_id}"), ADMIN, json=body))


async def log_call(api: AsyncClient, site: Site, lead_id: str) -> None:
    body = {"type": "call", "detail": "Asked about the agreement"}
    path = site.path(f"/leads/{lead_id}/activities")
    await ok(await call(api, "POST", path, ADMIN, json=body), 201)


async def test_every_page_gives_the_same_numbers(api: AsyncClient, site: Site, source: str) -> None:
    ids = [await lead(api, site, source, phone=f"+91987650010{n}") for n in range(6)]
    first, second, hot, gone = ids[:4]
    await booked(api, site, first, "A-0101")
    await booked(api, site, second, "A-0102")
    await booked(api, site, second, "A-0201")  # the same buyer takes a second flat
    await rate(api, site, hot, "Hot")
    # What used to make the pages disagree: activity on a booked lead, and an edited rating.
    await log_call(api, site, first)
    await rate(api, site, second, "Hot")
    archive = {"action": "archive", "lead_ids": [gone]}
    await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=archive))

    listed = await leads_page(api, site)
    centre = await get(api, site, "/analytics/command-centre")
    marketing = (await get(api, site, "/marketing/summary"))["total"]

    assert len(listed) == 5
    assert (await get(api, site, "/leads/stats?group_by=status"))["total"] == 5
    assert centre["total_leads"] == 5
    # Marketing keeps counting a deactivated lead: the channel did bring it (docs/MARKETING_…).
    assert marketing["leads"] == 5 + 1

    bookings = (await get(api, site, "/bookings"))["items"]
    rated_booked = {r["id"] for r in listed if r["rating"] == "Booked"}
    assert rated_booked == {b["lead_id"] for b in bookings} == {first, second}
    assert {r["id"] for r in await leads_page(api, site, "&rating=Booked")} == rated_booked
    assert marketing["booked_leads"] == centre["total_bookings"] == len(bookings) == 3

    assert [r["id"] for r in listed if r["rating"] == "Hot"] == [hot]
    assert [r["id"] for r in await leads_page(api, site, "&rating=Hot")] == [hot]
    assert centre["hot_leads"] == 1

    units = await get(api, site, "/units/stats?group_by=status")
    by_status = {r["key"]: r["count"] for r in units["rows"]}
    assert centre["available_units"] == by_status["open"] > 0
    assert centre["sold_or_booked_units"] == by_status["booked"] == 3


async def test_a_lead_is_never_booked_without_a_live_booking(
    api: AsyncClient, site: Site, source: str
) -> None:
    by_hand = await lead(api, site, source, phone="+919876500200")
    await rate(api, site, by_hand, "Booked")
    two_flats = await lead(api, site, source, phone="+919876500201")
    for unit in ("A-0101", "A-0102"):
        await booked(api, site, two_flats, unit)
    for booking in (await get(api, site, "/bookings"))["items"]:
        version = (await get(api, site, f"/bookings/{booking['id']}"))["version"]
        body = {"booking_id": booking["id"], "version": version}
        done = await action(api, site, action="cancel", reason="Changed their mind", **body)
        assert done.status_code == 200, done.text
    assert "Booked" not in {r["rating"] for r in await leads_page(api, site)}
    assert await leads_page(api, site, "&rating=Booked") == []


async def test_a_lead_is_booked_until_its_booking_is_cancelled(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    created = await booked(api, site, lead_id, "A-0101")
    await log_call(api, site, lead_id)
    row = (await leads_page(api, site))[0]
    assert (row["rating"], row["stage"]) == ("Booked", "Booked")

    cancelled = await action(
        api,
        site,
        action="cancel",
        reason="Changed their mind",
        booking_id=created["id"],
        version=created["version"],
    )
    assert cancelled.status_code == 200, cancelled.text
    row = (await leads_page(api, site))[0]
    assert row["rating"] != "Booked"
    assert row["stage"] != "Booked"
    assert await leads_page(api, site, "&rating=Booked") == []
