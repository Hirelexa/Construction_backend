# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Parking is set up with the towers and sold as priced packages (B1, B1+B2, B2+B2 ...)."""

from collections import Counter
from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    SALES,
    VIEWER,
    Site,
    api,
    call,
    ok,
    world,
)
from tests.test_sales_api import (  # noqa: F401  (fixtures)
    book,
    key,
    lead,
    site,
    source,
    unit_status,
)
from tests.test_structure_generate import Empty, empty, generate, make_empty  # noqa: F401


async def structure(api: AsyncClient, where: Empty | Site) -> Any:
    return await ok(await call(api, "GET", where.path("/structure")))


async def price(api: AsyncClient, where: Empty | Site, code: str, amount: str, **kw: Any) -> Any:
    return await call(
        api, "POST", where.path("/parking-prices"), json={"code": code, "price": amount}, **kw
    )


# --- parking set up with a tower ---------------------------------------------------------------


async def test_a_tower_is_generated_with_its_basement_levels_and_bays(
    api: AsyncClient, empty: Empty
) -> None:
    plan = empty.tower("A", 4, 2, parking_levels=2, bays_per_level=3)
    assert await ok(await generate(api, empty, [plan]), 201) == {
        "towers": 1,
        "flats": 8,
        "parking_bays": 6,
    }
    found = await structure(api, empty)
    tower = found["towers"][0]
    assert tower["parking_levels"] == 2
    [area] = found["parking_areas"]
    assert area["name"] == "A parking"
    assert area["tower_id"] == tower["id"]
    levels = {r["level_code"]: r for r in found["parking_summary"]}
    assert sorted(levels) == ["B1", "B2"]
    assert all(r["total"] == 3 and r["free"] == 3 for r in levels.values())
    bays = await ok(await call(api, "GET", empty.path("/parking-slots?limit=50&offset=0")))
    assert sorted((b["floor"], b["bay_number"]) for b in bays["items"]) == [
        (-2, 4),
        (-2, 5),
        (-2, 6),
        (-1, 1),
        (-1, 2),
        (-1, 3),
    ]


async def test_a_tower_without_parking_creates_none(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 3, 2)]), 201)
    found = await structure(api, empty)
    assert found["towers"][0]["parking_levels"] == 0
    assert found["parking_areas"] == []
    assert found["parking_summary"] == []


async def test_bays_need_levels_and_a_name_clash_creates_nothing(
    api: AsyncClient, empty: Empty
) -> None:
    refused = await generate(api, empty, [empty.tower("A", 3, 2, bays_per_level=5)])
    assert refused.status_code == 422
    await ok(await call(api, "POST", empty.path("/parking-areas"), json={"name": "B parking"}), 201)
    clash = await generate(api, empty, [empty.tower("B", 3, 2, parking_levels=1, bays_per_level=2)])
    assert clash.status_code == 409
    found = await structure(api, empty)
    assert found["towers"] == []  # one request, one transaction


# --- the parking price list --------------------------------------------------------------------


async def test_the_parking_price_list_is_kept_per_project(api: AsyncClient, empty: Empty) -> None:
    made = await ok(await price(api, empty, "b1+b2", "450000.00"), 201)
    assert (made["code"], made["price"]) == ("B1+B2", "450000.00")
    await ok(await price(api, empty, "B1", "250000"), 201)
    assert (await price(api, empty, "B1", "1")).status_code == 409
    for bad in ("C1", "B1+", "B1+B2+B1+B2+B1", "", "B100"):
        assert (await price(api, empty, bad, "1")).status_code == 422, bad
    assert (await price(api, empty, "B2", "-5")).status_code == 422
    listed = (await structure(api, empty))["parking_prices"]
    assert [p["code"] for p in listed] == ["B1", "B1+B2"]
    changed = await ok(
        await call(
            api, "PATCH", empty.path(f"/parking-prices/{made['id']}"), json={"price": "500000.00"}
        )
    )
    assert changed["price"] == "500000.00"
    gone = await call(api, "DELETE", empty.path(f"/parking-prices/{made['id']}"))
    assert gone.status_code == 204
    assert [p["code"] for p in (await structure(api, empty))["parking_prices"]] == ["B1"]
    other = await make_empty(api, "oak")
    assert (await structure(api, other))["parking_prices"] == []


