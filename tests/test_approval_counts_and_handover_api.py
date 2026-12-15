# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The Command Centre's two approval counts, and completing the key handover of a booking."""

from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import ADMIN, PM, Site, api, call, ok, world  # noqa: F401  (fixtures)
from tests.test_sales_api import (  # noqa: F401  (fixtures)
    action,
    booked,
    lead,
    site,
    source,
    unit_status,
)

PHOTO = {"evidence_doc_ids": ["site-photo.jpg"]}


async def get(api: AsyncClient, site: Site, tail: str) -> Any:
    return await ok(await call(api, "GET", site.path(tail)))


async def post(api: AsyncClient, site: Site, tail: str, body: dict[str, Any], code: int) -> Any:
    return await ok(await call(api, "POST", site.path(tail), PM, json=body), code)


async def register(api: AsyncClient, site: Site, booking: dict[str, Any]) -> None:
    done = await action(
        api,
        site,
        action="register",
        registered_on="2026-12-01",
        booking_id=booking["id"],
        version=booking["version"],
    )
    assert done.status_code == 200, done.text


async def hand_over(api: AsyncClient, site: Site, booking_id: str) -> dict[str, Any]:
    path = site.path(f"/bookings/{booking_id}/registration-handover")
    body = {"handover_checklist": {"keys": True}, "complete_handover": True}
    return dict(await ok(await call(api, "PATCH", path, ADMIN, json=body)))


async def test_milestone_approvals_equal_the_approvals_queue(api: AsyncClient, site: Site) -> None:
    async def waiting() -> int:
        centre = await get(api, site, "/analytics/command-centre")
        return int(centre["pending_milestone_approvals"])

    item = {"default_percent": "50.00", "due_in_days": 30}
    template = {
        "name": "Two stages",
        "total_slabs": 1,
        "items": [
            {"code": "M01", "name": "Plinth", "trigger_type": "tower_construction", **item},
            {"code": "U01", "name": "Tiling", "trigger_type": "unit_construction", **item},
        ],
    }
    made = await post(api, site, "/milestone-templates", template, 201)
    tower = {"tower_id": site.towers["A"], "start_date": "2026-12-01", "replace_existing": True}
    applied = await post(api, site, f"/milestone-templates/{made['id']}/apply", tower, 200)
    assert await waiting() == 0  # nothing has been sent for approval yet

    plinth = applied["report"]["items"][0]["id"]
    units = await get(api, site, f"/unit-milestones?tower_id={site.towers['A']}")
    await post(api, site, f"/milestones/{plinth}/submit", PHOTO, 200)
    for row in units[:2]:
        await post(api, site, f"/unit-milestones/{row['id']}/submit", PHOTO, 200)
    queue = await get(api, site, "/milestones/approvals")
    assert sorted(r["scope"] for r in queue) == ["tower", "unit", "unit"]
    assert await waiting() == len(queue) == 3

    approve = site.path(f"/unit-milestones/{units[0]['id']}/approve")
    await ok(await call(api, "POST", approve, ADMIN, json={"actual_approved_date": "2026-12-05"}))
    assert await waiting() == len(await get(api, site, "/milestones/approvals")) == 2


async def test_a_registered_booking_is_not_waiting_for_approval(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    units = ("A-0101", "A-0102", "A-0201", "A-0202")
    made = [await booked(api, site, lead_id, unit) for unit in units]
    _, approved, registered, cancelled = made
    await post_approval(api, site, approved["id"])
    await register(api, site, registered)
    gone = {"booking_id": cancelled["id"], "version": cancelled["version"]}
    done = await action(api, site, action="cancel", reason="Changed their mind", **gone)
    assert done.status_code == 200, done.text

    workflow = await get(api, site, f"/bookings/{registered['id']}/workflow")
    assert workflow["booking_approval_status"] == "pending"  # registering does not set it
    centre = await get(api, site, "/analytics/command-centre")
    assert centre["total_bookings"] == 3
    assert centre["pending_booking_approvals"] == 1  # only A-0101


async def post_approval(api: AsyncClient, site: Site, booking_id: str) -> None:
    path = site.path(f"/bookings/{booking_id}/advance-step")
    body = {"target_step": "booking_approval", "approve_booking": True}
    await ok(await call(api, "POST", path, ADMIN, json=body))


async def test_key_handover_completes_and_leaves_the_flat_as_its_booking_is(
    api: AsyncClient, site: Site, source: str
) -> None:
    lead_id = await lead(api, site, source)
    registered = await booked(api, site, lead_id, "A-0101")
    await register(api, site, registered)
    unregistered = await booked(api, site, lead_id, "A-0102")

    for booking, unit, status in (
        (registered, "A-0101", "registered"),
        (unregistered, "A-0102", "booked"),  # handing over the keys does not register the sale
    ):
        done = await hand_over(api, site, booking["id"])
        assert done["workflow_step"] == "key_handover"
        assert done["handover_completed_at"] is not None
        assert await unit_status(api, site, unit) == status
        assert (await get(api, site, f"/bookings/{booking['id']}"))["status"] == status
