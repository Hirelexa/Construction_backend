# ruff: noqa: F811
"""Wave 1B (S19 + S20 + T4): Configurable Tower & Unit Milestone Templates,
3-date tracking, Verification & Approval Queue, and ``milestone.approved`` outbox events.

Tests run under both superuser and restricted (RLS-enforced) database roles.
"""

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    api,
    build_site,
    call,
    ok,
    world,
)


async def test_seed_custom_template_apply_dates_and_approval_flow(api: AsyncClient) -> None:
    site = await build_site(api, who=ADMIN)
    tower_a = site.towers["A"]

    # Seed default template with custom slab count (22 slabs) and checkpoints
    seeded = await ok(
        await call(
            api,
            "POST",
            site.path("/milestone-templates/seed-default"),
            who=PM,
            json={
                "name": "22-Slab High-Rise Schedule",
                "total_slabs": 22,
                "slab_checkpoints": [5, 11, 17, 22],
                "is_default": True,
            },
        ),
        201,
    )
    assert seeded["total_slabs"] == 22
    assert seeded["is_default"] is True
    assert len(seeded["items"]) == 12
    assert any(item["trigger_type"] == "unit_construction" for item in seeded["items"])

    # Create a bespoke compact template (with optional slab checkpoints)
    custom = await ok(
        await call(
            api,
            "POST",
            site.path("/milestone-templates"),
            who=PM,
            json={
                "name": "Fast-Track 3-Stage Template",
                "description": "Tower + Unit verification",
                "total_slabs": 10,
                "is_default": False,
                "items": [
                    {
                        "code": "M01",
                        "name": "Foundation Complete",
                        "trigger_type": "tower_construction",
                        "default_percent": "50.00",
                        "due_in_days": 30,
                        "requires_evidence": True,
                    },
                    {
                        "code": "M02",
                        "name": "10th Slab Cast",
                        "trigger_type": "tower_construction",
                        "default_percent": "25.00",
                        "due_in_days": 60,
                        "requires_evidence": False,
                        "slab_number": 10,
                    },
                    {
                        "code": "U01",
                        "name": "Unit Internal Tiling",
                        "trigger_type": "unit_construction",
                        "default_percent": "25.00",
                        "due_in_days": 90,
                        "requires_evidence": True,
                    },
                ],
            },
        ),
        201,
    )
    assert len(custom["items"]) == 3

    # Duplicate template name raises 409
    await ok(
        await call(
            api,
            "POST",
            site.path("/milestone-templates"),
            who=PM,
            json={
                "name": "Fast-Track 3-Stage Template",
                "total_slabs": 10,
                "items": [
                    {
                        "code": "M01",
                        "name": "One",
                        "trigger_type": "tower_construction",
                        "default_percent": "100.00",
                        "due_in_days": 10,
                    }
                ],
            },
        ),
        409,
    )

    # Apply bespoke template to Tower A (which has 4 units in build_site)
    applied = await ok(
        await call(
            api,
            "POST",
            site.path(f"/milestone-templates/{custom['id']}/apply"),
            who=PM,
            json={"tower_id": tower_a, "start_date": "2026-12-01", "replace_existing": True},
        )
    )
    assert applied["tower_milestones_created"] == 2
    assert applied["unit_milestones_created"] == 4
    t_items = applied["report"]["items"]
    m1 = t_items[0]
    assert m1["baseline_date"] == "2026-12-31"
    assert m1["approval_status"] == "pending"

    # Update Baseline / Revised Forecast dates on M1
    dated = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/milestones/{m1['id']}/dates"),
            who=PM,
            json={"baseline_date": "2026-12-28", "revised_forecast_date": "2027-01-05"},
        )
    )
    assert dated["items"][0]["baseline_date"] == "2026-12-28"
    assert dated["items"][0]["revised_forecast_date"] == "2027-01-05"

    # Submitting M1 without evidence when requires_evidence=True is blocked (422)
    await ok(
        await call(
            api,
            "POST",
            site.path(f"/milestones/{m1['id']}/submit"),
            who=PM,
            json={"evidence_doc_ids": [], "notes": "No photos"},
        ),
        422,
    )

    # Submit M1 with evidence -> appears in Approvals Queue as submitted
    submitted = await ok(
        await call(
            api,
            "POST",
            site.path(f"/milestones/{m1['id']}/submit"),
            who=PM,
            json={"evidence_doc_ids": ["doc-slab-foundation-01.jpg"], "notes": "Verified"},
        )
    )
    assert submitted["items"][0]["approval_status"] == "submitted"

    queue = await ok(
        await call(
            api, "GET", site.path("/milestones/approvals?approval_status=submitted"), who=VIEWER
        )
    )
    assert len(queue) == 1
    assert queue[0]["scope"] == "tower"
    assert queue[0]["item_id"] == m1["id"]

    # Reject then resubmit
    rejected = await ok(
        await call(
            api,
            "POST",
            site.path(f"/milestones/{m1['id']}/reject"),
            who=ADMIN,
            json={"reason": "Attach structural engineer sign-off sheet"},
        )
    )
    assert rejected["items"][0]["approval_status"] == "rejected"
    assert "sign-off" in (rejected["items"][0]["rejection_reason"] or "")

    await ok(
        await call(
            api,
            "POST",
            site.path(f"/milestones/{m1['id']}/submit"),
            who=PM,
            json={"evidence_doc_ids": ["doc-signoff-02.pdf"]},
        )
    )

    # Approve M1 -> sets actual_approved_date + marks completed + publishes milestone.approved outbox event
    approved = await ok(
        await call(
            api,
            "POST",
            site.path(f"/milestones/{m1['id']}/approve"),
            who=ADMIN,
            json={"actual_approved_date": "2027-01-03"},
        )
    )
    assert approved["items"][0]["approval_status"] == "approved"
    assert approved["items"][0]["status"] == "completed"
    assert approved["items"][0]["actual_approved_date"] == "2027-01-03"

    # Baseline date cannot be modified after approval (409)
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/milestones/{m1['id']}/dates"),
            who=PM,
            json={"baseline_date": "2026-12-20"},
        ),
        409,
    )

    # Outbox now holds milestone.approved for M1
    outbox = await ok(
        await call(
            api, "GET", site.path("/outbox-events?event_type=milestone.approved"), who=VIEWER
        )
    )
    assert outbox["total"] == 1
    assert outbox["items"][0]["entity_id"] == m1["id"]
    assert outbox["items"][0]["payload"]["scope"] == "tower"

    # Unit milestones: list, edit forecast, submit & approve -> also publishes milestone.approved
    unit_rows = await ok(
        await call(api, "GET", site.path(f"/unit-milestones?tower_id={tower_a}"), who=VIEWER)
    )
    assert len(unit_rows) == 4
    u1 = unit_rows[0]

    u_dated = await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/unit-milestones/{u1['id']}/dates"),
            who=PM,
            json={"revised_forecast_date": "2027-03-10"},
        )
    )
    assert u_dated["revised_forecast_date"] == "2027-03-10"

    await ok(
        await call(
            api,
            "POST",
            site.path(f"/unit-milestones/{u1['id']}/submit"),
            who=PM,
            json={"evidence_doc_ids": ["unit-tiling-check.png"]},
        )
    )
    u_approved = await ok(
        await call(
            api,
            "POST",
            site.path(f"/unit-milestones/{u1['id']}/approve"),
            who=ADMIN,
            json={"actual_approved_date": "2027-03-08"},
        )
    )
    assert u_approved["status"] == "approved"
    assert u_approved["actual_approved_date"] == "2027-03-08"

    outbox2 = await ok(
        await call(
            api, "GET", site.path("/outbox-events?event_type=milestone.approved"), who=VIEWER
        )
    )
    assert outbox2["total"] == 2

    # Permissions & cross-org isolation
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/milestone-templates/{custom['id']}"),
            who=VIEWER,
            json={"description": "Not allowed"},
        ),
        403,
    )
    await ok(await call(api, "GET", site.path("/milestone-templates"), who=BETA), 404)
    await ok(
        await call(api, "DELETE", site.path(f"/milestone-templates/{seeded['id']}"), who=PM), 204
    )