async def test_only_inventory_managers_change_the_price_list(
    api: AsyncClient, empty: Empty
) -> None:
    made = await ok(await price(api, empty, "B1", "250000"), 201)
    for who in (VIEWER, SALES):
        assert (await price(api, empty, "B2", "1", who=who)).status_code == 403, who
        path = empty.path(f"/parking-prices/{made['id']}")
        assert (await call(api, "DELETE", path, who)).status_code == 403, who


# --- booking with a package --------------------------------------------------------------------


async def add_bays(api: AsyncClient, site: Site, per_level: dict[str, int]) -> None:
    """Free car bays on the site's shared basement, by level."""
    for level, count in per_level.items():
        path = site.path(f"/parking-areas/{site.area}/levels/{level}/bays")
        await ok(await call(api, "POST", path, json={"count": count}), 201)


async def bays_of_unit(api: AsyncClient, site: Site, unit: str = "A-0101") -> list[tuple[str, int]]:
    page = await ok(await call(api, "GET", site.path("/parking-slots?limit=100&offset=0")))
    return sorted(
        (b["level_code"], b["bay_number"])
        for b in page["items"]
        if b["unit_id"] == site.units[unit]
    )


async def options(api: AsyncClient, site: Site, unit: str = "A-0101") -> dict[str, Any]:
    found = await ok(
        await call(api, "GET", site.path(f"/units/{site.units[unit]}/parking-options"))
    )
    return {o["code"]: o for o in found}


async def test_a_booking_takes_the_package_price_from_the_list(
    api: AsyncClient, site: Site, source: str
) -> None:
    option = await ok(await price(api, site, "B1+B2", "300000.00"), 201)
    await add_bays(api, site, {"B1": 2, "B2": 2})
    lead_id = await lead(api, site, source, "+919876500301")
    created = await ok(
        await book(api, site, lead_id, cost={"parking_option_id": option["id"]}, headers=key()),
        201,
    )
    assert created["charge_lines"][0]["amount"] == "300000.00"
    assert created["agreement_value"] == "5300000.00"  # 1,000 sq ft at 5,000 plus the package
    assert created["parking_type"] == "package"
    assert created["parking_level"] == "B1+B2"
    assert created["parking_slots"] == 2
    assert created["charge_lines"][0]["name"] == "Car parking (B1 + B2, 2 slots)"
    # The price is read when the booking is made, so a later change does not move this booking.
    await ok(
        await call(
            api, "PATCH", site.path(f"/parking-prices/{option['id']}"), json={"price": "1.00"}
        )
    )
    again = await ok(await call(api, "GET", site.path(f"/bookings/{created['id']}")))
    assert again["agreement_value"] == "5300000.00"


async def test_a_booking_refuses_a_package_it_cannot_price(
    api: AsyncClient, site: Site, source: str
) -> None:
    option = await ok(await price(api, site, "B1", "250000"), 201)
    lead_id = await lead(api, site, source, "+919876500302")
    for cost in (
        {"parking_option_id": "00000000-0000-0000-0000-0000000000aa"},
        {
            "parking_option_id": option["id"],
            "parking": {"type": "open", "slots": 1, "amount": "1000.00"},
        },
    ):
        refused = await book(api, site, lead_id, cost=cost, headers=key())
        assert refused.status_code == 422, refused.text
        assert await unit_status(api, site) == "open"


# --- parking for a tower that already exists ---------------------------------------------------


async def tower_id(api: AsyncClient, where: Empty | Site, name: str = "A") -> str:
    found = await structure(api, where)
    return str(next(t["id"] for t in found["towers"] if t["name"] == name))


async def set_parking(
    api: AsyncClient, where: Empty | Site, tower: str, levels: list[int], who: str | None = ADMIN
) -> Any:
    return await call(
        api, "PUT", where.path(f"/towers/{tower}/parking"), who, json={"levels": levels}
    )


async def test_an_existing_tower_gets_its_parking_in_one_call(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 3, 2)]), 201)
    tower = await tower_id(api, empty)
    done = await ok(await set_parking(api, empty, tower, [3, 2]))
    assert done["bays_added"] == 5
    assert done["tower"]["parking_levels"] == 2
    found = await structure(api, empty)
    [area] = found["parking_areas"]
    assert (area["name"], area["tower_id"]) == ("A parking", tower)
    levels = {r["level_code"]: r["total"] for r in found["parking_summary"]}
    assert levels == {"B1": 3, "B2": 2}


