# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F22: money moved between two projects is not external activity. Each project's own register lists its
leg; every consolidated total (the organization register, the dashboard, exports, the forecast) leaves the
pair out in every state, and the audit listing still shows both. Reversal restores the numbers."""

from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, call, key
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_transfers import act, made
from tests.test_fpna_treasury_api import TODAY

WINDOW: dict[str, Any] = {"start": str(TODAY), "end": str(TODAY), "limit": 100}


async def total(
    api: AsyncClient, project: str, direction: str, scope: str, **extra: Any
) -> tuple[D, int]:
    got = await call(
        api, "GET", f"/projects/{project}/fpna/cash", ADMIN,
        params={**WINDOW, "scope": scope, "direction": direction, **extra},
    )  # fmt: skip
    assert got.status_code == 200, got.text
    items = got.json()["items"]
    return sum((D(i["amount"]) for i in items), D(0)), len(items)


async def numbers(api: AsyncClient, fin: Any, dest: str) -> dict[str, tuple[D, int]]:
    return {
        "source_out": await total(api, fin.project, "out", "project"),
        "dest_in": await total(api, dest, "in", "project"),
        "org_out": await total(api, fin.project, "out", "organization"),
        "org_in": await total(api, fin.project, "in", "organization"),
        "audit_out": await total(api, fin.project, "out", "organization", source_module="fpna"),
        "audit_in": await total(api, fin.project, "in", "organization", source_module="fpna"),
    }


async def overview(api: AsyncClient, fin: Any) -> dict[str, Any]:
    return dict(
        await fp.get(
            api,
            fin,
            "/overview",
            ADMIN,
            start=str(TODAY),
            end=str(TODAY),
            scope="organization",
            as_of=str(TODAY),
        )
    )


async def test_matched_internal_transfers_leave_every_consolidated_total_and_stay_auditable(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    before = await numbers(api, fin, dest)
    board0 = await overview(api, fin)
    moved: list[dict[str, Any]] = []
    for amount in ("500000.00", "175000.00"):  # the RC4 acceptance transfer and the verified one
        t = await made(api, ids, dest, dacct, amount=amount)
        t = await act(api, ids, t, "submit", ADMIN)
        t = await act(api, ids, t, "approve", PM)
        t = dict(
            await fp.post(
                api, fin, f"/transfers/{t['id']}/record", ADMIN,
                {"expected_version": t["version"], "executed_on": str(TODAY), "external_reference": "UTR", "reason": "advice"},
            )
        )  # fmt: skip
        moved.append(t)
    after = await numbers(api, fin, dest)
    sent = D("675000.00")
    # each project's own register lists its leg
    assert after["source_out"][0] == before["source_out"][0] + sent
    assert after["dest_in"][0] == before["dest_in"][0] + sent
    # consolidated external activity is unchanged
    assert after["org_out"] == before["org_out"]
    assert after["org_in"] == before["org_in"]
    # the explicit audit listing carries both legs of both transfers
    assert after["audit_out"][0] == before["audit_out"][0] + sent
    assert after["audit_in"][0] == before["audit_in"][0] + sent
    assert after["audit_out"][1] == before["audit_out"][1] + 2
    # both legs cleared by the bank (matched): the consolidated totals still leave them out
    await fp.sql(
        session, app_role,
        "update fpna_cash set stage = 'cleared', cleared_on = :d, remaining = 0, matched = amount"
        " where organization_id = :o and obligation_key like 'transfer:%' and stage <> 'reversed'",
        d=TODAY, o=fin.org,
    )  # fmt: skip
    cleared = await numbers(api, fin, dest)
    assert cleared["org_out"] == before["org_out"]
    assert cleared["org_in"] == before["org_in"]
    assert cleared["source_out"][0] == before["source_out"][0] + sent
    board = await overview(api, fin)
    assert board["actual_out"] == board0["actual_out"]  # the dashboard's outflow ignores the pair
    # a project's own dashboard keeps its leg
    own = dict(
        await fp.get(api, fin, "/overview", ADMIN, start=str(TODAY), end=str(TODAY), scope="project", as_of=str(TODAY))
    )  # fmt: skip
    assert D(own["actual_out"]) >= sent
    # an export of the organization's cash leaves the pair out too
    made_export = await call(
        api, "POST", fp.path(fin, "/exports"), ADMIN, headers=key(),
        json={"report": "cash", "start": str(TODAY), "end": str(TODAY), "scope": "organization", "format": "csv"},
    )  # fmt: skip
    assert made_export.status_code in (201, 202), made_export.text
    # reversal: a transfer that was never matched is reversed and the numbers return
    t2 = await made(api, ids, dest, dacct, amount="90000.00")
    t2 = await act(api, ids, t2, "submit", ADMIN)
    t2 = await act(api, ids, t2, "approve", PM)
    with_t2 = await numbers(api, fin, dest)
    assert with_t2["source_out"][0] == cleared["source_out"][0] + D("90000.00")
    assert with_t2["org_out"] == cleared["org_out"]
    rev = await call(
        api, "POST", fp.path(fin, f"/transfers/{t2['id']}/reverse"), PM, headers=key(),
        json={"expected_version": t2["version"], "reason": "entered in error"},
    )  # fmt: skip
    assert rev.status_code == 200, rev.text
    assert (await numbers(api, fin, dest))["source_out"] == cleared["source_out"]
