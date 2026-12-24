# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F17/F18: the rules that were not exercised elsewhere (projected overrun, channel efficiency), what they cite,
who may see it, and that a recommendation changes nothing until a person approves what it proposes. The other
rules (underspending, overspending, delayed collection, reserve breach, borrowing dependency) are exercised in
``test_fpna_automation_rules``, ``test_fpna_acceptance_fixtures`` and ``test_fpna_close_api``."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key
from tests.test_fpna_unused_budget import april, f03


async def run(
    api: AsyncClient, fin: Any, rules: list[str], month: str
) -> dict[str, dict[str, Any]]:
    r = await call(
        api,
        "POST",
        fp.path(fin, "/automation/runs"),
        PM,
        headers=key(),
        json={"rules": rules, "month": month},
    )
    assert r.status_code == 202, r.text
    return {x["rule"]: x for x in r.json()["items"]}


async def test_projected_overrun_cites_its_figures_is_visible_only_to_those_who_may_see_it_and_moves_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids, plan = await f03(
        api, session, app_role
    )  # consumed 7 lakh and committed 1 lakh of a 10 lakh month
    fin = ids["fin"]
    await fp.sql(
        session, app_role,
        "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference)"
        " select :o, :p, id, 250000, :d, 'Vendor', 'manual', 'extra' from expense_heads where organization_id = :o limit 1",
        o=fin.org, p=fin.project, d=fp.FY.replace(day=12),
    )  # consumed 9.5 lakh, committed 1 lakh  # fmt: skip
    month = f"{fp.FY:%Y-%m}"
    out = await run(api, fin, ["projected_overrun", "overspend"], month)
    assert (out["projected_overrun"]["status"], out["projected_overrun"]["created"]) == (
        "succeeded",
        1,
    )
    assert out["overspend"]["created"] == 0  # not over yet: only projected to be
    again = await run(api, fin, ["projected_overrun"], month)
    assert (
        again["projected_overrun"]["created"],
        again["projected_overrun"]["duplicates_skipped"],
    ) == (0, 1)
    recs = (
        await call(
            api, "GET", fp.path(fin, "/budget-recommendations"), VIEWER, params={"month": month}
        )
    ).json()["items"]
    mine = [r for r in recs if r["kind"] == "projected_overrun"]
    assert len(mine) == 1
    r = mine[0]
    assert (r["amount"], r["status"]) == ("50000.00", "open")
    assert r["department_id"] == ids["marketing"]
    assert {e["metric"] for e in r["evidence"]} >= {"revised", "consumed", "committed", "available"}
    assert {e["period"] for e in r["evidence"]} == {month}  # every figure names its period
    assert {e["metric"] for e in r["evidence"]} >= {"line"}  # and the budget line it concerns
    assert "commitments" in r["explanation"]
    # authorised visibility: a person with no planning grants is refused, and nothing was moved by detecting it
    assert (
        await call(
            api, "GET", fp.path(fin, "/budget-recommendations"), SALES, params={"month": month}
        )
    ).status_code == 403
    assert (await april(api, ids, plan))["revised"] == "1000000.00"
    # it can only be dismissed or reviewed: it proposes no movement
    bad = await call(
        api, "POST", fp.path(fin, f"/budget-recommendations/{r['id']}/actions"), ADMIN, headers=key(),
        json={"expected_version": r["version"], "action": "convert", "target_action": "carry_forward", "reason": "Not for this kind"},
    )  # fmt: skip
    assert bad.status_code == 422, bad.text


async def test_channel_efficiency_fires_when_spend_per_booking_is_high_and_not_otherwise(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    month = f"{fs.TODAY:%Y-%m}"
    quiet = await run(api, fin, ["channel_efficiency"], month)
    assert quiet["channel_efficiency"]["created"] == 0  # no spend and no booking: nothing to say
    await fs.booking(session, app_role, fin, "A-0101", price="10000000.00")
    await fs.add_spend(session, app_role, fin, "100000.00", days_ago=0)
    assert (await run(api, fin, ["channel_efficiency"], month))["channel_efficiency"][
        "created"
    ] == 0  # ₹1 lakh per ₹1 crore booking
    await fs.add_spend(
        session, app_role, fin, "300000.00", days_ago=0
    )  # ₹4 lakh against a ₹1 crore booking: above 2%
    fired = await run(api, fin, ["channel_efficiency"], month)
    assert (fired["channel_efficiency"]["status"], fired["channel_efficiency"]["created"]) == (
        "succeeded",
        1,
    )
    again = await run(api, fin, ["channel_efficiency"], month)
    assert (
        again["channel_efficiency"]["created"],
        again["channel_efficiency"]["duplicates_skipped"],
    ) == (0, 1)