async def test_asking_again_adds_only_what_is_missing(api: AsyncClient, empty: Empty) -> None:
    await ok(
        await generate(api, empty, [empty.tower("A", 3, 2, parking_levels=1, bays_per_level=2)]),
        201,
    )
    tower = await tower_id(api, empty)
    same = await ok(await set_parking(api, empty, tower, [2]))
    assert same["bays_added"] == 0
    more = await ok(await set_parking(api, empty, tower, [4, 1, 0]))
    assert more["bays_added"] == 3  # two more on B1 and one on B2; B3 stays empty
    assert more["tower"]["parking_levels"] == 3
    found = await structure(api, empty)
    assert len(found["parking_areas"]) == 1
    levels = {r["level_code"]: r["total"] for r in found["parking_summary"]}
    assert levels == {"B1": 4, "B2": 1}
    bays = await ok(await call(api, "GET", empty.path("/parking-slots?limit=50&offset=0")))
    numbers = sorted(b["bay_number"] for b in bays["items"])
    assert numbers == [1, 2, 3, 4, 5]  # numbers carry on, none repeat


async def test_bays_and_levels_are_never_taken_away(api: AsyncClient, empty: Empty) -> None:
    await ok(
        await generate(api, empty, [empty.tower("A", 3, 2, parking_levels=2, bays_per_level=3)]),
        201,
    )
    tower = await tower_id(api, empty)
    fewer_bays = await set_parking(api, empty, tower, [2, 3])
    assert fewer_bays.status_code == 422
    assert "B1" in fewer_bays.text
    fewer_levels = await set_parking(api, empty, tower, [3])
    assert fewer_levels.status_code == 422
    found = await structure(api, empty)
    assert {r["level_code"]: r["total"] for r in found["parking_summary"]} == {"B1": 3, "B2": 3}


async def test_it_takes_over_an_unattached_area_with_the_towers_name(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 3, 2)]), 201)
    await ok(await call(api, "POST", empty.path("/parking-areas"), json={"name": "A parking"}), 201)
    tower = await tower_id(api, empty)
    await ok(await set_parking(api, empty, tower, [2]))
    [area] = (await structure(api, empty))["parking_areas"]
    assert area["tower_id"] == tower


async def test_the_parking_request_is_checked_and_permissioned(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 3, 2)]), 201)
    tower = await tower_id(api, empty)
    for bad in ([], [-1], [501], [1] * 11, [500, 500, 500, 500, 1]):
        assert (await set_parking(api, empty, tower, bad)).status_code == 422, bad
    unknown = await set_parking(api, empty, "00000000-0000-0000-0000-0000000000aa", [1])
    assert unknown.status_code == 404
    for who in (VIEWER, SALES):
        assert (await set_parking(api, empty, tower, [1], who)).status_code == 403, who
    other = await make_empty(api, "oak")
    assert (await set_parking(api, other, tower, [1])).status_code == 404


# --- the layout of each level ------------------------------------------------------------------


async def parked(api: AsyncClient, empty: Empty, levels: list[int]) -> tuple[str, str]:
    """A tower with parking: its id and its parking area's id."""
    await ok(await generate(api, empty, [empty.tower("A", 3, 2)]), 201)
    tower = await tower_id(api, empty)
    await ok(await set_parking(api, empty, tower, levels))
    [area] = (await structure(api, empty))["parking_areas"]
    return tower, str(area["id"])


async def bays_of(api: AsyncClient, empty: Empty) -> list[Any]:
    page = await ok(await call(api, "GET", empty.path("/parking-slots?limit=100&offset=0")))
    return list(page["items"])


async def test_each_level_saves_its_own_layout(api: AsyncClient, empty: Empty) -> None:
    _, area = await parked(api, empty, [4, 4])
    assert (await structure(api, empty))["parking_areas"][0]["layout"] == {}
    path = empty.path(f"/parking-areas/{area}/levels/B1/layout")
    saved = await ok(await call(api, "PUT", path, json={"bays_per_row": 2, "driveway_after": 1}))
    assert saved["layout"] == {"B1": {"bays_per_row": 2, "driveway_after": 1}}
    other = empty.path(f"/parking-areas/{area}/levels/B2/layout")
    await ok(await call(api, "PUT", other, json={"bays_per_row": 4}))
    layout = (await structure(api, empty))["parking_areas"][0]["layout"]
    assert layout == {
        "B1": {"bays_per_row": 2, "driveway_after": 1},
        "B2": {"bays_per_row": 4, "driveway_after": 0},
    }
    again = await ok(await call(api, "PUT", path, json={"bays_per_row": 3, "driveway_after": 0}))
    assert again["layout"]["B1"] == {"bays_per_row": 3, "driveway_after": 0}
    assert again["layout"]["B2"]["bays_per_row"] == 4


