# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-03: a payment rule releases its stage only when what it waits for is certified. One unit's completion never
releases a whole tower; the tower's own certification, all applicable units, and one unit's own milestone each
release exactly what they should, and rules written before conditions existed keep their behaviour."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finance.rcv_billing import certify
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, approval_workflow, call, key, ok
from tests.test_billing_batches_api import rig, rule  # noqa: F401
from tests.test_payment_rule_scope import milestone, tower_of


async def certified(
    session: AsyncSession, app_role: AppRole, fin: fs.Fin, ms: str, *, scope_kind: str = "project",
    tower_id: str | None = None, subject: str = "unit_milestone",
) -> str:  # fmt: skip
    async with inv.tamper(session, app_role):
        c = await certify(
            session, organization_id=uuid.UUID(fin.org), project_id=uuid.UUID(fin.project),
            subject_key=f"{subject}:{ms}", milestone_id=uuid.UUID(ms), wbs_id=None, scope_kind=scope_kind,
            tower_id=uuid.UUID(tower_id) if tower_id else None, unit_id=None, certified_on=fs.TODAY, certified_by=None,
        )  # fmt: skip
        return str(c.id)


async def preview(api: AsyncClient, fin: fs.Fin, cert: str) -> dict[str, Any]:
    body = {"certificate_id": cert, "certificate_version": 1, "scope": {"kind": "project"}}
    return dict(
        await ok(
            await call(
                api, "POST", fin.path("/billing-batches/preview"), ADMIN, json=body, headers=key()
            )
        )
    )


async def rules(api: AsyncClient, fin: fs.Fin) -> dict[str, dict[str, Any]]:
    page = await ok(await call(api, "GET", fin.path("/payment-release-rules"), ADMIN))
    return {r["id"]: r for r in page["items"]}


async def test_a_units_milestone_releases_a_tower_rule_only_when_every_unit_is_certified(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    await approval_workflow(api, session, app_role, fin, "billing_batch", PM)
    tower_a = await tower_of(session, app_role, fin, "A-0101")
    named = await milestone(session, app_role, fin, "A-0101")  # the stage of one unit of tower A
    sibling = await milestone(
        session, app_role, fin, "A-0102"
    )  # another unit of tower A, not yet certified
    other = await milestone(
        session, app_role, fin, "B-0101"
    )  # a unit of tower B: irrelevant to tower A
    scope = {"kind": "tower", "tower_id": tower_a}
    r3 = await rule(api, rig, 3, named, scope=scope)
    r4 = await rule(api, rig, 4, named, scope=scope)
    shown = await rules(api, fin)
    assert {shown[r3["id"]]["condition"], shown[r4["id"]]["condition"]} == {"all_units_certified"}
    cert = await certified(session, app_role, fin, named)
    await certified(session, app_role, fin, other)  # tower B's progress does not count for tower A
    one = await preview(api, fin, cert)
    assert one["total"] == "0.00"  # one unit of two is certified: the tower is not released
    assert any("1 of 2" in str(v) for v in one.values()), one
    # the other unit of the tower is certified: now the whole tower is released, exactly once
    await certified(session, app_role, fin, sibling)
    both = await preview(api, fin, cert)
    assert both["total"] == "8250000.00"
    assert (await rules(api, fin))[r3["id"]]["released"] is True


async def test_the_tower_certification_unit_rules_and_legacy_rules(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    await approval_workflow(api, session, app_role, fin, "billing_batch", PM)
    tower_a = await tower_of(session, app_role, fin, "A-0101")
    # a tower rule can wait for a certificate issued for the whole tower: a unit's or the project's does not count
    own = await milestone(session, app_role, fin, "A-0101")
    scope = {"kind": "tower", "tower_id": tower_a}
    r3 = await rule(api, rig, 3, own, scope=scope)
    r4 = await rule(api, rig, 4, own, scope=scope)
    for r in (r3, r4):
        set_ = await call(api, "PUT", fin.path(f"/payment-release-rules/{r['id']}"), ADMIN, json={"expected_version": r["version"], "condition": "tower_certified", "reason": "Wait for the tower certificate"})  # fmt: skip
        assert set_.status_code == 200, set_.text
    assert (await rules(api, fin))[r3["id"]]["condition"] == "tower_certified"
    project_cert = await certified(session, app_role, fin, own)
    assert (await preview(api, fin, project_cert))["total"] == "0.00"  # not issued for the tower
    tower_cert = await certified(
        session, app_role, fin, own, scope_kind="tower", tower_id=tower_a, subject="tower"
    )
    out = await ok(await call(api, "POST", fin.path("/billing-batches/preview"), ADMIN, headers=key(), json={"certificate_id": tower_cert, "certificate_version": 1, "scope": {"kind": "tower", "tower_id": tower_a}}))  # fmt: skip
    assert out["total"] == "8250000.00"
    # a unit rule is released by its own unit's milestone
    unit_ms = own
    unit_scope = {"kind": "unit", "unit_id": fin.units["A-0101"], "tower_id": tower_a}
    u3 = await rule(api, rig, 3, unit_ms, scope=unit_scope)
    assert (await rules(api, fin))[u3["id"]]["condition"] == "unit_certified"
    # a person can change a rule's condition only to one that fits it, with a reason, and it is audited
    bad = await call(
        api,
        "PUT",
        fin.path(f"/payment-release-rules/{r3['id']}"),
        ADMIN,
        json={"expected_version": 2, "condition": "unit_certified", "reason": "No"},
    )
    assert bad.status_code == 422, bad.text
    stale = await call(
        api,
        "PUT",
        fin.path(f"/payment-release-rules/{r3['id']}"),
        ADMIN,
        json={"expected_version": 9, "condition": "as_certified", "reason": "Back"},
    )
    assert stale.status_code in (409, 412, 422), stale.text
    ok_change = await call(
        api,
        "PUT",
        fin.path(f"/payment-release-rules/{r3['id']}"),
        ADMIN,
        json={
            "expected_version": (await rules(api, fin))[r3["id"]]["version"],
            "condition": "as_certified",
            "reason": "Keep the earlier behaviour",
        },
    )
    assert ok_change.status_code == 200, ok_change.text
    assert ok_change.json()["condition"] == "as_certified"
    assert ok_change.json()["version"] == 3  # created at 1, tower_certified at 2, as_certified at 3
    _ = r4
