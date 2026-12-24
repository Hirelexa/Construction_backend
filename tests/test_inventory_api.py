"""Unit inventory: structure, units, the status machine, holds, parking and import.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import itertools
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from app.modules.inventory import floor_plans
from app.modules.inventory.service import sweep_expired_holds
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import superuser

API = "/api/v1"
PW = GOOD_PASSWORD
ADMIN, PM, SALES, SALES2, VIEWER, BETA = (
    "admin@acme.test",
    "pm@acme.test",
    "sales@acme.test",
    "sales2@acme.test",
    "viewer@acme.test",
    "admin@beta.test",
)


@pytest.fixture
async def world(identity: IdentityService) -> None:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", ADMIN),
        (acme, "Project manager", PM),
        (acme, "Sales executive", SALES),
        (acme, "Sales executive", SALES2),
        (acme, "Viewer", VIEWER),
        (beta, "Administrator", BETA),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=PW, context=SYSTEM,
        )  # fmt: skip


def _client_ns(api: object) -> int:
    """A number that belongs to this client object alone. ``id(api)`` is reused by Python once a client is gone, so
    a token signed in by an earlier test (whose session the rebuilt database no longer has) could be picked up
    by a later one and fail with 401 ``invalid_token`` depending on how fast the run was."""
    ns = vars(api).get("_token_ns")
    if ns is None:
        ns = next(_NS)
        vars(api)["_token_ns"] = ns
    return int(ns)


_NS = itertools.count(1)
_TOKENS: dict[tuple[int, str], str] = {}
_ISSUED: dict[tuple[int, str], float] = {}
# A signed-in token is reused for a while, then replaced by a new sign-in: a long run (or a laptop that
# slept) must not fail on a token the server rightly expired. Authentication itself is untouched.
_TOKEN_REUSE_SECONDS = 420.0


@asynccontextmanager
async def tamper(session: AsyncSession, app_role: AppRole) -> AsyncIterator[None]:
    """Run a block as the superuser and commit it, so a request's rollback cannot undo the setup."""
    async with superuser(session, app_role):
        yield
        await session.commit()


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
) -> AsyncClient:
    _TOKENS.clear()
    _ISSUED.clear()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def token_for(api: AsyncClient, email: str) -> str:
    key = (_client_ns(api), email)
    if key in _TOKENS and time.time() - _ISSUED.get(key, 0.0) > _TOKEN_REUSE_SECONDS:
        del _TOKENS[key]
    if key not in _TOKENS:
        api.cookies.clear()
        response = await api.post(f"{API}/auth/login", json={"email": email, "password": PW})
        assert response.status_code == 200, response.text
        _TOKENS[key] = str(response.json()["access_token"])
        _ISSUED[key] = time.time()
    return _TOKENS[key]


async def call(
    api: AsyncClient, method: str, path: str, who: str | None = ADMIN, **kw: Any
) -> Response:
    api.cookies.clear()
    headers = {"Authorization": f"Bearer {await token_for(api, who)}"} if who else {}
    headers.update(kw.pop("headers", {}))
    return await api.request(method, f"{API}{path}", headers=headers, **kw)


async def ok(response: Response, code: int = 200) -> Any:
    assert response.status_code == code, response.text
    return response.json() if response.content else None


# --- a small project with real structure -------------------------------------------------------

UNITS = [
    # number, tower, floor, pos, type, facing, carpet, saleable, rate, rise, view
    ("A-0101", "A", 1, 1, "2 BHK", "East", "800.00", "1000.00", "5000.00", "0.00", "0.00"),
    ("A-0102", "A", 1, 2, "3 BHK", "West", "1100.00", "1400.00", "5000.00", "20000.00", "10000.00"),
    ("A-0201", "A", 2, 1, "2 BHK", "East", "800.00", "1000.00", "5100.00", "0.00", "0.00"),
    ("A-0202", "A", 2, 2, "3 BHK", "North", "1100.00", "1400.00", "5100.00", "20000.00", "0.00"),
    ("B-0101", "B", 1, 1, "2 BHK", "South", "800.00", "1000.00", "4800.00", "0.00", "5000.00"),
    ("B-0201", "B", 2, 1, "3 BHK", "East", "1100.00", "1400.00", "4900.00", "0.00", "0.00"),
]


class Site:
    """The ids of one project's structure and units, filled in by ``build_site``."""

    def __init__(self, project: str) -> None:
        self.project = project
        self.towers: dict[str, str] = {}
        self.types: dict[str, str] = {}
        self.area = ""
        self.units: dict[str, str] = {}

    def path(self, tail: str) -> str:
        return f"/projects/{self.project}{tail}"


async def build_site(api: AsyncClient, who: str = ADMIN, code: str = "cedar") -> Site:
    project = await ok(
        await call(api, "POST", "/projects", who, json={"code": code, "name": "Cedar"}), 201
    )
    site = Site(project["id"])
    for name, floors in (("A", 10), ("B", 5)):
        tower = await ok(
            await call(
                api, "POST", site.path("/towers"), who, json={"name": name, "floors": floors}
            ),
            201,
        )
        site.towers[name] = tower["id"]
    for name, beds in (("2 BHK", 2), ("3 BHK", 3)):
        kind = await ok(
            await call(
                api, "POST", site.path("/unit-types"), who, json={"name": name, "bedrooms": beds}
            ),
            201,
        )
        site.types[name] = kind["id"]
    area = await ok(
        await call(api, "POST", site.path("/parking-areas"), who, json={"name": "Basement 1"}), 201
    )
    site.area = area["id"]
    for number, tower, floor, pos, kind, facing, carpet, saleable, rate, rise, view in UNITS:
        unit = await ok(
            await call(
                api,
                "POST",
                site.path("/units"),
                who,
                json={
                    "tower_id": site.towers[tower],
                    "unit_type_id": site.types[kind],
                    "number": number,
                    "floor": floor,
                    "position": pos,
                    "facing": facing,
                    "carpet_area": carpet,
                    "saleable_area": saleable,
                    "base_rate": rate,
                    "floor_rise_amount": rise,
                    "view_charge_amount": view,
                },
            ),
            201,
        )
        site.units[number] = unit["id"]
    return site


@pytest.fixture
async def site(api: AsyncClient) -> Site:
    return await build_site(api)


async def move(
    api: AsyncClient, site: Site, action: str, numbers: list[str], who: str = ADMIN, **extra: Any
) -> Response:
    ids = [site.units[n] for n in numbers]
    return await call(
        api,
        "POST",
        site.path("/units/transitions"),
        who,
        json={"action": action, "unit_ids": ids, **extra},
    )


async def status_of(api: AsyncClient, site: Site, number: str, who: str = ADMIN) -> str:
    detail = await ok(await call(api, "GET", site.path(f"/units/{site.units[number]}"), who))
    return str(detail["status"])


async def open_all(api: AsyncClient, site: Site) -> None:
    result = await ok(await move(api, site, "open", list(site.units)))
    assert result["changed"] == len(site.units)


# --- who may call, and whose inventory it is -----------------------------------------------------


async def test_the_api_is_closed_to_the_signed_out(api: AsyncClient, site: Site) -> None:
    for method, tail in (
        ("GET", "/structure"),
        ("GET", "/units"),
        ("GET", "/units/stats"),
        ("GET", f"/units/{site.units['A-0101']}"),
        ("GET", "/parking-slots"),
        ("POST", "/units/transitions"),
        ("POST", "/units"),
        ("POST", "/towers"),
        ("POST", "/inventory/import"),
    ):
        assert (await call(api, method, site.path(tail), None, json={})).status_code == 401, tail


async def test_reading_needs_inventory_view_and_changing_needs_the_matching_permission(
    api: AsyncClient, site: Site
) -> None:
    for who in (ADMIN, PM, SALES, VIEWER):
        assert (await call(api, "GET", site.path("/units"), who)).status_code == 200
    # A viewer reads but cannot move a unit; nobody without inventory:manage edits unit data.
    assert (await move(api, site, "open", ["A-0101"], VIEWER)).status_code == 403
    for who in (SALES, VIEWER):
        assert (
            await call(api, "POST", site.path("/towers"), who, json={"name": "C", "floors": 3})
        ).status_code == 403
        assert (
            await call(
                api,
                "PATCH",
                site.path(f"/units/{site.units['A-0101']}"),
                who,
                json={"version": 1, "facing": "West"},
            )
        ).status_code == 403
        assert (
            await call(api, "DELETE", site.path(f"/units/{site.units['A-0101']}"), who)
        ).status_code == 403
        assert (
            await call(
                api,
                "POST",
                site.path("/inventory/import"),
                who,
                content=b"x",
                headers={"Content-Type": "text/csv"},
            )
        ).status_code == 403


async def test_each_action_needs_its_own_permission(api: AsyncClient, site: Site) -> None:
    # A sales executive holds but cannot open units for booking (that needs inventory:open).
    assert (await move(api, site, "open", ["A-0101"], SALES)).status_code == 403
    assert (await move(api, site, "hold_back", ["A-0101"], SALES)).status_code == 403
    assert (await move(api, site, "extend", ["A-0101"], SALES)).status_code == 403
    assert (await move(api, site, "open", ["A-0101"], PM)).status_code == 200
    assert (await move(api, site, "hold", ["A-0101"], VIEWER)).status_code == 403
    assert (await move(api, site, "hold", ["A-0101"], SALES)).status_code == 200