async def test_a_layout_is_checked_and_needs_a_level_the_tower_has(
    api: AsyncClient, empty: Empty
) -> None:
    _, area = await parked(api, empty, [4, 4])
    base = f"/parking-areas/{area}/levels"
    for bad in (
        {"bays_per_row": 0},
        {"bays_per_row": 51},
        {"bays_per_row": 2, "driveway_after": -1},
    ):
        response = await call(api, "PUT", empty.path(f"{base}/B1/layout"), json=bad)
        assert response.status_code == 422, bad
    extra = {"bays_per_row": 2, "colour": "red"}
    assert (await call(api, "PUT", empty.path(f"{base}/B1/layout"), json=extra)).status_code == 422
    good = {"bays_per_row": 2}
    assert (await call(api, "PUT", empty.path(f"{base}/B3/layout"), json=good)).status_code == 422
    assert (await call(api, "PUT", empty.path(f"{base}/X1/layout"), json=good)).status_code == 422
    missing = empty.path("/parking-areas/00000000-0000-0000-0000-0000000000aa/levels/B1/layout")
    assert (await call(api, "PUT", missing, json=good)).status_code == 404
    for who in (VIEWER, SALES):
        response = await call(api, "PUT", empty.path(f"{base}/B1/layout"), who, json=good)
        assert response.status_code == 403, who
    other = await make_empty(api, "oak")
    assert (await call(api, "PUT", other.path(f"{base}/B1/layout"), json=good)).status_code == 404


async def test_bays_are_added_to_one_level_and_numbered_on(api: AsyncClient, empty: Empty) -> None:
    _, area = await parked(api, empty, [2, 2])
    path = empty.path(f"/parking-areas/{area}/levels/B1/bays")
    assert await ok(await call(api, "POST", path, json={"count": 3}), 201) == {"added": 3}
    await ok(await call(api, "POST", path, json={"count": 1, "vehicle_type": "bike"}), 201)
    bays = await bays_of(api, empty)
    b1 = sorted((b["bay_number"], b["vehicle_type"]) for b in bays if b["level_code"] == "B1")
    assert b1 == [(1, "car"), (2, "car"), (5, "car"), (6, "car"), (7, "car"), (8, "bike")]
    assert all(b["floor"] == -1 for b in bays if b["level_code"] == "B1")
    summary = {
        r["level_code"]: r["total"] for r in (await structure(api, empty))["parking_summary"]
    }
    assert summary == {"B1": 6, "B2": 2}


async def test_adding_bays_is_checked(api: AsyncClient, empty: Empty) -> None:
    _, area = await parked(api, empty, [2])
    base = f"/parking-areas/{area}/levels"
    for bad in ({"count": 0}, {"count": 201}, {"count": 1, "vehicle_type": "boat"}):
        assert (await call(api, "POST", empty.path(f"{base}/B1/bays"), json=bad)).status_code == 422
    assert (
        await call(api, "POST", empty.path(f"{base}/B2/bays"), json={"count": 1})
    ).status_code == 422
    for who in (VIEWER, SALES):
        response = await call(api, "POST", empty.path(f"{base}/B1/bays"), who, json={"count": 1})
        assert response.status_code == 403, who
    assert len(await bays_of(api, empty)) == 2


async def test_only_a_free_bay_can_be_removed(api: AsyncClient, empty: Empty) -> None:
    _, area = await parked(api, empty, [3])
    free, offered, held = await bays_of(api, empty)
    offered = await ok(
        await call(
            api,
            "PATCH",
            empty.path(f"/parking-slots/{offered['id']}"),
            json={"version": offered["version"], "status": "separate_sale", "sale_price": "1.00"},
        )
    )
    assert offered["status"] == "separate_sale"
    refused = await call(api, "DELETE", empty.path(f"/parking-slots/{offered['id']}"))
    assert refused.status_code == 409
    assert "separate sale" in refused.text
    for who in (VIEWER, SALES):
        assert (
            await call(api, "DELETE", empty.path(f"/parking-slots/{free['id']}"), who)
        ).status_code == 403
    assert (
        await call(api, "DELETE", empty.path(f"/parking-slots/{free['id']}"))
    ).status_code == 204
    assert (
        await call(api, "DELETE", empty.path(f"/parking-slots/{free['id']}"))
    ).status_code == 404
    assert sorted(b["id"] for b in await bays_of(api, empty)) == sorted([offered["id"], held["id"]])
    other = await make_empty(api, "oak")
    gone = await call(api, "DELETE", other.path(f"/parking-slots/{held['id']}"))
    assert gone.status_code == 404
    del area


