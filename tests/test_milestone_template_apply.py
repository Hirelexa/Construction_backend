# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Applying a milestone template to a tower that already has milestones: no server error, nothing applied
twice, nothing approved or financially linked overwritten, and a conflict says exactly why."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, key, ok


def items(*codes: str) -> list[dict[str, Any]]:
    return [
        {"code": c, "name": f"Stage {c}", "trigger_type": "unit_construction", "default_percent": "25",
         "due_in_days": 7, "requires_evidence": False}
        for c in codes
    ]  # fmt: skip


async def template(api: AsyncClient, fin: Any, *codes: str, name: str = "T") -> dict[str, Any]:
    return dict(
        await ok(
            await call(
                api, "POST", fin.path("/milestone-templates"), ADMIN,
                json={"name": name, "total_slabs": 0, "is_default": False, "items": items(*codes)},
            ),
            201,
        )
    )  # fmt: skip


async def add_missing(api: AsyncClient, fin: Any, tpl: str, tower: str) -> Any:
    return await call(
        api,
        "POST",
        fin.path(f"/milestone-templates/{tpl}/add-missing"),
        ADMIN,
        json={"tower_id": tower},
    )


async def apply(api: AsyncClient, fin: Any, tpl: str, tower: str, **o: Any) -> Any:
    return await call(
        api,
        "POST",
        fin.path(f"/milestone-templates/{tpl}/apply"),
        ADMIN,
        json={"tower_id": tower, **o},
    )


async def test_a_second_application_is_refused_plainly_and_nothing_is_doubled(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    tower = fin.site.towers["A"]
    tpl = await template(api, fin, "S01", "S02")
    first = await ok(await apply(api, fin, tpl["id"], tower))
    assert first["unit_milestones_created"] > 0
    before = await ok(
        await call(api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": tower})
    )
    again = await apply(api, fin, tpl["id"], tower)
    assert again.status_code == 409  # not a 500
    assert "already" in again.json()["error"]["message"].lower()
    after = await ok(
        await call(api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": tower})
    )
    assert [m["id"] for m in after] == [m["id"] for m in before]


async def test_a_tower_with_only_tower_milestones_or_only_flat_ones_is_also_a_conflict_not_a_crash(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    tower = fin.site.towers["A"]
    await ok(
        await call(
            api,
            "POST",
            fin.path("/milestones"),
            ADMIN,
            json={"tower_id": tower, "name": "Foundation"},
        ),
        201,
    )
    tpl = await template(api, fin, "S01")
    assert (await apply(api, fin, tpl["id"], tower)).status_code == 409
    # flat milestones only (a template of flat steps), applied by another template: also a conflict
    other = fin.site.towers["B"]
    await ok(await apply(api, fin, tpl["id"], other))
    second = await template(api, fin, "S09", name="Second")
    clash = await apply(api, fin, second["id"], other)
    assert clash.status_code == 409


async def test_new_steps_can_be_added_without_touching_existing_ones(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    tower = fin.site.towers["A"]
    tpl = await template(api, fin, "S01", "S02")
    await ok(await apply(api, fin, tpl["id"], tower))
    before = await ok(
        await call(api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": tower})
    )
    wider = await template(api, fin, "S01", "S02", "S03", name="Wider")
    merged = await ok(await add_missing(api, fin, wider["id"], tower))
    after = await ok(
        await call(api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": tower})
    )
    assert merged["unit_milestones_created"] == len(after) - len(before)
    assert {m["id"] for m in before} <= {
        m["id"] for m in after
    }  # every existing step is still there
    codes = {m["code"] for m in after}
    assert codes == {"S01", "S02", "S03"}
    # asking again adds nothing
    again = await ok(await add_missing(api, fin, wider["id"], tower))
    assert again["unit_milestones_created"] == 0
    assert again["tower_milestones_created"] == 0


async def test_replacing_never_overwrites_approved_or_linked_milestones(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    tower = fin.site.towers["A"]
    tpl = await template(api, fin, "S01")
    await ok(await apply(api, fin, tpl["id"], tower))
    mine = await ok(
        await call(api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": tower})
    )
    await fp.sql(
        session, app_role,
        "update unit_milestones set actual_approved_date = current_date, verified_at = now() where id = :i",
        i=mine[0]["id"],
    )  # fmt: skip
    refused = await apply(api, fin, tpl["id"], tower, replace_existing=True)
    assert refused.status_code == 409
    assert "approved" in refused.json()["error"]["message"].lower()
    # a milestone a payment rule points at is financially linked: not replaced either
    other = fin.site.towers["B"]
    await ok(await apply(api, fin, tpl["id"], other))
    linked = (
        await ok(
            await call(api, "GET", fin.path("/unit-milestones"), ADMIN, params={"tower_id": other})
        )
    )[0]
    plan = await ok(
        await call(api, "POST", fin.path("/payment-plans"), ADMIN,
                   json={"name": "Linked", "is_default": False, "milestones": [
                       {"name": "Booking", "percent": "10", "trigger": "on_booking", "due_in_days": 0},
                       {"name": "Stage", "percent": "90", "trigger": "on_stage", "due_in_days": 7}]}),
        201,
    )  # fmt: skip
    await ok(
        await call(api, "POST", fin.path("/payment-milestone-mappings"), ADMIN, headers=key(),
                   json={"payment_plan_id": plan["id"], "plan_version": 1, "sequence": 2, "trigger": "on_stage",
                         "scope": {"kind": "tower", "tower_id": other}, "offset_days": 7,
                         "certificate_policy": "required", "milestone_id": linked["id"], "percentage": "90"}),
        201,
    )  # fmt: skip
    held = await apply(api, fin, tpl["id"], other, replace_existing=True)
    assert held.status_code == 409
    assert "payment" in held.json()["error"]["message"].lower()
