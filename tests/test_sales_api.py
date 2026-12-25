# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Sales: opportunities, site visits, cost sheets and bookings.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.sales import bookings as booking_module
from app.modules.sales.repository import SalesRepository
from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    SALES2,
    VIEWER,
    Site,
    api,
    build_site,
    call,
    move,
    ok,
    open_all,
    status_of,
    tamper,
    world,
)

PHONE = "+919876543210"


@pytest.fixture
async def site(api: AsyncClient) -> Site:
    built = await build_site(api)
    await open_all(api, built)
    return built


@pytest.fixture
async def source(api: AsyncClient) -> str:
    response = await call(
        api, "POST", "/lead-sources", ADMIN, json={"name": "Walk-in", "kind": "offline"}
    )
    return str((await ok(response, 201))["id"])


async def lead(
    api: AsyncClient, site: Site, source: str, phone: str = PHONE, who: str = ADMIN, **extra: Any
) -> str:
    body = {"source_id": source, "phone": phone, "first_name": "Asha", "last_name": "Rao", **extra}
    created = await ok(await call(api, "POST", site.path("/leads"), who, json=body), 201)
    return str(created["lead_id"])


async def convert(
    api: AsyncClient, site: Site, lead_id: str, who: str = ADMIN, **body: Any
) -> dict[str, Any]:
    return dict(
        await ok(
            await call(api, "POST", site.path(f"/leads/{lead_id}/convert"), who, json=body or None),
            201,
        )
    )


def key() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


async def book(
    api: AsyncClient,
    site: Site,
    lead_id: str,
    unit: str = "A-0101",
    who: str = ADMIN,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> Any:
    return await call(
        api,
        "POST",
        site.path("/bookings"),
        who,
        json={"unit_id": site.units[unit], "lead_id": lead_id, **extra},
        headers=headers or key(),
    )


async def booked(
    api: AsyncClient, site: Site, lead_id: str, unit: str = "A-0101", **extra: Any
) -> dict[str, Any]:
    return dict(await ok(await book(api, site, lead_id, unit, **extra), 201))


async def action(api: AsyncClient, site: Site, who: str = ADMIN, **body: Any) -> Any:
    return await call(api, "POST", site.path("/bookings/actions"), who, json=body)


async def unit_status(api: AsyncClient, site: Site, unit: str = "A-0101") -> str:
    return await status_of(api, site, unit)


async def lead_row(api: AsyncClient, site: Site, lead_id: str) -> dict[str, Any]:
    return dict(await ok(await call(api, "GET", site.path(f"/leads/{lead_id}?include=activities"))))


async def make_slots(api: AsyncClient, site: Site, *specs: tuple[int, str | None]) -> list[str]:
    """Parking bays: (bay number, sale price or None for a free bay)."""
    ids = []
    for bay, price in specs:
        payload: dict[str, Any] = {"area_id": site.area, "bay_number": bay}
        if price is not None:
            payload.update(status="separate_sale", sale_price=price)
        slot = await ok(await call(api, "POST", site.path("/parking-slots"), json=payload), 201)
        ids.append(str(slot["id"]))
    return ids


# --- opportunities ----------------------------------------------------------------------------


async def test_converting_a_lead_creates_one_opportunity(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    opportunity = await convert(api, site, lead_id, expected_value="5000000.00")
    assert opportunity["opportunity_number"] == "OP-000001"
    assert (opportunity["outcome"], opportunity["stage_name"]) == ("open", "Opportunity Created")
    assert opportunity["expected_value"] == "5000000.00"  # money is a string
    assert [h["to_stage"] for h in opportunity["stage_history"]] == ["Opportunity Created"]
    assert (await lead_row(api, site, lead_id))["status"] == "Converted to Opportunity"
    again = await call(api, "POST", site.path(f"/leads/{lead_id}/convert"), ADMIN)
    assert again.status_code == 409
    assert (
        await call(api, "POST", site.path(f"/leads/{lead_id}/convert"), VIEWER)
    ).status_code == 403
    missing = await call(api, "POST", site.path(f"/leads/{uuid.uuid4()}/convert"), ADMIN)
    assert missing.status_code == 404


async def test_a_second_conversion_loses_at_the_database(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source)
    await convert(api, site, lead_id)
    async with tamper(session, app_role):
        with pytest.raises(IntegrityError, match="uq_opportunities_lead_id"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "insert into opportunities (organization_id, project_id, opportunity_number, "
                        "lead_id, stage_id, outcome) select organization_id, project_id, 99, lead_id, "
                        "stage_id, outcome from opportunities"
                    )
                )


async def test_the_outcome_always_follows_the_stage(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source)
    await convert(api, site, lead_id)
    async with tamper(session, app_role):
        with pytest.raises(IntegrityError, match="fk_opportunities_stage_id"):
            async with session.begin_nested():
                await session.execute(
                    text("update opportunities set outcome = 'won', closed_at = now()")
                )
        with pytest.raises(IntegrityError, match="ck_opportunities_lost_reason"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "update opportunities set outcome = 'lost', closed_at = now(), "
                        "stage_id = (select id from opportunity_stages where kind = 'lost' limit 1)"
                    )
                )