async def test_another_organizations_project_and_ids_are_not_found(
    api: AsyncClient, site: Site
) -> None:
    unit = site.units["A-0101"]
    for tail in ("/structure", "/units", "/units/stats", f"/units/{unit}", "/parking-slots"):
        assert (await call(api, "GET", site.path(tail), BETA)).status_code == 404, tail
    other = await build_site(api, BETA, "beta-tower")
    assert (await call(api, "GET", other.path(f"/units/{unit}"), BETA)).status_code == 404
    assert (
        await call(api, "GET", site.path(f"/units/{other.units['A-0101']}"), ADMIN)
    ).status_code == 404
    # Writing to someone else's project is just as invisible.
    assert (
        await call(api, "POST", site.path("/towers"), BETA, json={"name": "Z", "floors": 3})
    ).status_code == 404
    assert (
        await call(
            api, "PATCH", site.path(f"/units/{unit}"), BETA, json={"version": 1, "facing": "West"}
        )
    ).status_code == 404
    assert (await move(api, site, "open", ["A-0101"], BETA)).status_code == 404
    # ... and so is the same unit id used through your own project.
    own = await ok(await move(api, other, "open", ["A-0101"], BETA))
    assert own["changed"] == 1
    cross = await call(
        api,
        "POST",
        other.path("/units/transitions"),
        BETA,
        json={"action": "open", "unit_ids": [unit]},
    )
    assert cross.status_code == 404


# --- structure -------------------------------------------------------------------------------------


async def test_structure_comes_in_one_response_with_an_etag(api: AsyncClient, site: Site) -> None:
    response = await call(api, "GET", site.path("/structure"))
    body = await ok(response)
    assert [t["name"] for t in body["towers"]] == ["A", "B"]
    assert [t["name"] for t in body["unit_types"]] == ["2 BHK", "3 BHK"]
    assert [a["name"] for a in body["parking_areas"]] == ["Basement 1"]
    etag = response.headers["etag"]
    same = await call(api, "GET", site.path("/structure"), headers={"If-None-Match": etag})
    assert same.status_code == 304
    assert same.content == b""

    await ok(
        await call(api, "PATCH", site.path(f"/towers/{site.towers['A']}"), json={"floors": 12})
    )
    changed = await call(api, "GET", site.path("/structure"), headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag


async def test_structure_can_be_created_and_edited(api: AsyncClient, site: Site) -> None:
    tower = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/towers/{site.towers['B']}"),
            json={"name": "Tower B", "sort_order": 5},
        )
    )
    assert (tower["name"], tower["sort_order"]) == ("Tower B", 5)
    kind = await ok(
        await call(
            api, "PATCH", site.path(f"/unit-types/{site.types['3 BHK']}"), json={"bedrooms": None}
        )
    )
    assert kind["bedrooms"] is None
    area = await ok(
        await call(
            api, "PATCH", site.path(f"/parking-areas/{site.area}"), json={"name": "Basement 2"}
        )
    )
    assert area["name"] == "Basement 2"
    assert (
        await call(api, "PATCH", site.path(f"/towers/{uuid.uuid4()}"), json={"floors": 3})
    ).status_code == 404
    assert (
        await call(api, "PATCH", site.path(f"/unit-types/{uuid.uuid4()}"), json={"name": "x"})
    ).status_code == 404
    assert (
        await call(api, "PATCH", site.path(f"/parking-areas/{uuid.uuid4()}"), json={"name": "x"})
    ).status_code == 404


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/towers", {"name": "A", "floors": 4}),
        ("/unit-types", {"name": "2 BHK"}),
        ("/parking-areas", {"name": "Basement 1"}),
    ],
)
async def test_structure_names_are_unique_per_project(
    api: AsyncClient, site: Site, path: str, payload: dict[str, Any]
) -> None:
    response = await call(api, "POST", site.path(path), json=payload)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/towers", {"name": "C", "floors": 0}),
        ("/towers", {"name": "", "floors": 3}),
        ("/towers", {"name": "C", "floors": 3, "surprise": 1}),
        ("/unit-types", {"name": "x", "bedrooms": -1}),
        ("/parking-areas", {"name": "  "}),
    ],
)
async def test_structure_is_validated(
    api: AsyncClient, site: Site, path: str, payload: dict[str, Any]
) -> None:
    assert (await call(api, "POST", site.path(path), json=payload)).status_code == 422


async def test_a_structure_edit_must_change_something(api: AsyncClient, site: Site) -> None:
    tower = site.path(f"/towers/{site.towers['A']}")
    assert (await call(api, "PATCH", tower, json={})).status_code == 422
    assert (await call(api, "PATCH", tower, json={"name": None})).status_code == 422


# --- units: data and pricing ---------------------------------------------------------------------


async def test_the_server_computes_the_price_and_money_is_a_string(
    api: AsyncClient, site: Site
) -> None:
    detail = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0102']}")))
    # 1400 sq ft x 5000 + 20,000 floor rise + 10,000 view = 7,030,000
    assert detail["price_breakup"] == {
        "base": "7000000.00",
        "floor_rise": "20000.00",
        "view_charge": "10000.00",
        "additional_price": "0.00",
        "additional_price_reason": None,
        "total": "7030000.00",
    }  # fmt: skip
    assert detail["price"] == "7030000.00"
    assert detail["carpet_area"] == "1100.00"
    assert detail["base_rate"] == "5000.00"
    assert detail["tower_name"] == "A"
    assert detail["unit_type_name"] == "3 BHK"
    assert detail["status"] == "not_released"
    assert detail["version"] == 1


