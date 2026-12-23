# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-03: a payment rule is released only by a milestone of its own scope. An unrelated tower's or unit's
milestone cannot release a tower or a unit; the right one can, and repeating a rule is refused."""

import uuid
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, key
from tests.test_billing_batches_api import PLAN, rig  # noqa: F401


async def milestone(
    session: AsyncSession, app_role: AppRole, fin: fs.Fin, unit: str, *, tower_level: bool = False
) -> str:
    mid = str(uuid.uuid4())
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into unit_milestones (id, organization_id, project_id, tower_id, unit_id, seq, code, name,"
                " trigger_type, status) select :i, :o, :p, u.tower_id, CASE WHEN :t THEN NULL ELSE u.id END, 1, 'M1', 'Slab',"
                " 'tower_construction', 'approved' from units u where u.id = :u"
            ),
            {"i": mid, "o": fin.org, "p": fin.project, "u": fin.units[unit], "t": tower_level},
        )
    return mid


async def tower_of(session: AsyncSession, app_role: AppRole, fin: fs.Fin, unit: str) -> str:
    async with inv.tamper(session, app_role):
        return str(
            await session.scalar(
                text("select tower_id from units where id = :u"), {"u": fin.units[unit]}
            )
        )


async def attempt(
    api: AsyncClient, rig: dict[str, Any], seq: int, ms: str, scope: dict[str, Any]
) -> Any:
    fin = rig["fin"]
    version = (
        await call(api, "GET", fin.path(f"/payment-plans/{rig['plan']['id']}/version"), ADMIN)
    ).json()
    stage = PLAN[seq - 1]
    return await call(
        api, "POST", fin.path("/payment-milestone-mappings"), ADMIN, headers=key(),
        json={"payment_plan_id": rig["plan"]["id"], "plan_version": version["plan_version"], "sequence": seq,
              "trigger": stage[2], "scope": scope, "offset_days": stage[3], "certificate_policy": "required",
              "milestone_id": ms, "percentage": f"{Decimal(stage[1]):.2f}"},
    )  # fmt: skip


async def test_a_milestone_releases_only_the_tower_or_unit_it_belongs_to(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    tower_a = await tower_of(session, app_role, fin, "A-0101")
    other, same = "B-0101", "A-0102"
    tower_b = await tower_of(session, app_role, fin, other)
    mine = await milestone(session, app_role, fin, "A-0101")
    of_b = await milestone(session, app_role, fin, other)
    # a tower rule: a milestone of a unit in that tower is accepted ...
    ok_unit = await attempt(api, rig, 3, mine, {"kind": "tower", "tower_id": tower_a})
    assert ok_unit.status_code == 201, ok_unit.text
    # ... another tower's milestone cannot release this tower
    wrong = await attempt(api, rig, 4, of_b, {"kind": "tower", "tower_id": tower_a})
    assert wrong.status_code == 422
    assert "another tower" in wrong.json()["error"]["message"]
    assert (
        await attempt(api, rig, 4, mine, {"kind": "tower", "tower_id": tower_b})
    ).status_code == 422
    # a unit rule: its own milestone is accepted; an unrelated unit's is not
    unit_ok = await attempt(
        api, rig, 4, mine, {"kind": "unit", "unit_id": fin.units["A-0101"], "tower_id": tower_a}
    )
    assert unit_ok.status_code == 201, unit_ok.text
    unrelated = await attempt(
        api, rig, 4, of_b, {"kind": "unit", "unit_id": fin.units["A-0101"], "tower_id": tower_a}
    )
    assert unrelated.status_code == 422
    sibling = await milestone(session, app_role, fin, same)
    assert (
        await attempt(
            api,
            rig,
            4,
            sibling,
            {"kind": "unit", "unit_id": fin.units["A-0101"], "tower_id": tower_a},
        )
    ).status_code == 422
    # the same stage cannot be ruled twice for the same scope
    again = await attempt(api, rig, 3, mine, {"kind": "tower", "tower_id": tower_a})
    assert again.status_code in (409, 422)