async def test_stage_actions(api: AsyncClient, site: Site, source: str) -> None:
    lead_id = await lead(api, site, source)
    opportunity = await convert(api, site, lead_id)
    board = await ok(await call(api, "GET", site.path("/opportunities?view=board")))
    stages = {c["stage"]["name"]: c["stage"] for c in board["columns"]}
    assert [c["stage"]["kind"] for c in board["columns"]][-2:] == ["won", "lost"]
    ids = [opportunity["id"]]

    async def act(who: str = ADMIN, **body: Any) -> Any:
        return await call(
            api, "POST", site.path("/opportunities/actions"), who,
            json={"opportunity_ids": ids, **body},
        )  # fmt: skip

    moved = await ok(await act(action="move_stage", stage_id=stages["Negotiation"]["id"]))
    assert moved == {"changed": 1, "skipped": []}
    same = await ok(await act(action="move_stage", stage_id=stages["Negotiation"]["id"]))
    assert same["skipped"][0]["reason"] == "Already in this stage."
    assert (await act(action="move_stage", stage_id=stages["Booked"]["id"])).status_code == 422
    assert (await act(action="move_stage", stage_id=str(uuid.uuid4()))).status_code == 422
    assert (await act(action="close_lost")).status_code == 422  # needs a reason
    lost = await ok(await act(action="close_lost", reason="Bought elsewhere"))
    assert lost["changed"] == 1
    detail = await ok(await call(api, "GET", site.path(f"/opportunities/{ids[0]}")))
    assert (detail["outcome"], detail["lost_reason"], detail["stage_name"]) == (
        "lost", "Bought elsewhere", "Lost",
    )  # fmt: skip
    assert detail["closed_at"] is not None
    assert [h["to_stage"] for h in detail["stage_history"]] == [
        "Lost",
        "Negotiation",
        "Opportunity Created",
    ]
    # Reopening is a manager action.
    assert (await act(SALES, action="reopen")).status_code == 403
    reopened = await ok(await act(PM, action="reopen"))
    assert reopened["changed"] == 1
    back = await ok(await call(api, "GET", site.path(f"/opportunities/{ids[0]}")))
    assert (back["outcome"], back["stage_name"], back["closed_at"]) == (
        "open",
        "Opportunity Created",
        None,
    )
    nothing = await ok(await act(PM, action="reopen"))
    assert nothing["skipped"][0]["reason"] == "The opportunity is open."


async def test_assigning_and_editing_an_opportunity(
    api: AsyncClient, site: Site, source: str
) -> None:
    opportunity = await convert(api, site, await lead(api, site, source))
    me = await ok(await call(api, "GET", "/auth/me", SALES))
    path = site.path("/opportunities/actions")
    body = {"action": "assign", "opportunity_ids": [opportunity["id"]], "owner_id": me["id"]}
    assert (await call(api, "POST", path, SALES, json=body)).status_code == 403
    assert (await ok(await call(api, "POST", path, PM, json=body)))["changed"] == 1
    assert (await ok(await call(api, "POST", path, PM, json=body)))["skipped"][0][
        "reason"
    ] == "Already has this owner."
    stranger = {**body, "owner_id": str(uuid.uuid4())}
    assert (await call(api, "POST", path, PM, json=stranger)).status_code == 422
    one = site.path(f"/opportunities/{opportunity['id']}")
    version = (await ok(await call(api, "GET", one)))["version"]
    edited = await ok(
        await call(
            api, "PATCH", one, SALES,
            json={"version": version, "expected_value": "7500000.50", "unit_id": site.units["A-0102"]},
        )
    )  # fmt: skip
    assert edited["expected_value"] == "7500000.50"
    assert edited["unit_number"] == "A-0102"
    stale = await call(api, "PATCH", one, SALES, json={"version": version, "expected_value": "1"})
    assert stale.status_code == 409
    for forbidden in ({"stage_id": str(uuid.uuid4())}, {"owner_id": str(uuid.uuid4())}):
        refused = await call(api, "PATCH", one, SALES, json={"version": version + 1, **forbidden})
        assert refused.status_code == 422


async def test_opportunity_visibility_follows_leads(
    api: AsyncClient, site: Site, source: str
) -> None:
    mine = await convert(api, site, await lead(api, site, source, "+919876500001", SALES), SALES)
    await convert(api, site, await lead(api, site, source, "+919876500002", ADMIN))
    page = await ok(await call(api, "GET", site.path("/opportunities"), SALES))
    assert [o["id"] for o in page["items"]] == [mine["id"]]
    assert len((await ok(await call(api, "GET", site.path("/opportunities"), PM)))["items"]) == 2
    stats = await ok(
        await call(api, "GET", site.path("/opportunities/stats?group_by=owner"), SALES)
    )
    assert stats["total"] == 1
    other = await ok(await call(api, "GET", site.path("/opportunities"), ADMIN))
    hidden = next(o for o in other["items"] if o["id"] != mine["id"])
    assert (
        await call(api, "GET", site.path(f"/opportunities/{hidden['id']}"), SALES)
    ).status_code == 404


async def test_list_stats_and_board_agree(api: AsyncClient, site: Site, source: str) -> None:
    for i in range(3):
        await convert(
            api,
            site,
            await lead(api, site, source, f"+91987650010{i}"),
            expected_value="1000000.00",
        )
    stats = await ok(
        await call(api, "GET", site.path("/opportunities/stats?group_by=stage"), ADMIN)
    )
    assert (stats["total"], stats["total_value"]) == (3, "3000000.00")
    board = await ok(await call(api, "GET", site.path("/opportunities?view=board"), ADMIN))
    new = next(c for c in board["columns"] if c["stage"]["name"] == "Opportunity Created")
    assert new["count"] == 3
    assert len(new["cards"]) == 3
    by_stage = await ok(
        await call(
            api, "GET", site.path(f"/opportunities?stage_id={new['stage']['id']}&limit=2"), ADMIN
        )
    )
    assert len(by_stage["items"]) == 2
    assert by_stage["next_cursor"]
    rest = await ok(
        await call(
            api, "GET",
            site.path(f"/opportunities?stage_id={new['stage']['id']}&limit=2&cursor={by_stage['next_cursor']}"),
            ADMIN,
        )
    )  # fmt: skip
    assert len(rest["items"]) == 1
    assert rest["next_cursor"] is None
    found = await ok(await call(api, "GET", site.path("/opportunities?q=asha&outcome=open"), ADMIN))
    assert len(found["items"]) == 3


