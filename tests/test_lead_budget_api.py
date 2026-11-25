# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""A lead's budget: entry, edit, list, filters, segments, import and export."""

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient

from app.modules.leads.normalise import parse_budget
from tests.test_inventory_api import ADMIN, api, call, ok, world  # noqa: F401  (fixtures)
from tests.test_leads_api import Setup, add, site, upload  # noqa: F401  (fixtures)

CRORE = 10_000_000


async def lead_with(api: AsyncClient, site: Setup, n: int, budget: Any) -> str:
    _, made = await add(api, site, phone=f"+91987650020{n}", budget=budget)
    return str(made["lead_id"])


async def rows(api: AsyncClient, site: Setup, query: str = "") -> list[dict[str, Any]]:
    page = await ok(await call(api, "GET", site.path(f"/leads?limit=100{query}")))
    return list(page["items"])


@pytest.mark.parametrize(
    ("cell", "rupees"),
    [
        ("1.4 Cr", 14_000_000),
        ("1.4cr", 14_000_000),
        ("2 crores", 20_000_000),
        ("95 L", 9_500_000),
        ("95 lakh", 9_500_000),
        ("85 Lacs", 8_500_000),
        ("1,40,00,000", 14_000_000),
        ("Rs 80,00,000", 8_000_000),
        ("₹1.2 crore", 12_000_000),
        ("INR 9500000", 9_500_000),
        ("50k", 50_000),
        ("95" + chr(0xA0) + "L", 9_500_000),  # a no-break space pasted from a spreadsheet
        ("", None),
    ],
)
def test_budget_cells_are_read_the_way_people_write_them(cell: str, rupees: int | None) -> None:
    assert parse_budget(cell) == (None if rupees is None else Decimal(rupees))


@pytest.mark.parametrize("cell", ["about a crore", "1.4 Cr 2", "-5 L", "0", "2000 Cr"])
def test_unreadable_budgets_are_refused(cell: str) -> None:
    with pytest.raises(ValueError, match=r"amount|outside"):
        parse_budget(cell)


async def test_a_lead_keeps_its_budget(api: AsyncClient, site: Setup) -> None:
    lead = await lead_with(api, site, 1, 14_000_000)
    detail = await ok(await call(api, "GET", site.path(f"/leads/{lead}")))
    assert Decimal(detail["budget"]) == Decimal(14_000_000)
    assert Decimal((await rows(api, site))[0]["budget"]) == Decimal(14_000_000)
    path = site.path(f"/leads/{lead}")
    changed = await ok(
        await call(
            api, "PATCH", path, ADMIN, json={"version": detail["version"], "budget": "9500000"}
        )
    )
    assert Decimal(changed["budget"]) == Decimal(9_500_000)
    cleared = await ok(
        await call(api, "PATCH", path, ADMIN, json={"version": changed["version"], "budget": None})
    )
    assert cleared["budget"] is None


@pytest.mark.parametrize("budget", [0, -1, 20_000_000_000, "1.234", "lots"])
async def test_a_wrong_budget_is_refused(api: AsyncClient, site: Setup, budget: Any) -> None:
    body = {"source_id": site.source, "phone": "+919876500299", "budget": budget}
    response = await call(api, "POST", site.path("/leads"), ADMIN, json=body)
    assert response.status_code == 422


async def test_the_leads_list_filters_on_budget(api: AsyncClient, site: Setup) -> None:
    low = await lead_with(api, site, 1, 8_000_000)
    high = await lead_with(api, site, 2, 14_000_000)
    await lead_with(api, site, 3, None)  # no budget: never matches a budget filter
    above = await rows(api, site, f"&budget_min={CRORE}")
    assert [r["id"] for r in above] == [high]
    below = await rows(api, site, f"&budget_max={CRORE}")
    assert [r["id"] for r in below] == [low]
    assert len(await rows(api, site)) == 3


