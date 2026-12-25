# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""RC4 final RBAC closure: an organization-wide department in ``scope/me`` (D-04), a department person's
slice of a budget that spans departments (D-09), the payment-rule permission the session and the API
share, and unused-budget policies listed with the key that creates them."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key
from tests.test_fpna_department_scope import grant, scope, setup
from tests.test_fpna_treasury_api import TODAY

ME = "/auth/me"


async def revoke(
    session: AsyncSession, app_role: AppRole, fin: Any, email: str, *keys: str
) -> None:
    await fp.sql(
        session, app_role,
        "delete from module_role_permissions where permission = any(:k) and role_id in ("
        " select m.role_id from module_memberships m join accounts a on a.id = m.account_id"
        " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o)",
        k=list(keys), e=email, o=fin.org,
    )  # fmt: skip


async def test_an_approved_organization_wide_department_is_reported_with_its_coverage(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """The approved request gives ONE department on every project: ``scope/me`` lists it with coverage
    ``organization``; ``all_departments_grant`` (the role grant of every department) stays false."""
    ids = await setup(api, session, app_role)
    fin, who = ids["fin"], ids["viewer_id"]
    await scope(api, ids, who, "sales")  # a project-only department, for contrast
    made = await call(
        api, "POST", fp.path(fin, "/access-requests"), ADMIN, headers=key(),
        json={"user_id": who, "department_id": ids["marketing"], "reason": "Every project"},
    )  # fmt: skip
    assert made.status_code == 201, made.text
    r = made.json()
    done = await call(
        api, "POST", fp.path(fin, f"/access-requests/{r['id']}/actions"), PM, headers=key(),
        json={"expected_version": r["version"], "action": "approve", "reason": "Independent approval"},
    )  # fmt: skip
    assert done.status_code == 200, done.text
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert (me["limited"], me["all_departments_grant"]) == (True, False)
    assert {d["id"] for d in me["departments"]} == {ids["marketing"], ids["sales"]}
    coverage = {a["department_id"]: a["coverage"] for a in me["assignments"]}
    assert coverage == {ids["marketing"]: "organization", ids["sales"]: "project"}


async def test_a_department_person_reads_their_slice_and_every_view_agrees(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin, mixed, year = ids["fin"], ids["p_mixed"]["id"], ids["years"][2]
    await scope(api, ids, ids["viewer_id"], "marketing")
    listed = (await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(year)))["items"]
    assert [b["id"] for b in listed] == [mixed]
    mine = listed[0]
    assert [ln["dimensions"]["department_id"] for ln in mine["data"]["lines"]] == [ids["marketing"]]
    assert (mine["total"], mine["actions"]) == ("6000000.00", [])  # their line only, read only
    detail = await fp.get(api, fin, f"/budgets/{mixed}", VIEWER)
    assert detail == mine
    full = await fp.get(api, fin, f"/budgets/{mixed}", ADMIN)
    assert (full["total"], len(full["data"]["lines"])) == ("12000000.00", 2)  # unchanged for others
    window: dict[str, Any] = {
        "start": str(year),
        "end": str(year + timedelta(days=364)),
        "scope": "project",
    }
    board = await fp.get(api, fin, "/overview", VIEWER, as_of=str(TODAY), **window)
    use = await fp.get(api, fin, "/utilization", VIEWER, limit=100, **window)
    assert {u["dimensions"]["department_id"] for u in use["items"]} == {ids["marketing"]}
    baseline = sum((Decimal(u["baseline"]) for u in use["items"]), Decimal(0))
    assert Decimal(board["approved"]) == baseline == Decimal(mine["total"])
    # the record stays protected: nothing that changes or reconstructs it opens to the slice reader
    assert (
        await call(api, "GET", fp.path(fin, f"/budgets/{mixed}/versions"), VIEWER)
    ).status_code == 404
    assert (
        await call(
            api, "POST", fp.path(fin, f"/budgets/{mixed}/actions"), VIEWER, headers=key(),
            json={"expected_version": mine["version"], "action": "cancel", "reason": "Not theirs"},
        )
    ).status_code == 404  # fmt: skip
    # a budget with none of their lines stays invisible
    other = ids["p_construction"]["id"]
    assert (await call(api, "GET", fp.path(fin, f"/budgets/{other}"), VIEWER)).status_code == 404


async def test_payment_rules_use_one_permission_in_the_session_and_the_api(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """billing_rules:view opens the payment rules; the session lists the same key from the same role,
    so a screen gated on it agrees with the server. Nothing else (roles:manage) is needed."""
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    me = (await call(api, "GET", ME, PM)).json()
    assert "billing_rules:view" in me["module_permissions"]["crm"]
    assert "roles:manage" not in me["permissions"]
    for tail in ("/payment-milestone-mappings", "/payment-release-rules"):
        assert (await call(api, "GET", fin.path(tail), PM)).status_code == 200, tail
        assert (await call(api, "GET", fin.path(tail), SALES)).status_code == 403, tail
    await revoke(session, app_role, fin, PM, "billing_rules:view")
    me = (await call(api, "GET", ME, PM)).json()
    assert "billing_rules:view" not in me["module_permissions"]["crm"]
    for tail in ("/payment-milestone-mappings", "/payment-release-rules"):
        assert (await call(api, "GET", fin.path(tail), PM)).status_code == 403, tail


async def test_policy_keys_list_unused_budget_policies_without_opening_budgets(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    body = {"name": "Unused budget", "actions_allowed": ["carry_forward"], "same_year_only": True,
            "effective_from": "2020-01-01", "reason": "Policy listing test"}  # fmt: skip
    made = await call(
        api, "POST", fp.path(fin, "/budget-policies"), ADMIN, json=body, headers=key()
    )
    assert made.status_code == 201, made.text
    # a policy administrator: the policy keys and the all-departments grant, no budget key
    await revoke(
        session, app_role, fin, VIEWER, "fpna_budget:view", "fpna_budget:edit", "fpna_budget:submit",
        "fpna_budget:act", "fpna_policy:view", "fpna_policy:manage",
    )  # fmt: skip
    assert (
        await call(api, "GET", fp.path(fin, "/budget-policies"), VIEWER)
    ).status_code == 403  # no policy key, no budget key
    await grant(
        session,
        app_role,
        fin,
        "fpna_policy:view",
        "fpna_policy:manage",
        "fpna_access:all_departments",
    )
    page = await fp.get(api, fin, "/budget-policies", VIEWER)
    assert made.json()["id"] in [p["id"] for p in page["items"]]
    for tail in ("/budgets", "/utilization"):  # the policy keys open no budget data
        got = await call(
            api, "GET", fp.path(fin, tail), VIEWER,
            params={"fiscal_start": str(fp.FY), "start": str(fp.FY), "end": str(fp.FY), "scope": "project"},
        )  # fmt: skip
        assert got.status_code == 403, tail


async def test_a_saved_export_fails_closed_for_a_department_limited_person(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """A saved file does not record its departments: a limited person (even its creator) is offered
    none and cannot download it; with every department it is offered again."""
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    await scope(api, ids, ids["viewer_id"], "marketing")
    body = {"report": "budget", "start": str(fp.FY), "end": str(fp.FY + timedelta(days=330)),
            "scope": "project", "format": "csv"}  # fmt: skip
    made = await call(api, "POST", fp.path(fin, "/exports"), VIEWER, json=body, headers=key())
    assert made.status_code in (200, 201, 202), made.text
    doc = made.json()["document_id"]
    download = fin.path(f"/planning-files/{doc}/download")
    listed = (await call(api, "GET", fp.path(fin, "/exports"), VIEWER)).json()["items"]
    assert [(e["file_id"], e["status"], e["can_download"]) for e in listed] == [
        (doc, "revoked", False)
    ]
    assert "departments" in listed[0]["reason"]
    refused = await call(api, "GET", download, VIEWER)
    assert refused.status_code == 403, refused.text
    await grant(session, app_role, fin, "fpna_access:all_departments")
    listed = (await call(api, "GET", fp.path(fin, "/exports"), VIEWER)).json()["items"]
    assert [(e["status"], e["can_download"]) for e in listed] == [("ready", True)]
    assert (await call(api, "GET", download, VIEWER)).status_code == 200


async def test_the_policy_administrator_prepares_and_the_finance_head_activates(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """Decision (4): fpna_policy:manage prepares (create, edit, withdraw a draft, list and read); the
    budget approver (fpna_budget:act) activates, never their own draft."""
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    # the Policy Administrator: policy keys and every department, no budget key
    await revoke(
        session, app_role, fin, VIEWER, "fpna_budget:view", "fpna_budget:edit", "fpna_budget:submit",
        "fpna_budget:act",
    )  # fmt: skip
    await grant(
        session,
        app_role,
        fin,
        "fpna_policy:view",
        "fpna_policy:manage",
        "fpna_access:all_departments",
    )
    # the Finance Head: decides budgets, holds no policy key
    await revoke(session, app_role, fin, PM, "fpna_policy:view", "fpna_policy:manage")
    body = {"name": "Prepared policy", "actions_allowed": ["carry_forward"], "same_year_only": True,
            "effective_from": "2020-01-01", "reason": "Prepared by the administrator"}  # fmt: skip
    made = await call(
        api, "POST", fp.path(fin, "/budget-policies"), VIEWER, json=body, headers=key()
    )
    assert made.status_code == 201, made.text
    draft = made.json()
    assert (draft["status"], draft["actions"]) == ("draft", ["retire"])  # withdraw, never activate
    read = await fp.get(api, fin, f"/budget-policies/{draft['id']}", VIEWER)
    assert read["id"] == draft["id"]
    act = fp.path(fin, f"/budget-policies/{draft['id']}/actions")

    def decision(action: str, version: int) -> dict[str, Any]:
        return {"expected_version": version, "action": action, "reason": f"{action} it"}

    assert (
        await call(api, "POST", act, VIEWER, json=decision("activate", 1), headers=key())
    ).status_code == 403  # the preparer cannot activate
    seen = await fp.get(api, fin, f"/budget-policies/{draft['id']}", PM)
    assert "activate" in seen["actions"]
    done = await call(api, "POST", act, PM, json=decision("activate", 1), headers=key())
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "active"
    assert (
        await call(api, "POST", act, VIEWER, json=decision("retire", 2), headers=key())
    ).status_code == 403  # an active policy is retired by the approver
    # an approver who prepared a draft still cannot activate it
    await grant(session, app_role, fin, "fpna_budget:act")
    await revoke(session, app_role, fin, PM, "fpna_budget:act")
    own = await call(
        api, "POST", fp.path(fin, "/budget-policies"), VIEWER, headers=key(),
        json={**body, "name": "Own draft", "department_id": ids["sales"]},
    )  # fmt: skip
    assert own.status_code == 201, own.text
    own_act = fp.path(fin, f"/budget-policies/{own.json()['id']}/actions")
    assert (
        await call(api, "POST", own_act, VIEWER, json=decision("activate", 1), headers=key())
    ).status_code == 403
    assert (
        await call(api, "POST", own_act, PM, json=decision("activate", 1), headers=key())
    ).status_code == 403  # no approval grant now


async def test_automation_is_managed_without_reading_insights(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """Decision (5), RC4 final.2 keys: fpna_automation:run starts the rules and fpna_automation:view sees
    each run's status and counts; the insights themselves stay behind fpna_insight:view."""
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    await revoke(
        session,
        app_role,
        fin,
        VIEWER,
        "fpna_insight:view",
        "fpna_insight:run",
        "fpna_insight:review",
        "fpna_policy:manage",
    )
    await grant(session, app_role, fin, "fpna_automation:run", "fpna_access:all_departments")
    month = TODAY.strftime("%Y-%m")
    ran = await call(
        api, "POST", fp.path(fin, "/automation/runs"), VIEWER, headers=key(),
        json={"rules": ["month_end"], "month": month},
    )  # fmt: skip
    assert ran.status_code == 202, ran.text
    runs = await fp.get(api, fin, "/automation/runs", VIEWER)
    assert runs["items"]
    assert {k for r in runs["items"] for k in r} == {
        "id", "rule", "period", "status", "created", "duplicates_skipped", "error", "started_at",
    }  # fmt: skip
    assert (await call(api, "GET", fp.path(fin, "/insights"), VIEWER)).status_code == 403
    # without an automation key the runs are closed, whatever insight or policy grant is held
    await revoke(session, app_role, fin, VIEWER, "fpna_automation:run", "fpna_automation:view")
    await grant(session, app_role, fin, "fpna_policy:manage", "fpna_insight:view")
    assert (await call(api, "GET", fp.path(fin, "/automation/runs"), VIEWER)).status_code == 403
    assert (
        await call(
            api, "POST", fp.path(fin, "/automation/runs"), VIEWER, headers=key(),
            json={"rules": ["month_end"], "month": month},
        )  # fmt: skip
    ).status_code == 403