async def test_a_bay_can_be_a_bike_bay_and_have_a_size(api: AsyncClient, empty: Empty) -> None:
    await parked(api, empty, [2])
    first, _ = await bays_of(api, empty)
    path = empty.path(f"/parking-slots/{first['id']}/details")
    body = {"version": first["version"], "vehicle_type": "bike", "size_label": " 9 x 18 ft "}
    changed = await ok(await call(api, "PATCH", path, json=body))
    assert (changed["vehicle_type"], changed["size_label"]) == ("bike", "9 x 18 ft")
    assert changed["version"] == first["version"] + 1
    cleared = {"version": changed["version"], "size_label": None}
    assert (await ok(await call(api, "PATCH", path, json=cleared)))["size_label"] is None
    stale = await call(api, "PATCH", path, json={"version": 1, "vehicle_type": "car"})
    assert stale.status_code == 409
    for bad in ({"version": 99}, {"version": 99, "vehicle_type": "boat"}, {"version": 99, "x": 1}):
        assert (await call(api, "PATCH", path, json=bad)).status_code == 422, bad
    for who in (VIEWER, SALES):
        assert (await call(api, "PATCH", path, who, json=body)).status_code == 403, who


async def test_an_allotted_bay_keeps_its_vehicle_type(api: AsyncClient, site: Site) -> None:
    area = (await structure(api, site))["parking_areas"][0]["id"]
    made = await ok(
        await call(
            api,
            "POST",
            site.path("/parking-slots"),
            json={"area_id": area, "bay_number": 9001},
        ),
        201,
    )
    unit = (await ok(await call(api, "GET", site.path("/units?limit=1&offset=0"))))["items"][0]
    held = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{made['id']}"),
            json={"version": made["version"], "status": "allotted", "unit_id": unit["id"]},
        )
    )
    path = site.path(f"/parking-slots/{made['id']}/details")
    refused = await call(
        api, "PATCH", path, json={"version": held["version"], "vehicle_type": "bike"}
    )
    assert refused.status_code == 409
    sized = {"version": held["version"], "size_label": "8 x 16 ft"}
    assert (await ok(await call(api, "PATCH", path, json=sized)))["size_label"] == "8 x 16 ft"
    gone = await call(api, "DELETE", site.path(f"/parking-slots/{made['id']}"))
    assert gone.status_code == 409
    assert "allotted" in gone.text


async def test_the_options_say_which_packages_have_free_bays(api: AsyncClient, site: Site) -> None:
    for code, amount in (
        ("B1", "250000"),
        ("B2", "200000"),
        ("B1+B2", "400000"),
        ("B1+B1", "480000"),
    ):
        await ok(await price(api, site, code, amount), 201)
    await add_bays(api, site, {"B1": 1, "B2": 3})
    found = await options(api, site)
    assert sorted(found) == ["B1", "B1+B1", "B1+B2", "B2"]
    assert found["B1"]["available"]
    assert found["B1+B2"]["available"]
    assert found["B2"]["price"] == "200000.00"
    assert found["B1+B2"]["needs"] == [
        {"level": "B1", "needed": 1, "free": 1},
        {"level": "B2", "needed": 1, "free": 3},
    ]
    short = found["B1+B1"]
    assert not short["available"]
    assert short["needs"] == [{"level": "B1", "needed": 2, "free": 1}]
    assert short["reason"] == "B1: needs 2, 1 free"
    assert found["B1"]["reason"] is None


async def test_a_level_with_no_bays_makes_its_packages_unavailable(
    api: AsyncClient, site: Site
) -> None:
    await ok(await price(api, site, "B2", "200000"), 201)
    assert (await options(api, site))["B2"]["reason"] == "B2: none free"
    other = await make_empty(api, "oak")
    gone = await call(api, "GET", other.path(f"/units/{site.units['A-0101']}/parking-options"))
    assert gone.status_code == 404


