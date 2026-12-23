# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F22 with two isolated synthetic projects: each project still shows its own movements, the organization
view leaves out an internal transfer whose two legs match, and keeps anything that is not eligible."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, ok
from tests.test_fpna_treasury_api import MONTH0, TODAY, cash, nxt, run_forecast


async def second_project(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, ids: dict[str, Any]
) -> tuple[str, str]:
    other = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": "birch", "name": "Birch"}), 201
    )
    account = await ok(
        await call(
            api,
            "POST",
            f"/projects/{other['id']}/bank-accounts",
            ADMIN,
            json={
                "name": "Birch",
                "bank_name": "SBI",
                "account_last4": "9999",
                "account_type": "current",
                "opening_balance": "1000000.00",
                "opening_date": str(TODAY - timedelta(days=100)),
            },
        ),
        201,
    )
    return other["id"], account["id"]


async def leg(
    session: AsyncSession, app_role: AppRole, ids: dict[str, Any], project: str, ref: str,
    direction: str, amount: str,
) -> None:  # fmt: skip
    src = {
        "module": "fpna", "entity_type": "transfer", "entity_id": str(uuid.uuid4()),
        "project_id": project, "version": 1, "reference": ref, "hint": "other_receipts",
    }  # fmt: skip
    await fp.sql(
        session, app_role,
        "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (gen_random_uuid(), :o, :p, :k, cast(:s as jsonb), :d, 'operating', 'invoiced', :a, :a, :due, :due, 'x')",
        o=ids["fin"].org, p=project, k=f"transfer:{ref}", s=json.dumps(src), d=direction, a=D(amount), due=nxt(1),
    )  # fmt: skip


def flows(fc: dict[str, Any]) -> dict[str, D]:
    return {
        k: sum((D(p[k]) for p in fc["periods"]), D(0))
        for k in ("collected", "other_in", "operating_out")
    }


async def test_projects_keep_their_transfer_legs_and_the_organization_leaves_matched_ones_out(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    other, account = await second_project(api, session, app_role, ids)
    await cash(session, app_role, ids, "sales", "in", "2000000.00", nxt(1))
    # eligible: both legs, opposite directions, different projects, the same amount
    await leg(session, app_role, ids, fin.project, "T1", "out", "500000.00")
    await leg(session, app_role, ids, other, "T1", "in", "500000.00")
    # not eligible: one leg only, and two legs that differ in amount
    await leg(session, app_role, ids, fin.project, "T2", "out", "70000.00")
    await leg(session, app_role, ids, fin.project, "T3", "out", "30000.00")
    await leg(session, app_role, ids, other, "T3", "in", "30001.00")

    mine = await run_forecast(api, session, app_role, ids)
    assert flows(mine)["operating_out"] == D(
        "600000.00"
    )  # T1 + T2 + T3: all visible in its project
    # the other project's own view, asked on its own path
    theirs_fin = fp.world  # noqa: F841 - the same organization, the other project
    body = {
        "scope": "project", "as_of": str(TODAY), "start": str(MONTH0), "months": 3,
        "grain": "month", "opening_source_id": account, "reserve": "0.00", "include_financing": True,
    }  # fmt: skip
    posted = await ok(
        await call(
            api, "POST", f"/projects/{other}/fpna/forecasts/run", ADMIN, json=body,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        202,
    )  # fmt: skip
    assert posted["id"]

    org = await run_forecast(api, session, app_role, ids, scope="organization")
    assert sorted(org["scope_projects"]) == sorted([fin.project, other])
    # T1 is eliminated (nets to nothing); T2 stays (an unmatched leg); T3 stays (the legs differ)
    assert flows(org)["operating_out"] == D("100000.00")
    assert flows(org)["other_in"] == D("30001.00")
    opening = D("5000000.00") + D("1000000.00")
    closing = D(org["periods"][-1]["closing"])
    assert closing == opening + D("2000000.00") - D("100000.00") + D("30001.00")