# --- site visits ------------------------------------------------------------------------------


async def test_site_visits_keep_the_lead_count_exact(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source, who=SALES)
    when = "2030-01-10T10:00:00+00:00"

    async def count() -> int:
        row = (await ok(await call(api, "GET", site.path("/leads"), ADMIN)))["items"][0]
        return int(row["site_visit_count"])

    visit = await ok(
        await call(
            api, "POST", site.path("/site-visits"), SALES,
            json={"lead_id": lead_id, "unit_id": site.units["A-0101"], "scheduled_at": when},
        ),
        201,
    )  # fmt: skip
    assert visit["status"] == "scheduled"
    assert visit["unit_number"] == "A-0101"
    assert await count() == 0
    one = site.path(f"/site-visits/{visit['id']}")
    moved = await ok(
        await call(
            api,
            "PATCH",
            one,
            SALES,
            json={"version": 1, "scheduled_at": "2030-01-11T10:00:00+00:00"},
        )
    )
    assert moved["scheduled_at"].startswith("2030-01-11")
    assert moved["version"] == 2
    assert (
        await call(api, "PATCH", one, SALES, json={"version": 1, "status": "completed"})
    ).status_code == 409
    done = await ok(
        await call(
            api,
            "PATCH",
            one,
            SALES,
            json={"version": 2, "status": "completed", "outcome_note": "Liked it"},
        )
    )
    assert done["completed_at"] is not None
    assert await count() == 1
    # A finished visit cannot change again, and an outcome and a new time are separate calls.
    assert (
        await call(api, "PATCH", one, SALES, json={"version": 3, "status": "cancelled"})
    ).status_code == 409
    assert (
        await call(
            api, "PATCH", one, SALES, json={"version": 3, "scheduled_at": when, "status": "no_show"}
        )
    ).status_code == 422
    # The database, not the code, keeps the count: reopening or deleting a visit fixes it.
    async with tamper(session, app_role):
        await session.execute(
            text("update site_visits set status = 'scheduled', completed_at = null")
        )
    assert await count() == 0
    async with tamper(session, app_role):
        await session.execute(
            text("update site_visits set status = 'completed', completed_at = now()")
        )
    assert await count() == 1
    async with tamper(session, app_role):
        await session.execute(text("delete from site_visits"))
    assert await count() == 0


async def test_site_visit_filters_and_rules(api: AsyncClient, site: Site, source: str) -> None:
    lead_id = await lead(api, site, source, who=SALES)
    base = {"lead_id": lead_id, "scheduled_at": "2030-02-01T09:00:00+00:00"}
    first = await ok(await call(api, "POST", site.path("/site-visits"), SALES, json=base), 201)
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/site-visits/{first['id']}"),
            SALES,
            json={"version": 1, "status": "no_show"},
        )
    )
    await ok(
        await call(
            api,
            "POST",
            site.path("/site-visits"),
            SALES,
            json={**base, "scheduled_at": "2030-03-01T09:00:00+00:00"},
        ),
        201,
    )
    listing = await ok(await call(api, "GET", site.path("/site-visits?status=scheduled"), SALES))
    assert len(listing["items"]) == 1
    both = await ok(
        await call(
            api,
            "GET",
            site.path(
                f"/site-visits?lead_id={lead_id}&from=2030-01-01T00:00:00Z&to=2030-12-31T00:00:00Z"
            ),
            SALES,
        )
    )
    assert len(both["items"]) == 2
    assert (
        await call(api, "POST", site.path("/site-visits"), VIEWER, json=base)
    ).status_code == 403
    nobody = {**base, "unit_id": str(uuid.uuid4())}
    assert (
        await call(api, "POST", site.path("/site-visits"), SALES, json=nobody)
    ).status_code == 422
    # Someone who cannot see the lead cannot book a visit for it.
    assert (
        await call(api, "POST", site.path("/site-visits"), SALES2, json=base)
    ).status_code == 404


# --- cost sheets ------------------------------------------------------------------------------


async def sheet(
    api: AsyncClient, site: Site, lead_id: str, unit: str = "A-0102", who: str = ADMIN, **extra: Any
) -> Any:
    body = {"lead_id": lead_id, "unit_id": site.units[unit], **extra}
    return await call(api, "POST", site.path("/cost-sheets"), who, json=body, headers=key())