async def test_the_options_follow_the_flats_own_tower(api: AsyncClient, empty: Empty) -> None:
    await ok(await price(api, empty, "B1", "250000"), 201)
    towers = [empty.tower("A", 2, 1), empty.tower("B", 2, 1)]
    await ok(await generate(api, empty, towers), 201)
    a = await tower_id(api, empty, "A")
    await ok(await set_parking(api, empty, a, [2]))
    grid = await ok(await call(api, "GET", empty.path("/units?view=grid&limit=50&offset=0")))
    units = {u["number"]: u["id"] for u in grid["items"]}

    async def has_bay(number: str) -> bool:
        path = empty.path(f"/units/{units[number]}/parking-options")
        return bool((await ok(await call(api, "GET", path)))[0]["available"])

    assert await has_bay("A-0101")
    # Tower B has no parking of its own, and the only basement is Tower A's: not shared.
    assert not await has_bay("B-0101")


async def test_a_package_booking_allots_the_lowest_free_bay_on_each_level(
    api: AsyncClient, site: Site, source: str
) -> None:
    option = await ok(await price(api, site, "B1+B2", "300000.00"), 201)
    await add_bays(api, site, {"B1": 2, "B2": 2})
    lead_id = await lead(api, site, source, "+919876500311")
    await ok(await book(api, site, lead_id, cost={"parking_option_id": option["id"]}), 201)
    assert await bays_of_unit(api, site) == [("B1", 1), ("B2", 3)]
    found = await options(api, site, "A-0102")
    assert found["B1+B2"]["needs"] == [
        {"level": "B1", "needed": 1, "free": 1},
        {"level": "B2", "needed": 1, "free": 1},
    ]


async def test_a_package_booking_is_refused_whole_when_a_level_is_short(
    api: AsyncClient, site: Site, source: str
) -> None:
    option = await ok(await price(api, site, "B1+B1", "480000"), 201)
    await add_bays(api, site, {"B1": 1})
    lead_id = await lead(api, site, source, "+919876500312")
    refused = await book(api, site, lead_id, cost={"parking_option_id": option["id"]})
    assert refused.status_code == 409, refused.text
    assert "Not enough free parking on B1" in refused.text
    assert await unit_status(api, site) == "open"
    assert await bays_of_unit(api, site) == []
    assert (await options(api, site))["B1+B1"]["needs"][0]["free"] == 1


async def test_two_bookings_cannot_take_the_same_last_bay(
    api: AsyncClient, site: Site, source: str
) -> None:
    option = await ok(await price(api, site, "B1", "250000"), 201)
    await add_bays(api, site, {"B1": 1})
    first = await lead(api, site, source, "+919876500313")
    second = await lead(api, site, source, "+919876500314")
    cost = {"parking_option_id": option["id"]}
    await ok(await book(api, site, first, cost=cost), 201)
    late = await book(api, site, second, "A-0102", cost=cost, headers=key())
    assert late.status_code == 409, late.text
    assert await unit_status(api, site, "A-0102") == "open"
    assert len(await bays_of_unit(api, site)) == 1


async def test_only_people_who_can_see_inventory_read_the_options(
    api: AsyncClient, site: Site
) -> None:
    path = site.path(f"/units/{site.units['A-0101']}/parking-options")
    assert (await call(api, "GET", path, VIEWER)).status_code == 200
    assert (await call(api, "GET", path, None)).status_code == 401


# --- bays made from the number of flats --------------------------------------------------------


async def bays_from_flats(
    api: AsyncClient,
    where: Empty | Site,
    tower: str,
    who: str | None = ADMIN,
    **body: Any,
) -> Any:
    return await call(
        api, "POST", where.path(f"/towers/{tower}/parking-from-flats"), who, json=body
    )