async def test_a_client_cannot_send_a_total_or_a_status(api: AsyncClient, site: Site) -> None:
    base = {
        "tower_id": site.towers["A"], "unit_type_id": site.types["2 BHK"], "number": "A-0301", "floor": 3,
        "position": 1, "facing": "East", "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    for extra in ({"status": "open"}, {"price": "1.00"}, {"organization_id": str(uuid.uuid4())}):
        assert (
            await call(api, "POST", site.path("/units"), json={**base, **extra})
        ).status_code == 422
    created = await ok(await call(api, "POST", site.path("/units"), json=base), 201)
    assert created["status"] == "not_released"
    patch = await call(
        api, "PATCH", site.path(f"/units/{created['id']}"), json={"version": 1, "status": "open"}
    )
    assert patch.status_code == 422


@pytest.mark.parametrize(
    "override",
    [
        {"carpet_area": "0"},
        {"carpet_area": "-5"},
        {"saleable_area": "500.00"},  # below the 800 carpet area
        {"base_rate": "-1"},
        {"floor_rise_amount": "-1"},
        {"view_charge_amount": "-0.01"},
        {"base_rate": "12.345"},  # more than two decimals
        {"base_rate": "1" + "0" * 14},  # too many digits for numeric(14,2)
        {"facing": "Up"},
        {"position": 0},
        {"floor": -1},
        {"number": ""},
    ],
)
async def test_unit_data_is_validated(
    api: AsyncClient, site: Site, override: dict[str, Any]
) -> None:
    base = {
        "tower_id": site.towers["A"], "unit_type_id": site.types["2 BHK"], "number": "A-0301", "floor": 3,
        "position": 1, "facing": "East", "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    assert (
        await call(api, "POST", site.path("/units"), json={**base, **override})
    ).status_code == 422


async def test_a_unit_needs_a_real_tower_type_floor_and_a_free_place(
    api: AsyncClient, site: Site
) -> None:
    base = {
        "tower_id": site.towers["A"], "unit_type_id": site.types["2 BHK"], "number": "A-0301", "floor": 3,
        "position": 1, "facing": "East", "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    assert (
        await call(api, "POST", site.path("/units"), json={**base, "tower_id": str(uuid.uuid4())})
    ).status_code == 422
    assert (
        await call(
            api, "POST", site.path("/units"), json={**base, "unit_type_id": str(uuid.uuid4())}
        )
    ).status_code == 422
    too_high = await call(
        api, "POST", site.path("/units"), json={**base, "tower_id": site.towers["B"], "floor": 6}
    )
    assert too_high.status_code == 422
    assert "5 floors" in too_high.json()["error"]["message"]
    assert (
        await call(api, "POST", site.path("/units"), json={**base, "number": "A-0101"})
    ).status_code == 409
    taken = await call(api, "POST", site.path("/units"), json={**base, "floor": 1, "position": 1})
    assert taken.status_code == 409
    assert "floor and position" in taken.json()["error"]["message"]


async def test_editing_needs_the_current_version_and_bumps_it(api: AsyncClient, site: Site) -> None:
    path = site.path(f"/units/{site.units['A-0101']}")
    edited = await ok(
        await call(
            api, "PATCH", path, json={"version": 1, "facing": "North", "view_label": "Garden"}
        )
    )
    assert (edited["facing"], edited["view_label"], edited["version"]) == ("North", "Garden", 2)
    stale = await call(api, "PATCH", path, json={"version": 1, "facing": "West"})
    assert stale.status_code == 409
    assert "changed by someone else" in stale.json()["error"]["message"]
    cleared = await ok(await call(api, "PATCH", path, json={"version": 2, "view_label": None}))
    assert cleared["view_label"] is None
    for bad in ({"version": 3}, {"facing": "West"}, {"version": 3, "carpet_area": None}):
        assert (await call(api, "PATCH", path, json=bad)).status_code == 422
    assert (
        await call(api, "PATCH", path, json={"version": 3, "saleable_area": "700.00"})
    ).status_code == 422  # < carpet
    assert (
        await call(api, "PATCH", path, json={"version": 3, "tower_id": str(uuid.uuid4())})
    ).status_code == 422
    assert (
        await call(
            api, "PATCH", site.path(f"/units/{uuid.uuid4()}"), json={"version": 1, "facing": "West"}
        )
    ).status_code == 404


async def test_a_rate_change_is_audited_with_old_and_new_values(
    api: AsyncClient, site: Site
) -> None:
    path = site.path(f"/units/{site.units['A-0101']}")
    await ok(await call(api, "PATCH", path, json={"version": 1, "base_rate": "5500.00"}))
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    entry = next(e for e in log["items"] if e["action"] == "Changed unit price")
    assert "A-0101" in entry["detail"]
    assert "5000.00 to 5500.00" in entry["detail"]
    assert entry["actor_label"] == "Admin Person"
    # The price follows the new rate, and only the server computed it.
    assert (await ok(await call(api, "GET", path)))["price"] == "5500000.00"


async def test_booked_and_registered_units_are_frozen(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    unit = site.units["A-0101"]
    for frozen in ("booked", "registered"):
        async with tamper(session, app_role):
            await session.execute(
                text("update units set status = :s where id = :u"), {"s": frozen, "u": unit}
            )
        version = (await ok(await call(api, "GET", site.path(f"/units/{unit}"))))["version"]
        response = await call(
            api,
            "PATCH",
            site.path(f"/units/{unit}"),
            json={"version": version, "base_rate": "1.00"},
        )
        assert response.status_code == 409
        assert "cannot be changed" in response.json()["error"]["message"]
        assert (await call(api, "DELETE", site.path(f"/units/{unit}"))).status_code == 409


async def test_only_a_never_released_unit_can_be_deleted(api: AsyncClient, site: Site) -> None:
    assert (
        await call(api, "DELETE", site.path(f"/units/{site.units['A-0101']}"))
    ).status_code == 204
    assert (await call(api, "GET", site.path(f"/units/{site.units['A-0101']}"))).status_code == 404
    assert (
        await call(api, "DELETE", site.path(f"/units/{site.units['A-0101']}"))
    ).status_code == 404
    await move(api, site, "open", ["A-0102"])
    assert (
        await call(api, "DELETE", site.path(f"/units/{site.units['A-0102']}"))
    ).status_code == 409
    await move(api, site, "hold_back", ["A-0102"])  # back to not released, but it has history
    assert (
        await call(api, "DELETE", site.path(f"/units/{site.units['A-0102']}"))
    ).status_code == 409


# --- reads: list, grid, stats ---------------------------------------------------------------------


async def test_the_list_is_paginated_stable_and_complete(api: AsyncClient, site: Site) -> None:
    first = await ok(await call(api, "GET", site.path("/units?limit=4")))
    assert (first["total"], first["limit"], first["offset"], len(first["items"])) == (6, 4, 0, 4)
    rest = await ok(await call(api, "GET", site.path("/units?limit=4&offset=4")))
    numbers = [u["number"] for u in first["items"] + rest["items"]]
    assert numbers == ["A-0101", "A-0102", "A-0201", "A-0202", "B-0101", "B-0201"]
    assert (await ok(await call(api, "GET", site.path("/units?limit=4"))))["items"] == first[
        "items"
    ]
    row = first["items"][0]
    assert {"tower_name", "unit_type_name", "carpet_area", "base_rate", "version", "price"} <= set(
        row
    )


async def test_the_grid_view_is_compact_and_allows_a_whole_tower_in_one_request(
    api: AsyncClient, site: Site
) -> None:
    grid = await ok(await call(api, "GET", site.path("/units?view=grid&limit=1000")))
    assert grid["total"] == 6
    assert set(grid["items"][0]) == {
        "id", "number", "tower_id", "unit_type_id", "floor", "position", "facing", "status",
        "saleable_area", "price", "allocation", "is_mortgaged", "inventory_number",
    }  # fmt: skip
    assert (await call(api, "GET", site.path("/units?limit=101"))).status_code == 422
    assert (await call(api, "GET", site.path("/units?view=grid&limit=1001"))).status_code == 422
    assert (await call(api, "GET", site.path("/units?view=weird"))).status_code == 422
    assert (await call(api, "GET", site.path("/units?offset=-1"))).status_code == 422


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("tower_id={A}", ["A-0101", "A-0102", "A-0201", "A-0202"]),
        ("tower_id={A}&tower_id={B}&floor_min=2", ["A-0201", "A-0202", "B-0201"]),
        ("unit_type_id={3 BHK}", ["A-0102", "A-0202", "B-0201"]),
        ("facing=East", ["A-0101", "A-0201", "B-0201"]),
        ("facing=East&facing=West", ["A-0101", "A-0102", "A-0201", "B-0201"]),
        ("floor_min=1&floor_max=1", ["A-0101", "A-0102", "B-0101"]),
        ("price_min=7000000", ["A-0102", "A-0202"]),
        ("price_max=5000000", ["A-0101", "B-0101"]),
        ("q=0201", ["A-0201", "B-0201"]),
        ("q=b-", ["B-0101", "B-0201"]),
        ("q=%25", []),  # a literal percent sign matches nothing; it is not a wildcard
        ("status=not_released", ["A-0101", "A-0102", "A-0201", "A-0202", "B-0101", "B-0201"]),
        ("status=open", []),
    ],
)
async def test_filters(api: AsyncClient, site: Site, query: str, expected: list[str]) -> None:
    for name, value in {
        **{f"{{{k}}}": v for k, v in site.towers.items()},
        **{f"{{{k}}}": v for k, v in site.types.items()},
    }.items():
        query = query.replace(name, value)
    page = await ok(await call(api, "GET", site.path(f"/units?{query}&limit=100")))
    assert [u["number"] for u in page["items"]] == expected
    assert page["total"] == len(expected)


async def test_stats_use_the_same_filters_and_are_consistent_with_the_list(
    api: AsyncClient, site: Site
) -> None:
    await move(api, site, "open", ["A-0101", "A-0102", "B-0101"])
    await move(api, site, "hold", ["A-0101"], SALES)
    by_status = await ok(await call(api, "GET", site.path("/units/stats")))
    assert by_status["total"] == 6
    assert {r["key"]: r["count"] for r in by_status["rows"]} == {
        "not_released": 3, "open": 2, "hold": 1, "booked": 0, "registered": 0,
    }  # fmt: skip
    assert [r["key"] for r in by_status["rows"]] == [
        "not_released",
        "open",
        "hold",
        "booked",
        "registered",
    ]

    tower = site.towers["A"]
    filtered = await ok(await call(api, "GET", site.path(f"/units/stats?tower_id={tower}")))
    listed = await ok(await call(api, "GET", site.path(f"/units?tower_id={tower}&limit=100")))
    assert filtered["total"] == listed["total"] == 4
    by_tower = await ok(await call(api, "GET", site.path("/units/stats?group_by=tower")))
    assert [(r["label"], r["count"]) for r in by_tower["rows"]] == [("A", 4), ("B", 2)]
    by_type = await ok(
        await call(api, "GET", site.path("/units/stats?group_by=unit_type&facing=East"))
    )
    assert [(r["label"], r["count"]) for r in by_type["rows"]] == [("2 BHK", 2), ("3 BHK", 1)]
    assert (await call(api, "GET", site.path("/units/stats?group_by=floor"))).status_code == 422


# --- the status machine -----------------------------------------------------------------------------

ACTIONS = ["open", "hold_back", "hold", "release", "extend"]


async def test_every_allowed_transition_and_its_history(api: AsyncClient, site: Site) -> None:
    unit = "A-0101"
    assert await status_of(api, site, unit) == "not_released"
    assert (await ok(await move(api, site, "open", [unit], note="launch")))["changed"] == 1
    assert await status_of(api, site, unit) == "open"
    await ok(await move(api, site, "hold", [unit], SALES, note="Mr Rao is visiting"))
    assert await status_of(api, site, unit) == "hold"
    await ok(await move(api, site, "release", [unit], SALES))
    assert await status_of(api, site, unit) == "open"
    await ok(await move(api, site, "hold_back", [unit]))
    assert await status_of(api, site, unit) == "not_released"

    detail = await ok(
        await call(api, "GET", site.path(f"/units/{site.units[unit]}?include=history"))
    )
    steps = [
        (h["from_status"], h["to_status"], h["changed_by_label"])
        for h in reversed(detail["history"])
    ]
    assert steps == [
        ("not_released", "open", "Admin Person"),
        ("open", "hold", "Sales Person"),
        ("hold", "open", "Sales Person"),
        ("open", "not_released", "Admin Person"),
    ]
    assert (
        next(
            h
            for h in detail["history"]
            if h["to_status"] == "open" and h["from_status"] == "not_released"
        )["reason"]
        == "launch"
    )
    without = await ok(await call(api, "GET", site.path(f"/units/{site.units[unit]}")))
    assert without["history"] is None


