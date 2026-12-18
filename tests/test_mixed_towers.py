# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""A tower can mix flat types by floor, and a building can be a clubhouse with no flats."""

from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    SALES,
    VIEWER,
    api,
    call,
    ok,
    world,
)
from tests.test_structure_generate import (  # noqa: F401  (fixtures)
    Empty,
    empty,
    generate,
    make_empty,
    nothing_was_created,
    numbers,
)


def flat(kind: str, carpet: str, saleable: str, rate: str = "6000.00") -> Any:
    return {
        "unit_type_id": kind,
        "carpet_area": carpet,
        "saleable_area": saleable,
        "base_rate": rate,
    }


async def three_bhk(api: AsyncClient, where: Empty) -> str:
    made = await ok(
        await call(
            api,
            "POST",
            where.path("/unit-types"),
            json={"name": "3 BHK", "bedrooms": 3},
        ),
        201,
    )
    return str(made["id"])


def mixed(where: Empty, three: str, **extra: Any) -> Any:
    big = flat(three, "1200.00", "1500.00", "6500.00")
    small = flat(where.unit_type, "800.00", "1000.00")
    return {
        "name": "A",
        "floors": 4,
        "floor_groups": [
            {"from_floor": 1, "to_floor": 2, "flats": [big, small, small]},
            {"from_floor": 3, "to_floor": 4, "flats": [big]},
        ],
        **extra,
    }


async def flats_of(api: AsyncClient, where: Empty) -> dict[str, Any]:
    page = await ok(await call(api, "GET", where.path("/units?view=full&limit=100&offset=0")))
    return {u["number"]: u for u in page["items"]}


async def structure(api: AsyncClient, where: Empty) -> Any:
    return await ok(await call(api, "GET", where.path("/structure")))


# --- a mix of flat types -----------------------------------------------------------------------


async def test_floor_groups_make_each_flat_with_its_own_type_areas_and_rate(
    api: AsyncClient, empty: Empty
) -> None:
    three = await three_bhk(api, empty)
    done = await ok(await generate(api, empty, [mixed(empty, three)]), 201)
    assert done == {"towers": 1, "flats": 8}
    flats = await flats_of(api, empty)
    assert sorted(flats) == [
        "A-0101",
        "A-0102",
        "A-0103",
        "A-0201",
        "A-0202",
        "A-0203",
        "A-0301",
        "A-0401",
    ]
    big, small = flats["A-0101"], flats["A-0102"]
    assert (big["unit_type_id"], big["carpet_area"], big["saleable_area"]) == (
        three,
        "1200.00",
        "1500.00",
    )
    assert big["base_rate"] == "6500.00"
    assert (small["unit_type_id"], small["carpet_area"], small["base_rate"]) == (
        empty.unit_type,
        "800.00",
        "6000.00",
    )
    assert flats["A-0301"]["unit_type_id"] == three
    assert flats["A-0301"]["position"] == 1
    assert all(u["status"] == "not_released" for u in flats.values())


async def test_groups_can_be_given_in_any_order(api: AsyncClient, empty: Empty) -> None:
    three = await three_bhk(api, empty)
    plan = mixed(empty, three)
    plan["floor_groups"].reverse()
    assert (await ok(await generate(api, empty, [plan]), 201))["flats"] == 8


async def test_every_floor_must_be_in_exactly_one_group(api: AsyncClient, empty: Empty) -> None:
    three = await three_bhk(api, empty)
    one = [flat(three, "1200.00", "1500.00")]

    def groups(*spans: tuple[int, int]) -> Any:
        return {
            "name": "A",
            "floors": 4,
            "floor_groups": [{"from_floor": a, "to_floor": b, "flats": one} for a, b in spans],
        }

    for bad in (
        groups((1, 2)),  # floors 3 and 4 have nothing
        groups((2, 4)),  # floor 1 has nothing
        groups((1, 2), (4, 4)),  # a gap at floor 3
        groups((1, 3), (3, 4)),  # floor 3 twice
        groups((1, 5)),  # past the top
        groups((3, 1)),  # backwards
    ):
        assert (await generate(api, empty, [bad])).status_code == 422, bad["floor_groups"]
    await nothing_was_created(api, empty)


async def test_a_mixed_tower_is_checked_like_any_other(api: AsyncClient, empty: Empty) -> None:
    three = await three_bhk(api, empty)
    plan = mixed(empty, three)
    smaller = flat(three, "1500.00", "1200.00")
    cases = [
        {**plan, "flats_per_floor": 2},  # both shapes
        {**plan, "base_rate": "1.00"},
        {**plan, "floor_groups": [{"from_floor": 1, "to_floor": 4, "flats": [smaller]}]},
        {**plan, "floor_groups": [{"from_floor": 1, "to_floor": 4, "flats": []}]},
        {**plan, "floor_groups": [{"from_floor": 1, "to_floor": 4, "flats": [smaller] * 21}]},
        {**plan, "floor_groups": []},
        {"name": "A", "floors": 4},  # neither shape
    ]
    for bad in cases:
        assert (await generate(api, empty, [bad])).status_code == 422, bad
    unknown = mixed(empty, "00000000-0000-0000-0000-0000000000aa")
    assert (await generate(api, empty, [unknown])).status_code == 422
    await nothing_was_created(api, empty)


