# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Workbook import (preview, then confirm into a draft) and exports, with the shared fixture."""

import io
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.files import TrustAllScanner
from app.core.storage import document_storage
from app.db.tenancy import clear_bindings
from app.modules.planhub.files import scan_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import ADMIN, VIEWER, call, key, minimal_xlsx, ok, user_id

GRID = {
    "November": [("A", 2450, 7900), ("B", 2285, 7950), ("C", 1875, 8000)],
    "December": [("A", 2070, 8000), ("B", 2070, 8000), ("C", 1785, 8100)],
    "January": [("A", 2285, 7950), ("B", 2070, 8000), ("C", 1785, 8100)],
    "Febuary": [("A", 2285, 8000), ("B", 2070, 8000), ("C", 2055, 8100)],
    "Mar": [("A", 2450, 7900), ("B", 2070, 8000), ("C", 1785, 8100)],
    "April": [("A", 2070, 8000), ("B", 2285, 8000), ("C", 2055, 8100)],
}


def workbook(*, bad_cell: bool = False) -> bytes:
    rows = [
        ["", "", "", "", "Current Status"],
        ["", "", "", "", "Tower-A", "0.45"],
        ["", "Tower", "Size", "Avg Price", "Flat Cost", "Nov", "Dec"],
    ]
    for month, items in GRID.items():
        for i, (tower, size, rate) in enumerate(items):
            rows.append(
                [
                    month if i == 0 else "",
                    tower,
                    str(size),
                    "oops" if bad_cell and rate == 8100 else str(rate),
                    str(size * rate),
                ]
            )
    rows.append(["", "", "37800", "", "302628000"])  # the totals row is not a sale
    rows.append(["", "", "", "", "Sales", "5252075"])
    return minimal_xlsx(rows)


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


COLUMNS = [
    {"column": "A", "field": "month"},
    {"column": "Tower", "field": "tower"},
    {"column": "Size", "field": "area_per_unit_sqft"},
    {"column": "Avg Price", "field": "rate_per_sqft"},
]


async def site_with_three_towers(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> fs.Fin:
    fin = await fs.build(api, session, app_role)
    tower_c = await ok(
        await call(api, "POST", fin.path("/towers"), ADMIN, json={"name": "C", "floors": 9}), 201
    )
    fin.site.towers["C"] = tower_c["id"]
    kind = next(iter(fin.site.types.values()))
    for tower in ("A", "B", "C"):
        for n in range(1, 8):
            await ok(
                await call(
                    api,
                    "POST",
                    fin.path("/units"),
                    ADMIN,
                    json={
                        "tower_id": fin.site.towers[tower],
                        "unit_type_id": kind,
                        "number": f"{tower}-X{n:02d}",
                        "floor": (n - 1) // 2 + 1,
                        "position": (n - 1) % 2 + 3,
                        "facing": "East",
                        "carpet_area": "800.00",
                        "saleable_area": "1000.00",
                        "base_rate": "5000.00",
                        "floor_rise_amount": "0.00",
                        "view_charge_amount": "0.00",
                    },
                ),
                201,
            )
    await ok(
        await call(
            api,
            "POST",
            fin.path("/payment-plans"),
            ADMIN,
            json={
                "name": "Standard",
                "is_default": True,
                "milestones": [
                    {"name": "Booking", "percent": "10", "trigger": "on_booking", "due_in_days": 0},
                    {
                        "name": "Rest",
                        "percent": "90",
                        "trigger": "on_registration",
                        "due_in_days": 7,
                    },
                ],
            },
        ),
        201,
    )
    return fin


async def upload_book(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, fin: fs.Fin, raw: bytes
) -> str:
    made = await call(
        api,
        "POST",
        fin.path("/planning-files"),
        ADMIN,
        data={"purpose": "import_xlsx"},
        files={"file": ("projections.xlsx", io.BytesIO(raw), "application/octet-stream")},
        headers=key(),
    )
    assert made.status_code == 201, made.text
    async with inv.tamper(session, app_role):
        await scan_pending(session, document_storage(get_settings()), TrustAllScanner())
    return str(made.json()["document_id"])


async def test_the_projection_workbook_imports_into_one_draft_plan(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await site_with_three_towers(api, session, app_role)
    doc = await upload_book(api, session, app_role, fin, workbook())
    body = {"document_id": doc, "kind": "sales", "first_month": "2026-11-01", "columns": COLUMNS}
    preview = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=body, headers=key()
        )
    )
    assert (preview["accepted_rows"], preview["rejected_rows"]) == (18, 0)
    assert preview["errors"] == []
    assert preview["totals"] == {"units": 18, "area_sqft": "37800", "sales_value": "302628000.00"}
    # Nothing exists yet: a preview creates no plan.
    assert (await ok(await call(api, "GET", fin.path("/sales-plans"), ADMIN)))["items"] == []
    confirm = {"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}
    done = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/confirm"), ADMIN, json=confirm, headers=key()
        ),
        201,
    )
    assert len(done["draft_ids"]) == 1
    again = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/confirm"), ADMIN, json=confirm, headers=key()
        ),
        201,
    )
    assert again == done  # confirming twice makes one draft
    plans = (await ok(await call(api, "GET", fin.path("/sales-plans"), ADMIN)))["items"]
    assert len(plans) == 1
    plan = plans[0]
    assert plan["status"] == "draft"
    assert len(plan["lines"]) == 18
    assert plan["totals"]["sales_value"] == "302628000.00"
    # The sheet runs Nov to Apr: the year rolls over after December.
    assert sorted({ln["month"] for ln in plan["lines"]}) == [
        "2026-11-01", "2026-12-01", "2027-01-01", "2027-02-01", "2027-03-01", "2027-04-01",
    ]  # fmt: skip
    assert plan["date_from"] == "2026-11-01"
    assert plan["date_to"] == "2027-04-30"