@pytest.mark.parametrize(
    ("start", "action"),
    [
        ("not_released", "hold_back"),
        ("not_released", "hold"),
        ("not_released", "release"),
        ("not_released", "extend"),
        ("open", "open"),
        ("open", "release"),
        ("open", "extend"),
        ("hold", "open"),
        ("hold", "hold_back"),
        ("hold", "hold"),
        ("booked", "open"),
        ("booked", "hold_back"),
        ("booked", "hold"),
        ("booked", "release"),
        ("registered", "open"),
        ("registered", "hold"),
    ],
)
async def test_every_disallowed_transition_is_a_conflict_and_changes_nothing(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole, start: str, action: str
) -> None:
    unit = site.units["A-0101"]
    if start == "hold":
        await move(api, site, "open", ["A-0101"])
        await move(api, site, "hold", ["A-0101"], SALES)
    else:
        async with tamper(session, app_role):
            await session.execute(
                text("update units set status = :s where id = :u"), {"s": start, "u": unit}
            )
    before = await ok(await call(api, "GET", site.path(f"/units/{unit}?include=history")))
    response = await move(api, site, action, ["A-0101"])
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"
    after = await ok(await call(api, "GET", site.path(f"/units/{unit}?include=history")))
    assert after["status"] == before["status"] == (start if start != "hold" else "hold")
    assert after["history"] == before["history"]
    assert after["hold"] == before["hold"]


async def test_a_bulk_call_reports_what_changed_and_what_was_skipped(
    api: AsyncClient, site: Site
) -> None:
    await move(api, site, "open", ["A-0101"])
    result = await ok(
        await move(
            api, site, "open", ["A-0101", "A-0102", "A-0201", str(uuid.uuid4())[:0] or "A-0202"]
        )
    )
    assert (result["changed"], result["skipped"]) == (3, 1)
    assert {u["number"] for u in result["changed_units"]} == {"A-0102", "A-0201", "A-0202"}
    skipped = result["skipped_units"][0]
    assert skipped["number"] == "A-0101"
    assert skipped["reason"] == "The unit is open for booking; it must be not released."
    unknown = await ok(
        await call(
            api,
            "POST",
            site.path("/units/transitions"),
            json={"action": "open", "unit_ids": [str(uuid.uuid4())]},
        )
        if False
        else await call(
            api,
            "POST",
            site.path("/units/transitions"),
            json={"action": "open", "unit_ids": [site.units["B-0101"], str(uuid.uuid4())]},
        )
    )
    assert unknown["changed"] == 1
    assert unknown["skipped_units"][0] == {
        "id": unknown["skipped_units"][0]["id"],
        "number": None,
        "reason": "Not found in this project.",
    }
    # The same ids twice change a unit once.
    twice = await ok(await move(api, site, "open", ["B-0201", "B-0201"]))
    assert twice["changed"] == 1


async def test_bulk_by_filters_acts_on_exactly_what_the_list_showed(
    api: AsyncClient, site: Site
) -> None:
    filters = {"tower_id": [site.towers["A"]], "floor_min": 2, "floor_max": 2}
    shown = await ok(
        await call(
            api,
            "GET",
            site.path(f"/units?tower_id={site.towers['A']}&floor_min=2&floor_max=2&limit=100"),
        )
    )
    result = await ok(
        await call(
            api,
            "POST",
            site.path("/units/transitions"),
            json={"action": "open", "filters": filters},
        )
    )
    assert (
        sorted(u["number"] for u in result["changed_units"])
        == sorted(u["number"] for u in shown["items"])
        == ["A-0201", "A-0202"]
    )
    stats = await ok(await call(api, "GET", site.path("/units/stats")))
    assert {r["key"]: r["count"] for r in stats["rows"]}["open"] == 2
    # The filter on status uses what the units are now, so a second run finds nothing to open.
    again = await ok(
        await call(
            api,
            "POST",
            site.path("/units/transitions"),
            json={"action": "open", "filters": {**filters, "status": ["not_released"]}},
        )
    )
    assert again["changed"] == again["skipped"] == 0


async def test_a_transition_request_chooses_ids_or_filters_but_not_both_or_neither(
    api: AsyncClient, site: Site
) -> None:
    path = site.path("/units/transitions")
    assert (await call(api, "POST", path, json={"action": "open"})).status_code == 422
    both = {"action": "open", "unit_ids": [site.units["A-0101"]], "filters": {}}
    assert (await call(api, "POST", path, json=both)).status_code == 422
    assert (
        await call(api, "POST", path, json={"action": "open", "unit_ids": []})
    ).status_code == 422
    assert (
        await call(api, "POST", path, json={"action": "close", "unit_ids": [site.units["A-0101"]]})
    ).status_code == 422
    assert (
        await call(
            api,
            "POST",
            path,
            json={"action": "open", "unit_ids": [site.units["A-0101"]], "status": "booked"},
        )
    ).status_code == 422


async def test_every_transition_is_audited_once_per_call(api: AsyncClient, site: Site) -> None:
    await move(api, site, "open", ["A-0101", "A-0102", "A-0201"], note="phase 1")
    await move(api, site, "hold", ["A-0101"], SALES)
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    actions = [(e["action"], e["detail"], e["actor_label"]) for e in log["items"]]
    assert ("Opened units for booking", "3 changed, 0 skipped (phase 1)", "Admin Person") in actions
    assert ("Placed hold", "1 changed, 0 skipped", "Sales Person") in actions
    assert (
        len([a for a in actions if a[0] == "Opened units for booking"]) == 1
    )  # one entry, not three


