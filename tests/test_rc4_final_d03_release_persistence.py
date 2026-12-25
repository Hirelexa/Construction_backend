# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-03 (RC4 final): a payment rule's release condition, once changed, is stored.

The tests share one transaction across requests, so a service that forgot to commit still looked
right: the next request read the same session's unsaved change. Here every write is followed by
``session.rollback()``, which is what closing the request's session does in production, so the
next read is an independent read of what was actually stored."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, key, ok
from tests.test_billing_batches_api import rig, rule  # noqa: F401
from tests.test_payment_rule_scope import milestone, tower_of


async def new_request(session: AsyncSession) -> None:
    """End the request: whatever was not committed is gone, and nothing is read from memory."""
    await session.rollback()
    session.expunge_all()


async def release_rule(api: AsyncClient, fin: fs.Fin, rule_id: str) -> dict[str, Any]:
    page = await ok(await call(api, "GET", fin.path("/payment-release-rules"), ADMIN))
    return dict(next(r for r in page["items"] if r["id"] == rule_id))


async def stored(
    session: AsyncSession, app_role: AppRole, fin: fs.Fin, rule_id: str
) -> tuple[str, int, int, int]:
    async with inv.tamper(session, app_role):
        row = (
            await session.execute(
                text(
                    "SELECT release_condition, version, (SELECT count(*) FROM payment_milestone_mappings d"
                    " WHERE d.project_id = m.project_id AND d.payment_plan_id = m.payment_plan_id"
                    " AND d.sequence = m.sequence) AS same_slot,"
                    " (SELECT count(*) FROM planning_audit a WHERE a.source_id = m.id"
                    " AND a.action = 'release_condition_changed') AS audited"
                    " FROM payment_milestone_mappings m WHERE m.id = :i AND m.project_id = :p"
                ),
                {"i": rule_id, "p": fin.project},
            )
        ).one()
    return str(row.release_condition), int(row.version), int(row.same_slot), int(row.audited)


async def put_condition(
    api: AsyncClient, fin: fs.Fin, rule_id: str, version: int, condition: str
) -> Any:
    return await call(
        api, "PUT", fin.path(f"/payment-release-rules/{rule_id}"), ADMIN,
        json={"expected_version": version, "condition": condition, "reason": "Wait for the tower"},
    )  # fmt: skip


async def test_a_changed_release_condition_is_stored_and_read_back_by_a_new_request(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    tower_a = await tower_of(session, app_role, fin, "A-0101")
    named = await milestone(session, app_role, fin, "A-0101")
    created = await rule(api, rig, 3, named, scope={"kind": "tower", "tower_id": tower_a})
    await new_request(session)
    assert created["version"] == 1
    assert (await release_rule(api, fin, created["id"]))["condition"] == "all_units_certified"

    # update: the answer says version 2 ...
    changed = await put_condition(api, fin, created["id"], 1, "tower_certified")
    assert changed.status_code == 200, changed.text
    assert (changed.json()["version"], changed.json()["condition"]) == (2, "tower_certified")
    # ... and a new request reads version 2 from both reads, from one record
    await new_request(session)
    shown = await release_rule(api, fin, created["id"])
    assert (shown["version"], shown["condition"]) == (2, "tower_certified")
    got = await ok(
        await call(api, "GET", fin.path(f"/payment-milestone-mappings/{created['id']}"), ADMIN)
    )
    assert got["version"] == 2
    await new_request(session)
    assert await stored(session, app_role, fin, created["id"]) == ("tower_certified", 2, 1, 1)

    # an update written against the old version is refused, and changes nothing
    stale = await put_condition(api, fin, created["id"], 1, "as_certified")
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "stale_version", stale.text
    await new_request(session)
    assert await stored(session, app_role, fin, created["id"]) == ("tower_certified", 2, 1, 1)

    # setting what the rule already waits for is refused, not stored as a new version
    same = await put_condition(api, fin, created["id"], 2, "tower_certified")
    assert same.status_code == 409, same.text
    await new_request(session)
    assert (await release_rule(api, fin, created["id"]))["version"] == 2


async def test_editing_the_rule_keeps_the_chosen_condition_and_is_stored(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    tower_a = await tower_of(session, app_role, fin, "A-0101")
    named = await milestone(session, app_role, fin, "A-0101")
    created = await rule(api, rig, 3, named, scope={"kind": "tower", "tower_id": tower_a})
    await new_request(session)
    assert (await put_condition(api, fin, created["id"], 1, "tower_certified")).status_code == 200
    await new_request(session)

    path = fin.path(f"/payment-milestone-mappings/{created['id']}")
    # updatePaymentRule (PATCH) with the current version: stored, and the chosen condition stays
    edit = await call(
        api, "PATCH", path, ADMIN, headers=key(),
        json={"expected_version": 2, "offset_days": created["offset_days"]},
    )  # fmt: skip
    assert edit.status_code == 200, edit.text
    assert edit.json()["version"] == 3
    await new_request(session)
    assert (await ok(await call(api, "GET", path, ADMIN)))["version"] == 3
    shown = await release_rule(api, fin, created["id"])
    assert (shown["version"], shown["condition"]) == (3, "tower_certified")

    # a PATCH written against an old version gets a 409 and changes nothing
    stale = await call(
        api, "PATCH", path, ADMIN, headers=key(),
        json={"expected_version": 2, "offset_days": created["offset_days"]},
    )  # fmt: skip
    assert stale.status_code == 409, stale.text
    await new_request(session)
    assert (await ok(await call(api, "GET", path, ADMIN)))["version"] == 3

    # a change of what the rule waits for derives the condition again: a project rule keeps the
    # earlier behaviour
    moved = await call(
        api, "PATCH", path, ADMIN, headers=key(),
        json={"expected_version": 3, "scope": {"kind": "project"}},
    )  # fmt: skip
    assert moved.status_code == 200, moved.text
    await new_request(session)
    shown = await release_rule(api, fin, created["id"])
    assert (shown["version"], shown["condition"]) == (4, "as_certified")
    assert uuid.UUID(shown["id"]) == uuid.UUID(created["id"])