async def test_bad_cells_are_reported_by_row_and_block_the_confirmation(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await site_with_three_towers(api, session, app_role)
    doc = await upload_book(api, session, app_role, fin, workbook(bad_cell=True))
    body = {"document_id": doc, "kind": "sales", "first_month": "2026-11-01", "columns": COLUMNS}
    preview = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=body, headers=key()
        )
    )
    assert preview["rejected_rows"] == 5
    assert {e["issue"]["code"] for e in preview["errors"]} == {"number_invalid"}
    assert all(e["row"] >= 4 for e in preview["errors"])
    refused = await call(
        api, "POST", fin.path("/planning-imports/confirm"), ADMIN,
        json={"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}, headers=key(),
    )  # fmt: skip
    assert refused.status_code == 422
    assert (await ok(await call(api, "GET", fin.path("/sales-plans"), ADMIN)))["items"] == []


async def test_a_plan_that_sells_more_than_the_towers_hold_is_a_conflict_not_a_draft(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    await ok(
        await call(api, "POST", fin.path("/payment-plans"), ADMIN, json={
            "name": "Standard", "is_default": True,
            "milestones": [{"name": "All", "percent": "100", "trigger": "on_booking", "due_in_days": 0}]}),
        201,
    )  # fmt: skip
    rows = [["", "Tower", "Size", "Avg Price"], *[["Nov", "B", "1000", "5000"]] * 1]
    rows = [
        rows[0],
        ["Nov", "B", "1000", "5000"],
        ["Dec", "B", "1000", "5000"],
        ["Jan", "B", "1000", "5000"],
    ]
    doc = await upload_book(api, session, app_role, fin, minimal_xlsx(rows))
    body = {"document_id": doc, "kind": "sales", "first_month": "2026-11-01", "columns": COLUMNS}
    preview = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=body, headers=key()
        )
    )
    assert "capacity_exceeded" in {
        e["issue"]["code"] for e in preview["errors"]
    }  # tower B holds two


async def test_import_needs_the_permission_and_the_right_kind_of_file(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await site_with_three_towers(api, session, app_role)
    doc = await upload_book(api, session, app_role, fin, workbook())
    body = {"document_id": doc, "kind": "sales", "first_month": "2026-11-01", "columns": COLUMNS}
    assert (
        await call(
            api, "POST", fin.path("/planning-imports/preview"), VIEWER, json=body, headers=key()
        )
    ).status_code == 403
    missing = {**body, "columns": COLUMNS[:2]}
    assert (
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=missing, headers=key()
        )
    ).status_code == 422
    other = {**body, "kind": "marketing"}
    assert (
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=other, headers=key()
        )
    ).status_code == 422
    foreign = {**body, "document_id": "00000000-0000-4000-8000-0000000000aa"}
    assert (
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=foreign, headers=key()
        )
    ).status_code == 422


