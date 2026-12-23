# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Every permission key the RC4 and RC4.1 routes demand is registered, and no viewer default writes."""

from typing import Any

from app.main import create_app
from app.modules.auth.permissions import DEFAULT_ROLES, MODULE_PERMISSIONS
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)


def _keys() -> set[str]:
    keys: set[str] = set()
    for item in create_app().openapi()["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and str(op.get("operationId", "")).startswith("rc4"):
                keys.add(op["x-permission"])
    return keys - {""}


def test_every_route_permission_is_registered() -> None:
    keys = _keys()
    assert len(keys) >= 15
    assert keys <= set(MODULE_PERMISSIONS)


def test_fifteen_planning_groups_plus_setup_fund_transfers_and_policies() -> None:
    groups = {k.split(":")[0] for k in MODULE_PERMISSIONS if k.startswith("fpna_")}
    assert len(groups) == 18  # the 17 of RC4.2 and fpna_policy (RC4.3.2)
    assert "fpna_policy" in groups
    assert "fpna_fundtransfer" in groups
    assert "fpna_setup" in groups


def test_viewer_defaults_hold_no_fpna_write_or_act_key() -> None:
    viewer = next(r for r in DEFAULT_ROLES if r.name == "Viewer")
    writes = {k for k in viewer.permissions if k.startswith("fpna_") and not k.endswith(":view")}
    assert writes == set()


async def test_edit_submit_and_approve_are_three_separate_authorities(
    api: Any, session: Any, app_role: Any
) -> None:
    from tests import fpna_support as fp
    from tests.finance_support import SALES, VIEWER
    from tests.sp_support import call, key

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    draft = await fp.make_plan(api, ids)

    async def grant(*keys: str) -> None:
        for k in keys:
            await fp.sql(
                session, app_role,
                "insert into module_role_permissions (role_id, permission)"
                " select m.role_id, :k from module_memberships m join accounts a on a.id = m.account_id"
                " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o"
                " on conflict do nothing",
                k=k, e=VIEWER, o=fin.org,
            )  # fmt: skip

    def body(rec: dict[str, Any], action: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "expected_version": rec["version"],
            "action": action,
            "reason": "x for the test",
        }
        if action in ("approve", "return", "reject"):
            out["approval_id"] = rec["approval_id"]
        return out

    async def send(who: str, rec: dict[str, Any], action: str) -> Any:
        return await call(
            api,
            "POST",
            fp.path(fin, f"/budgets/{rec['id']}/actions"),
            who,
            json=body(rec, action),
            headers=key(),
        )

    assert (await send(SALES, draft, "submit")).status_code == 403  # no grant at all
    await grant("fpna_access:view", "fpna_budget:view", "fpna_budget:edit")
    assert (await send(VIEWER, draft, "submit")).status_code == 403  # may edit, may not send
    await grant("fpna_budget:submit")
    sent = await send(VIEWER, draft, "submit")
    assert sent.status_code == 200, sent.text  # may send
    rec = sent.json()
    assert (await send(VIEWER, rec, "approve")).status_code == 403  # may not decide
    assert (await send(VIEWER, rec, "reject")).status_code == 403
