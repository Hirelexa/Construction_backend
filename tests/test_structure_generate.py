# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Generate towers and all their flats in one request.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory import generator as generator_module
from app.modules.inventory.repository import InventoryRepository
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    Site,
    api,
    build_site,
    call,
    ok,
    site,
    world,
)

NOT_PERMITTED = (VIEWER, SALES)


class Empty:
    """A project with one unit type and no towers."""

    def __init__(self, project: str, unit_type: str) -> None:
        self.project, self.unit_type = project, unit_type

    def path(self, tail: str) -> str:
        return f"/projects/{self.project}{tail}"

    def tower(self, name: str = "A", floors: int = 10, per_floor: int = 4, **extra: Any) -> Any:
        return {
            "name": name,
            "floors": floors,
            "flats_per_floor": per_floor,
            "unit_type_id": self.unit_type,
            "carpet_area": "800.00",
            "saleable_area": "1000.00",
            "base_rate": "5000.00",
            **extra,
        }


async def make_empty(api: AsyncClient, code: str = "cedar", who: str = ADMIN) -> Empty:
    project = await ok(
        await call(api, "POST", "/projects", who, json={"code": code, "name": code.title()}), 201
    )
    path = f"/projects/{project['id']}/unit-types"
    kind = await ok(await call(api, "POST", path, who, json={"name": "2 BHK", "bedrooms": 2}), 201)
    return Empty(project["id"], kind["id"])


@pytest.fixture
async def empty(api: AsyncClient) -> Empty:
    return await make_empty(api)


async def generate(
    api: AsyncClient, where: Empty | Site, towers: list[Any], who: str | None = ADMIN
) -> Response:
    return await call(api, "POST", where.path("/structure/generate"), who, json={"towers": towers})


async def numbers(api: AsyncClient, where: Empty | Site, query: str = "") -> list[str]:
    page = await ok(
        await call(api, "GET", where.path(f"/units?view=grid&limit=1000&offset=0{query}"))
    )
    return sorted(u["number"] for u in page["items"])


async def tower_names(api: AsyncClient, where: Empty | Site) -> list[str]:
    structure = await ok(await call(api, "GET", where.path("/structure")))
    return sorted(t["name"] for t in structure["towers"])


async def nothing_was_created(api: AsyncClient, where: Empty, towers: int = 0) -> None:
    assert len(await tower_names(api, where)) == towers
    assert await numbers(api, where) == []


# --- what is created ---------------------------------------------------------------------------


async def test_ten_floors_of_four_flats_are_numbered_by_floor_and_position(
    api: AsyncClient, empty: Empty
) -> None:
    response = await generate(api, empty, [empty.tower("A", 10, 4)])
    assert await ok(response, 201) == {"towers": 1, "flats": 40}
    found = await numbers(api, empty)
    assert len(found) == 40
    assert {"A-0101", "A-0102", "A-0103", "A-0104", "A-0201", "A-1004"} <= set(found)
    assert "A-0105" not in found
    assert "A-1101" not in found
    last = await ok(await call(api, "GET", empty.path("/units?q=A-1004")))
    unit = last["items"][0]
    assert (unit["floor"], unit["position"], unit["tower_name"]) == (10, 4, "A")


async def test_every_floor_has_every_position(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("T", 3, 2)]), 201)
    assert await numbers(api, empty) == ["T-0101", "T-0102", "T-0201", "T-0202", "T-0301", "T-0302"]


async def test_two_towers_in_one_request(api: AsyncClient, empty: Empty) -> None:
    towers = [empty.tower("A", 3, 2), empty.tower("B", 2, 3)]
    assert await ok(await generate(api, empty, towers), 201) == {"towers": 2, "flats": 12}
    assert await tower_names(api, empty) == ["A", "B"]
    assert len(await numbers(api, empty)) == 12
    structure = await ok(await call(api, "GET", empty.path("/structure")))
    assert {t["name"]: t["floors"] for t in structure["towers"]} == {"A": 3, "B": 2}
    expected = {
        "A": ["A-0101", "A-0102", "A-0201", "A-0202", "A-0301", "A-0302"],
        "B": ["B-0101", "B-0102", "B-0103", "B-0201", "B-0202", "B-0203"],
    }
    for tower in structure["towers"]:
        assert await numbers(api, empty, "&tower_id=" + tower["id"]) == expected[tower["name"]]


