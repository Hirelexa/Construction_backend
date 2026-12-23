# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Phase 16: each rule fires on a seeded condition, creates one action-centre item for someone who may
act on it, is idempotent, records a failure and retries, and never decides anything."""

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fpna.automation import AutomationMixin, run_scheduled
from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, call, key
from tests.test_fpna_approval_policies import activate, create, policy, role_of
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_financing_recon import bank_line
from tests.test_fpna_transfers import act, made
from tests.test_fpna_treasury_api import TODAY, cash, nxt, run_forecast

MONTH = f"{TODAY:%Y-%m}"
COUNTS = {
    "fpna_adjustments": "select count(*) from fpna_adjustments where project_id = :p",
    "fpna_matches": "select count(*) from fpna_matches where project_id = :p",
    "fpna_transfers": "select count(*) from fpna_transfers where project_id = :p",
}


async def run(
    api: AsyncClient, fin: Any, rules: list[str], month: str = MONTH, who: str = PM
) -> dict[str, Any]:
    r = await call(
        api,
        "POST",
        fp.path(fin, "/automation/runs"),
        who,
        headers=key(),
        json={"rules": rules, "month": month},
    )
    assert r.status_code == 202, r.text
    return {x["rule"]: x for x in r.json()["items"]}


async def items(session: AsyncSession, app_role: AppRole, fin: Any, prefix: str) -> list[Any]:
    async with inv.tamper(session, app_role):
        return list(
            (
                await session.execute(
                    text(
                        "select code, owner_id, status from planning_exceptions where project_id = :p and code like :c"
                    ),
                    {"p": fin.project, "c": f"{prefix}%"},
                )
            ).all()
        )


async def test_each_rule_creates_one_item_for_a_person_who_may_act_and_repeats_are_duplicates(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    # delayed collections: an unpaid demand well past due (most of what is owed)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="10000000.00")
    inv_row = await fs.raise_invoice(api, fin, booking, "2000000.00", days=30)
    await fs.backdate_invoice(session, app_role, inv_row["id"], 45)
    # a bank row nobody matched, more than a week old
    await bank_line(session, app_role, ids, "40000.00", "0")
    await fp.sql(
        session,
        app_role,
        "update bank_statement_lines set txn_date = :d",
        d=TODAY - timedelta(days=10),
    )
    # a reserve breach with borrowing that holds it, a payment, and a financing payment falling due
    await cash(
        session,
        app_role,
        ids,
        "loan",
        "in",
        "5000000.00",
        nxt(1),
        hint="financing_in",
        klass="financing",
    )
    await cash(session, app_role, ids, "spend", "out", "8000000.00", nxt(1), hint="contractor")
    await cash(
        session,
        app_role,
        ids,
        "emi",
        "out",
        "100000.00",
        TODAY + timedelta(days=5),
        hint="debt",
        klass="financing",
    )
    await run_forecast(api, session, app_role, ids, reserve="900000000.00")
    rules = [
        "delayed_collection",
        "cash_shortage",
        "financing_due",
        "unreconciled_bank",
        "borrowing_dependency",
        "month_end",
    ]
    first = await run(api, fin, rules)
    for rule in ("delayed_collection", "cash_shortage", "financing_due", "unreconciled_bank"):
        assert (first[rule]["status"], first[rule]["created"]) == ("succeeded", 1), (
            rule,
            first[rule],
        )
    again = await run(api, fin, rules)
    for rule in ("delayed_collection", "cash_shortage", "financing_due", "unreconciled_bank"):
        assert (again[rule]["created"], again[rule]["duplicates_skipped"]) == (0, 1), (
            rule
        )  # one item, not two
    mine = await items(session, app_role, fin, "fpna_auto_")
    assert len(mine) == sum(r["created"] for r in first.values())
    assert all(
        owner is not None for _code, owner, _s in mine
    )  # assigned to someone who holds the permission
    assert not [1 for _c, _o, s in mine if s == "resolved"]
    # no rule decided or posted anything: no transfer, no match, no adjustment exists
    async with inv.tamper(session, app_role):
        for statement in (
            "select count(*) from fpna_adjustments where project_id = :p",
            "select count(*) from fpna_matches where project_id = :p",
            "select count(*) from fpna_transfers where project_id = :p",
        ):
            assert await session.scalar(text(statement), {"p": fin.project}) == 0
    # a person without the manage grant cannot trigger the rules
    assert (
        await call(
            api,
            "POST",
            fp.path(fin, "/automation/runs"),
            fs.SALES,
            headers=key(),
            json={"rules": ["month_end"], "month": MONTH},
        )
    ).status_code == 403


async def test_a_failing_rule_is_recorded_retried_and_does_not_stop_the_others(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    real = AutomationMixin._run_rule
    state = {"fail": True}

    async def flaky(self: Any, org: Any, project_id: Any, rule: str, month: Any) -> tuple[int, int]:
        if rule == "cash_shortage" and state["fail"]:
            raise RuntimeError("the forecast store is not reachable")
        return await real(self, org, project_id, rule, month)

    monkeypatch.setattr(AutomationMixin, "_run_rule", flaky)
    first = await run(api, fin, ["month_end", "cash_shortage", "financing_due"])
    assert first["cash_shortage"]["status"] == "failed"
    assert "not reachable" in first["cash_shortage"]["error"]
    assert (first["month_end"]["status"], first["financing_due"]["status"]) == (
        "succeeded",
        "succeeded",
    )
    state["fail"] = False  # the fault clears: the next pass retries it
    second = await run(api, fin, ["cash_shortage"])
    assert (second["cash_shortage"]["status"], second["cash_shortage"]["error"]) == (
        "succeeded",
        None,
    )
    runs = (
        await call(
            api, "GET", fp.path(fin, "/automation/runs"), PM, params={"rule": "cash_shortage"}
        )
    ).json()["items"]
    assert len(runs) == 1  # one row per rule and period, attempts counted inside


async def test_the_worker_pass_runs_every_rule_once_a_month_for_projects_with_a_budget(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await fp.active_plan(api, ids)
    async with inv.tamper(session, app_role):
        first = await run_scheduled(session)
        second = await run_scheduled(session)
    assert first["projects"] >= 1
    assert first["rules_run"] >= 11
    assert second["rules_run"] == 0  # every rule already succeeded this month
    page = (
        await call(api, "GET", fp.path(fin, "/automation/runs"), PM, params={"limit": 100})
    ).json()["items"]
    assert {r["rule"] for r in page} >= {"month_end", "unused_budget", "pending_approvals"}


async def test_a_request_waiting_too_long_is_escalated_once_and_never_decided(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    for k in ("fpna_fundtransfer:act", "fpna_access:all_departments", "fpna_fundtransfer:view"):
        await fp.sql(
            session, app_role,
            "insert into module_role_permissions (role_id, permission) select m.role_id, :k from module_memberships m"
            " join accounts a on a.id = m.account_id where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
            k=k, e=fs.VIEWER, o=fin.org,
        )  # fmt: skip
    viewer_role, pm_role = (
        await role_of(session, app_role, fin, fs.VIEWER),
        await role_of(session, app_role, fin, PM),
    )
    body = policy([viewer_role, pm_role], "0.00", "1000000.00", name="Escalating")
    body["escalation"] = {"after_hours": 1, "to_role_id": pm_role}
    await activate(api, fin, await create(api, fin, body), PM)
    dest, dacct = await second_project(api, session, app_role, ids)
    t = await act(api, ids, await made(api, ids, dest, dacct, amount="300000.00"), "submit", ADMIN)
    assert (await run(api, fin, ["pending_approvals"]))["pending_approvals"][
        "created"
    ] == 0  # not yet late
    await fp.sql(
        session, app_role, "update fpna_policy_bindings set created_at = now() - interval '3 hours'"
    )
    first = await run(api, fin, ["pending_approvals"], month="2026-12")
    assert first["pending_approvals"]["created"] == 1
    again = await run(api, fin, ["pending_approvals"], month="2026-11")
    assert (
        again["pending_approvals"]["created"],
        again["pending_approvals"]["duplicates_skipped"],
    ) == (0, 1)
    seen = (await call(api, "GET", fp.path(fin, f"/transfers/{t['id']}"), ADMIN)).json()
    assert seen["status"] == "submitted"  # escalation told someone; it decided nothing
