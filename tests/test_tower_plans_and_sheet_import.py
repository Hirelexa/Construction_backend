# ruff: noqa: PT018  (imported fixtures are re-declared as parameters; compound asserts)
"""Tower payment plans with their construction stages, and importing a price sheet (an Excel laid
out the way a sales team keeps its inventory).

The API tests run as the superuser and as a plain role, where row level security really applies.
"""

import io
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import xlsx
from app.modules.inventory import importer
from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import ADMIN, TODAY, apply_plan, build, call, get, make_plan, ok

world = fx.world
accounts = fx.accounts
api = fx.api

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def workbook(rows: list[list[Any]]) -> bytes:
    """A real .xlsx file: inline strings for text, numbers as numbers."""

    def cell(ref: str, value: Any) -> str:
        if isinstance(value, int | float | Decimal):
            return f'<c r="{ref}"><v>{value}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'

    def letter(i: int) -> str:
        return chr(65 + i) if i < 26 else chr(64 + i // 26) + chr(65 + i % 26)

    body = "".join(
        f'<row r="{r}">'
        + "".join(cell(f"{letter(c)}{r}", v) for c, v in enumerate(row) if v != "")
        + "</row>"
        for r, row in enumerate(rows, start=1)
    )
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
            '<sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>',
        )
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{main}"><sheetData>{body}'
                   "</sheetData></worksheet>")  # fmt: skip
    return out.getvalue()


HEADER = [
    "Sl.No", "TOWER", "FLOOR NO.", "FLAT NO.", "SIZES", "FACING", "BASIC PRICE",
    "FACING CHARGES", "CORNER FACING", "TOTLET FACING", "CLUB VIEW", "FLOOR RISE",
    "AMENITIES & INFRASTRUCTURE CHARGES", "UNIT COST", "CAR PARKING", "STATUS",
    "READY TO MOVE IN", "CORPUS", "MAINTENANCE", "SHARE", "MORTGAGED",
]  # fmt: skip
SHEET: list[list[Any]] = [
    HEADER,
    [1, "T", 1, 1, 2285, "WEST", "", 0, 150, 0, 0, 0, 350, 1142500, 700000, "Available", "No",
     114250, 50000, "Mortgage", "YES"],
    [2, "T", 1, 2, 2070, "EAST", "", 100, 0, 150, 150, 50, 350, 1656000, 700000, "Booked", "No",
     103500, 50000, "Landlorg MG", "NO"],
    [3, "T", 2, 1, 1785, "west", "", 0, 0, 0, 0, 25, 350, 669375, 700000, "Available", "No",
     89250, 50000, "Booked", "NO"],
]  # fmt: skip


# --- the pure parts ---------------------------------------------------------------------------


def test_an_excel_price_sheet_becomes_the_apps_unit_columns() -> None:
    raw = workbook(SHEET)
    assert xlsx.is_xlsx(raw) and importer.is_price_sheet(raw)
    table = importer.parse_table(raw, importer.SHEET_REQUIRED)
    assert table[0][1]["number"] == "1" and table[0][1]["saleable_area"] == "2285"
    converted = [importer.sheet_unit(v, Decimal("8000")) for _, v in table]
    rows, errors = importer.check_rows(
        [(i, out) for i, (out, _) in enumerate(converted, start=2)], importer.UnitRow
    )
    assert errors == []
    first, second, third = (r for _, r in rows)
    assert (first.number, first.position, first.facing) == ("T-0101", 1, "West")
    assert first.base_rate == Decimal("8500")  # 8000 basic + 350 amenities + 150 corner
    assert (second.number, second.facing, second.view) == ("T-0102", "East", "Club view")
    # Each flat's price is the sheet's unit cost plus the basic price over its size.
    for (_, sheet_row), (_, r) in zip(table, rows, strict=True):
        cost = Decimal(sheet_row["unit_cost"]) + Decimal(sheet_row["saleable_area"]) * 8000
        assert r.saleable_area * r.base_rate + r.floor_rise_amount + r.view_charge_amount == cost
    assert third.facing == "West" and third.carpet_area == third.saleable_area
    extras = [e for _, e in converted]
    assert (extras[0].allocation, extras[0].is_mortgaged, extras[0].is_corner) == (
        "developer", True, True,
    )  # fmt: skip
    assert (extras[1].allocation, extras[1].is_mortgaged) == ("landowner", True)
    assert "Booked in file" in extras[1].labels and "Toilet facing" in extras[1].labels
    assert extras[2].allocation is None and "Share to confirm" in extras[2].labels
    assert extras[0].corpus_fund == Decimal("114250")
    assert importer.allocation_of("Bonsai") == ("developer", False)
    assert importer.allocation_of("Landlord") == ("landowner", False)


def test_a_file_in_the_apps_own_columns_is_not_a_price_sheet() -> None:
    header = ",".join(importer.UNIT_REQUIRED).encode()
    assert not importer.is_price_sheet(header + b"\nA,A-1,1,1,2 BHK,East,800,1000,5000\n")


# --- importing it --------------------------------------------------------------------------------