async def test_flats_take_the_areas_rate_and_type_of_their_tower_and_start_not_released(
    api: AsyncClient, empty: Empty
) -> None:
    other = await ok(
        await call(api, "POST", empty.path("/unit-types"), json={"name": "3 BHK", "bedrooms": 3}),
        201,
    )
    towers = [
        empty.tower("A", 2, 1),
        empty.tower(
            "B",
            2,
            1,
            unit_type_id=other["id"],
            carpet_area="1100.50",
            saleable_area="1400.25",
            base_rate="5100.75",
        ),
    ]
    await ok(await generate(api, empty, towers), 201)
    page = await ok(await call(api, "GET", empty.path("/units?limit=100")))
    by_number = {u["number"]: u for u in page["items"]}
    a, b = by_number["A-0101"], by_number["B-0201"]
    assert (a["carpet_area"], a["saleable_area"], a["base_rate"]) == (
        "800.00",
        "1000.00",
        "5000.00",
    )
    assert (b["carpet_area"], b["saleable_area"], b["base_rate"]) == (
        "1100.50",
        "1400.25",
        "5100.75",
    )
    assert (a["unit_type_name"], b["unit_type_name"]) == ("2 BHK", "3 BHK")
    assert {u["status"] for u in page["items"]} == {"not_released"}
    assert {(u["floor_rise_amount"], u["view_charge_amount"]) for u in page["items"]} == {
        ("0.00", "0.00")
    }
    assert {u["version"] for u in page["items"]} == {1}
    detail = await ok(await call(api, "GET", empty.path(f"/units/{a['id']}?include=history")))
    assert detail["price_breakup"]["total"] == "5000000.00"
    assert detail["history"] == []  # a new flat is not a status change


async def test_generated_flats_can_be_opened_like_any_other(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 1, 2)]), 201)
    ids = [u["id"] for u in (await ok(await call(api, "GET", empty.path("/units"))))["items"]]
    moved = await ok(
        await call(
            api,
            "POST",
            empty.path("/units/transitions"),
            json={"action": "open", "unit_ids": ids},
        )
    )
    assert moved["changed"] == 2


async def test_a_tower_name_is_trimmed_and_may_have_spaces(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("  Tower 1 ", 1, 1)]), 201)
    assert await numbers(api, empty) == ["Tower 1-0101"]
    assert await tower_names(api, empty) == ["Tower 1"]


async def test_the_longest_name_with_the_most_floors_still_fits_a_flat_number(
    api: AsyncClient, empty: Empty
) -> None:
    name = "N" * 24
    await ok(await generate(api, empty, [empty.tower(name, 100, 2)]), 201)
    longest = f"{name}-10002"
    assert len(longest) == 30
    assert longest in await numbers(api, empty, f"&q={name}")


async def test_towers_can_be_added_in_a_later_request(api: AsyncClient, empty: Empty) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 2, 2)]), 201)
    await ok(await generate(api, empty, [empty.tower("B", 2, 2)]), 201)
    assert len(await numbers(api, empty)) == 8


async def test_it_adds_to_a_project_that_already_has_towers(api: AsyncClient, site: Site) -> None:
    before = len(await numbers(api, site))
    tower = {
        "name": "C",
        "floors": 2,
        "flats_per_floor": 2,
        "unit_type_id": site.types["2 BHK"],
        "carpet_area": "700.00",
        "saleable_area": "900.00",
        "base_rate": "4000.00",
    }
    assert await ok(await generate(api, site, [tower]), 201) == {"towers": 1, "flats": 4}
    assert len(await numbers(api, site)) == before + 4


async def test_the_largest_allowed_request_is_accepted(api: AsyncClient, empty: Empty) -> None:
    towers = [empty.tower("A", 100, 15), empty.tower("B", 100, 15)]
    assert await ok(await generate(api, empty, towers), 201) == {"towers": 2, "flats": 3000}
    stats = await ok(await call(api, "GET", empty.path("/units/stats")))
    assert stats["total"] == 3000