async def test_a_segment_of_hot_leads_above_one_crore(api: AsyncClient, site: Setup) -> None:
    hot_rich = (await add(api, site, phone="+919876500211", rating="Hot", budget=14_000_000))[1]
    await add(api, site, phone="+919876500212", rating="Hot", budget=9_500_000)
    await add(api, site, phone="+919876500213", rating="Warm", budget=20_000_000)
    await add(api, site, phone="+919876500214", rating="Hot")
    rules = {"rating": ["Hot"], "budget_min": CRORE}
    count = await ok(
        await call(api, "POST", site.path("/lead-segments/preview"), ADMIN, json={"rules": rules})
    )
    assert count == {"count": 1}
    segment = await ok(
        await call(
            api, "POST", site.path("/lead-segments"), ADMIN,
            json={"name": "Hot above 1 Cr", "rules": rules},
        ),
        201,
    )  # fmt: skip
    assert segment["member_count"] == 1
    assert Decimal(segment["rules"]["budget_min"]) == Decimal(CRORE)
    members = await rows(api, site, f"&segment_id={segment['id']}")
    assert [r["id"] for r in members] == [hot_rich["lead_id"]]
    # Raising a lead's budget brings it into the segment.
    detail = await ok(await call(api, "GET", site.path(f"/leads/{members[0]['id']}")))
    assert detail["rating"] == "Hot"
    second = (await rows(api, site, "&budget_max=9500000"))[0]
    lead = await ok(await call(api, "GET", site.path(f"/leads/{second['id']}")))
    await ok(
        await call(
            api, "PATCH", site.path(f"/leads/{second['id']}"), ADMIN,
            json={"version": lead["version"], "budget": 11_000_000},
        )
    )  # fmt: skip
    again = await ok(await call(api, "GET", site.path(f"/lead-segments/{segment['id']}")))
    assert again["member_count"] == 2


async def test_segment_budget_bounds_must_make_sense(api: AsyncClient, site: Setup) -> None:
    rules = {"budget_min": 2 * CRORE, "budget_max": CRORE}
    response = await call(
        api, "POST", site.path("/lead-segments/preview"), ADMIN, json={"rules": rules}
    )
    assert response.status_code == 422


async def test_import_reads_the_budget_column(api: AsyncClient, site: Setup) -> None:
    csv = (
        "Name,Mobile,Source,Budget\n"
        "Asha Rao,9876500301,Instagram,1.4 Cr\n"
        "Ravi Kumar,9876500302,Instagram,95 L\n"
        "Meera Das,9876500303,Instagram,\n"
    )
    done = await ok(await upload(api, site, csv, query="?dry_run=false"))
    assert done["created"] == 3
    budgets = {r["first_name"]: r["budget"] for r in await rows(api, site)}
    assert Decimal(budgets["Asha"]) == Decimal(14_000_000)
    assert Decimal(budgets["Ravi"]) == Decimal(9_500_000)
    assert budgets["Meera"] is None


async def test_an_unreadable_budget_fails_the_import_with_its_row(
    api: AsyncClient, site: Setup
) -> None:
    csv = "Name,Mobile,Source,Budget\nAsha Rao,9876500301,Instagram,about a crore\n"
    preview = await ok(await upload(api, site, csv))
    assert [(e["row"], e["field"]) for e in preview["errors"]] == [(2, "budget")]
    report = await ok(await upload(api, site, csv, query="?dry_run=false"))
    assert report["status"] == "failed"
    assert [(e["row"], e["field"]) for e in report["errors"]] == [(2, "budget")]
    assert await rows(api, site) == []


async def test_export_has_the_budget(api: AsyncClient, site: Setup) -> None:
    await lead_with(api, site, 1, 14_000_000)
    response = await call(api, "GET", site.path("/leads/export"))
    assert response.status_code == 200
    header, first = response.text.splitlines()[:2]
    columns = header.split(",")
    assert "budget" in columns
    assert Decimal(first.split(",")[columns.index("budget")]) == Decimal(14_000_000)