async def test_history_cannot_be_edited_or_deleted(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    await move(api, site, "open", ["A-0101"])
    async with tamper(session, app_role):
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin_nested():
                await session.execute(text("update unit_status_history set reason = 'x'"))
    async with tamper(session, app_role):
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin_nested():
                await session.execute(text("delete from unit_status_history"))


# --- holds ---------------------------------------------------------------------------------------


async def test_a_hold_records_who_until_when_and_is_one_per_unit(
    api: AsyncClient, site: Site
) -> None:
    await open_all(api, site)
    await ok(await move(api, site, "hold", ["A-0101"], SALES, note="Mr Rao"))
    detail = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0101']}")))
    hold = detail["hold"]
    assert (hold["held_by_label"], hold["note"], hold["extended"]) == (
        "Sales Person",
        "Mr Rao",
        False,
    )
    assert detail["status"] == "hold"
    assert (
        detail["hold"]["expires_at"] > detail["server_time"]
    )  # the countdown needs no client clock
    # Another executive pressing Hold on the same unit loses.
    second = await move(api, site, "hold", ["A-0101"], SALES2)
    assert second.status_code == 409
    assert "on hold" in second.json()["error"]["message"]


async def test_the_database_allows_only_one_active_hold_per_unit(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101"], SALES)
    async with tamper(session, app_role):
        with pytest.raises(IntegrityError, match="uq_unit_holds_one_active"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "insert into unit_holds (organization_id, unit_id, held_by_label, expires_at) "
                        "select organization_id, id, 'x', now() + interval '1 hour' from units where id = :u"
                    ),
                    {"u": site.units["A-0101"]},
                )


async def test_a_person_can_only_hold_so_many_units_at_once(api: AsyncClient, site: Site) -> None:
    app = api._transport.app  # type: ignore[attr-defined]
    app.state.settings = app.state.settings.model_copy(
        update={"inventory_max_active_holds_per_user": 2}
    )
    await open_all(api, site)
    result = await ok(await move(api, site, "hold", ["A-0101", "A-0102", "A-0201"], SALES))
    assert (result["changed"], result["skipped"]) == (2, 1)
    assert result["skipped_units"][0]["reason"] == "Hold limit reached (2 active holds)."
    third = await move(api, site, "hold", ["A-0202"], SALES)
    assert third.status_code == 409
    # Someone else has their own allowance, and releasing one frees a place.
    assert (await move(api, site, "hold", ["A-0202"], SALES2)).status_code == 200
    await ok(await move(api, site, "release", ["A-0101"], SALES))
    assert (await move(api, site, "hold", ["B-0101"], SALES)).status_code == 200


async def test_the_holder_or_a_manager_can_release_but_nobody_else(
    api: AsyncClient, site: Site
) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101"], SALES)
    other = await move(api, site, "release", ["A-0101"], SALES2)
    assert other.status_code == 409
    assert other.json()["error"]["message"] == "Held by someone else."
    assert (await move(api, site, "release", ["A-0101"], PM)).status_code == 200  # inventory:open
    assert await status_of(api, site, "A-0101") == "open"


async def test_a_manager_can_extend_a_hold_once(api: AsyncClient, site: Site) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101"], SALES)
    path = site.path(f"/units/{site.units['A-0101']}")
    first = (await ok(await call(api, "GET", path)))["hold"]["expires_at"]
    assert (await move(api, site, "extend", ["A-0101"], SALES)).status_code == 403
    await ok(await move(api, site, "extend", ["A-0101"]))
    extended = (await ok(await call(api, "GET", path)))["hold"]
    assert extended["extended"] is True
    assert extended["expires_at"] > first
    again = await move(api, site, "extend", ["A-0101"])
    assert again.status_code == 409
    assert "already extended" in again.json()["error"]["message"]


async def expire(session: AsyncSession, app_role: AppRole, unit: str) -> None:
    async with tamper(session, app_role):
        await session.execute(
            text(
                "update unit_holds set expires_at = now() - interval '1 hour' where unit_id = :u and released_at is null"
            ),
            {"u": unit},
        )


async def test_an_expired_hold_is_invisible_to_reads_even_before_the_sweep_runs(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101"], SALES)
    await expire(session, app_role, site.units["A-0101"])

    detail = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0101']}")))
    assert (detail["status"], detail["hold"]) == ("open", None)
    listed = await ok(await call(api, "GET", site.path("/units?status=open&limit=100")))
    assert "A-0101" in [u["number"] for u in listed["items"]]
    assert "A-0101" not in [
        u["number"]
        for u in (await ok(await call(api, "GET", site.path("/units?status=hold"))))["items"]
    ]
    stats = {
        r["key"]: r["count"]
        for r in (await ok(await call(api, "GET", site.path("/units/stats"))))["rows"]
    }
    assert (stats["open"], stats["hold"]) == (6, 0)
    # An expired hold does not count against the person's allowance either.
    app = api._transport.app  # type: ignore[attr-defined]
    app.state.settings = app.state.settings.model_copy(
        update={"inventory_max_active_holds_per_user": 1}
    )
    assert (await move(api, site, "hold", ["A-0102"], SALES)).status_code == 200


async def test_an_expired_hold_can_be_replaced_without_the_sweep(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101"], SALES)
    await expire(session, app_role, site.units["A-0101"])
    await ok(await move(api, site, "hold", ["A-0101"], SALES2))
    detail = await ok(
        await call(api, "GET", site.path(f"/units/{site.units['A-0101']}?include=history"))
    )
    assert detail["hold"]["held_by_label"] == "Sales2 Person"
    steps = [
        (h["from_status"], h["to_status"], h["changed_by_label"])
        for h in reversed(detail["history"])
    ]
    assert ("hold", "open", "system") in steps  # the expiry that was written when it was replaced
    assert steps[-1] == ("open", "hold", "Sales2 Person")


async def test_the_sweep_returns_expired_holds_to_open_with_a_history_row(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101", "A-0102"], SALES)
    await expire(session, app_role, site.units["A-0101"])
    async with tamper(session, app_role):
        assert await sweep_expired_holds(session) == 1
        assert await sweep_expired_holds(session) == 0  # safe to run again
        rows = (
            await session.execute(
                text(
                    "select to_status, changed_by_label, reason from unit_status_history where unit_id = :u order by created_at"
                ),
                {"u": site.units["A-0101"]},
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        ("open", "Admin Person", None),
        ("hold", "Sales Person", None),
        ("open", "system", "hold expired"),
    ]
    assert await status_of(api, site, "A-0101") == "open"
    assert await status_of(api, site, "A-0102") == "hold"  # still live
    await move(api, site, "hold", ["A-0101"], SALES2)  # and it can be held again


async def test_hold_back_works_on_a_unit_whose_hold_has_expired(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    await open_all(api, site)
    await move(api, site, "hold", ["A-0101"], SALES)
    await expire(session, app_role, site.units["A-0101"])
    assert (await ok(await move(api, site, "hold_back", ["A-0101"])))["changed"] == 1
    assert await status_of(api, site, "A-0101") == "not_released"


# --- parking -------------------------------------------------------------------------------------


async def slot(api: AsyncClient, site: Site, bay: int, **extra: Any) -> dict[str, Any]:
    created: dict[str, Any] = await ok(
        await call(
            api,
            "POST",
            site.path("/parking-slots"),
            json={"area_id": site.area, "bay_number": bay, **extra},
        ),
        201,
    )
    return created


async def test_parking_bays_are_created_allotted_freed_and_sold_separately(
    api: AsyncClient, site: Site
) -> None:
    free = await slot(api, site, 1)
    assert (free["status"], free["unit_id"], free["area_name"]) == ("free", None, "Basement 1")
    unit = site.units["A-0101"]
    allotted = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{free['id']}"),
            json={"version": 1, "status": "allotted", "unit_id": unit},
        )
    )
    assert (allotted["status"], allotted["unit_number"], allotted["version"]) == (
        "allotted",
        "A-0101",
        2,
    )
    detail = await ok(await call(api, "GET", site.path(f"/units/{unit}")))
    assert [(s["bay_number"], s["area_name"]) for s in detail["parking_slots"]] == [
        (1, "Basement 1")
    ]

    again = await call(
        api,
        "PATCH",
        site.path(f"/parking-slots/{free['id']}"),
        json={"version": 2, "status": "allotted", "unit_id": site.units["A-0102"]},
    )
    assert again.status_code == 409
    assert "Only a free bay" in again.json()["error"]["message"]
    to_sale = await call(
        api,
        "PATCH",
        site.path(f"/parking-slots/{free['id']}"),
        json={"version": 2, "status": "separate_sale", "sale_price": "300000.00"},
    )
    assert to_sale.status_code == 409  # free it first

    freed = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{free['id']}"),
            json={"version": 2, "status": "free"},
        )
    )
    assert (freed["status"], freed["unit_id"]) == ("free", None)
    sale = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{free['id']}"),
            json={"version": 3, "status": "separate_sale", "sale_price": "300000.00"},
        )
    )
    assert (sale["status"], sale["sale_price"]) == ("separate_sale", "300000.00")
    # A bay offered for sale cannot be allotted until it is freed.
    blocked = await call(
        api,
        "PATCH",
        site.path(f"/parking-slots/{free['id']}"),
        json={"version": 4, "status": "allotted", "unit_id": unit},
    )
    assert blocked.status_code == 409
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    assert {"Allotted parking", "Freed parking", "Offered parking for sale"} <= {
        e["action"] for e in log["items"]
    }


async def test_a_unit_can_have_several_bays_but_a_bay_has_one_unit(
    api: AsyncClient, site: Site
) -> None:
    unit = site.units["A-0101"]
    for bay in (1, 2):
        created = await slot(api, site, bay)
        await ok(
            await call(
                api,
                "PATCH",
                site.path(f"/parking-slots/{created['id']}"),
                json={"version": 1, "status": "allotted", "unit_id": unit},
            )
        )
    detail = await ok(await call(api, "GET", site.path(f"/units/{unit}")))
    assert [s["bay_number"] for s in detail["parking_slots"]] == [1, 2]
    # A unit with bays cannot be deleted out from under them.
    assert (await call(api, "DELETE", site.path(f"/units/{unit}"))).status_code == 409


async def test_parking_rules_and_validation(api: AsyncClient, site: Site) -> None:
    await slot(api, site, 1)
    assert (
        await call(
            api, "POST", site.path("/parking-slots"), json={"area_id": site.area, "bay_number": 1}
        )
    ).status_code == 409
    assert (
        await call(
            api,
            "POST",
            site.path("/parking-slots"),
            json={"area_id": str(uuid.uuid4()), "bay_number": 9},
        )
    ).status_code == 422
    bad_creates = [
        {"area_id": site.area, "bay_number": 0},
        {"area_id": site.area, "bay_number": 5, "status": "separate_sale"},
        {"area_id": site.area, "bay_number": 5, "sale_price": "10.00"},
        {"area_id": site.area, "bay_number": 5, "status": "allotted"},
        {"area_id": site.area, "bay_number": 5, "sale_price": "-1", "status": "separate_sale"},
    ]
    for payload in bad_creates:
        assert (
            await call(api, "POST", site.path("/parking-slots"), json=payload)
        ).status_code == 422, payload
    created = await slot(api, site, 7)
    path = site.path(f"/parking-slots/{created['id']}")
    for bad in (
        {"version": 1, "status": "allotted"},
        {"version": 1, "status": "free", "unit_id": site.units["A-0101"]},
        {"version": 1, "status": "separate_sale"},
        {"version": 1, "status": "free", "sale_price": "5.00"},
        {"status": "free"},
    ):
        assert (await call(api, "PATCH", path, json=bad)).status_code == 422, bad
    assert (
        await call(
            api,
            "PATCH",
            path,
            json={"version": 1, "status": "allotted", "unit_id": str(uuid.uuid4())},
        )
    ).status_code == 422
    await ok(
        await call(
            api, "PATCH", path, json={"version": 1, "status": "separate_sale", "sale_price": "1.00"}
        )
    )
    assert (
        await call(api, "PATCH", path, json={"version": 1, "status": "free"})
    ).status_code == 409  # stale
    assert (
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{uuid.uuid4()}"),
            json={"version": 1, "status": "free"},
        )
    ).status_code == 404