# --- what is refused ---------------------------------------------------------------------------


async def test_a_tower_name_used_twice_in_the_request_is_a_conflict_naming_it(
    api: AsyncClient, empty: Empty
) -> None:
    response = await generate(
        api, empty, [empty.tower("A"), empty.tower("B"), empty.tower(" A ", 2, 2)]
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert "A" in response.json()["error"]["message"]
    assert "more than once" in response.json()["error"]["message"]
    await nothing_was_created(api, empty)


async def test_an_existing_tower_is_a_conflict_naming_it(api: AsyncClient, site: Site) -> None:
    before = await numbers(api, site)
    tower = {
        "name": "B",
        "floors": 2,
        "flats_per_floor": 2,
        "unit_type_id": site.types["2 BHK"],
        "carpet_area": "700.00",
        "saleable_area": "900.00",
        "base_rate": "4000.00",
    }
    response = await generate(api, site, [{**tower, "name": "NEW"}, tower])
    assert response.status_code == 409
    assert "Tower B already exists" in response.json()["error"]["message"]
    assert await tower_names(api, site) == ["A", "B"]
    assert await numbers(api, site) == before


async def test_a_clash_with_an_existing_flat_number_is_a_conflict(
    api: AsyncClient, empty: Empty
) -> None:
    other = await ok(
        await call(api, "POST", empty.path("/towers"), json={"name": "X", "floors": 3}), 201
    )
    flat = {
        "tower_id": other["id"],
        "unit_type_id": empty.unit_type,
        "number": "A-0102",
        "floor": 1,
        "position": 2,
        "facing": "East",
        "carpet_area": "800.00",
        "saleable_area": "1000.00",
        "base_rate": "5000.00",
    }
    await ok(await call(api, "POST", empty.path("/units"), json=flat), 201)
    response = await generate(api, empty, [empty.tower("A", 2, 2)])
    assert response.status_code == 409
    assert "A-0102" in response.json()["error"]["message"]
    assert await tower_names(api, empty) == ["X"]
    assert await numbers(api, empty) == ["A-0102"]


async def test_a_clash_on_the_second_tower_leaves_nothing_from_the_first(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [empty.tower("B", 1, 1)]), 201)
    response = await generate(api, empty, [empty.tower("A", 5, 4), empty.tower("B", 1, 1)])
    assert response.status_code == 409
    assert await tower_names(api, empty) == ["B"]
    assert await numbers(api, empty) == ["B-0101"]