async def test_a_cost_sheet_is_built_by_the_server(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    slots = await make_slots(api, site, (1, "300000.00"), (2, None))
    created = await ok(
        await sheet(
            api, site, lead_id, parking_slot_ids=slots,
            charge_lines=[{"name": "Legal charges", "amount": "25000.00"}, {"name": "Club house", "amount": "100000.50"}],
            discount_amount="50000.00", valid_until="2030-06-30",
        ),
        201,
    )  # fmt: skip
    # 1400 x 5000 = 7,000,000 + floor rise 20,000 + view 10,000 + parking 300,000 + 125,000.50 - 50,000
    assert created["base_price"] == "7000000.00"
    assert (created["floor_rise_amount"], created["view_charge_amount"]) == ("20000.00", "10000.00")
    assert (created["parking_amount"], created["other_charges_amount"]) == (
        "300000.00",
        "125000.50",
    )
    assert created["total_amount"] == "7405000.50"
    assert created["sheet_number"] == "CS-000001"
    assert created["tower_name"] == "A"
    document = created["document"]
    assert document["total"] == "7405000.50"
    assert document["unit"] == "A A-0102"
    assert [line["label"] for line in document["lines"]][-2:] == ["Legal charges", "Club house"]
    # Nothing is reserved by a quote: the unit and the bays are as they were.
    assert await unit_status(api, site, "A-0102") == "open"
    slot = await ok(await call(api, "GET", site.path("/parking-slots")))
    assert {s["status"] for s in slot["items"]} == {"free", "separate_sale"}
    fetched = await ok(await call(api, "GET", site.path(f"/cost-sheets/{created['id']}")))
    assert fetched == created
    listed = await ok(await call(api, "GET", site.path(f"/cost-sheets?lead_id={lead_id}")))
    assert [s["id"] for s in listed["items"]] == [created["id"]]


async def test_a_quote_does_not_change_when_the_rate_does(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    quoted = await ok(await sheet(api, site, lead_id), 201)
    unit = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0102']}")))
    changed = await call(
        api, "PATCH", site.path(f"/units/{site.units['A-0102']}"), ADMIN,
        json={"version": unit["version"], "base_rate": "9000.00"},
    )  # fmt: skip
    assert changed.status_code == 200, changed.text
    again = await ok(await call(api, "GET", site.path(f"/cost-sheets/{quoted['id']}")))
    assert (again["base_price"], again["total_amount"]) == ("7000000.00", quoted["total_amount"])
    fresh = await ok(await sheet(api, site, lead_id), 201)
    assert fresh["base_price"] == "12600000.00"


async def test_cost_sheets_are_idempotent_and_refuse_bad_input(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    body = {"lead_id": lead_id, "unit_id": site.units["A-0102"], "discount_amount": "1000.00"}
    headers = key()
    first = await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=body, headers=headers)
    again = await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=body, headers=headers)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    other = {**body, "discount_amount": "2000.00"}
    clash = await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=other, headers=headers)
    assert clash.status_code == 409
    listed = await ok(await call(api, "GET", site.path("/cost-sheets")))
    assert len(listed["items"]) == 1
    assert (await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=body)).status_code == 422
    for bad in (
        {"discount_amount": "99999999.00"},  # more than the price
        {"discount_amount": "-1"},
        {"total_amount": "1.00"},  # the client never sends a total
        {"charge_lines": [{"name": "x", "amount": "0"}]},
        {"unit_id": str(uuid.uuid4())},
    ):
        refused = await call(
            api, "POST", site.path("/cost-sheets"), ADMIN, json={**body, **bad}, headers=key()
        )
        assert refused.status_code == 422, bad
    assert (await sheet(api, site, lead_id, who=VIEWER)).status_code == 403


async def test_a_cost_sheet_takes_the_longest_idempotency_key(
    api: AsyncClient, site: Site, source: str
) -> None:
    # 80 characters is the most the API accepts; with its scope and organization the stored key
    # once ran past the 100 character column and the request failed with a server error.
    lead_id = await lead(api, site, source)
    body = {"lead_id": lead_id, "unit_id": site.units["A-0102"]}
    headers = {"Idempotency-Key": "k" * 80}
    first = await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=body, headers=headers)
    again = await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=body, headers=headers)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"]
    other = {**body, "discount_amount": "2000.00"}
    clash = await call(api, "POST", site.path("/cost-sheets"), ADMIN, json=other, headers=headers)
    assert clash.status_code == 409


async def test_charge_lines_must_add_up_at_commit(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source)
    created = await ok(
        await sheet(api, site, lead_id, charge_lines=[{"name": "Legal", "amount": "10.00"}]), 201
    )
    async with tamper(session, app_role):
        await session.execute(
            text("update cost_sheets set other_charges_amount = 11 where id = :i"),
            {"i": created["id"]},
        )
        with pytest.raises(DBAPIError, match="do not match"):
            await session.execute(text("set constraints all immediate"))
        await session.rollback()


# --- bookings: creating one ---------------------------------------------------------------------


async def test_a_booking_changes_everything_together(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, "+919876500011", SALES, rating="Warm")
    opportunity = await convert(api, site, lead_id, SALES)
    await ok(await move(api, site, "hold", ["A-0102"], SALES))
    slots = await make_slots(api, site, (1, "300000.00"), (2, None))

    created = await booked(
        api, site, lead_id, "A-0102", who=SALES,
        parking_slot_ids=slots, token_amount="500000.00", discount_amount="30000.00",
        charge_lines=[{"name": "Legal", "amount": "20000.00"}],
    )  # fmt: skip
    assert created["booking_number"] == "BK-000001"
    assert created["status"] == "booked"
    # 7,000,000 + 20,000 + 10,000 + 300,000 + 20,000 - 30,000
    assert created["agreement_value"] == "7320000.00"
    assert (created["parking_amount"], created["other_charges_amount"]) == ("300000.00", "20000.00")
    assert (created["buyer_name"], created["buyer_phone"]) == ("Asha Rao", "+919876500011")
    assert created["lead_number"] == "LD-000001"
    assert created["tower_name"] == "A"
    assert created["sales_executive_name"]
    assert created["token_amount"] == "500000.00"
    assert [e["event"] for e in created["events"]] == ["created"]
    # The unit, its hold, the bays, the opportunity and the lead all moved with it.
    assert await unit_status(api, site, "A-0102") == "booked"
    held = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0102']}")))
    assert held["hold"] is None
    bays = await ok(await call(api, "GET", site.path("/parking-slots")))
    assert [s["status"] for s in bays["items"]] == ["allotted", "allotted"]
    won = await ok(await call(api, "GET", site.path(f"/opportunities/{opportunity['id']}")))
    assert (won["outcome"], won["stage_name"], won["booking"]["id"]) == (
        "won",
        "Booked",
        created["id"],
    )
    assert [h["to_stage"] for h in won["stage_history"]][:1] == ["Booked"]
    row = await lead_row(api, site, lead_id)
    assert row["rating"] == "Booked"
    listed = await ok(await call(api, "GET", site.path("/bookings"), SALES))
    assert [b["id"] for b in listed["items"]] == [created["id"]]
    assert listed["items"][0]["unit_number"] == "A-0102"


