# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Approval bands: a maximum described as "up to" is inclusive and the next band begins above it. Preview
(simulate), validation and the real workflow use one rule, exact Decimal comparison; a configured policy that
covers a transaction's scope but not its amount refuses the request instead of approving it unchecked. The
approver lookup offers names only to a policy manager. All figures are illustrative test data."""

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fpna.policy import in_band
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, call, key, user_id
from tests.test_fpna_approval_policies import activate, create, policy, setup
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_transfers import act, made

TEN_LAKH = "1000000.00"


@pytest.mark.parametrize(
    ("amount", "lo", "hi", "expected"),
    [
        ("999999.99", "0.00", TEN_LAKH, True),
        (TEN_LAKH, "0.00", TEN_LAKH, True),  # "up to ten lakh" includes ten lakh
        ("1000000.01", "0.00", TEN_LAKH, False),
        ("999999.99", TEN_LAKH, None, False),
        (TEN_LAKH, TEN_LAKH, None, False),  # the next band begins above it
        ("1000000.01", TEN_LAKH, None, True),
        ("0.00", "0.00", TEN_LAKH, True),  # the lowest band holds zero
        ("0.01", "0.00", TEN_LAKH, True),
        ("0.00", "0.01", TEN_LAKH, False),
    ],
)
def test_the_one_boundary_rule(amount: str, lo: str, hi: str | None, expected: bool) -> None:
    assert in_band(Decimal(amount), Decimal(lo), None if hi is None else Decimal(hi)) is expected


async def simulate(api: AsyncClient, ids: dict[str, Any], amount: str) -> dict[str, Any]:
    r = await call(
        api, "POST", fp.path(ids["fin"], "/approval-policies/simulate"), ADMIN, headers=key(),
        json={"transaction_type": "inter_project_transfer", "amount": amount, "project_id": str(ids["fin"].project), "as_of": "2026-06-15"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    return dict(r.json())


async def bound_policy(session: AsyncSession, app_role: AppRole, transfer: dict[str, Any]) -> Any:
    async with inv.tamper(session, app_role):
        return await session.scalar(
            text("select policy_id from fpna_policy_bindings where source_id = :s"),
            {"s": transfer["id"]},
        )


async def test_preview_validation_and_the_workflow_agree_at_the_boundary(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    low = await create(
        api,
        fin,
        policy([ids["viewer_role"], ids["pm_role"]], "0.00", TEN_LAKH, name="Up to ten lakh"),
    )
    await activate(api, fin, low, PM)
    # touching bands do not overlap: the validation of the upper band finds no conflict and no gap
    check = (
        await call(
            api,
            "POST",
            fp.path(fin, "/approval-policies/validate"),
            ADMIN,
            headers=key(),
            json=policy(
                [ids["pm_role"], ids["viewer_role"]], TEN_LAKH, None, name="Above ten lakh"
            ),
        )
    ).json()
    assert "conflicts" in check, check
    assert check["conflicts"] == [], check
    assert check["gaps"] == [], check
    high = await create(
        api,
        fin,
        policy([ids["pm_role"], ids["viewer_role"]], TEN_LAKH, None, name="Above ten lakh"),
    )
    await activate(api, fin, high, PM)
    # an overlapping band is a conflict
    overlap = (
        await call(
            api,
            "POST",
            fp.path(fin, "/approval-policies/validate"),
            ADMIN,
            headers=key(),
            json=policy(
                [ids["pm_role"], ids["viewer_role"]], "500000.00", "2000000.00", name="Overlap"
            ),
        )
    ).json()
    assert overlap["conflicts"], overlap
    # preview: each amount lands in exactly one band
    expect = {"999999.99": low["id"], TEN_LAKH: low["id"], "1000000.01": high["id"]}
    for amount, pid in expect.items():
        sim = await simulate(api, ids, amount)
        assert sim["policy_id"] == pid, (amount, sim)
    # the real workflow binds the same policy
    dest, dacct = await second_project(api, session, app_role, ids)
    for amount, pid in expect.items():
        t = await act(api, ids, await made(api, ids, dest, dacct, amount=amount), "submit", ADMIN)
        assert str(await bound_policy(session, app_role, t)) == pid, amount


async def test_a_configured_policy_never_lets_an_uncovered_amount_through(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    only = await create(
        api,
        fin,
        policy([ids["viewer_role"], ids["pm_role"]], "0.00", TEN_LAKH, name="Only up to ten lakh"),
    )
    await activate(api, fin, only, PM)
    gap = await simulate(api, ids, "1000000.01")
    assert gap["coverage"] == "gap", gap
    assert gap["blockers"], gap
    # the policy's own validation says so before it is relied upon
    check = (
        await call(
            api,
            "POST",
            fp.path(fin, "/approval-policies/validate"),
            ADMIN,
            headers=key(),
            json=policy(
                [ids["viewer_role"], ids["pm_role"]], "0.00", TEN_LAKH, name="Only up to ten lakh"
            ),
        )
    ).json()
    assert "gaps" in check, check
    assert any("above" in g for g in check["gaps"]), check
    dest, dacct = await second_project(api, session, app_role, ids)
    t = await made(api, ids, dest, dacct, amount="1000000.01")
    refused = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/actions"), ADMIN, headers=key(),
        json={"expected_version": t["version"], "action": "submit", "reason": "Uncovered amount"},
    )  # fmt: skip
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "policy_missing"
    # a covered amount still goes through
    t2 = await act(api, ids, await made(api, ids, dest, dacct, amount=TEN_LAKH), "submit", ADMIN)
    assert t2["status"] == "submitted"


async def test_the_approver_lookup_is_names_only_and_for_policy_managers(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    path = fp.path(fin, "/approval-policy-approvers")
    people = await call(
        api, "GET", path, ADMIN, params={"transaction_type": "inter_project_transfer"}
    )
    assert people.status_code == 200, people.text
    items = people.json()["items"]
    assert items
    assert all(set(i) == {"id", "label", "kind"} for i in items)
    assert {i["kind"] for i in items} == {"user"}
    assert any(i["label"] for i in items)
    found = await call(
        api,
        "GET",
        path,
        ADMIN,
        params={"transaction_type": "inter_project_transfer", "search": items[0]["label"][:3]},
    )
    assert any(i["id"] == items[0]["id"] for i in found.json()["items"])
    roles = await call(
        api,
        "GET",
        path,
        ADMIN,
        params={"transaction_type": "inter_project_transfer", "kind": "role"},
    )
    assert roles.status_code == 200
    assert {r["id"] for r in roles.json()["items"]} >= {ids["viewer_role"], ids["pm_role"]}
    # only people who could decide that kind of transaction are offered
    viewer = await user_id(session, app_role, VIEWER)
    assert viewer in {i["id"] for i in items}  # the test grant made the viewer a transfer decider
    await fp.sql(
        session, app_role,
        "delete from module_role_permissions where permission = 'fpna_debt:act' and role_id = :r",
        r=ids["viewer_role"],
    )  # fmt: skip
    bank = await call(api, "GET", path, ADMIN, params={"transaction_type": "loan_facility"})
    assert bank.status_code == 200, bank.text
    offered = {i["id"] for i in bank.json()["items"]}
    assert viewer not in offered  # no debt decision grant: never offered as a facility approver
    async with inv.tamper(session, app_role):
        holders = {
            str(u)
            for u in await session.scalars(
                text(
                    "select distinct u.id from users u join module_memberships m on m.account_id = u.account_id"
                    " and m.organization_id = u.organization_id and m.module_id = 'crm' and m.status = 'active'"
                    " join module_role_permissions p on p.role_id = m.role_id and p.permission = 'fpna_debt:act'"
                    " where u.organization_id = :o and u.status = 'active'"
                ),
                {"o": fin.org},
            )
        }
    assert offered == holders
    unknown = await call(api, "GET", path, ADMIN, params={"transaction_type": "nope"})
    assert unknown.status_code == 422
    # a person who cannot manage policies gets no directory
    sales = await call(
        api, "GET", path, "sales@acme.test", params={"transaction_type": "inter_project_transfer"}
    )
    assert sales.status_code in (403, 404), sales.text