async def test_a_database_conflict_after_the_first_tower_was_written_rolls_everything_back(
    api: AsyncClient, empty: Empty, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    """Two requests can both pass the checks; the unique constraint then refuses the second one's
    tower B after its tower A and flats were already flushed. Neither may remain."""
    await ok(await generate(api, empty, [empty.tower("B", 1, 1)]), 201)

    async def no_checks(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(generator_module.StructureGenerator, "_check_request", no_checks)
    response = await generate(api, empty, [empty.tower("A", 5, 4), empty.tower("B", 1, 1)])
    assert response.status_code == 409
    assert "tower with this name already exists" in response.json()["error"]["message"]
    await session.rollback()
    monkeypatch.undo()
    assert await tower_names(api, empty) == ["B"]
    assert await numbers(api, empty) == ["B-0101"]


async def test_a_failure_while_writing_leaves_no_tower_and_no_flat(
    api: AsyncClient, empty: Empty, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("forced failure")

    monkeypatch.setattr(generator_module, "record_audit", boom)
    response = await generate(api, empty, [empty.tower("A", 5, 4)])
    assert response.status_code == 500
    await session.rollback()  # what closing the request's session does in production
    monkeypatch.undo()
    await nothing_was_created(api, empty)
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    assert all(e["action"] != "Generated towers and flats" for e in log["items"])


async def test_a_failure_while_inserting_the_flats_leaves_no_tower(
    api: AsyncClient, empty: Empty, monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    async def clash(self: InventoryRepository, rows: list[dict[str, Any]]) -> None:
        raise IntegrityError("insert", {}, Exception("uq_units_project_id_number"))

    monkeypatch.setattr(InventoryRepository, "add_units", clash)
    response = await generate(api, empty, [empty.tower("A", 5, 4)])
    assert response.status_code == 409
    assert response.json()["error"]["message"] == "A unit with this number already exists."
    await session.rollback()
    monkeypatch.undo()
    await nothing_was_created(api, empty)


async def test_a_unit_type_of_another_project_is_refused(api: AsyncClient, empty: Empty) -> None:
    other = await make_empty(api, "elm")
    response = await generate(api, empty, [empty.tower("A", unit_type_id=other.unit_type)])
    assert response.status_code == 422
    assert "unit type" in response.json()["error"]["message"].lower()
    await nothing_was_created(api, empty)


async def test_an_unknown_unit_type_and_one_of_another_organization_are_refused(
    api: AsyncClient, empty: Empty
) -> None:
    beta = await make_empty(api, "beta-tower", BETA)
    for unit_type in (str(uuid.uuid4()), beta.unit_type):
        response = await generate(api, empty, [empty.tower("A", unit_type_id=unit_type)])
        assert response.status_code == 422
    await nothing_was_created(api, empty)


async def test_every_tower_needs_a_unit_type_of_this_project(
    api: AsyncClient, empty: Empty
) -> None:
    other = await make_empty(api, "elm")
    towers = [empty.tower("A"), empty.tower("B", unit_type_id=other.unit_type)]
    assert (await generate(api, empty, towers)).status_code == 422
    await nothing_was_created(api, empty)


@pytest.mark.parametrize(
    ("towers", "field"),
    [
        ([], "body.towers"),
        ([{"floors": 0}], "body.towers.0.floors"),
        ([{"floors": 101}], "body.towers.0.floors"),
        ([{"floors": -1}], "body.towers.0.floors"),
        ([{"flats_per_floor": 0}], "body.towers.0.flats_per_floor"),
        ([{"flats_per_floor": 21}], "body.towers.0.flats_per_floor"),
        ([{"name": ""}], "body.towers.0.name"),
        ([{"name": "   "}], "body.towers.0.name"),
        ([{"name": "N" * 25}], "body.towers.0.name"),
        ([{"carpet_area": "0"}], "body.towers.0.carpet_area"),
        ([{"carpet_area": "-5.00"}], "body.towers.0.carpet_area"),
        ([{"saleable_area": "0"}], "body.towers.0.saleable_area"),
        ([{"base_rate": "-1"}], "body.towers.0.base_rate"),
        ([{"base_rate": "1.234"}], "body.towers.0.base_rate"),
        ([{"unit_type_id": "not-a-uuid"}], "body.towers.0.unit_type_id"),
        ([{"surprise": 1}], "body.towers.0.surprise"),
        ([{"saleable_area": "700.00"}], "body.towers.0"),
    ],
)
async def test_each_limit_is_a_validation_error(
    api: AsyncClient, empty: Empty, towers: list[dict[str, Any]], field: str
) -> None:
    body = [empty.tower(**{"name": "A", **extra}) for extra in towers]
    response = await generate(api, empty, body)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert any(d["field"].startswith(field) for d in error["details"]), error["details"]
    await nothing_was_created(api, empty)


async def test_a_tower_field_that_is_missing_is_a_validation_error(
    api: AsyncClient, empty: Empty
) -> None:
    for missing in ("name", "floors"):
        tower = empty.tower("A")
        del tower[missing]
        response = await generate(api, empty, [tower])
        assert response.status_code == 422, missing
        assert f"body.towers.0.{missing}" in [
            d["field"] for d in response.json()["error"]["details"]
        ]


async def test_a_tower_missing_a_flat_field_is_told_what_to_give(
    api: AsyncClient, empty: Empty
) -> None:
    """A tower has flats either every floor the same or in floor groups, so a missing flat field
    is reported on the tower as a whole, naming what to give."""
    for missing in ("flats_per_floor", "unit_type_id", "carpet_area", "saleable_area", "base_rate"):
        tower = empty.tower("A")
        del tower[missing]
        response = await generate(api, empty, [tower])
        assert response.status_code == 422, missing
        assert "floor_groups" in response.text, missing
        assert "flats_per_floor" in response.text, missing
    await nothing_was_created(api, empty)


async def test_more_than_twenty_towers_is_refused(api: AsyncClient, empty: Empty) -> None:
    towers = [empty.tower(f"T{n}", 1, 1) for n in range(21)]
    response = await generate(api, empty, towers)
    assert response.status_code == 422
    assert any(d["field"] == "body.towers" for d in response.json()["error"]["details"])
    await nothing_was_created(api, empty)
    assert await ok(await generate(api, empty, towers[:20]), 201) == {"towers": 20, "flats": 20}


async def test_more_than_3000_flats_is_refused_with_the_count(
    api: AsyncClient, empty: Empty
) -> None:
    towers = [empty.tower("A", 100, 20), empty.tower("B", 100, 10), empty.tower("C", 1, 1)]
    response = await generate(api, empty, towers)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    messages = " ".join(d["message"] for d in error["details"])
    assert "3000" in messages
    assert "3001" in messages
    await nothing_was_created(api, empty)


async def test_unknown_fields_are_refused(api: AsyncClient, empty: Empty) -> None:
    response = await call(
        api,
        "POST",
        empty.path("/structure/generate"),
        json={"towers": [empty.tower("A")], "status": "open"},
    )
    assert response.status_code == 422
    assert "body.status" in [d["field"] for d in response.json()["error"]["details"]]


# --- who may do it, and whose project it is ----------------------------------------------------


@pytest.mark.parametrize("who", NOT_PERMITTED)
async def test_a_role_without_inventory_manage_is_refused(
    api: AsyncClient, empty: Empty, who: str
) -> None:
    response = await generate(api, empty, [empty.tower("A", 1, 1)], who)
    assert response.status_code == 403
    await nothing_was_created(api, empty)


async def test_the_project_manager_may_generate(api: AsyncClient, empty: Empty) -> None:
    assert (await generate(api, empty, [empty.tower("A", 1, 1)], PM)).status_code == 201


async def test_the_signed_out_are_refused(api: AsyncClient, empty: Empty) -> None:
    assert (await generate(api, empty, [empty.tower("A")], None)).status_code == 401


async def test_another_organizations_project_and_an_unknown_one_are_404(
    api: AsyncClient, empty: Empty
) -> None:
    response = await generate(api, empty, [empty.tower("A")], BETA)
    assert response.status_code == 404
    unknown = await call(
        api,
        "POST",
        f"/projects/{uuid.uuid4()}/structure/generate",
        json={"towers": [empty.tower("A")]},
    )
    assert unknown.status_code == 404
    await nothing_was_created(api, empty)


async def test_the_flats_of_one_project_never_show_in_another(
    api: AsyncClient, empty: Empty
) -> None:
    other = await make_empty(api, "elm")
    await ok(await generate(api, empty, [empty.tower("A", 2, 2)]), 201)
    await ok(await generate(api, other, [other.tower("A", 1, 1)]), 201)
    assert await numbers(api, empty) == ["A-0101", "A-0102", "A-0201", "A-0202"]
    assert await numbers(api, other) == ["A-0101"]


# --- the audit log -----------------------------------------------------------------------------


async def test_one_audit_entry_is_written_for_the_whole_request(
    api: AsyncClient, empty: Empty
) -> None:
    await ok(await generate(api, empty, [empty.tower("A", 3, 2), empty.tower("B", 2, 2)]), 201)
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    entries = [e for e in log["items"] if e["action"] == "Generated towers and flats"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["category"] == "Inventory"
    assert entry["actor_label"] == "Admin Person"
    assert "2 towers" in entry["detail"]
    assert "10 flats" in entry["detail"]
    assert "A (3 x 2)" in entry["detail"]
    assert not any(e["action"] == "Added unit" for e in log["items"])


async def test_a_refused_request_writes_no_audit_entry(api: AsyncClient, empty: Empty) -> None:
    await generate(api, empty, [empty.tower("A"), empty.tower("A")])
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    assert all(e["action"] != "Generated towers and flats" for e in log["items"])


async def test_build_site_still_works_next_to_generation(api: AsyncClient) -> None:
    """The hand-made structure and the generated one are the same kind of data."""
    built = await build_site(api)
    assert len(await numbers(api, built)) == 6