async def test_a_bay_cannot_be_allotted_to_a_unit_of_another_project(
    api: AsyncClient, site: Site
) -> None:
    other = await build_site(api, ADMIN, "maple")
    created = await slot(api, site, 1)
    response = await call(
        api, "PATCH", site.path(f"/parking-slots/{created['id']}"),
        json={"version": 1, "status": "allotted", "unit_id": other.units["A-0101"]},
    )  # fmt: skip
    assert response.status_code == 422
    assert "Unknown unit" in response.json()["error"]["message"]


async def test_parking_slots_are_listed_with_filters(api: AsyncClient, site: Site) -> None:
    for bay in (1, 2, 3):
        await slot(api, site, bay)
    second = await ok(
        await call(api, "POST", site.path("/parking-areas"), json={"name": "Basement 2"}), 201
    )
    await ok(
        await call(
            api,
            "POST",
            site.path("/parking-slots"),
            json={
                "area_id": second["id"],
                "bay_number": 1,
                "status": "separate_sale",
                "sale_price": "250000.00",
            },
        ),
        201,
    )
    everything = await ok(await call(api, "GET", site.path("/parking-slots?limit=100")))
    assert [(s["area_name"], s["bay_number"]) for s in everything["items"]] == [
        ("Basement 1", 1), ("Basement 1", 2), ("Basement 1", 3), ("Basement 2", 1),
    ]  # fmt: skip
    assert everything["total"] == 4
    only = await ok(await call(api, "GET", site.path(f"/parking-slots?area_id={second['id']}")))
    assert only["total"] == 1
    sale = await ok(await call(api, "GET", site.path("/parking-slots?status=separate_sale")))
    assert sale["items"][0]["sale_price"] == "250000.00"
    assert (await ok(await call(api, "GET", site.path("/parking-slots?limit=2&offset=3"))))[
        "items"
    ][0]["area_name"] == "Basement 2"
    assert (await call(api, "GET", site.path("/parking-slots?status=taken"))).status_code == 422


# --- import --------------------------------------------------------------------------------------

HEADER = "tower,number,floor,position,unit_type,facing,view,carpet_area,saleable_area,base_rate,floor_rise_amount,view_charge_amount\n"


def unit_csv(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows) + "\n").encode()


async def do_import(
    api: AsyncClient,
    site: Site,
    body: bytes,
    dry_run: bool,
    kind: str = "units",
    who: str = ADMIN,
    ctype: str = "text/csv",
) -> Response:
    return await call(
        api,
        "POST",
        site.path(f"/inventory/import?kind={kind}&dry_run={'true' if dry_run else 'false'}"),
        who,
        content=body,
        headers={"Content-Type": ctype},
    )


async def count_units(api: AsyncClient, site: Site) -> int:
    return int((await ok(await call(api, "GET", site.path("/units?limit=1"))))["total"])


async def test_an_import_dry_run_writes_nothing_and_a_real_run_creates_the_units(
    api: AsyncClient, site: Site
) -> None:
    body = unit_csv(
        "A,A-0301,3,1,2 BHK,East,Garden,800,1000,5000,0,0",
        "A,A-0302,3,2,3 BHK,West,,1100,1400,5000,20000,10000",
    )
    before = await count_units(api, site)
    dry = await ok(await do_import(api, site, body, True))
    assert (dry["dry_run"], dry["ok"], dry["created"], dry["errors"]) == (True, True, 2, [])
    assert await count_units(api, site) == before  # nothing written
    real = await ok(await do_import(api, site, body, False))
    assert (real["dry_run"], real["created"], real["updated"], real["unchanged"]) == (
        False,
        2,
        0,
        0,
    )
    assert await count_units(api, site) == before + 2
    created = await ok(await call(api, "GET", site.path("/units?q=A-0302")))
    assert created["items"][0]["price"] == "7030000.00"
    # The default is the safe one: no flag means a dry run.
    default = await call(
        api,
        "POST",
        site.path("/inventory/import"),
        content=unit_csv("A,A-0303,3,3,2 BHK,East,,800,1000,5000,0,0"),
        headers={"Content-Type": "text/csv"},
    )
    assert (await ok(default))["dry_run"] is True
    assert await count_units(api, site) == before + 2


async def test_importing_the_same_file_again_changes_nothing_and_changes_are_updates(
    api: AsyncClient, site: Site
) -> None:
    row = "A,A-0301,3,1,2 BHK,East,Garden,800,1000,5000,0,0"
    await ok(await do_import(api, site, unit_csv(row), False))
    detail = await ok(await call(api, "GET", site.path("/units?q=A-0301")))
    again = await ok(await do_import(api, site, unit_csv(row), False))
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 1)
    after = await ok(await call(api, "GET", site.path("/units?q=A-0301")))
    assert after["items"][0]["version"] == detail["items"][0]["version"]  # nothing was touched
    changed = await ok(await do_import(api, site, unit_csv(row.replace(",5000,", ",5200,")), False))
    assert (changed["updated"], changed["unchanged"]) == (1, 0)
    assert (await ok(await call(api, "GET", site.path("/units?q=A-0301"))))["items"][0][
        "base_rate"
    ] == "5200.00"


async def test_an_import_never_changes_a_booked_or_registered_unit(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    async with tamper(session, app_role):
        await session.execute(
            text("update units set status = 'booked' where id = :u"), {"u": site.units["A-0101"]}
        )
        await session.execute(
            text("update units set status = 'registered' where id = :u"),
            {"u": site.units["A-0102"]},
        )
    body = unit_csv(
        "A,A-0101,1,1,2 BHK,East,,800,1000,9999,0,0",
        "A,A-0102,1,2,3 BHK,West,,1100,1400,9999,0,0",
        "A,A-0201,2,1,2 BHK,East,,800,1000,9999,0,0",
    )
    report = await ok(await do_import(api, site, body, False))
    assert (report["updated"], len(report["skipped"])) == (1, 2)
    assert {s["row"] for s in report["skipped"]} == {2, 3}
    assert "booked" in report["skipped"][0]["message"]
    assert (await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0101']}"))))[
        "base_rate"
    ] == "5000.00"
    assert (await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0201']}"))))[
        "base_rate"
    ] == "9999.00"


async def test_an_import_with_errors_lists_every_row_and_is_all_or_nothing(
    api: AsyncClient, site: Site
) -> None:
    body = unit_csv(
        "A,A-0301,3,1,2 BHK,East,,800,1000,5000,0,0",  # fine
        "Z,A-0302,3,2,2 BHK,East,,800,1000,5000,0,0",  # unknown tower
        "A,A-0303,3,3,9 BHK,East,,800,1000,5000,0,0",  # unknown unit type
        "A,A-0304,3,4,2 BHK,Up,,800,1000,5000,0,0",  # bad facing
        "A,A-0305,3,5,2 BHK,East,,800,700,5000,0,0",  # saleable below carpet
        "A,A-0301,3,6,2 BHK,East,,800,1000,5000,0,0",  # number repeated
        "A,A-0307,3,1,2 BHK,East,,800,1000,5000,0,0",  # same place as the first row
        "B,B-0308,6,1,2 BHK,East,,800,1000,5000,0,0",  # above the tower
        "A,A-0309,x,1,2 BHK,East,,800,1000,5000,0,0",  # not a number
    )
    dry = await ok(await do_import(api, site, body, True))
    assert dry["ok"] is False
    assert [e["row"] for e in dry["errors"]] == [3, 4, 5, 6, 7, 8, 9, 10]
    assert "unknown tower 'Z'" in dry["errors"][0]["message"]
    assert "5 floors" in dry["errors"][6]["message"]
    before = await count_units(api, site)
    real = await do_import(api, site, body, False)
    assert real.status_code == 422
    assert real.json()["error"]["details"][0] == {
        "field": "row 3",
        "message": dry["errors"][0]["message"],
    }
    assert await count_units(api, site) == before  # even the valid first row was not imported


async def test_an_import_cannot_collide_with_an_existing_position(
    api: AsyncClient, site: Site
) -> None:
    body = unit_csv(
        "A,A-0999,1,1,2 BHK,East,,800,1000,5000,0,0"
    )  # A floor 1 position 1 is A-0101's
    assert (await do_import(api, site, body, False)).status_code == 409
    assert await count_units(api, site) == 6


@pytest.mark.parametrize(
    ("body", "ctype", "code"),
    [
        (b"", "text/csv", 422),
        (HEADER.encode(), "text/csv", 422),  # no rows
        (b"tower,number\nA,A-1\n", "text/csv", 422),  # missing columns
        (b"\xff\xfe\x00bad", "text/csv", 422),  # not UTF-8
        (unit_csv("A,A-1,1,1,2 BHK,East,,800,1000,5000,0,0"), "application/json", 415),
        (unit_csv("A,A-1,1,1,2 BHK,East,,800,1000,5000,0,0"), "application/pdf", 415),
        (b"x" * 2_100_000, "text/csv", 413),
    ],
)
async def test_an_import_file_is_checked_before_it_is_read(
    api: AsyncClient, site: Site, body: bytes, ctype: str, code: int
) -> None:
    assert (await do_import(api, site, body, True, ctype=ctype)).status_code == code


async def test_an_import_has_a_row_limit(api: AsyncClient, site: Site) -> None:
    rows = [f"A,A-{n:04d},1,{n},2 BHK,East,,800,1000,5000,0,0" for n in range(1, 5002)]
    assert (await do_import(api, site, unit_csv(*rows), True)).status_code == 422


async def test_importing_parking_bays(api: AsyncClient, site: Site) -> None:
    body = b"area,bay_number,status,sale_price\nBasement 1,1,,\nBasement 1,2,separate_sale,250000\nBasement 1,3,free,\n"
    dry = await ok(await do_import(api, site, body, True, kind="parking"))
    assert (dry["kind"], dry["created"], dry["ok"]) == ("parking", 3, True)
    assert (await ok(await call(api, "GET", site.path("/parking-slots"))))["total"] == 0
    await ok(await do_import(api, site, body, False, kind="parking"))
    slots = await ok(await call(api, "GET", site.path("/parking-slots?limit=100")))
    assert [(s["bay_number"], s["status"], s["sale_price"]) for s in slots["items"]] == [
        (1, "free", None), (2, "separate_sale", "250000.00"), (3, "free", None),
    ]  # fmt: skip
    again = await ok(await do_import(api, site, body, False, kind="parking"))
    assert (again["created"], again["unchanged"]) == (0, 3)
    # An allotted bay is skipped, never changed.
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/parking-slots/{slots['items'][0]['id']}"),
            json={"version": 1, "status": "allotted", "unit_id": site.units["A-0101"]},
        )
    )
    skipped = await ok(
        await do_import(
            api, site, b"area,bay_number,status\nBasement 1,1,free\n", False, kind="parking"
        )
    )
    assert len(skipped["skipped"]) == 1
    bad = b"area,bay_number,status,sale_price\nBasement 9,1,,\nBasement 1,4,separate_sale,\nBasement 1,5,,\nBasement 1,5,,\n"
    report = await ok(await do_import(api, site, bad, True, kind="parking"))
    assert [e["row"] for e in report["errors"]] == [2, 3, 5]
    assert (await do_import(api, site, bad, False, kind="parking")).status_code == 422