async def test_the_flat_limit_counts_a_mixed_tower_by_its_groups(
    api: AsyncClient, empty: Empty
) -> None:
    spec = flat(empty.unit_type, "800.00", "1000.00")
    one_group = {"from_floor": 1, "to_floor": 100, "flats": [spec] * 20}
    towers = [{"name": n, "floors": 100, "floor_groups": [one_group]} for n in "AB"]
    assert (await generate(api, empty, towers)).status_code == 422  # 4000 flats
    await nothing_was_created(api, empty)
    assert len(await numbers(api, empty)) == 0


async def test_a_mixed_tower_can_have_parking(api: AsyncClient, empty: Empty) -> None:
    three = await three_bhk(api, empty)
    plan = mixed(empty, three, parking_levels=2, bays_per_level=3)
    done = await ok(await generate(api, empty, [plan]), 201)
    assert done["parking_bays"] == 6


# --- clubhouse and other buildings -------------------------------------------------------------


async def test_a_clubhouse_is_a_building_with_floors_and_no_flats(
    api: AsyncClient, empty: Empty
) -> None:
    tower = empty.tower("A", 3, 2)
    club = {"name": "Clubhouse", "floors": 2, "kind": "clubhouse"}
    assert await ok(await generate(api, empty, [tower, club]), 201) == {"towers": 2, "flats": 6}
    towers = {t["name"]: t for t in (await structure(api, empty))["towers"]}
    assert (towers["A"]["kind"], towers["Clubhouse"]["kind"]) == ("tower", "clubhouse")
    assert towers["Clubhouse"]["floors"] == 2
    assert not [n for n in await numbers(api, empty) if n.startswith("Clubhouse")]


async def test_a_building_without_a_kind_is_a_tower(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 2, 2)]), 201)
    assert (await structure(api, empty))["towers"][0]["kind"] == "tower"


async def test_a_clubhouse_takes_no_flats_and_no_parking(api: AsyncClient, empty: Empty) -> None:
    base = {"name": "Club", "floors": 2, "kind": "clubhouse"}
    spec = flat(empty.unit_type, "800.00", "1000.00")
    for extra in (
        {"flats_per_floor": 2},
        {"parking_levels": 1, "bays_per_level": 2},
        {"floor_groups": [{"from_floor": 1, "to_floor": 2, "flats": [spec]}]},
        {"unit_type_id": empty.unit_type},
    ):
        assert (await generate(api, empty, [{**base, **extra}])).status_code == 422, extra
    assert (await generate(api, empty, [{**base, "kind": "boat"}])).status_code == 422
    await nothing_was_created(api, empty)


async def test_flats_and_parking_cannot_be_added_to_a_clubhouse(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [{"name": "Club", "floors": 2, "kind": "other"}]), 201)
    club = (await structure(api, empty))["towers"][0]
    assert club["kind"] == "other"
    flat_body = {
        "tower_id": club["id"],
        "unit_type_id": empty.unit_type,
        "number": "C-0101",
        "floor": 1,
        "position": 1,
        "facing": "North",
        "carpet_area": "800.00",
        "saleable_area": "1000.00",
        "base_rate": "5000.00",
    }
    made = await call(api, "POST", empty.path("/units"), json=flat_body)
    assert made.status_code == 422
    assert "no flats" in made.text
    parking = await call(
        api, "PUT", empty.path(f"/towers/{club['id']}/parking"), json={"levels": [2]}
    )
    assert parking.status_code == 422
    again = await call(
        api, "PATCH", empty.path(f"/towers/{club['id']}"), json={"parking_levels": 1}
    )
    assert again.status_code == 422


async def test_a_clubhouse_can_be_added_by_hand(api: AsyncClient, empty: Empty) -> None:
    body = {"name": "Club", "floors": 2, "kind": "clubhouse"}
    made = await ok(await call(api, "POST", empty.path("/towers"), json=body), 201)
    assert made["kind"] == "clubhouse"
    refused = await call(
        api, "POST", empty.path("/towers"), json={**body, "name": "Spa", "parking_levels": 1}
    )
    assert refused.status_code == 422


async def test_only_people_who_manage_inventory_generate_buildings(
    api: AsyncClient, empty: Empty
) -> None:
    three = await three_bhk(api, empty)
    for who in (VIEWER, SALES):
        assert (await generate(api, empty, [mixed(empty, three)], who)).status_code == 403
    other = await make_empty(api, "oak")
    assert (await generate(api, other, [mixed(empty, three)])).status_code == 422


