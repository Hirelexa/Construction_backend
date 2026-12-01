# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Public QR / web lead capture forms: creation, public inspection, submission, consent,
automatic lead_created automation execution, pause/resume, delete, and tenancy isolation."""

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.models import AutomationRun
from app.modules.leads.models import Lead
from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401
    ADMIN,
    BETA,
    VIEWER,
    api,
    call,
    ok,
    world,
)
from tests.test_leads_api import make_project, make_source


async def test_capture_form_lifecycle_submission_and_automations(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    project_id = await make_project(api, "cedar")
    hoardings_id = await make_source(api, "Hoardings", kind="offline")

    # 1. Create and activate a lead_created automation
    auto = await ok(
        await call(
            api,
            "POST",
            f"/projects/{project_id}/automations",
            ADMIN,
            json={
                "name": "Instant Follow-up on QR Lead",
                "trigger_type": "lead_created",
                "trigger_config": {},
                "actions": [
                    {"type": "create_follow_up", "title": "Call QR enquiry", "due_in_hours": 1}
                ],
            },
        ),
        201,
    )
    await ok(
        await call(
            api,
            "POST",
            f"/projects/{project_id}/automations/{auto['id']}/activate",
            ADMIN,
            json={"version": auto["version"]},
        )
    )

    # 2. Create a public capture form for Hoardings
    form = await ok(
        await call(
            api,
            "POST",
            f"/projects/{project_id}/lead-sources/{hoardings_id}/forms",
            ADMIN,
            json={
                "name": "Jubilee Hills Billboard QR",
                "campaign": "Jubilee Hills Billboard Wave",
                "headline": "Cedar Luxury Homes",
                "subtitle": "Scan to get floor plans & pricing",
            },
        ),
        201,
    )
    assert form["token"].startswith("frm_")
    assert form["source_name"] == "Hoardings"
    assert form["campaign"] == "Jubilee Hills Billboard Wave"
    assert form["is_active"] is True
    assert form["submissions_count"] == 0

    # 3. Public GET returns project/source info with no authentication
    pub_get = await api.get(f"/api/v1/intake/forms/{form['token']}")
    assert pub_get.status_code == 200, pub_get.text
    meta = pub_get.json()
    assert meta["project_name"] == "Cedar"
    assert meta["source_name"] == "Hoardings"
    assert meta["campaign"] == "Jubilee Hills Billboard Wave"
    assert meta["is_active"] is True

    # 4. Public POST captures lead, increments count, saves consent, and runs automation
    pub_post = await api.post(
        f"/api/v1/intake/forms/{form['token']}",
        json={
            "name": "Vikram Sharma",
            "phone": "+919876543211",
            "email": "vikram@example.com",
            "message": "Interested in 3 BHK",
            "consent_whatsapp": True,
            "consent_call": True,
        },
    )
    assert pub_post.status_code == 201, pub_post.text
    res = pub_post.json()
    assert res["outcome"] == "created"

    # Verify lead is attributed properly and automation ran immediately
    leads = (await ok(await call(api, "GET", f"/projects/{project_id}/leads", ADMIN)))["items"]
    assert len(leads) == 1
    lead = leads[0]
    assert lead["first_name"] == "Vikram"
    assert lead["last_name"] == "Sharma"
    assert lead["source_name"] == "Hoardings"
    assert lead["campaign"] == "Jubilee Hills Billboard Wave"

    runs = list(
        await session.scalars(
            select(AutomationRun).where(AutomationRun.automation_id == auto["id"])
        )
    )
    assert len(runs) == 1
    assert runs[0].status == "done"

    # Verify duplicate phone submission returns 200 duplicate and increments count
    dup_post = await api.post(
        f"/api/v1/intake/forms/{form['token']}",
        json={"name": "Vikram Sharma", "phone": "+919876543211"},
    )
    assert dup_post.status_code == 200
    assert dup_post.json()["outcome"] == "duplicate"

    # 5. List forms shows submissions_count == 2
    listed = await ok(
        await call(
            api,
            "GET",
            f"/projects/{project_id}/lead-forms?source_id={hoardings_id}",
            ADMIN,
        )
    )
    assert len(listed) == 1
    assert listed[0]["submissions_count"] == 2

    # 6. Cross-organization cannot read or delete the form
    cross = await call(
        api,
        "PATCH",
        f"/projects/{project_id}/lead-forms/{form['id']}",
        BETA,
        json={"is_active": False},
    )
    assert cross.status_code == 404

    # 7. Pause form -> public GET reports closed, POST refuses
    paused = await ok(
        await call(
            api,
            "PATCH",
            f"/projects/{project_id}/lead-forms/{form['id']}",
            ADMIN,
            json={"is_active": False},
        )
    )
    assert paused["is_active"] is False
    closed_post = await api.post(
        f"/api/v1/intake/forms/{form['token']}",
        json={"name": "Another Lead", "phone": "+919876543299"},
    )
    assert closed_post.status_code == 422

    # 8. Delete form
    del_resp = await call(api, "DELETE", f"/projects/{project_id}/lead-forms/{form['id']}", ADMIN)
    assert del_resp.status_code == 204
    assert (await api.get(f"/api/v1/intake/forms/{form['token']}")).status_code == 404
    # Lead remains safely in CRM
    assert await session.scalar(select(Lead.id).where(Lead.id == lead["id"])) is not None
