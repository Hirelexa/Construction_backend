# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Sales plans over the real API and database: preview, versions, approval, activation, the legacy
targets they publish, fulfilment by real bookings and the permission and tenancy rules."""

import uuid
from datetime import date
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import (
    ADMIN,
    PM,
    SALES,
    VIEWER,
    approval_workflow,
    call,
    first_of_month,
    key,
    ok,
    payment_plan,
    user_id,
)

TODAY = fs.TODAY


async def setup(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> tuple[fs.Fin, dict[str, Any], str]:
    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    owner = await user_id(session, app_role, ADMIN)
    await approval_workflow(api, session, app_role, fin, "sales_plan", PM)
    return fin, plan, owner


def draft(fin: fs.Fin, plan: dict[str, Any], owner: str, **over: Any) -> dict[str, Any]:
    month = first_of_month(TODAY)
    body: dict[str, Any] = {
        "name": "FY plan",
        "date_from": str(month),
        "date_to": str(first_of_month(TODAY, 5)),
        "currency": "INR",
        "owner_id": owner,
        "method": "tower",
        "lines": [
            {
                "month": str(month),
                "tower_id": fin.site.towers["A"],
                "quantity": 2,
                "area_per_unit_sqft": "1000",
                "rate_per_sqft": "5000",
                "premium_per_unit": "0.00",
                "discount_per_unit": "0.00",
                "payment_plan_id": plan["id"],
            },
            {
                "month": str(first_of_month(TODAY, 1)),
                "tower_id": fin.site.towers["B"],
                "quantity": 1,
                "area_per_unit_sqft": "1000",
                "rate_per_sqft": "4800",
                "premium_per_unit": "0.00",
                "discount_per_unit": "0.00",
                "payment_plan_id": plan["id"],
            },
        ],
    }
    body.update(over)
    return body


async def create(
    api: AsyncClient, fin: fs.Fin, body: dict[str, Any], who: str = ADMIN
) -> dict[str, Any]:
    return dict(
        await ok(
            await call(api, "POST", fin.path("/sales-plans"), who, json=body, headers=key()), 201
        )
    )


async def act(
    api: AsyncClient, fin: fs.Fin, plan: dict[str, Any], action: str, who: str = ADMIN, **extra: Any
) -> Any:
    if action in ("approve", "return", "reject") and plan.get("approval_id"):
        extra.setdefault("approval_request_id", plan["approval_id"])
    return await call(
        api,
        "POST",
        fin.path(f"/sales-plans/{plan['id']}/actions"),
        who,
        json={"action": action, "expected_version": plan["version"], **extra},
        headers=key(),
    )


async def test_preview_prices_the_lines_and_changes_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    body = draft(fin, plan, owner)
    out = await ok(
        await call(api, "POST", fin.path("/sales-plans/preview"), ADMIN, json=body, headers=key())
    )
    assert out["totals"] == {"units": 3, "area_sqft": "3000", "sales_value": "14800000.00"}
    assert out["conflicts"] == []
    this_month = out["receipts"][0]
    assert this_month["booking"] == "1000000.00"  # 10% of the two flats booked this month
    assert next(r["month"] for r in out["receipts"]) == str(first_of_month(TODAY))
    listed = await ok(await call(api, "GET", fin.path("/sales-plans"), ADMIN))
    assert listed["items"] == []


async def test_preview_reports_oversell_and_unknown_towers_as_conflicts(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    body = draft(fin, plan, owner)
    body["lines"][1]["quantity"] = 9  # tower B has two flats
    body["lines"][0]["tower_id"] = str(uuid.uuid4())
    out = await ok(
        await call(api, "POST", fin.path("/sales-plans/preview"), ADMIN, json=body, headers=key())
    )
    codes = {i["code"] for i in out["conflicts"]}
    assert {"capacity_exceeded", "tower_unknown"} <= codes


async def test_create_replays_the_same_key_and_refuses_a_changed_body(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    body = draft(fin, plan, owner)
    headers = {"Idempotency-Key": "same-key-12345"}
    first = await call(api, "POST", fin.path("/sales-plans"), ADMIN, json=body, headers=headers)
    assert first.status_code == 201
    again = await call(api, "POST", fin.path("/sales-plans"), ADMIN, json=body, headers=headers)
    assert again.status_code == 201
    assert again.json() == first.json()
    assert again.headers["Idempotent-Replayed"] == "true"
    other = await call(
        api,
        "POST",
        fin.path("/sales-plans"),
        ADMIN,
        json={**body, "name": "Other"},
        headers=headers,
    )
    assert other.status_code == 409
    assert other.json()["error"]["code"] == "idempotency_mismatch"
    assert len((await ok(await call(api, "GET", fin.path("/sales-plans"), ADMIN)))["items"]) == 1
    missing = await call(api, "POST", fin.path("/sales-plans"), ADMIN, json=body)
    assert missing.status_code == 422


async def test_permissions_and_tenancy(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    body = draft(fin, plan, owner)
    assert (
        await call(api, "POST", fin.path("/sales-plans"), VIEWER, json=body, headers=key())
    ).status_code == 403
    made = await create(api, fin, body)
    assert (
        await call(api, "GET", fin.path(f"/sales-plans/{made['id']}"), VIEWER)
    ).status_code == 200
    # Another organization sees nothing of it: not even that it exists.
    other = await call(api, "GET", fin.path(f"/sales-plans/{made['id']}"), inv.BETA)
    assert other.status_code == 404
    assert (await call(api, "GET", fin.path("/sales-plans"), inv.BETA)).status_code == 404


async def test_approval_activation_publishes_targets_and_protects_them(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    made = await create(api, fin, draft(fin, plan, owner))
    assert made["status"] == "draft"
    assert made["allowed_actions"] == ["submit", "cancel"] or "submit" in made["allowed_actions"]

    submitted = await ok(await act(api, fin, made, "submit"))
    assert submitted["status"] == "submitted"
    assert submitted["version"] == made["version"] + 1
    # The person who submitted it cannot approve it.
    assert (await act(api, fin, submitted, "approve")).status_code == 403
    # A stale version is refused without changing anything.
    stale = await act(api, fin, {**submitted, "version": 1}, "approve", who=PM)
    assert stale.status_code == 409
    approved = await ok(await act(api, fin, submitted, "approve", who=PM))
    assert approved["status"] == "approved"
    # Nothing is published until the plan is activated.
    assert (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/sales-targets"),
                ADMIN,
                params={"start": f"{TODAY:%Y-%m}", "months": 3},
            )
        )
    )["cells"] == []

    active = await ok(await act(api, fin, approved, "activate", who=PM))
    assert active["status"] == "active"
    cells = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/sales-targets"),
                ADMIN,
                params={"start": f"{TODAY:%Y-%m}", "months": 3},
            )
        )
    )["cells"]
    by = {(c["tower_id"], c["month"]): c for c in cells}
    cell = by[(fin.site.towers["A"], f"{TODAY:%Y-%m}")]
    assert cell["target_units"] == 2
    assert cell["avg_price"] == "5000.00"  # base value over eligible area
    # The legacy PUT cannot change a month the plan published.
    put = await call(
        api,
        "PUT",
        fin.path("/sales-targets"),
        ADMIN,
        json={
            "items": [
                {
                    "tower_id": fin.site.towers["A"],
                    "month": f"{TODAY:%Y-%m}",
                    "target_units": 9,
                    "avg_price": "1.00",
                }
            ]
        },
    )
    assert put.status_code == 409
    # But a month the plan does not cover still takes a legacy target.
    later = first_of_month(TODAY, 8)
    free = await call(
        api,
        "PUT",
        fin.path("/sales-targets"),
        ADMIN,
        json={
            "items": [
                {
                    "tower_id": fin.site.towers["A"],
                    "month": f"{later:%Y-%m}",
                    "target_units": 1,
                    "avg_price": None,
                }
            ]
        },
    )
    assert free.status_code == 200, free.text
    # Versions are kept: one snapshot per change.
    async with inv.tamper(session, app_role):
        versions = await session.scalar(
            text("select count(*) from sales_plan_versions where plan_id = :p"), {"p": active["id"]}
        )
        history = await session.scalar(
            text("select count(*) from planning_audit where source_id = :p"), {"p": active["id"]}
        )
    assert versions == active["version"]
    assert history == versions


async def test_a_second_active_plan_over_the_same_days_is_refused_and_a_revision_replaces(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    first = await create(api, fin, draft(fin, plan, owner))
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        first = await ok(await act(api, fin, first, action, who=who))
    rival = await create(api, fin, draft(fin, plan, owner, name="Rival"))
    for who, action in ((ADMIN, "submit"), (PM, "approve")):
        rival = await ok(await act(api, fin, rival, action, who=who))
    clash = await act(api, fin, rival, "activate", who=PM)
    assert clash.status_code == 409

    refused = await act(api, fin, first, "revise", who=ADMIN)
    assert refused.status_code == 422  # a revision always says why
    revision = await ok(await act(api, fin, first, "revise", who=ADMIN, reason="Rates revised"))
    assert revision["status"] == "draft"
    assert revision["baseline_id"] == first["id"]
    body = draft(fin, plan, owner)
    body["lines"][0]["quantity"] = 1
    edited = await ok(
        await call(
            api,
            "PATCH",
            fin.path(f"/sales-plans/{revision['id']}"),
            ADMIN,
            json={"lines": body["lines"], "expected_version": revision["version"]},
            headers=key(),
        )
    )
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        edited = await ok(await act(api, fin, edited, action, who=who))
    assert edited["status"] == "active"
    old = await ok(await call(api, "GET", fin.path(f"/sales-plans/{first['id']}"), ADMIN))
    assert old["status"] == "superseded"
    cells = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/sales-targets"),
                ADMIN,
                params={"start": f"{TODAY:%Y-%m}", "months": 1},
            )
        )
    )["cells"]
    assert next(c for c in cells if c["tower_id"] == fin.site.towers["A"])["target_units"] == 1


async def test_a_real_booking_replaces_its_assumption_and_variance_stays(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    made = await create(api, fin, draft(fin, plan, owner))
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        made = await ok(await act(api, fin, made, action, who=who))
    await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    rows = (
        await ok(
            await call(
                api,
                "GET",
                fin.path(f"/sales-plans/{made['id']}/performance"),
                VIEWER,
                params={"tower_id": fin.site.towers["A"], "limit": 100},
            )
        )
    )["items"]
    this_month = next(r for r in rows if r["month"] == str(first_of_month(TODAY)))
    assert (this_month["baseline"], this_month["revised"], this_month["actual"]) == (2, 2, 1)
    assert this_month["variance"] == -1
    assert this_month["sales_actual"] == "5000000.00"
    nxt = next(r for r in rows if r["month"] == str(first_of_month(TODAY, 1)))
    assert nxt["carry"] == 1  # the missed flat is carried once, into the next month
    assert len(this_month["booking_ids"]) == 1


async def test_a_plan_needs_lines_and_a_reason_is_needed_to_reject(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    empty = await call(
        api,
        "POST",
        fin.path("/sales-plans"),
        ADMIN,
        json=draft(fin, plan, owner, lines=[]),
        headers=key(),
    )
    assert empty.status_code == 422  # the contract asks for at least one line
    full = await create(api, fin, draft(fin, plan, owner, name="Second"))
    sent = await ok(await act(api, fin, full, "submit"))
    assert sent["approval_id"]
    no_reason = await act(api, fin, sent, "reject", who=PM)
    assert no_reason.status_code == 422
    no_request = await call(
        api, "POST", fin.path(f"/sales-plans/{sent['id']}/actions"), PM,
        json={"action": "approve", "expected_version": sent["version"]}, headers=key(),
    )  # fmt: skip
    assert no_request.status_code == 422  # an approval always names its request
    rejected = await ok(await act(api, fin, sent, "reject", who=PM, reason="Targets too low"))
    assert rejected["status"] == "rejected"
    assert date.fromisoformat(rejected["date_from"]) <= date.fromisoformat(rejected["date_to"])
    _ = SALES


async def test_without_an_approval_workflow_a_plan_cannot_be_submitted(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    owner = await user_id(session, app_role, ADMIN)
    made = await create(api, fin, draft(fin, plan, owner))
    blocked = await act(api, fin, made, "submit")
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "approval_unavailable"
    again = await ok(await call(api, "GET", fin.path(f"/sales-plans/{made['id']}"), ADMIN))
    assert again["status"] == "draft"