async def test_the_hold_is_released_as_converted(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source, who=SALES)
    await ok(await move(api, site, "hold", ["A-0101"], SALES))
    await booked(api, site, lead_id, "A-0101", who=SALES)
    async with tamper(session, app_role):
        released = (
            (await session.execute(text("select release_reason from unit_holds"))).scalars().all()
        )
        history = (
            await session.execute(
                text(
                    "select from_status, to_status from unit_status_history order by created_at desc limit 1"
                )
            )
        ).one()
    assert released == ["converted"]
    assert tuple(history) == ("hold", "booked")


async def test_a_hold_by_someone_else_needs_a_manager(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source, who=SALES2)
    await ok(await move(api, site, "hold", ["A-0101"], SALES))
    refused = await book(api, site, lead_id, "A-0101", who=SALES2)
    assert refused.status_code == 409
    assert "on hold" in refused.text
    assert await unit_status(api, site) == "hold"
    created = await book(api, site, lead_id, "A-0101", who=PM)
    assert created.status_code == 201


async def test_two_bookings_of_one_unit_one_wins(api: AsyncClient, site: Site, source: str) -> None:
    first = await lead(api, site, source, "+919876500021")
    second = await lead(api, site, source, "+919876500022")
    assert (await book(api, site, first)).status_code == 201
    loser = await book(api, site, second)
    assert loser.status_code == 409
    assert (await ok(await call(api, "GET", site.path("/bookings/stats?group_by=status"))))[
        "total"
    ] == 1
    assert await unit_status(api, site) == "booked"