async def test_a_price_sheet_imports_with_its_towers_types_and_facts(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)

    async def send(dry_run: bool, **params: Any) -> Any:
        query = "&".join([f"dry_run={'true' if dry_run else 'false'}",
                          *(f"{k}={v}" for k, v in params.items())])  # fmt: skip
        return await call(api, "POST", fin.path(f"/inventory/import?{query}"), ADMIN,
                          content=workbook(SHEET), headers={"Content-Type": XLSX})  # fmt: skip

    no_price = await send(True)
    assert no_price.status_code == 422 and "basic price" in no_price.text
    unknown = await ok(await send(True, default_base_rate=8000))
    assert not unknown["ok"] and "unknown tower 'T'" in unknown["errors"][0]["message"]

    preview = await ok(await send(True, default_base_rate=8000, create_missing="true"))
    assert preview["ok"] and preview["created"] == 3
    said = " | ".join(n["message"] for n in preview["notes"])
    assert "tower 'T' is created with 2 floors" in said
    assert "3 flat(s): carpet area is not in the file" in said
    done = await ok(await send(False, default_base_rate=8000, create_missing="true"))
    assert done["created"] == 3

    units = (await get(api, fin, "/units", limit=100, q="T-01"))["items"]
    by_number = {u["number"]: u for u in units}
    flat = await get(api, fin, f"/units/{by_number['T-0102']['id']}")
    assert Decimal(flat["price"]) == Decimal("1656000") + 2070 * 8000
    assert (flat["allocation"], flat["is_mortgaged"]) == ("landowner", True)
    assert "Booked in file" in flat["labels"] and Decimal(flat["corpus_fund"]) == 103500
    assert flat["status"] == "not_released"


# --- tower plans and their stages ----------------------------------------------------------------

STAGES = [("On booking", 10, "on_booking"), ("Footings", 40, "on_stage"),
          ("Before registration", 50, "on_registration")]  # fmt: skip


async def tower_plan(api: AsyncClient, fin: fx.Fin, tower: str, name: str) -> dict[str, Any]:
    body = {
        "name": name,
        "tower_id": fin.site.towers[tower],
        "milestones": [
            {"name": n, "percent": str(p), "trigger": t, "due_in_days": 7,
             "expected_on": (TODAY + timedelta(days=90)).isoformat() if t == "on_stage" else None}
            for n, p, t in STAGES
        ],
    }  # fmt: skip
    return dict(
        await ok(await call(api, "POST", fin.path("/payment-plans"), ADMIN, json=body), 201)
    )


async def test_a_booking_follows_its_towers_plan_and_a_stage_bills_the_whole_tower(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)  # the project's default plan, for towers without one
    plan_a = await tower_plan(api, fin, "A", "Tower A plan")
    assert plan_a["tower_id"] == fin.site.towers["A"]
    assert plan_a["milestones"][1]["expected_on"] == (TODAY + timedelta(days=90)).isoformat()
    twice = await call(api, "POST", fin.path("/payment-plans"), ADMIN,
                       json={"name": "Second", "tower_id": fin.site.towers["A"],
                             "milestones": [{"name": "All", "percent": "100",
                                             "trigger": "on_booking"}]})  # fmt: skip
    assert twice.status_code == 409 and "already has a plan" in twice.text

    first = await fx.booking(session, app_role, fin, "A-0101")
    second = await fx.booking(session, app_role, fin, "A-0102")
    elsewhere = await fx.booking(session, app_role, fin, "B-0101")
    schedule = await apply_plan(api, fin, first)
    assert [m["name"] for m in schedule] == [n for n, _, _ in STAGES]  # the tower's plan
    assert schedule[1]["expected_on"] == (TODAY + timedelta(days=90)).isoformat()
    await apply_plan(api, fin, second)
    other = await apply_plan(api, fin, elsewhere)
    assert [m["name"] for m in other] == [n for n, _, _ in fx.PLAN]  # the project's default

    # Footings done for Tower A: both of its bookings are billed, once.
    path = fin.path(f"/payment-plans/{plan_a['id']}/stages/2/complete")
    done = await ok(await call(api, "POST", path, ADMIN, json={}))
    assert done["changed"] == 2
    again = await ok(await call(api, "POST", path, ADMIN, json={}))
    assert again["changed"] == 0
    footings = (await get(api, fin, f"/bookings/{first}/finance"))["milestones"][1]
    assert footings["completed_at"] and footings["invoice_id"]
    plans = await get(api, fin, "/payment-plans")
    [saved] = [p for p in plans if p["id"] == plan_a["id"]]
    # A stage is completed on the project's own date (Asia/Kolkata by default), which is already
    # tomorrow in UTC from 18:30 UTC on.
    project_today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    assert saved["milestones"][1]["completed_on"] == project_today.isoformat()

    # A flat booked after footings were done is billed for them at once.
    late = await fx.booking(session, app_role, fin, "A-0201")
    late_schedule = await apply_plan(api, fin, late)
    assert late_schedule[1]["completed_at"] and late_schedule[1]["invoice_id"]

    # Only a construction stage is completed by hand.
    by_itself = await call(
        api, "POST", fin.path(f"/payment-plans/{plan_a['id']}/stages/1/complete"), ADMIN, json={}
    )
    assert by_itself.status_code == 422


def test_a_sheets_tower_matches_the_projects_tower_by_its_letter() -> None:
    keys = {importer.tower_key(n) for n in ("A", "Tower A", "tower-a", " TOWER  a ")}
    assert keys == {"a"}
    assert importer.tower_key("Block B") == "b"
    assert importer.tower_key("Tower A") != importer.tower_key("Tower B")