async def test_an_import_is_audited_once_with_counts(api: AsyncClient, site: Site) -> None:
    await ok(
        await do_import(api, site, unit_csv("A,A-0301,3,1,2 BHK,East,,800,1000,5000,0,0"), False)
    )
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Inventory&limit=100"))
    entry = next(e for e in log["items"] if e["action"] == "Imported units")
    assert entry["detail"] == "1 created, 0 updated, 0 unchanged, 0 skipped"


# --- tenancy at the database ---------------------------------------------------------------------


async def test_the_database_refuses_a_cross_organization_link(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    other = await build_site(api, BETA, "beta-tower")
    async with tamper(session, app_role):
        beta_org = await session.scalar(
            text("select organization_id from towers where id = :t"), {"t": other.towers["A"]}
        )
        with pytest.raises(IntegrityError, match="fk_units_tower_id_towers"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "insert into units (organization_id, project_id, tower_id, unit_type_id, number, floor, position, "
                        "facing, carpet_area, saleable_area, base_rate, inventory_number) "
                        "select :o, p.id, :t, :k, 'X-1', 1, 99, 'East', 10, 10, 1, 999 "
                        "from projects p where p.id = :p"
                    ),
                    {
                        "o": beta_org,
                        "t": site.towers["A"],
                        "k": other.types["2 BHK"],
                        "p": other.project,
                    },
                )


