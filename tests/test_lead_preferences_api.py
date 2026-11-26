# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""What a buyer is looking for: property types, purchase timeline, city and NRI. Entry, edit, list,
filters, import, export and anonymising."""

from csv import reader
from typing import Any

import pytest
from httpx import AsyncClient

from app.modules.leads.normalise import parse_property_types, parse_timeline, parse_yes_no
from tests.test_inventory_api import ADMIN, api, call, ok, world  # noqa: F401  (fixtures)
from tests.test_leads_api import Setup, add, site, upload  # noqa: F401  (fixtures)


async def lead(api: AsyncClient, site: Setup, n: int, **fields: Any) -> str:
    _, made = await add(api, site, phone=f"+91987650040{n}", **fields)
    return str(made["lead_id"])


async def rows(api: AsyncClient, site: Setup, query: str = "") -> list[dict[str, Any]]:
    page = await ok(await call(api, "GET", site.path(f"/leads?limit=100{query}")))
    return list(page["items"])


async def ids(api: AsyncClient, site: Setup, query: str) -> list[str]:
    return sorted(r["id"] for r in await rows(api, site, query))


# --- reading import cells -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cell", "types"),
    [
        ("3BHK", ["3 BHK"]),
        ("3 bhk", ["3 BHK"]),
        ("2/3 BHK", ["2 BHK", "3 BHK"]),
        ("2 & 3 BHK", ["2 BHK", "3 BHK"]),
        ("3 BHK, 2 BHK, 3bhk", ["2 BHK", "3 BHK"]),
        ("2 or 3 bhk flat", ["2 BHK", "3 BHK"]),
        ("villa", ["Villa"]),
        ("Villa / Plot", ["Villa", "Plot"]),
        ("5+ BHK", ["5+ BHK"]),
        ("6 BHK", ["5+ BHK"]),
        ("Commercial", ["Commercial"]),
        ("", []),
    ],
)
def test_property_types_are_read_the_way_people_write_them(cell: str, types: list[str]) -> None:
    assert parse_property_types(cell) == types


@pytest.mark.parametrize("cell", ["penthouse", "3 BHK villa", "0 BHK", "2.5 BHK"])
def test_unreadable_property_types_are_refused(cell: str) -> None:
    with pytest.raises(ValueError, match="property type"):
        parse_property_types(cell)


@pytest.mark.parametrize(
    ("cell", "code"),
    [
        ("immediately", "immediate"),
        ("Immediate", "immediate"),
        ("ASAP", "immediate"),
        ("1 month", "30_days"),
        ("2 weeks", "30_days"),
        ("Within 30 days", "30_days"),
        ("3 months", "90_days"),
        ("within 90 days", "90_days"),
        ("in a month", "30_days"),
        ("6 months", "6_months"),
        ("6_months", "6_months"),
        ("1 year", "later"),
        ("later", "later"),
        ("Later / just looking", "later"),
        ("just looking", "later"),
        ("", None),
    ],
)
def test_timelines_are_read_the_way_people_write_them(cell: str, code: str | None) -> None:
    assert parse_timeline(cell) == code


@pytest.mark.parametrize("cell", ["soon-ish", "few months", "next week maybe"])
def test_unreadable_timelines_are_refused(cell: str) -> None:
    with pytest.raises(ValueError, match="timeline"):
        parse_timeline(cell)


@pytest.mark.parametrize(
    ("cell", "value"),
    [("yes", True), ("Y", True), ("TRUE", True), ("no", False), ("n", False), ("", None)],
)
def test_nri_cells(cell: str, value: bool | None) -> None:
    assert parse_yes_no(cell) is value


def test_an_unreadable_nri_cell_is_refused() -> None:
    with pytest.raises(ValueError, match="yes or no"):
        parse_yes_no("Dubai")


# --- entry, edit, list ---------------------------------------------------------------------------


async def test_a_lead_keeps_what_the_buyer_is_looking_for(api: AsyncClient, site: Setup) -> None:
    made = await lead(
        api, site, 1,
        property_types=["3 BHK", "2 BHK", "3 BHK"], purchase_timeline="90_days",
        city="  Pune ", nri=True,
    )  # fmt: skip
    path = site.path(f"/leads/{made}")
    detail = await ok(await call(api, "GET", path))
    assert detail["property_types"] == ["2 BHK", "3 BHK"]  # each once, in the usual order
    assert (detail["purchase_timeline"], detail["city"], detail["nri"]) == ("90_days", "Pune", True)
    row = (await rows(api, site))[0]
    assert (row["property_types"], row["purchase_timeline"], row["city"], row["nri"]) == (
        ["2 BHK", "3 BHK"], "90_days", "Pune", True,
    )  # fmt: skip
    changed = await ok(
        await call(
            api, "PATCH", path, ADMIN,
            json={"version": detail["version"], "property_types": ["Villa"],
                  "purchase_timeline": "immediate", "city": "Dubai"},
        )
    )  # fmt: skip
    assert (changed["property_types"], changed["purchase_timeline"], changed["city"]) == (
        ["Villa"], "immediate", "Dubai",
    )  # fmt: skip
    assert changed["nri"] is True  # not sent: unchanged
    cleared = await ok(
        await call(
            api, "PATCH", path, ADMIN,
            json={"version": changed["version"], "property_types": None,
                  "purchase_timeline": None, "city": "   ", "nri": None},
        )
    )  # fmt: skip
    assert (cleared["property_types"], cleared["purchase_timeline"]) == ([], None)
    assert (cleared["city"], cleared["nri"]) == (None, False)


async def test_a_new_lead_has_none_of_them(api: AsyncClient, site: Setup) -> None:
    detail = await ok(await call(api, "GET", site.path(f"/leads/{await lead(api, site, 1)}")))
    assert (detail["property_types"], detail["purchase_timeline"]) == ([], None)
    assert (detail["city"], detail["nri"]) == (None, False)


@pytest.mark.parametrize(
    "fields",
    [
        {"property_types": ["6 BHK"]},
        {"property_types": "3 BHK"},
        {"purchase_timeline": "tomorrow"},
        {"city": "x" * 81},
        {"city": "Pune\x00"},
        {"nri": "maybe"},
    ],
)
async def test_wrong_values_are_refused(
    api: AsyncClient, site: Setup, fields: dict[str, Any]
) -> None:
    body = {"source_id": site.source, "phone": "+919876500499", **fields}
    response = await call(api, "POST", site.path("/leads"), ADMIN, json=body)
    assert response.status_code == 422, fields


async def test_the_leads_list_filters_on_them(api: AsyncClient, site: Setup) -> None:
    a = await lead(
        api, site, 1, property_types=["3 BHK"], purchase_timeline="immediate", city="Pune"
    )
    b = await lead(api, site, 2, property_types=["2 BHK", "Villa"], city="mumbai", nri=True)
    c = await lead(api, site, 3, purchase_timeline="later", nri=True)
    assert await ids(api, site, "&property_type=3 BHK&property_type=Villa") == sorted([a, b])
    assert await ids(api, site, "&purchase_timeline=immediate&purchase_timeline=later") == sorted(
        [a, c]
    )
    assert await ids(api, site, "&city=PUNE&city=Mumbai") == sorted([a, b])
    assert await ids(api, site, "&nri=true") == sorted([b, c])
    assert await ids(api, site, "&nri=false") == [a]
    assert await ids(api, site, "&nri=true&property_type=Villa") == [b]
    for query in (
        "property_type=Castle",
        "purchase_timeline=soon",
        "city=" + "x" * 81,
        "&".join(f"city=c{n}" for n in range(21)),  # at most 20 cities
    ):
        bad = await call(api, "GET", site.path(f"/leads?{query}"))
        assert bad.status_code == 422, query
    # The same filters select "everything on this filter" for a bulk action.
    done = await ok(
        await call(
            api, "POST", site.path("/leads/actions"), ADMIN,
            json={"action": "favourite", "filters": {"nri": True, "city": ["MUMBAI"]}},
        )
    )  # fmt: skip
    assert done["changed"] == 1


async def test_anonymising_erases_the_city_and_keeps_the_rest(
    api: AsyncClient, site: Setup
) -> None:
    made = await lead(
        api, site, 1, property_types=["3 BHK"], purchase_timeline="30_days", city="Pune", nri=True
    )
    await ok(
        await call(
            api, "POST", site.path("/leads/actions"), ADMIN,
            json={"action": "anonymise", "lead_ids": [made]},
        )
    )  # fmt: skip
    detail = await ok(await call(api, "GET", site.path(f"/leads/{made}")))
    assert detail["anonymized"] is True
    assert detail["city"] is None
    assert (detail["property_types"], detail["purchase_timeline"], detail["nri"]) == (
        ["3 BHK"], "30_days", True,
    )  # fmt: skip


# --- import and export ---------------------------------------------------------------------------


async def test_import_reads_the_new_columns(api: AsyncClient, site: Setup) -> None:
    csv = (
        "Name,Mobile,Source,Budget,BHK,Timeline,City,NRI\n"
        "Asha Rao,9876500401,Instagram,1.4 Cr,2/3 BHK,3 months,Pune,yes\n"
        "Ravi Kumar,9876500402,Instagram,,villa,immediately, Dubai ,n\n"
        "Meera Das,9876500403,Instagram,,,,,\n"
    )
    done = await ok(await upload(api, site, csv, query="?dry_run=false"))
    assert done["created"] == 3
    got = {
        r["first_name"]: (r["property_types"], r["purchase_timeline"], r["city"], r["nri"])
        for r in await rows(api, site)
    }
    assert got["Asha"] == (["2 BHK", "3 BHK"], "90_days", "Pune", True)
    assert got["Ravi"] == (["Villa"], "immediate", "Dubai", False)
    assert got["Meera"] == ([], None, None, False)


async def test_a_file_without_the_new_columns_still_imports(api: AsyncClient, site: Setup) -> None:
    csv = "Name,Mobile,Source,Budget\nAsha Rao,9876500401,Instagram,95 L\n"
    done = await ok(await upload(api, site, csv, query="?dry_run=false"))
    assert done["created"] == 1


async def test_unreadable_cells_fail_the_import_with_their_rows(
    api: AsyncClient, site: Setup
) -> None:
    csv = (
        "Name,Mobile,Source,BHK,Timeline,City,NRI\n"
        "Asha Rao,9876500401,Instagram,penthouse,3 months,Pune,yes\n"
        "Ravi Kumar,9876500402,Instagram,3 BHK,soon-ish,Pune,maybe\n"
        f"Meera Das,9876500403,Instagram,,,{'x' * 81},\n"
    )
    preview = await ok(await upload(api, site, csv))
    assert [(e["row"], e["field"]) for e in preview["errors"]] == [
        (2, "property_types"),
        (3, "purchase_timeline"),
        (3, "nri"),
        (4, "city"),
    ]
    report = await ok(await upload(api, site, csv, query="?dry_run=false"))
    assert report["status"] == "failed"
    assert await rows(api, site) == []


async def test_export_has_the_new_columns(api: AsyncClient, site: Setup) -> None:
    await lead(
        api, site, 1, property_types=["2 BHK", "3 BHK"], purchase_timeline="6_months",
        city="Pune", nri=True,
    )  # fmt: skip
    response = await call(api, "GET", site.path("/leads/export"))
    assert response.status_code == 200
    header, first = list(reader(response.text.splitlines()[:2]))
    row = dict(zip(header, first, strict=True))
    assert (row["property_types"], row["purchase_timeline"], row["city"], row["nri"]) == (
        "2 BHK, 3 BHK", "6_months", "Pune", "yes",
    )  # fmt: skip
    # What the export writes, the import reads back.
    assert parse_property_types(row["property_types"]) == ["2 BHK", "3 BHK"]
    assert parse_timeline(row["purchase_timeline"]) == "6_months"