# --- what each floor of a clubhouse is ---------------------------------------------------------


async def club(api: AsyncClient, empty: Empty, **extra: Any) -> str:
    plan = {"name": "Clubhouse", "floors": 3, "kind": "clubhouse", **extra}
    await ok(await generate(api, empty, [empty.tower("A", 2, 1), plan]), 201)
    found = (await structure(api, empty))["towers"]
    return str(next(t["id"] for t in found if t["name"] == "Clubhouse"))


def floor_path(empty: Empty, tower: str, floor: int) -> str:
    return empty.path(f"/towers/{tower}/floors/{floor}")


async def test_a_clubhouse_is_set_up_with_its_floors_named(api: AsyncClient, empty: Empty) -> None:
    tower = await club(
        api,
        empty,
        facilities=[
            {"floor": 1, "name": "Swimming pool", "kind": "swimming_pool"},
            {"floor": 2, "name": " Gym ", "kind": "gym", "notes": "Open 6am to 10pm"},
        ],
    )
    found = (await structure(api, empty))["floor_facilities"]
    assert [(f["tower_id"], f["floor"], f["name"], f["kind"], f["notes"]) for f in found] == [
        (tower, 1, "Swimming pool", "swimming_pool", None),
        (tower, 2, "Gym", "gym", "Open 6am to 10pm"),
    ]


async def test_floor_names_are_checked_when_a_building_is_generated(
    api: AsyncClient, empty: Empty
) -> None:
    pool = {"floor": 1, "name": "Pool", "kind": "swimming_pool"}
    club = {"name": "Club", "floors": 2, "kind": "clubhouse"}
    for bad in (
        {**club, "facilities": [pool, pool]},  # a floor twice
        {**club, "facilities": [{**pool, "floor": 3}]},  # above the top
        {**club, "facilities": [{**pool, "kind": "casino"}]},
        {**club, "facilities": [{**pool, "name": " "}]},
        {**club, "facilities": [{**pool, "extra": 1}]},
        {**empty.tower("A", 2, 1), "facilities": [pool]},  # a tower has flats, not facilities
    ):
        assert (await generate(api, empty, [bad])).status_code == 422, bad
    await nothing_was_created(api, empty)


async def test_a_floor_can_be_named_changed_and_cleared(api: AsyncClient, empty: Empty) -> None:
    tower = await club(api, empty)
    assert (await structure(api, empty))["floor_facilities"] == []
    path = floor_path(empty, tower, 2)
    made = await ok(await call(api, "PUT", path, json={"name": "Gym", "kind": "gym"}))
    assert (made["floor"], made["name"], made["kind"], made["notes"]) == (2, "Gym", "gym", None)
    again = await ok(
        await call(api, "PUT", path, json={"name": "Yoga studio", "notes": "Mats provided"})
    )
    assert (again["name"], again["kind"], again["notes"]) == (
        "Yoga studio",
        "other",
        "Mats provided",
    )
    assert len((await structure(api, empty))["floor_facilities"]) == 1
    assert (await call(api, "DELETE", path)).status_code == 204
    assert (await structure(api, empty))["floor_facilities"] == []
    assert (await call(api, "DELETE", path)).status_code == 404


async def test_floor_names_are_for_clubhouses_not_towers(api: AsyncClient, empty: Empty) -> None:
    await club(api, empty)
    towers = {t["name"]: t["id"] for t in (await structure(api, empty))["towers"]}
    body = {"name": "Gym", "kind": "gym"}
    flats = await call(api, "PUT", floor_path(empty, towers["A"], 1), json=body)
    assert flats.status_code == 422
    assert "flats" in flats.text
    high = await call(api, "PUT", floor_path(empty, towers["Clubhouse"], 4), json=body)
    assert high.status_code == 422
    assert (
        await call(api, "PUT", floor_path(empty, towers["Clubhouse"], 0), json=body)
    ).status_code == 422
    unknown = floor_path(empty, "00000000-0000-0000-0000-0000000000aa", 1)
    assert (await call(api, "PUT", unknown, json=body)).status_code == 404
    for bad in ({"name": "", "kind": "gym"}, {"name": "G", "kind": "casino"}, {"kind": "gym"}):
        path = floor_path(empty, towers["Clubhouse"], 1)
        assert (await call(api, "PUT", path, json=bad)).status_code == 422, bad


async def test_only_managers_name_floors_and_other_projects_cannot(
    api: AsyncClient, empty: Empty
) -> None:
    tower = await club(api, empty)
    path = floor_path(empty, tower, 1)
    body = {"name": "Gym", "kind": "gym"}
    for who in (VIEWER, SALES):
        assert (await call(api, "PUT", path, who, json=body)).status_code == 403, who
        assert (await call(api, "DELETE", path, who)).status_code == 403, who
    other = await make_empty(api, "oak")
    assert (await call(api, "PUT", floor_path(other, tower, 1), json=body)).status_code == 404
