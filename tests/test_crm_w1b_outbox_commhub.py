# ruff: noqa: F811
"""Wave 1B (T4 + S27): Domain Event Outbox & Unified Communication Hub API tests.

Tests run under both superuser and restricted (RLS-enforced) database roles.
"""

import uuid

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.interface import publish_domain_event
from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.automations.outbox import (
    CRM_TRIGGER_CATALOG,
    MAX_ATTEMPTS,
    OutboxProcessor,
    register_outbox_handler,
)
from app.modules.leads.models import LeadActivity
from tests.conftest import AppRole
from tests.test_automations_api import lead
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
    tamper,
    world,
)
from tests.test_leads_api import Setup, make_project, make_source, site  # noqa: F401
from tests.test_outreach_api import consent


async def test_outbox_enqueue_process_retry_and_api(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    me = await ok(await call(api, "GET", "/auth/me", ADMIN))
    org_id = uuid.UUID(me["organization"]["id"])
    proj_id = uuid.UUID(site.project)
    lead_id = uuid.UUID(await lead(api, site, 1, who=SALES))

    handled: list[uuid.UUID] = []

    async def ok_handler(_s: AsyncSession, evt: CRMDomainEventOutbox) -> None:
        handled.append(evt.entity_id)

    async def fail_handler(_s: AsyncSession, _evt: CRMDomainEventOutbox) -> None:
        raise RuntimeError("simulated webhook timeout")

    evt_ok_type = f"test.w1b.ok.{uuid.uuid4().hex[:8]}"
    evt_fail_type = f"test.w1b.fail.{uuid.uuid4().hex[:8]}"
    register_outbox_handler(evt_ok_type, ok_handler)
    register_outbox_handler(evt_fail_type, fail_handler)

    async with tamper(session, app_role):
        e1 = await publish_domain_event(
            session,
            org_id=org_id,
            project_id=proj_id,
            event_type=evt_ok_type,
            entity_type="lead",
            entity_id=lead_id,
            payload={"step": "approved"},
        )
        e2 = await publish_domain_event(
            session,
            org_id=org_id,
            project_id=proj_id,
            event_type=evt_fail_type,
            entity_type="lead",
            entity_id=lead_id,
            payload={"step": "broken"},
        )

    listed = await ok(await call(api, "GET", site.path("/outbox-events"), who=VIEWER))
    assert listed["total"] == 2
    assert {row["status"] for row in listed["items"]} == {"pending"}

    # Processing needs marketing:campaign: neither a Viewer nor a Sales executive holds it.
    for who in (VIEWER, SALES):
        await ok(await call(api, "POST", site.path("/outbox-events/process"), who=who), 403)

    report = await ok(await call(api, "POST", site.path("/outbox-events/process"), who=PM))
    # The failing event is marked "failed" and scheduled for a retry, not dead yet.
    assert report == {"picked": 2, "processed": 1, "retrying": 1, "failed": 0}
    assert handled == [lead_id]

    after_ok = await ok(
        await call(api, "GET", site.path("/outbox-events?status=processed"), who=VIEWER)
    )
    assert after_ok["total"] == 1
    assert after_ok["items"][0]["id"] == str(e1)

    retrying = await ok(
        await call(api, "GET", site.path("/outbox-events?status=failed"), who=VIEWER)
    )
    assert retrying["total"] == 1
    assert retrying["items"][0]["id"] == str(e2)
    assert retrying["items"][0]["attempts"] == 1

    # The last allowed attempt fails too: the event is counted as failed (the dead letter)
    async with tamper(session, app_role):
        row = await session.scalar(
            select(CRMDomainEventOutbox).where(CRMDomainEventOutbox.id == e2)
        )
        assert row is not None
        row.attempts = MAX_ATTEMPTS - 1
        row.next_attempt_at = row.created_at
    async with tamper(session, app_role):
        rep2 = await OutboxProcessor(session).process_batch(
            project_id=proj_id, organization_id=org_id
        )
        assert (rep2.picked, rep2.processed, rep2.retrying, rep2.failed) == (1, 0, 0, 1)
        # ... and is never picked again.
        rep3 = await OutboxProcessor(session).process_batch(
            project_id=proj_id, organization_id=org_id
        )
        assert rep3.picked == 0

    dead = await ok(await call(api, "GET", site.path("/outbox-events?status=failed"), who=VIEWER))
    assert dead["total"] == 1
    assert dead["items"][0]["id"] == str(e2)
    assert dead["items"][0]["attempts"] == MAX_ATTEMPTS
    assert "simulated webhook timeout" in (dead["items"][0]["last_error"] or "")

    # Cross-org isolation (RLS + scoping)
    await ok(await call(api, "GET", site.path("/outbox-events"), who=BETA), 404)


async def test_commhub_calls_send_history_and_triggers(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    lead_id = await lead(api, site, 2, who=SALES)

    # Trigger catalog exposes all 18 canonical events
    triggers = await ok(await call(api, "GET", site.path("/commhub/triggers"), who=VIEWER))
    assert len(triggers) == len(CRM_TRIGGER_CATALOG) == 18
    assert any(t["event_type"] == "milestone.approved" for t in triggers)

    # VIEWER cannot log calls or send messages
    await ok(
        await call(
            api,
            "POST",
            site.path("/commhub/calls"),
            who=VIEWER,
            json={
                "entity_type": "lead",
                "entity_id": lead_id,
                "phone_e164": "+919876500002",
            },
        ),
        403,
    )

    # Log a manual call -> creates CallLog AND lead activity
    created_call = await ok(
        await call(
            api,
            "POST",
            site.path("/commhub/calls"),
            who=SALES,
            json={
                "entity_type": "lead",
                "entity_id": lead_id,
                "direction": "outbound",
                "phone_e164": "+919876500002",
                "status": "connected",
                "outcome": "Site visit interested",
                "duration_seconds": 185,
                "notes": "Discussed Tower A 3 BHK pricing",
            },
        ),
        201,
    )
    assert created_call["entity_id"] == lead_id
    assert created_call["duration_seconds"] == 185

    calls_page = await ok(
        await call(api, "GET", site.path(f"/commhub/calls?entity_id={lead_id}"), who=VIEWER)
    )
    assert calls_page["total"] == 1

    # Opt out lead from WhatsApp -> CommHub send rejects with 409; Email still succeeds
    await consent(api, site, lead_id, channel="whatsapp", status="opted_out", who=ADMIN)
    await ok(
        await call(
            api,
            "POST",
            site.path("/commhub/send"),
            who=SALES,
            json={
                "entity_type": "lead",
                "entity_id": lead_id,
                "channel": "whatsapp",
                "to_address": "+919876500002",
                "body": "Hello!",
            },
        ),
        409,
    )

    # CommHub sends free text: no template needed.
    sent_email = await ok(
        await call(
            api,
            "POST",
            site.path("/commhub/send"),
            who=SALES,
            json={
                "entity_type": "lead",
                "entity_id": lead_id,
                "channel": "email",
                "to_address": "buyer@example.com",
                "subject": "Floor plan & cost sheet",
                "body": "Please find the updated 3 BHK options attached.",
            },
        ),
        201,
    )
    assert sent_email["channel"] == "email"
    assert sent_email["status"] == "sent"

    # Unified history combines manual call + sent email
    history = await ok(
        await call(api, "GET", site.path(f"/commhub/history?entity_id={lead_id}"), who=VIEWER)
    )
    assert history["total"] == 2
    assert {item["kind"] for item in history["items"]} == {"manual_call", "message"}

    # Filtered history
    calls_only = await ok(
        await call(
            api,
            "GET",
            site.path(f"/commhub/history?entity_id={lead_id}&channel=manual_call"),
            who=VIEWER,
        )
    )
    assert calls_only["total"] == 1

    # Verify LeadActivity rows were recorded too
    async with tamper(session, app_role):
        acts = list(
            await session.scalars(
                select(LeadActivity).where(LeadActivity.lead_id == uuid.UUID(lead_id))
            )
        )
    assert any(a.type == "call" for a in acts)

    # Cross-org isolation
    await ok(await call(api, "GET", site.path("/commhub/history"), who=BETA), 404)
    await ok(await call(api, "GET", site.path("/commhub/triggers"), who=BETA), 404)