async def test_row_level_security_hides_other_organizations_rows(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    other = await build_site(api, BETA, "beta-tower")
    async with tamper(session, app_role):
        both = await session.scalar(text("select count(*) from units"))
    assert both == 12
    await call(
        api, "GET", other.path("/units"), BETA
    )  # binds Beta's organization on this connection
    visible = await session.scalar(text("select count(*) from units"))
    assert visible == (
        12
        if (
            await session.scalar(text("select rolsuper from pg_roles where rolname = current_user"))
        )
        else 6
    )


# --- shape of the work: queries and settings -----------------------------------------------------


async def test_listing_many_units_uses_a_fixed_number_of_queries(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    def statements(path: str) -> int:
        return 0  # replaced below

    counted: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        counted.append(statement)

    engine = session.bind.engine if hasattr(session.bind, "engine") else session.bind  # type: ignore[union-attr]
    sync_engine = engine.sync_engine  # type: ignore[union-attr]

    async def queries_for_grid() -> int:
        counted.clear()
        event.listen(sync_engine, "before_cursor_execute", record)
        try:
            await ok(await call(api, "GET", site.path("/units?view=grid&limit=1000")))
        finally:
            event.remove(sync_engine, "before_cursor_execute", record)
        return len([s for s in counted if "FROM units" in s or "units" in s.split("FROM")[-1][:40]])

    few = await queries_for_grid()
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into units (organization_id, project_id, tower_id, unit_type_id, number, floor, position, facing, "
                "carpet_area, saleable_area, base_rate, inventory_number) "
                "select t.organization_id, t.project_id, t.id, (select id from unit_types where project_id = t.project_id limit 1), "
                "'Z-' || g, 100 + g, 1, 'East', 800, 1000, 5000, 1000 + g "
                "from towers t, generate_series(1, 300) g where t.id = :t"
            ),
            {"t": site.towers["A"]},
        )
    many = await queries_for_grid()
    page = await ok(await call(api, "GET", site.path("/units?view=grid&limit=1000")))
    assert page["total"] == 306
    assert many == few  # 306 units, the same number of queries as 6


def test_the_default_hold_settings() -> None:
    settings = get_settings()
    assert settings.inventory_hold_hours == 48
    assert settings.inventory_max_active_holds_per_user == 5


# --- floor plan parameters -------------------------------------------------------------------


def _use_parameters(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str) -> None:
    path = tmp_path / "floor_plans.json"
    path.write_text(content)
    monkeypatch.setattr(floor_plans, "PARAMETERS_FILE", path)
    monkeypatch.setattr(floor_plans, "_cached", None)


def test_the_shipped_floor_plan_parameters_are_valid() -> None:
    parameters = floor_plans.read_parameters(floor_plans.PARAMETERS_FILE)
    assert {"2 BHK", "3 BHK"} <= set(parameters.unit_types)


async def test_a_flat_gets_its_types_rooms_from_the_parameter_file(
    api: AsyncClient, site: Site
) -> None:
    plan = await ok(
        await call(api, "GET", site.path(f"/units/{site.units['A-0101']}/floor-plan"), VIEWER)
    )
    expected = floor_plans.read_parameters(floor_plans.PARAMETERS_FILE).unit_types["2 BHK"]
    assert plan["unit_number"] == "A-0101"
    assert plan["unit_type_name"] == "2 BHK"
    assert plan["source"] == "unit_type"
    assert plan["carpet_area"] == "800.00"
    assert plan["rooms"] == [r.model_dump() for r in expected]
    assert plan["total_sqft"] == sum(r.sqft for r in expected)


async def test_a_flats_own_entry_wins_over_its_type(
    api: AsyncClient, site: Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_parameters(
        monkeypatch,
        tmp_path,
        '{"version": 1, "unit_types": {"3 BHK": [{"name": "Hall", "kind": "living", "sqft": 99}]},'
        ' "flats": {"A-0102": [{"name": "Big hall", "kind": "living", "sqft": 400},'
        ' {"name": "Bedroom", "kind": "bedroom", "sqft": 150}]}}',
    )
    own = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0102']}/floor-plan")))
    assert own["source"] == "flat"
    assert [r["name"] for r in own["rooms"]] == ["Big hall", "Bedroom"]
    assert own["total_sqft"] == 550
    typed = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0202']}/floor-plan")))
    assert typed["source"] == "unit_type"
    assert typed["rooms"] == [{"name": "Hall", "kind": "living", "sqft": 99}]


async def test_a_flat_without_parameters_has_no_floor_plan(
    api: AsyncClient, site: Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_parameters(monkeypatch, tmp_path, '{"version": 1}')
    response = await call(api, "GET", site.path(f"/units/{site.units['A-0101']}/floor-plan"))
    assert response.status_code == 404
    assert "A-0101" in response.json()["error"]["message"]


async def test_a_broken_parameter_file_says_where(
    api: AsyncClient, site: Site, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_parameters(
        monkeypatch,
        tmp_path,
        '{"version": 1, "unit_types": {"2 BHK": [{"name": "Hall", "kind": "garage", "sqft": 99}]}}',
    )
    response = await call(api, "GET", site.path(f"/units/{site.units['A-0101']}/floor-plan"))
    assert response.status_code == 500
    assert response.json()["error"]["message"].startswith(
        "floor_plans.json is not valid at unit_types.2 BHK.0.kind"
    )


async def test_another_organizations_flat_has_no_floor_plan(api: AsyncClient, site: Site) -> None:
    response = await call(api, "GET", site.path(f"/units/{site.units['A-0101']}/floor-plan"), BETA)
    assert response.status_code == 404


async def test_the_buildings_are_placed_on_the_site_plan_all_together(
    api: AsyncClient, site: Site
) -> None:
    a, b = site.towers["A"], site.towers["B"]
    plan = {
        "towers": [
            {"tower_id": a, "x_m": "12.50", "y_m": "-30", "rotation": 90},
            {"tower_id": b, "x_m": "-40", "y_m": "15.25"},
        ]
    }
    placed = {
        t["name"]: t
        for t in await ok(await call(api, "PUT", site.path("/towers/layout"), json=plan))
    }
    assert (placed["A"]["site_x_m"], placed["A"]["site_y_m"], placed["A"]["site_rotation"]) == (
        "12.50", "-30.00", 90,
    )  # fmt: skip
    assert (placed["B"]["site_x_m"], placed["B"]["site_rotation"]) == ("-40.00", 0)
    structure = await ok(await call(api, "GET", site.path("/structure")))
    assert {t["name"]: t["site_x_m"] for t in structure["towers"]} == {"A": "12.50", "B": "-40.00"}

    # A building given no coordinates goes back to the automatic placement, and loses its turn.
    reset = {"towers": [{"tower_id": a, "rotation": 180}]}
    again = {
        t["name"]: t
        for t in await ok(await call(api, "PUT", site.path("/towers/layout"), json=reset))
    }
    assert (again["A"]["site_x_m"], again["A"]["site_y_m"], again["A"]["site_rotation"]) == (
        None, None, 0,
    )  # fmt: skip
    assert again["B"]["site_x_m"] == "-40.00"  # not named, so left where it was


@pytest.mark.parametrize(
    "bad",
    [
        {"x_m": "10"},
        {"y_m": "10"},
        {"x_m": "2001", "y_m": "0"},
        {"x_m": "0", "y_m": "-2001"},
        {"x_m": "0", "y_m": "0", "rotation": 45},
        {"x_m": "0.123", "y_m": "0"},
    ],
)
async def test_a_site_position_is_checked(
    api: AsyncClient, site: Site, bad: dict[str, Any]
) -> None:
    body = {"towers": [{"tower_id": site.towers["A"], **bad}]}
    assert (await call(api, "PUT", site.path("/towers/layout"), json=body)).status_code == 422


async def test_the_site_plan_only_takes_the_buildings_of_the_project_once_each(
    api: AsyncClient, site: Site
) -> None:
    a = site.towers["A"]
    here = {"x_m": "1", "y_m": "1"}
    for towers in (
        [{"tower_id": a, **here}, {"tower_id": a, **here}],
        [{"tower_id": str(uuid.uuid4()), **here}],
        [],
    ):
        response = await call(api, "PUT", site.path("/towers/layout"), json={"towers": towers})
        assert response.status_code == 422
    one = {"towers": [{"tower_id": a, **here}]}
    for who in (SALES, VIEWER):
        assert (
            await call(api, "PUT", site.path("/towers/layout"), who, json=one)
        ).status_code == 403
    assert (await call(api, "PUT", site.path("/towers/layout"), None, json=one)).status_code == 401
    assert (await call(api, "PUT", site.path("/towers/layout"), BETA, json=one)).status_code == 404


async def test_the_roads_are_saved_with_the_buildings_and_replaced_together(
    api: AsyncClient, site: Site
) -> None:
    a = site.towers["A"]
    here = [{"tower_id": a, "x_m": "0", "y_m": "0"}]
    main = {
        "name": "Project entrance & internal road",
        "x1_m": "-60",
        "y1_m": "40",
        "x2_m": "60",
        "y2_m": "40",
    }
    side = {
        "name": "Side road",
        "x1_m": "10.5",
        "y1_m": "-20",
        "x2_m": "10.5",
        "y2_m": "40",
        "width_m": "9",
    }
    await ok(
        await call(
            api, "PUT", site.path("/towers/layout"), json={"towers": here, "roads": [main, side]}
        )
    )
    roads = {
        r["name"]: r
        for r in (await ok(await call(api, "GET", site.path("/structure"))))["site_roads"]
    }
    assert set(roads) == {"Project entrance & internal road", "Side road"}
    assert roads["Side road"]["width_m"] == "9.00"
    assert roads["Project entrance & internal road"]["width_m"] == "6.00"  # the usual width

    # Saving the buildings without naming the roads leaves the roads alone.
    await ok(await call(api, "PUT", site.path("/towers/layout"), json={"towers": here}))
    structure = await ok(await call(api, "GET", site.path("/structure")))
    assert len(structure["site_roads"]) == 2

    # A list replaces them all; an empty list takes them all away.
    await ok(
        await call(api, "PUT", site.path("/towers/layout"), json={"towers": here, "roads": [side]})
    )
    structure = await ok(await call(api, "GET", site.path("/structure")))
    assert [r["name"] for r in structure["site_roads"]] == ["Side road"]
    await ok(
        await call(api, "PUT", site.path("/towers/layout"), json={"towers": here, "roads": []})
    )
    assert (await ok(await call(api, "GET", site.path("/structure"))))["site_roads"] == []


@pytest.mark.parametrize(
    "bad",
    [
        {"x2_m": "5", "y2_m": "5"},  # slanted
        {"x2_m": "0", "y2_m": "0"},  # no length
        {"width_m": "1"},
        {"width_m": "51"},
        {"x2_m": "2001", "y2_m": "0"},
        {"name": ""},
        {"name": "x" * 61},
        {"colour": "red"},
    ],
)
async def test_a_road_is_checked(api: AsyncClient, site: Site, bad: dict[str, Any]) -> None:
    road = {"name": "Road", "x1_m": "0", "y1_m": "0", "x2_m": "40", "y2_m": "0", **bad}
    body = {"towers": [{"tower_id": site.towers["A"], "x_m": "0", "y_m": "0"}], "roads": [road]}
    assert (await call(api, "PUT", site.path("/towers/layout"), json=body)).status_code == 422


def _square(x: int, y: int, size: int) -> list[list[str]]:
    return [
        [str(x), str(y)],
        [str(x + size), str(y)],
        [str(x + size), str(y + size)],
        [str(x), str(y + size)],
    ]


async def test_the_boundary_and_amenities_are_saved_with_the_plan(
    api: AsyncClient, site: Site
) -> None:
    here = [{"tower_id": site.towers["A"], "x_m": "0", "y_m": "0"}]
    wall = {"kind": "boundary", "name": "Site boundary", "points": _square(-100, -100, 200)}
    court = {
        "kind": "amenity",
        "category": "court",
        "name": "Basketball court",
        "points": [["30", "30"], ["58", "30"], ["58", "45"], ["30", "45"]],
    }
    park = {
        "kind": "amenity",
        "category": "park",
        "name": "Central park",
        "points": _square(-60, 20, 30),
    }
    path = site.path("/towers/layout")
    await ok(await call(api, "PUT", path, json={"towers": here, "shapes": [wall, court, park]}))
    shapes = (await ok(await call(api, "GET", site.path("/structure"))))["site_shapes"]
    by_name = {s["name"]: s for s in shapes}
    assert set(by_name) == {"Site boundary", "Basketball court", "Central park"}
    assert by_name["Basketball court"]["category"] == "court"
    assert by_name["Basketball court"]["points"][1] == ["58.00", "30.00"]
    assert by_name["Site boundary"]["kind"] == "boundary"

    # Saving the buildings without the shapes leaves them alone; a list replaces them all.
    await ok(await call(api, "PUT", path, json={"towers": here}))
    structure = await ok(await call(api, "GET", site.path("/structure")))
    assert len(structure["site_shapes"]) == 3
    await ok(await call(api, "PUT", path, json={"towers": here, "shapes": [court]}))
    structure = await ok(await call(api, "GET", site.path("/structure")))
    assert [s["name"] for s in structure["site_shapes"]] == ["Basketball court"]
    await ok(await call(api, "PUT", path, json={"towers": here, "shapes": []}))
    assert (await ok(await call(api, "GET", site.path("/structure"))))["site_shapes"] == []


@pytest.mark.parametrize(
    "bad",
    [
        {"points": [["0", "0"], ["10", "0"]]},  # two corners
        {"points": [["0", "0"], ["10", "0"], ["20", "0"]]},  # in a line: no area
        {"points": [["0", "0"], ["10", "0"], ["10", "0"], ["10", "10"]]},  # a repeated corner
        {"points": [["0", "0"], ["10", "10"], ["10", "0"], ["0", "10"]]},  # sides cross (a bow tie)
        {"points": [["0", "0"], ["2001", "0"], ["0", "10"]]},
        {"category": "casino"},
        {"kind": "wall"},
        {"name": ""},
        {"colour": "green"},
    ],
)
async def test_a_drawn_shape_is_checked(api: AsyncClient, site: Site, bad: dict[str, Any]) -> None:
    shape = {"kind": "amenity", "name": "Park", "points": _square(0, 0, 10), **bad}
    body = {"towers": [{"tower_id": site.towers["A"], "x_m": "0", "y_m": "0"}], "shapes": [shape]}
    assert (await call(api, "PUT", site.path("/towers/layout"), json=body)).status_code == 422


async def test_a_project_has_only_one_boundary(api: AsyncClient, site: Site) -> None:
    wall = {"kind": "boundary", "name": "Wall", "points": _square(0, 0, 50)}
    body = {
        "towers": [{"tower_id": site.towers["A"], "x_m": "0", "y_m": "0"}],
        "shapes": [wall, {**wall, "name": "Second wall"}],
    }
    assert (await call(api, "PUT", site.path("/towers/layout"), json=body)).status_code == 422