async def test_a_retry_with_the_same_key_returns_the_first_booking(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    headers = key()
    first = await book(api, site, lead_id, headers=headers, token_amount="100.00")
    again = await book(api, site, lead_id, headers=headers, token_amount="100.00")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"]
    reused = await book(api, site, lead_id, headers=headers, token_amount="200.00")
    assert reused.status_code == 409
    listed = await ok(await call(api, "GET", site.path("/bookings")))
    assert len(listed["items"]) == 1
    nokey = await call(
        api, "POST", site.path("/bookings"), ADMIN,
        json={"unit_id": site.units["A-0102"], "lead_id": lead_id}, headers={"Idempotency-Key": ""},
    )  # fmt: skip
    assert nokey.status_code == 422
    assert (await book(api, site, lead_id, headers={"X-Other": "1"})).status_code == 422


@pytest.mark.parametrize("fail_at", ["allot_parking", "set_rating", "add_event", "finish_key"])
async def test_a_failure_at_any_step_leaves_nothing_changed(
    api: AsyncClient,
    site: Site,
    source: str,
    session: AsyncSession,
    app_role: AppRole,
    monkeypatch: pytest.MonkeyPatch,
    fail_at: str,
) -> None:
    lead_id = await lead(api, site, source, "+919876500031", SALES, rating="Warm")
    opportunity = await convert(api, site, lead_id, SALES)
    await ok(await move(api, site, "hold", ["A-0101"], SALES))
    slots = await make_slots(api, site, (1, "100.00"))

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("forced failure")

    if fail_at in {"allot_parking", "set_rating"}:
        monkeypatch.setattr(booking_module, fail_at, boom)
    else:
        monkeypatch.setattr(SalesRepository, fail_at, boom)
    response = await book(api, site, lead_id, "A-0101", who=SALES, parking_slot_ids=slots)
    assert response.status_code == 500
    await session.rollback()  # what closing the request's session does in production
    monkeypatch.undo()

    assert await unit_status(api, site) == "hold"
    assert (await lead_row(api, site, lead_id))["rating"] == "Warm"
    won = await ok(await call(api, "GET", site.path(f"/opportunities/{opportunity['id']}")))
    assert (won["outcome"], won["booking"]) == ("open", None)
    bays = await ok(await call(api, "GET", site.path("/parking-slots")))
    assert [s["status"] for s in bays["items"]] == ["separate_sale"]
    async with tamper(session, app_role):
        left = (
            await session.execute(
                text(
                    "select (select count(*) from bookings), (select count(*) from sales_counters "
                    "where kind = 'booking'), (select count(*) from unit_holds where released_at is null), "
                    "(select count(*) from idempotency_keys where key like 'sales:booking:%')"
                )
            )
        ).one()
    assert tuple(left) == (0, 0, 1, 0)
    # And the booking can be made once the fault is gone.
    assert (
        await book(api, site, lead_id, "A-0101", who=SALES, parking_slot_ids=slots)
    ).status_code == 201


async def test_a_booking_from_a_cost_sheet_copies_its_price(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    quote = await ok(
        await sheet(
            api, site, lead_id, "A-0102", discount_amount="10000.00",
            charge_lines=[{"name": "Legal", "amount": "5000.00"}],
        ),
        201,
    )  # fmt: skip
    created = await booked(api, site, lead_id, "A-0102", cost_sheet_id=quote["id"])
    assert created["agreement_value"] == quote["total_amount"] == "7025000.00"
    assert created["cost_sheet_id"] == quote["id"]
    assert [(c["name"], c["amount"]) for c in created["charge_lines"]] == [("Legal", "5000.00")]
    # A sheet for another unit or lead is refused.
    other_lead = await lead(api, site, source, "+919876500041")
    mismatched = await book(api, site, other_lead, "A-0101", cost_sheet_id=quote["id"])
    assert mismatched.status_code == 422
    assert await unit_status(api, site, "A-0101") == "open"


async def test_the_price_rules(api: AsyncClient, site: Site, source: str) -> None:
    lead_id = await lead(api, site, source)
    for bad in (
        {"discount_amount": "99999999.00"},
        {"token_amount": "99999999.00"},
        {"token_amount": "-1"},
        {"agreement_value": "1.00"},
        {"parking_slot_ids": [str(uuid.uuid4())]},
    ):
        refused = await book(api, site, lead_id, **bad)
        assert refused.status_code == 422, bad
    assert await unit_status(api, site) == "open"  # nothing stuck behind a refusal
    ok_ = await book(api, site, lead_id, token_amount="5000000.00")
    assert ok_.status_code == 201  # the token may equal the agreement value


async def test_who_may_book(api: AsyncClient, site: Site, source: str) -> None:
    lead_id = await lead(api, site, source, who=SALES)
    assert (await book(api, site, lead_id, who=VIEWER)).status_code == 403
    sales_two = await book(api, site, lead_id, who=SALES2)
    assert sales_two.status_code == 404  # cannot see the lead
    me = await ok(await call(api, "GET", "/auth/me", SALES2))
    other = await book(api, site, lead_id, who=SALES, sales_executive_id=me["id"])
    assert other.status_code == 403  # choosing the executive is a manager action
    assigned = await book(api, site, lead_id, who=PM, sales_executive_id=me["id"])
    assert assigned.status_code == 201
    assert (await ok(assigned, 201))["sales_executive_id"] == me["id"]


async def test_a_booking_without_an_opportunity_and_for_a_lost_one(
    api: AsyncClient, site: Site, source: str
) -> None:
    plain = await lead(api, site, source, "+919876500051")
    created = await booked(api, site, plain, "A-0101")
    assert created["opportunity_id"] is None
    lost_lead = await lead(api, site, source, "+919876500052")
    opportunity = await convert(api, site, lost_lead)
    await ok(
        await call(
            api, "POST", site.path("/opportunities/actions"), ADMIN,
            json={"action": "close_lost", "opportunity_ids": [opportunity["id"]], "reason": "No budget"},
        )
    )  # fmt: skip
    refused = await book(api, site, lost_lead, "A-0102")
    assert refused.status_code == 409
    assert "lost" in refused.text
    assert await unit_status(api, site, "A-0102") == "open"


# --- bookings: actions --------------------------------------------------------------------------


async def test_register_and_what_cannot_follow(api: AsyncClient, site: Site, source: str) -> None:
    created = await booked(api, site, await lead(api, site, source))
    base = {"booking_id": created["id"], "version": created["version"]}
    assert (
        await action(api, site, SALES, action="register", registered_on="2030-05-01", **base)
    ).status_code == 403
    assert (await action(api, site, action="register", **base)).status_code == 422
    done = await ok(
        await action(api, site, PM, action="register", registered_on="2030-05-01", **base)
    )
    assert (done["status"], done["registered_on"]) == ("registered", "2030-05-01")
    assert await unit_status(api, site) == "registered"
    assert [e["event"] for e in done["events"]] == ["registered", "created"]
    again = await action(
        api,
        site,
        action="register",
        registered_on="2030-05-02",
        booking_id=created["id"],
        version=done["version"],
    )
    assert again.status_code == 409
    cancel = await action(
        api,
        site,
        action="cancel",
        reason="Changed mind",
        booking_id=created["id"],
        version=done["version"],
    )
    assert cancel.status_code == 409
    assert "registered" in cancel.text
    reprice = await action(
        api,
        site,
        action="reprice",
        discount_amount="1.00",
        booking_id=created["id"],
        version=done["version"],
    )
    assert reprice.status_code == 409


async def test_cancelling_puts_everything_back(api: AsyncClient, site: Site, source: str) -> None:
    lead_id = await lead(api, site, source, "+919876500061", rating="Hot")
    opportunity = await convert(api, site, lead_id)
    negotiate = next(
        c["stage"]
        for c in (await ok(await call(api, "GET", site.path("/opportunities?view=board"))))[
            "columns"
        ]
        if c["stage"]["name"] == "Negotiation"
    )
    await ok(
        await call(
            api, "POST", site.path("/opportunities/actions"), ADMIN,
            json={"action": "move_stage", "opportunity_ids": [opportunity["id"]], "stage_id": negotiate["id"]},
        )
    )  # fmt: skip
    slots = await make_slots(api, site, (1, "100.00"))
    created = await booked(api, site, lead_id, "A-0101", parking_slot_ids=slots)
    assert (await lead_row(api, site, lead_id))["rating"] == "Booked"

    stale = await action(
        api, site, PM, action="cancel", reason="x", booking_id=created["id"], version=99
    )
    assert stale.status_code == 409
    assert (
        await action(
            api, site, SALES, action="cancel", reason="x", booking_id=created["id"], version=1
        )
    ).status_code == 403
    cancelled = await ok(
        await action(
            api,
            site,
            PM,
            action="cancel",
            reason="Loan refused",
            booking_id=created["id"],
            version=created["version"],
        )
    )
    assert (cancelled["status"], cancelled["cancel_reason"]) == ("cancelled", "Loan refused")
    assert [e["event"] for e in cancelled["events"]] == ["cancelled", "created"]
    assert await unit_status(api, site) == "open"
    bays = await ok(await call(api, "GET", site.path("/parking-slots")))
    assert [s["status"] for s in bays["items"]] == ["free"]
    back = await ok(await call(api, "GET", site.path(f"/opportunities/{opportunity['id']}")))
    assert (back["outcome"], back["stage_name"], back["closed_at"]) == ("open", "Negotiation", None)
    assert (await lead_row(api, site, lead_id))["rating"] == "Hot"
    inventory = await ok(
        await call(api, "GET", site.path(f"/units/{site.units['A-0101']}?include=history"))
    )
    assert [h["to_status"] for h in inventory["history"]][:2] == ["open", "booked"]
    again = await action(
        api,
        site,
        PM,
        action="cancel",
        reason="x",
        booking_id=created["id"],
        version=cancelled["version"],
    )
    assert again.status_code == 409
    # The unit can be booked again, by the same person or another, and numbers are never reused.
    second = await booked(api, site, lead_id, "A-0101")
    assert second["booking_number"] == "BK-000002"


async def test_reassign_and_reprice_are_logged(api: AsyncClient, site: Site, source: str) -> None:
    created = await booked(
        api, site, await lead(api, site, source), "A-0102", token_amount="1000000.00",
        charge_lines=[{"name": "Legal", "amount": "10000.00"}],
    )  # fmt: skip
    me = await ok(await call(api, "GET", "/auth/me", SALES))
    base = {"booking_id": created["id"], "version": created["version"]}
    moved = await ok(
        await action(api, site, PM, action="reassign", sales_executive_id=me["id"], **base)
    )
    assert moved["sales_executive_id"] == me["id"]
    assert moved["version"] == 2
    ghost = await action(
        api,
        site,
        PM,
        action="reassign",
        sales_executive_id=str(uuid.uuid4()),
        booking_id=created["id"],
        version=2,
    )
    assert ghost.status_code == 422
    repriced = await ok(
        await action(
            api, site, PM, action="reprice", discount_amount="70000.00",
            charge_lines=[{"name": "Legal", "amount": "20000.00"}, {"name": "Club", "amount": "5000.00"}],
            booking_id=created["id"], version=2,
        )
    )  # fmt: skip
    # 7,000,000 + 20,000 + 10,000 + 25,000 - 70,000
    assert repriced["agreement_value"] == "6985000.00"
    assert repriced["other_charges_amount"] == "25000.00"
    assert repriced["discount_amount"] == "70000.00"
    event = next(e for e in repriced["events"] if e["event"] == "repriced")
    assert event["detail"]["old"]["agreement_value"] == "7040000.00"
    assert event["detail"]["new"]["agreement_value"] == "6985000.00"
    assert [(c["name"], c["amount"]) for c in repriced["charge_lines"]] == [
        ("Legal", "20000.00"),
        ("Club", "5000.00"),
    ]
    tiny = await action(
        api,
        site,
        PM,
        action="reprice",
        discount_amount="6100000.00",
        booking_id=created["id"],
        version=repriced["version"],
    )
    assert tiny.status_code == 422
    assert "token" in tiny.text  # the token would exceed the new value


# --- bookings: reads and rules ------------------------------------------------------------------


async def test_booking_lists_stats_and_visibility(
    api: AsyncClient, site: Site, source: str
) -> None:
    mine_lead = await lead(api, site, source, "+919876500071", SALES)
    mine = await ok(await book(api, site, mine_lead, "A-0101", who=SALES), 201)
    their_lead = await lead(api, site, source, "+919876500072")
    theirs = await ok(await book(api, site, their_lead, "A-0102"), 201)
    only_mine = await ok(await call(api, "GET", site.path("/bookings"), SALES))
    assert [b["id"] for b in only_mine["items"]] == [mine["id"]]
    assert len((await ok(await call(api, "GET", site.path("/bookings"), PM)))["items"]) == 2
    hidden = await call(api, "GET", site.path(f"/bookings/{theirs['id']}"), SALES)
    assert hidden.status_code == 404
    stats = await ok(await call(api, "GET", site.path("/bookings/stats?group_by=status"), SALES))
    assert (stats["total"], stats["total_value"]) == (1, "5000000.00")
    by_tower = await ok(await call(api, "GET", site.path("/bookings/stats?group_by=tower"), PM))
    assert [(r["label"], r["count"]) for r in by_tower["rows"]] == [("A", 2)]
    by_exec = await ok(await call(api, "GET", site.path("/bookings/stats?group_by=executive"), PM))
    assert by_exec["total"] == 2
    assert by_exec["total_value"] == "12030000.00"
    query = "/bookings?q=asha&status=booked&booked_from=2020-01-01"
    assert len((await ok(await call(api, "GET", site.path(query), PM)))["items"]) == 2
    by_phone = await ok(await call(api, "GET", site.path("/bookings?q=9876500072"), PM))
    assert [b["id"] for b in by_phone["items"]] == [theirs["id"]]
    unit_path = f"/bookings?unit_id={site.units['A-0101']}"
    by_unit = await ok(await call(api, "GET", site.path(unit_path), PM))
    assert [b["id"] for b in by_unit["items"]] == [mine["id"]]
    page = await ok(await call(api, "GET", site.path("/bookings?limit=1"), PM))
    next_path = f"/bookings?limit=1&cursor={page['next_cursor']}"
    rest = await ok(await call(api, "GET", site.path(next_path), PM))
    assert {page["items"][0]["id"], rest["items"][0]["id"]} == {mine["id"], theirs["id"]}
    assert (await call(api, "GET", site.path("/bookings?cursor=junk"), PM)).status_code == 422
    assert (await call(api, "GET", site.path("/bookings"), BETA)).status_code == 404


async def test_listing_runs_a_fixed_number_of_queries(
    api: AsyncClient, site: Site, source: str, session: AsyncSession
) -> None:
    counted: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        counted.append(statement)

    sync_engine = session.bind.engine.sync_engine  # type: ignore[union-attr]

    async def queries(path: str) -> int:
        counted.clear()
        event.listen(sync_engine, "before_cursor_execute", record)
        try:
            await ok(await call(api, "GET", site.path(path), PM))
        finally:
            event.remove(sync_engine, "before_cursor_execute", record)
        return len([s for s in counted if "FROM bookings" in s or "FROM opportunities" in s])

    await booked(api, site, await lead(api, site, source, "+919876500081"), "A-0101")
    await convert(api, site, await lead(api, site, source, "+919876500082"))
    few = (await queries("/bookings?limit=100"), await queries("/opportunities?view=board"))
    for i, unit in enumerate(["A-0102", "A-0201", "A-0202", "B-0101"]):
        await booked(api, site, await lead(api, site, source, f"+91987650009{i}"), unit)
        await convert(api, site, await lead(api, site, source, f"+91987650010{i}"))
    assert (await queries("/bookings?limit=100"), await queries("/opportunities?view=board")) == few


async def test_the_database_enforces_the_booking_rules(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    created = await booked(api, site, await lead(api, site, source), "A-0101", token_amount="1.00")
    elm = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": "elm", "name": "Elm"}), 201
    )
    insert = (
        "insert into bookings (organization_id, project_id, booking_number, unit_id, lead_id, "
        "booked_on, buyer_name, base_price, status, cancelled_at, cancel_reason) "
        "select organization_id, {project}, {number}, unit_id, lead_id, current_date, 'x', 1, "
        "{status} from bookings"
    )
    checks = (
        (
            "update bookings set token_amount = agreement_value + 1",
            "ck_bookings_token_within_value",
        ),
        ("update bookings set status = 'registered'", "ck_bookings_registered"),
        (
            "update bookings set status = 'cancelled', cancelled_at = now()",
            "ck_bookings_cancelled",
        ),
        (
            "update bookings set discount_amount = base_price + 999999999",
            "ck_bookings_agreement_positive",
        ),
        (
            insert.format(project="project_id", number=90, status="'booked', null, null"),
            "uq_bookings_one_live_per_unit",
        ),
        (
            insert.format(
                project=f"'{elm['id']}'::uuid",
                number=91,
                status="'cancelled', now(), 'x'",  # not live, so only the project link can fail
            ),
            "fk_bookings_unit_id_units",
        ),
    )
    async with tamper(session, app_role):
        for statement, constraint in checks:
            with pytest.raises(IntegrityError, match=constraint):
                async with session.begin_nested():
                    await session.execute(text(statement))
    assert created["status"] == "booked"


async def test_events_and_stage_history_are_append_only(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source)
    await convert(api, site, lead_id)
    created = await booked(api, site, lead_id)
    async with tamper(session, app_role):
        for statement in (
            "update booking_events set actor_label = 'x'",
            "delete from booking_events",
            "update opportunity_stage_history set reason = 'x'",
            "delete from opportunity_stage_history",
        ):
            with pytest.raises(DBAPIError, match="append-only"):
                async with session.begin_nested():
                    await session.execute(text(statement))
        # A booking with events cannot be deleted at all: bookings are cancelled, never deleted.
        with pytest.raises(IntegrityError, match="fk_booking_events_booking_id_bookings"):
            async with session.begin_nested():
                await session.execute(
                    text("delete from bookings where id = :i"), {"i": created["id"]}
                )


async def test_audit_entries_and_privacy(
    api: AsyncClient, site: Site, source: str, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, source, "+919876500111")
    await convert(api, site, lead_id)
    created = await booked(api, site, lead_id)
    await ok(
        await action(
            api,
            site,
            PM,
            action="cancel",
            reason="Loan refused",
            booking_id=created["id"],
            version=1,
        )
    )
    async with tamper(session, app_role):
        rows = (
            await session.execute(
                text(
                    "select action, detail from audit_log where category = 'Sales' "
                    "order by created_at"
                )
            )
        ).all()
    # Compared as a set of entries: two requests in a row can share a timestamp (the clock on some
    # machines ticks slower than the requests), and audit_log has nothing else that orders them.
    assert sorted(r[0] for r in rows) == [
        "Booking cancelled",
        "Booking created",
        "Converted lead to opportunity",
    ]
    assert "9876500111" not in " ".join(r[1] for r in rows)


async def test_another_organizations_sales_data_is_invisible(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    opportunity = await convert(api, site, lead_id)
    created = await booked(api, site, lead_id)
    for path in (
        f"/opportunities/{opportunity['id']}",
        f"/bookings/{created['id']}",
        "/opportunities",
        "/bookings",
        "/cost-sheets",
        "/site-visits",
    ):
        assert (await call(api, "GET", site.path(path), BETA)).status_code == 404, path


async def test_the_sales_api_is_closed_to_the_signed_out(api: AsyncClient, site: Site) -> None:
    for method, path in (
        ("GET", "/opportunities"),
        ("GET", "/bookings"),
        ("POST", "/bookings"),
        ("POST", "/bookings/actions"),
        ("GET", "/site-visits"),
        ("POST", "/cost-sheets"),
    ):
        assert (await call(api, method, site.path(path), None)).status_code == 401, path