async def test_a_tower_gets_a_bay_per_flat_and_half_as_many_again_for_sale(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 5, 4)]), 201)  # 20 flats
    tower = await tower_id(api, empty)
    await price(api, empty, "B1", "100000.00")
    seen = await ok(
        await bays_from_flats(api, empty, tower, levels=2, extra_price="40000.00", preview=True)
    )
    assert (seen["flats"], seen["included_added"], seen["extra_added"]) == (20, 20, 10)
    assert seen["applied"] is False
    assert seen["unpriced_levels"] == ["B2"]  # only B1 has a common price listed
    assert (await structure(api, empty))["parking_areas"] == []  # a preview writes nothing

    done = await ok(await bays_from_flats(api, empty, tower, levels=2, extra_price="40000.00"))
    assert done["applied"] is True
    assert done["tower"]["parking_levels"] == 2
    bays = await bays_of(api, empty)
    assert len(bays) == 30
    assert sum(b["status"] == "free" for b in bays) == 20
    for_sale = [b for b in bays if b["status"] == "separate_sale"]
    assert len(for_sale) == 10
    assert {b["sale_price"] for b in for_sale} == {"40000.00"}
    assert {b["level_code"] for b in bays} == {"B1", "B2"}
    assert sorted(b["bay_number"] for b in bays) == list(range(1, 31))
    per_level = Counter(b["level_code"] for b in bays)
    assert per_level["B1"] == per_level["B2"] == 15

    # Asking again creates nothing more, and a smaller ratio never removes bays.
    again = await ok(await bays_from_flats(api, empty, tower, levels=2, extra_price="40000.00"))
    assert (again["included_added"], again["extra_added"], again["applied"]) == (0, 0, False)
    fewer = await ok(await bays_from_flats(api, empty, tower, extra_percent=0))
    assert fewer["included_added"] == fewer["extra_added"] == 0
    assert len(await bays_of(api, empty)) == 30
    # Two bays a flat adds the missing included bays only.
    more = await ok(await bays_from_flats(api, empty, tower, bays_per_flat=2, extra_percent=0))
    assert (more["included_added"], more["extra_added"]) == (20, 0)


async def test_bays_from_flats_is_checked_and_permissioned(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 3, 2)]), 201)
    tower = await tower_id(api, empty)
    for bad in (
        {"bays_per_flat": 0},
        {"bays_per_flat": 5},
        {"extra_percent": -1},
        {"extra_percent": 201},
        {"levels": 0},
        {"levels": 11},
        {"extra_price": "-1"},
        {"surprise": 1},
    ):
        assert (await bays_from_flats(api, empty, tower, **bad)).status_code == 422, bad
    for who in (VIEWER, SALES):
        assert (await bays_from_flats(api, empty, tower, who)).status_code == 403, who
    unknown = await bays_from_flats(api, empty, "00000000-0000-0000-0000-0000000000aa")
    assert unknown.status_code == 404
    other = await make_empty(api, "oak")
    assert (await bays_from_flats(api, other, tower)).status_code == 404
    # Levels cannot be taken away, and a tower with parking levels keeps them.
    await ok(await set_parking(api, empty, tower, [1, 1]))
    assert (await bays_from_flats(api, empty, tower, levels=1)).status_code == 422
    kept = await ok(await bays_from_flats(api, empty, tower))
    assert kept["levels"] == 2


async def test_a_tower_with_no_flats_has_nothing_to_size(api: AsyncClient, empty: Empty) -> None:
    made = await ok(
        await call(
            api,
            "POST",
            empty.path("/towers"),
            json={"name": "Z", "floors": 3, "kind": "tower"},
        ),
        201,
    )
    refused = await bays_from_flats(api, empty, made["id"])
    assert refused.status_code == 422
    assert "no flats" in refused.text


async def test_a_picked_bay_with_the_flat_costs_the_common_price_and_a_sale_bay_its_own(
    api: AsyncClient, site: Site, source: str
) -> None:
    await price(api, site, "B1", "100000.00")
    await add_bays(api, site, {"B1": 2})
    page = await ok(await call(api, "GET", site.path("/parking-slots?limit=100&offset=0")))
    free_bay, sale_bay = [b for b in page["items"] if b["level_code"] == "B1"][:2]
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{sale_bay['id']}"),
            json={
                "status": "separate_sale",
                "sale_price": "25000.00",
                "version": sale_bay["version"],
            },
        )
    )
    path = site.path(f"/units/{site.units['A-0101']}/parking-bays")
    listed = await ok(await call(api, "GET", path))
    assert {(b["id"], b["for_sale"], b["charge"]) for b in listed} == {
        (free_bay["id"], False, "100000.00"),
        (sale_bay["id"], True, "25000.00"),
    }
    assert (await call(api, "GET", path, VIEWER)).status_code == 200
    lead_id = await lead(api, site, source, "+919876500302")
    created = await ok(
        await book(api, site, lead_id, parking_slot_ids=[free_bay["id"], sale_bay["id"]]), 201
    )
    assert created["parking_amount"] == "125000.00"
    assert created["agreement_value"] == "5125000.00"
