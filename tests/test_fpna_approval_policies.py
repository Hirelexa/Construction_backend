# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-13: approval policies as data. Bands are validated, simulated, versioned and activated by a second
person; a request keeps the version it was sent under; the pinned policy gates the workflow's decision.
Every figure here is illustrative test data, not a business threshold."""

from datetime import date
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, call, key
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_transfers import act, made

EFFECTIVE = str(date(2020, 1, 1))


async def role_of(session: AsyncSession, app_role: AppRole, fin: Any, email: str) -> str:
    async with inv.tamper(session, app_role):
        from sqlalchemy import text

        return str(
            await session.scalar(
                text(
                    "select m.role_id from module_memberships m join accounts a on a.id = m.account_id"
                    " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o"
                ),
                {"e": email, "o": fin.org},
            )
        )


def policy(
    roles: list[str],
    lo: str,
    hi: str | None,
    *,
    mode: str = "sequential",
    name: str = "Transfers",
    **over: Any,
) -> dict[str, Any]:
    return {
        "name": name, "transaction_type": "inter_project_transfer", "currency": "INR", "min_amount": lo,
        "max_amount": hi, "mode": mode, "required_count": len(roles) if mode == "sequential" else 2,
        "levels": [{"order": i + 1, "name": f"Level {i + 1}", "approver_role_id": r} for i, r in enumerate(roles)],
        "delegation_allowed": False, "effective_from": EFFECTIVE, "reason": "Illustrative test band", **over,
    }  # fmt: skip


async def setup(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> dict[str, Any]:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    for k in ("fpna_fundtransfer:act", "fpna_access:all_departments", "fpna_fundtransfer:view"):
        await fp.sql(
            session, app_role,
            "insert into module_role_permissions (role_id, permission)"
            " select m.role_id, :k from module_memberships m join accounts a on a.id = m.account_id"
            " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
            k=k, e=VIEWER, o=fin.org,
        )  # fmt: skip
    ids["viewer_role"] = await role_of(session, app_role, fin, VIEWER)
    ids["pm_role"] = await role_of(session, app_role, fin, PM)
    return ids


async def create(
    api: AsyncClient, fin: Any, body: dict[str, Any], who: str = ADMIN, expect: int = 201
) -> Any:
    r = await call(api, "POST", fp.path(fin, "/approval-policies"), who, json=body, headers=key())
    assert r.status_code == expect, r.text
    return r.json()


async def activate(
    api: AsyncClient, fin: Any, p: dict[str, Any], who: str, expect: int = 200
) -> Any:
    r = await call(
        api, "POST", fp.path(fin, f"/approval-policies/{p['id']}/actions"), who, headers=key(),
        json={"expected_version": p["version"], "action": "activate", "reason": "Approved by the owner"},
    )  # fmt: skip
    assert r.status_code == expect, r.text
    return r.json()


async def test_policies_are_validated_versioned_and_activated_by_a_second_person(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    two = [ids["viewer_role"], ids["pm_role"]]
    low = await create(api, fin, policy(two, "0.00", "1000000.00", name="Low"))
    assert low["status"] == "draft"
    assert low["actions"] == ["retire"]  # the editor may withdraw it but cannot activate their own
    # a second person rejects a draft: it ends as retired and nothing becomes active
    spare = await create(api, fin, policy(two, "5000000.00", "6000000.00", name="Rejected"))
    rej = await call(
        api,
        "POST",
        fp.path(fin, f"/approval-policies/{spare['id']}/actions"),
        PM,
        headers=key(),
        json={"expected_version": spare["version"], "action": "retire", "reason": "Not approved"},
    )
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "retired"
    # an overlapping band for the same scope, a gap and a single-approver policy are caught before saving
    clash = await call(
        api,
        "POST",
        fp.path(fin, "/approval-policies/validate"),
        ADMIN,
        json=policy(two, "500000.00", None, name="Clash"),
        headers=key(),
    )
    assert clash.status_code == 200
    assert clash.json()["valid"] is False
    assert clash.json()["conflicts"]
    lonely = await call(
        api,
        "POST",
        fp.path(fin, "/approval-policies/validate"),
        ADMIN,
        json=policy([ids["pm_role"]], "1000000.00", None, name="One"),
        headers=key(),
    )
    assert lonely.json()["deadlocks"], (
        lonely.text
    )  # one role, one person: the preparer would block it
    refused = await create(api, fin, policy(two, "500000.00", None, name="Clash"), expect=422)
    assert refused["error"]["code"] in ("unprocessable", "validation_error")
    # activation: not by the editor, then by someone else
    await activate(api, fin, low, ADMIN, expect=403)
    live = await activate(api, fin, low, PM)
    assert (live["status"], live["activated_by"] is not None) == ("active", True)
    high = await create(api, fin, policy(two, "1000000.00", None, mode="parallel", name="High"))
    high = await activate(api, fin, high, PM)

    # simulation: each band, and a currency/period with no policy is a gap
    async def sim(amount: str, **o: Any) -> Any:
        return await call(
            api, "POST", fp.path(fin, "/approval-policies/simulate"), ADMIN, headers=key(),
            json={"transaction_type": "inter_project_transfer", "amount": amount, "project_id": fin.project, "as_of": str(fp.TODAY), **o},
        )  # fmt: skip

    a = (await sim("500000.00")).json()
    assert (a["coverage"], a["policy_version"], a["mode"], a["required_count"]) == (
        "covered",
        1,
        "sequential",
        2,
    )
    b = (await sim("2000000.00")).json()
    assert (b["coverage"], b["mode"], b["required_count"]) == ("covered", "parallel", 2)
    assert (await sim("500000.00", as_of="2019-01-01")).json()["coverage"] == "gap"
    prepared = (
        await sim(
            "500000.00",
            requested_by=str(ids["viewer_id"] if "viewer_id" in ids else ids["admin_id"]),
        )
    ).json()
    assert prepared["levels"]
    # an active policy is changed by a new version, activated by a different person; the old one is superseded
    v2 = await call(
        api, "PUT", fp.path(fin, f"/approval-policies/{live['id']}"), ADMIN, headers=key(),
        json=policy(two, "0.00", "900000.00", name="Low"),
    )  # fmt: skip
    assert v2.status_code == 200, v2.text
    assert (v2.json()["version"], v2.json()["status"]) == (2, "draft")
    v2j = await activate(api, fin, v2.json(), PM)
    versions = (
        await call(api, "GET", fp.path(fin, f"/approval-policies/{live['id']}/versions"), ADMIN)
    ).json()["items"]
    assert [(v["version"], v["status"]) for v in versions] == [(2, "active"), (1, "superseded")]
    assert v2j["policy_key"] == live["policy_key"]


async def test_the_pinned_policy_gates_the_decision_and_a_request_keeps_its_version(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    two = [
        ids["viewer_role"],
        ids["pm_role"],
    ]  # first the viewer's role, then the project manager's
    p = await create(api, fin, policy(two, "0.00", "1000000.00", name="Sequential"))
    await activate(api, fin, p, PM)
    t = await made(api, ids, dest, dacct, amount="400000.00")
    t = await act(api, ids, t, "submit", ADMIN)
    # level 1 is the viewer's role: the project manager is told to wait for someone else
    early = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/actions"), PM, headers=key(),
        json={"expected_version": t["version"], "action": "approve", "reason": "too early", "approval_id": t["approval_id"]},
    )  # fmt: skip
    assert early.status_code == 403, early.text
    # the viewer approves level 1: recorded, the transfer is still waiting
    first = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/actions"), VIEWER, headers=key(),
        json={"expected_version": t["version"], "action": "approve", "reason": "level one", "approval_id": t["approval_id"]},
    )  # fmt: skip
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "submitted"
    # a new policy version is activated meanwhile; this request stays under version 1
    v2 = await call(
        api,
        "PUT",
        fp.path(fin, f"/approval-policies/{p['id']}"),
        ADMIN,
        headers=key(),
        json=policy([ids["pm_role"], ids["viewer_role"]], "0.00", "1000000.00", name="Sequential"),
    )
    await activate(api, fin, v2.json(), PM)
    final = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/actions"), PM, headers=key(),
        json={"expected_version": t["version"], "action": "approve", "reason": "level two", "approval_id": t["approval_id"]},
    )  # fmt: skip
    assert final.status_code == 200, final.text
    assert (
        final.json()["status"] == "approved"
    )  # version 1 (viewer then PM) governed it, not version 2


async def test_a_request_nobody_independent_could_approve_is_refused_when_it_is_sent(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """The approver of the budget workflow is the project manager alone: if the project manager sends the
    budget themselves nobody else could ever approve it, so it is refused at once instead of waiting."""
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.make_plan(api, ids)
    own = await call(
        api, "POST", fp.path(fin, f"/budgets/{plan['id']}/actions"), PM, headers=key(),
        json={"expected_version": plan["version"], "action": "submit", "reason": "Sent by the only approver"},
    )  # fmt: skip
    assert own.status_code == 422, own.text
    assert own.json()["error"]["code"] == "policy_missing"
    ok = await call(
        api, "POST", fp.path(fin, f"/budgets/{plan['id']}/actions"), ADMIN, headers=key(),
        json={"expected_version": plan["version"], "action": "submit", "reason": "Sent by the maker"},
    )  # fmt: skip
    assert ok.status_code == 200, ok.text