async def export_of(
    api: AsyncClient, fin: fs.Fin, kind: str, source: str, fmt: str = "xlsx", who: str = ADMIN
) -> Any:
    return await call(
        api,
        "POST",
        fin.path("/planning-exports"),
        who,
        json={
            "kind": kind,
            "source_id": source,
            "format": fmt,
            "date_from": "2026-11-01",
            "date_to": "2027-05-01",
        },
        headers=key(),
    )


async def test_an_export_is_plain_data_stored_privately_and_scoped(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await site_with_three_towers(api, session, app_role)
    doc = await upload_book(api, session, app_role, fin, workbook())
    body = {"document_id": doc, "kind": "sales", "first_month": "2026-11-01", "columns": COLUMNS}
    preview = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=body, headers=key()
        )
    )
    done = await ok(
        await call(api, "POST", fin.path("/planning-imports/confirm"), ADMIN,
                   json={"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}, headers=key()),
        201,
    )  # fmt: skip
    plan_id = done["draft_ids"][0]
    made = await export_of(api, fin, "sales", plan_id)
    assert made.status_code == 201, made.text
    document = made.json()
    got = await call(
        api, "GET", fin.path(f"/planning-files/{document['document_id']}/download"), ADMIN
    )
    assert got.status_code == 200
    assert got.content[:2] == b"PK"  # a workbook
    pdf = await export_of(api, fin, "sales", plan_id, "pdf")
    assert pdf.status_code == 201
    assert pdf.json()["media_type"] == "application/pdf"
    # A person who cannot see sales plans cannot export them.
    assert (await export_of(api, fin, "sales", plan_id, who=VIEWER)).status_code == 403
    # An unknown source is not found, and another organization sees nothing.
    assert (
        await export_of(api, fin, "sales", "00000000-0000-4000-8000-0000000000bb")
    ).status_code == 404
    assert (await export_of(api, fin, "sales", plan_id, who=inv.BETA)).status_code == 404
    _ = user_id


async def make_tower_plan(
    api: AsyncClient, fin: fs.Fin, tower: str, name: str, *, default: bool = False
) -> dict[str, Any]:
    return dict(
        await ok(
            await call(
                api, "POST", fin.path("/payment-plans"), ADMIN,
                json={
                    "name": name, "tower_id": fin.site.towers[tower], "is_default": default,
                    "milestones": [
                        {"name": "Booking", "percent": "20", "trigger": "on_booking", "due_in_days": 0},
                        {"name": "Rest", "percent": "80", "trigger": "on_registration", "due_in_days": 7},
                    ],
                },
            ),
            201,
        )
    )  # fmt: skip


async def preview_of(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, fin: fs.Fin
) -> Any:
    doc = await upload_book(api, session, app_role, fin, workbook())
    body = {"document_id": doc, "kind": "sales", "first_month": "2026-11-01", "columns": COLUMNS}
    return await ok(
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=body, headers=key()
        )
    )


async def test_the_importer_gives_each_tower_its_own_payment_plan(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await site_with_three_towers(api, session, app_role)
    own = await make_tower_plan(api, fin, "C", "Tower C plan")
    preview = await preview_of(api, session, app_role, fin)
    assert (preview["accepted_rows"], preview["rejected_rows"]) == (18, 0)
    confirm = {"preview_id": preview["preview_id"], "source_digest": preview["source_digest"]}
    await ok(
        await call(
            api, "POST", fin.path("/planning-imports/confirm"), ADMIN, json=confirm, headers=key()
        ),
        201,
    )
    plan = (await ok(await call(api, "GET", fin.path("/sales-plans"), ADMIN)))["items"][0]
    by_tower: dict[str, set[str]] = {}
    for line in plan["lines"]:
        by_tower.setdefault(line["tower_id"], set()).add(line["payment_plan_id"])
    assert by_tower[fin.site.towers["C"]] == {own["id"]}  # tower C follows its own plan
    default = by_tower[fin.site.towers["A"]]
    assert len(default) == 1
    assert default == by_tower[fin.site.towers["B"]]
    assert own["id"] not in default  # the other towers keep the project's default
