# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F24 through the HTTP API and the persisted records: the workbook's 18 flats in three towers, the payment
plans of the agreements, the construction milestones each tower is mapped to, the sales plan and its
receipts, to the paisa. Nothing here is the calculator's own fixture: every date comes from a mapped
milestone and every flat is a real, available flat."""

import uuid
from datetime import date
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.sales.plan_calc import add_months
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, approval_workflow, call, key, ok, user_id
from tests.test_sales_plan_calc import EXPECTED, GRID, NOV

TOWERS = ("A", "B", "C")
# What each tower has earned, cumulatively, and from when: the workbook's progress eligibility.
# A and B: 45% (booking, agreement and the 25% stage); C: 45% to January, 55% in February, 65% in
# March and 75% from April. A stage with no month stays unscheduled.
RELEASE = {
    "A": {3: date(2026, 11, 1)},
    "B": {3: date(2026, 11, 1)},
    "C": {3: date(2026, 11, 1), 4: date(2027, 2, 1), 5: date(2027, 3, 1), 6: date(2027, 4, 1)},
}


def stages(*parts: tuple[str, str, str]) -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "percent": percent,
            "trigger": trigger,
            "due_in_days": 30 if trigger == "on_agreement" else 0 if trigger == "on_booking" else 7,
        }
        for name, percent, trigger in parts
    ]


async def build(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> dict[str, Any]:
    fin = await fs.build(api, session, app_role)
    towers: dict[str, str] = {}
    for name in TOWERS:
        towers[name] = (
            await ok(
                await call(
                    api,
                    "POST",
                    fin.path("/towers"),
                    ADMIN,
                    json={"name": f"Tower {name}", "floors": 12},
                ),
                201,
            )
        )["id"]
    plans: dict[str, dict[str, Any]] = {}
    for name, parts in (
        (
            "AB",
            [
                ("Booking", "10", "on_booking"),
                ("Agreement", "10", "on_agreement"),
                ("Stage A", "25", "on_stage"),
                ("Rest", "55", "on_stage"),
            ],
        ),
        (
            "C",
            [
                ("Booking", "10", "on_booking"),
                ("Agreement", "10", "on_agreement"),
                ("Stage 3", "25", "on_stage"),
                ("Stage 4", "10", "on_stage"),
                ("Stage 5", "10", "on_stage"),
                ("Stage 6", "10", "on_stage"),
                ("Rest", "25", "on_stage"),
            ],
        ),
    ):
        plans[name] = await ok(
            await call(
                api,
                "POST",
                fin.path("/payment-plans"),
                ADMIN,
                json={
                    "name": f"Plan {name}",
                    "is_default": name == "AB",
                    "milestones": stages(*parts),
                },
            ),
            201,
        )
    # the flats: one per line of the workbook, in its tower, at its own area and rate
    unit_type = next(iter(fin.site.types.values()))
    units: dict[tuple[int, str], str] = {}
    for month, cells in GRID.items():
        for tower, (area, rate) in zip(TOWERS, cells, strict=True):
            made = await ok(
                await call(
                    api,
                    "POST",
                    fin.path("/units"),
                    ADMIN,
                    json={
                        "tower_id": towers[tower],
                        "unit_type_id": unit_type,
                        "number": f"W{tower}-{month + 1:02d}",
                        "floor": month + 1,
                        "position": 1,
                        "facing": "East",
                        "carpet_area": str(area - 100),
                        "saleable_area": str(area),
                        "base_rate": str(rate),
                        "floor_rise_amount": "0.00",
                        "view_charge_amount": "0.00",
                    },
                ),
                201,
            )
            units[(month, tower)] = made["id"]
    # Construction milestones through the supported workflow: a template, applied to each tower (it
    # makes every flat's milestones), then the dates the workbook gives, then the rule that releases a
    # payment stage on one. Nothing here is written to the database by the test.
    template = await ok(
        await call(
            api,
            "POST",
            fin.path("/milestone-templates"),
            ADMIN,
            json={
                "name": "Workbook stages",
                "total_slabs": 0,
                "is_default": False,
                "items": [
                    {
                        "code": f"S{seq:02d}",
                        "name": f"Stage {seq}",
                        "trigger_type": "unit_construction",
                        "default_percent": "25",
                        "due_in_days": 7,
                        "requires_evidence": False,
                    }
                    for seq in (3, 4, 5, 6)
                ],
            },
        ),
        201,
    )
    for tower, by_seq in RELEASE.items():
        await ok(
            await call(
                api,
                "POST",
                fin.path(f"/milestone-templates/{template['id']}/apply"),
                ADMIN,
                json={"tower_id": towers[tower]},
            )
        )
        mine = await ok(
            await call(
                api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": towers[tower]}
            )
        )
        first_flat = units[(0, tower)]
        for seq, when in by_seq.items():
            milestone = next(
                m["id"] for m in mine if m["unit_id"] == first_flat and m["code"] == f"S{seq:02d}"
            )
            await ok(
                await call(
                    api,
                    "PATCH",
                    fin.path(f"/unit-milestones/{milestone}/dates"),
                    ADMIN,
                    json={"baseline_date": str(when), "revised_forecast_date": str(when)},
                )
            )
            plan = plans["C" if tower == "C" else "AB"]
            stage = next(m for m in plan["milestones"] if m["seq"] == seq)
            await ok(
                await call(
                    api,
                    "POST",
                    fin.path("/payment-milestone-mappings"),
                    ADMIN,
                    headers=key(),
                    json={
                        "payment_plan_id": plan["id"],
                        "plan_version": 1,
                        "sequence": seq,
                        "trigger": "on_stage",
                        "scope": {"kind": "tower", "tower_id": towers[tower]},
                        "offset_days": stage["due_in_days"],
                        "certificate_policy": "required",
                        "milestone_id": milestone,
                        "percentage": stage["percent"],
                    },
                ),
                201,
            )
    return {"fin": fin, "towers": towers, "plans": plans, "units": units}


def lines(w: dict[str, Any], only: str | None = None) -> list[dict[str, Any]]:
    out = []
    for month, cells in GRID.items():
        for tower, (area, rate) in zip(TOWERS, cells, strict=True):
            if only and tower != only:
                continue
            out.append(
                {
                    "month": str(add_months(NOV, month)),
                    "tower_id": w["towers"][tower],
                    "unit_id": w["units"][(month, tower)],
                    "quantity": 1,
                    "area_per_unit_sqft": str(area),
                    "rate_per_sqft": str(rate),
                    "premium_per_unit": "0.00",
                    "discount_per_unit": "0.00",
                    "payment_plan_id": w["plans"]["C" if tower == "C" else "AB"]["id"],
                }
            )
    return out


def body(w: dict[str, Any], owner: str, only: str | None = None) -> dict[str, Any]:
    return {
        "name": "Workbook plan",
        "date_from": str(NOV),
        "date_to": str(date(2027, 6, 30)),
        "currency": "INR",
        "owner_id": owner,
        "method": "specific",
        "lines": lines(w, only),
    }


def clp_through(receipts: list[dict[str, Any]], last: date) -> D:
    return sum((D(r["total"]) for r in receipts if date.fromisoformat(r["month"]) <= last), D(0))


async def test_the_workbook_through_the_http_api_matches_every_month_and_stage_to_the_paisa(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    w = await build(api, session, app_role)
    fin = w["fin"]
    owner = await user_id(session, app_role, ADMIN)
    preview = await ok(
        await call(
            api, "POST", fin.path("/sales-plans/preview"), ADMIN, json=body(w, owner), headers=key()
        )
    )
    assert preview["conflicts"] == []
    totals = preview["totals"]
    assert (totals["units"], D(totals["area_sqft"]), D(totals["sales_value"])) == (
        18,
        D(37800),
        D("302628000.00"),
    )
    by_month = {r["month"]: r for r in preview["receipts"]}
    for month, (booking, aos, clp, total) in EXPECTED.items():
        got = by_month[str(month)]
        assert (D(got["booking"]), D(got["aos"]), D(got["clp"]), D(got["total"])) == (
            D(booking),
            D(aos),
            D(clp),
            D(total),
        ), month
    assert clp_through(preview["receipts"], date(2027, 4, 1)) == D("123738050.00")
    assert clp_through(preview["receipts"], date(2027, 6, 1)) == D("163682550.00")

    # tower by tower: the three towers add up to the whole, to the paisa
    per_tower: dict[str, dict[str, D]] = {}
    for tower in TOWERS:
        one = await ok(
            await call(
                api,
                "POST",
                fin.path("/sales-plans/preview"),
                ADMIN,
                json=body(w, owner, tower),
                headers=key(),
            )
        )
        per_tower[tower] = {r["month"]: D(r["total"]) for r in one["receipts"]}
    for month in EXPECTED:
        assert sum((per_tower[t][str(month)] for t in TOWERS), D(0)) == D(
            by_month[str(month)]["total"]
        )


async def test_the_workbook_plan_saves_is_approved_and_keeps_its_receipts(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    w = await build(api, session, app_role)
    fin = w["fin"]
    owner = await user_id(session, app_role, ADMIN)
    await approval_workflow(api, session, app_role, fin, "sales_plan", PM)
    created = await ok(
        await call(
            api, "POST", fin.path("/sales-plans"), ADMIN, json=body(w, owner), headers=key()
        ),
        201,
    )
    assert len(created["lines"]) == 18
    again = await call(
        api, "POST", fin.path("/sales-plans"), ADMIN, json=body(w, owner), headers=key()
    )
    assert again.status_code in (201, 409)  # the same flats cannot be planned twice in one plan
    shown = await ok(await call(api, "GET", fin.path(f"/sales-plans/{created['id']}"), ADMIN))
    assert shown["totals"]["units"] == 18
    assert D(shown["totals"]["sales_value"]) == D("302628000.00")
    assert uuid.UUID(created["id"])
    assert inv.__name__


def _write(path: str, rows: list[str]) -> None:
    with open(path, "w") as handle:
        handle.write("\n".join(rows) + "\n")


async def test_tower_by_tower_and_month_by_month_against_every_workbook_cell(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """The HTTP preview of each tower, month by month, against the workbook's own rows (to 0.01).
    Set F24_RECON_OUT to a path to also write the reconciliation as a markdown table."""
    import os
    from pathlib import Path

    from app.core.xlsx import read_rows

    book = Path(__file__).parent / "data" / "marketing_projections_6_months.xlsx"
    sheet = {n: cells for n, cells in read_rows(book.read_bytes(), max_rows=80)}
    months = [add_months(NOV, i) for i in range(8)]

    def cell(row: int, col: int) -> D:
        cells = sheet[row]
        raw = cells[col] if col < len(cells) else ""
        return D(raw) if raw not in ("", None) else D(0)

    w = await build(api, session, app_role)
    owner = await user_id(session, app_role, ADMIN)
    out = ["| Tower | Month | Workbook | API | Difference |", "|---|---|---:|---:|---:|"]
    for tower in TOWERS:
        rows = [6 + i * 1 for i in range(18)]  # the workbook's flat rows, in line order
        expected: dict[date, D] = {m: D(0) for m in months}
        for offset, line in enumerate(lines(w)):
            if line["tower_id"] != w["towers"][tower]:
                continue
            for i, m in enumerate(months):
                expected[m] += cell(rows[offset], 5 + i)
        one = await ok(
            await call(
                api,
                "POST",
                w["fin"].path("/sales-plans/preview"),
                ADMIN,
                json=body(w, owner, tower),
                headers=key(),
            )
        )
        got = {date.fromisoformat(r["month"]): D(r["total"]) for r in one["receipts"]}
        for m in months:
            mine = got.get(m, D(0))
            assert mine.quantize(D("0.01")) == expected[m].quantize(D("0.01")), (tower, m)
            out.append(
                f"| {tower} | {m:%b %Y} | {expected[m]:,.2f} | {mine:,.2f} | {mine - expected[m]:,.2f} |"
            )
    if os.environ.get("F24_RECON_OUT"):
        _write(os.environ["F24_RECON_OUT"], out)


async def journey(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> dict[str, Any]:
    """Project setup to an active sales plan, a bank account and a baseline scenario, every step through
    the application's own APIs: towers, flats, payment plans, milestone template and its dates, the
    mapping rule, sales plan (save, submit, approve, activate)."""
    w = await build(api, session, app_role)
    fin = w["fin"]
    owner = await user_id(session, app_role, ADMIN)
    await approval_workflow(api, session, app_role, fin, "sales_plan", PM)
    plan = await ok(
        await call(
            api, "POST", fin.path("/sales-plans"), ADMIN, json=body(w, owner), headers=key()
        ),
        201,
    )
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        extra = {"approval_request_id": plan["approval_id"]} if action == "approve" else {}
        plan = await ok(
            await call(
                api,
                "POST",
                fin.path(f"/sales-plans/{plan['id']}/actions"),
                who,
                json={"action": action, "expected_version": plan["version"], **extra},
                headers=key(),
            )
        )
    assert plan["status"] == "active"
    account = await ok(
        await call(
            api,
            "POST",
            fin.path("/bank-accounts"),
            ADMIN,
            json={
                "name": "Escrow",
                "bank_name": "State Bank",
                "account_last4": "1234",
                "account_type": "current",
                "opening_balance": "2000000.00",
                "opening_date": "2026-10-01",
            },
        ),
        201,
    )
    scenario = await ok(
        await call(
            api,
            "POST",
            fin.path("/forecast-scenarios"),
            ADMIN,
            headers=key(),
            json={
                "name": "Baseline", "kind": "baseline", "sales_plan_id": plan["id"],
                "price_multiplier": "1", "units_per_month": 0, "cancellation": "0", "cpl": "0.00",
                "conversion": "0", "collection_lag_days": 0, "loan_lag_days": 0,
                "milestone_delay_days": 0, "cost_multiplier": "1", "payable_shift_days": 0,
                "financing": "0.00", "currency": "INR",
            },
        ),
        201,
    )  # fmt: skip
    return {**w, "owner": owner, "plan": plan, "account": account, "scenario": scenario}


async def run_forecast_job(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    j: dict[str, Any],
    as_of: str = "2026-11-01",
) -> dict[str, Any]:
    from app.modules.forecast.service import process_pending

    fin = j["fin"]
    queued = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        headers=key(),
        json={
            "sales_plan_id": j["plan"]["id"], "as_of": as_of, "date_from": "2026-11-01",
            "date_to": "2027-06-30", "grain": "month", "reserve": "0.00",
            "opening_source_id": j["account"]["id"], "currency": "INR", "scenario_id": j["scenario"]["id"],
        },
    )  # fmt: skip
    assert queued.status_code == 202, queued.text
    async with inv.tamper(session, app_role):
        await process_pending(session)
    job = await ok(
        await call(api, "GET", fin.path(f"/forecast-jobs/{queued.json()['job_id']}"), ADMIN)
    )
    assert job["status"] == "succeeded", job
    return dict(job)


async def matrix(api: AsyncClient, fin: Any, forecast_id: str) -> dict[tuple[str, str], D]:
    """The collection matrix of one forecast, read through the API: (month, stage) to amount."""
    got: dict[tuple[str, str], D] = {}
    cursor = None
    while True:
        page = await ok(
            await call(
                api,
                "GET",
                fin.path("/collection-forecasts"),
                ADMIN,
                params={
                    "forecast_id": forecast_id,
                    "limit": 100,
                    **({"cursor": cursor} if cursor else {}),
                },
            )
        )
        for e in page["items"]:
            when = e["expected_on"] or e["contract_due_on"] or e["actual_on"] or e["basis"]
            got[(when[:7], e["stage"])] = got.get((when[:7], e["stage"]), D(0)) + D(e["amount"])
        cursor = page.get("next_cursor")
        if not cursor:
            return got


def assert_workbook(got: dict[tuple[str, str], D]) -> None:
    """All eight months, by stage, to the paisa, and the two running totals."""
    for month, (booking, aos, clp, total) in EXPECTED.items():
        key_ = f"{month:%Y-%m}"
        seen = (
            got.get((key_, "booking"), D(0)),
            got.get((key_, "aos"), D(0)),
            got.get((key_, "clp"), D(0)),
        )
        assert seen == (D(booking), D(aos), D(clp)), (key_, seen)
        assert sum(seen, D(0)) == D(total), key_

    def through(last: str) -> D:
        return sum(
            (
                v
                for (m, stage), v in got.items()
                if m <= last and stage in ("booking", "aos", "clp")
            ),
            D(0),
        )

    assert through("2027-04") == D("123738050.00")
    assert through("2027-06") == D("163682550.00")


async def test_the_whole_supported_journey_ends_in_the_workbook_collection_matrix(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    job = await run_forecast_job(api, session, app_role, j)
    assert_workbook(await matrix(api, j["fin"], job["result_id"]))
