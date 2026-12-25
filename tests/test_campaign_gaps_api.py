# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The Campaign page's later additions (docs/CAMPAIGNS.md, docs/OUTREACH.md): consent for many
leads, merges keeping an opt-out, the reach preview with costs, template approval, the campaign
calendar (start, complete, repeat, planned sends), new segment conditions, a lead's lists and
messages, the content library with tracked links, new automation actions, and the analytics
additions. Each API test runs as the superuser and as a plain role (row level security)."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.modules.outreach.models import ScheduledSend
from app.modules.outreach.scheduling import run_campaign_schedule
from tests.conftest import AppRole
from tests.test_flows_api import superuser
from tests.test_inventory_api import ADMIN, api, call, ok, world  # noqa: F401  (fixtures)
from tests.test_lead_audiences_api import add_members, make_list
from tests.test_lead_campaigns_api import act, campaign
from tests.test_leads_api import Setup, add, make_project, site  # noqa: F401  (fixtures)
from tests.test_outreach_api import (
    Outbox,
    app_of,
    consent,
    consents,
    lead,
    messages,
    send,
    template,
)


async def preview_count(api: AsyncClient, site: Setup, rules: dict[str, Any]) -> int:
    path = site.path("/lead-segments/preview")
    return int((await ok(await call(api, "POST", path, ADMIN, json={"rules": rules})))["count"])


async def test_consent_for_a_whole_list_keeps_opt_outs(api: AsyncClient, site: Setup) -> None:
    a = await lead(api, site, "+919876502001", "Anu")
    b = await lead(api, site, "+919876502002", "Bhanu")
    await ok(await consent(api, site, b, "whatsapp", "opted_out"))
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b])
    body = {"list_id": expo["id"], "channel": "whatsapp", "status": "opted_in", "source": "form"}
    path = site.path("/lead-consents/bulk")
    assert await ok(await call(api, "POST", path, ADMIN, json=body)) == {
        "changed": 1,
        "unchanged": 1,
        "skipped": 0,
    }
    assert (await consents(api, site, a))["whatsapp"]["status"] == "opted_in"
    assert (await consents(api, site, b))["whatsapp"]["status"] == "opted_out"  # kept
    # Twice: nothing changes.
    again = await ok(await call(api, "POST", path, ADMIN, json=body))
    assert (again["changed"], again["unchanged"]) == (0, 2)


async def test_a_merge_keeps_the_opt_out(api: AsyncClient, site: Setup) -> None:
    _, keep = await add(api, site, phone="+919876502011", first_name="Kiran")
    _, drop = await add(api, site, phone="+919876502012", first_name="Kiran")
    await ok(await consent(api, site, keep["lead_id"], "sms", "opted_in"))
    await ok(await consent(api, site, drop["lead_id"], "sms", "opted_out"))
    await ok(await consent(api, site, drop["lead_id"], "whatsapp", "opted_in"))
    path = site.path(f"/leads/{keep['lead_id']}/merge")
    await ok(await call(api, "POST", path, ADMIN, json={"duplicate_id": drop["lead_id"]}))
    kept = await consents(api, site, keep["lead_id"])
    assert kept["sms"]["status"] == "opted_out"  # an opt-out on either side wins
    assert kept["whatsapp"]["status"] == "opted_in"  # taken over


async def test_reach_preview_counts_skips_and_costs(api: AsyncClient, site: Setup) -> None:
    a = await lead(api, site, "+919876502021", "Ravi", "ravi@example.com")
    b = await lead(api, site, "+919876502022", "Sita")
    await ok(await consent(api, site, a, "whatsapp", "opted_in"))
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b])
    settings = {"version": 0, "approval_required": False, "cost_whatsapp": "0.80"}
    await ok(await call(api, "PUT", site.path("/outreach-settings"), ADMIN, json=settings))
    planned = await campaign(
        api, site, channels=["whatsapp", "email"], audience={"include_lists": [expo["id"]]}
    )
    path = site.path(f"/lead-campaigns/{planned['id']}/reach-preview")
    reach = await ok(await call(api, "POST", path, ADMIN))
    assert (reach["people"], reach["basis"]) == (2, "audience")
    whatsapp = next(c for c in reach["channels"] if c["channel"] == "whatsapp")
    assert (whatsapp["will_reach"], whatsapp["skipped"]) == (1, {"no_consent": 1})
    assert whatsapp["estimated_cost"] == "0.80"
    email = next(c for c in reach["channels"] if c["channel"] == "email")
    assert (email["will_reach"], email["skipped"], email["cost_each"]) == (1, {"no_email": 1}, None)


async def test_templates_wait_for_approval_when_the_project_asks(
    api: AsyncClient, site: Setup
) -> None:
    settings = {"version": 0, "approval_required": True}
    await ok(await call(api, "PUT", site.path("/outreach-settings"), ADMIN, json=settings))
    made = await template(api, site, channel="email", name="Launch", subject="Hi {first_name}")
    assert made["approval"] == "pending"
    a = await lead(api, site, None, "Uma", "uma@example.com")
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a])
    planned = await campaign(
        api, site, channels=["email"], audience={"include_lists": [expo["id"]]}
    )
    started = await ok(await act(api, site, planned, "start"))
    refused = await send(api, site, started["id"], "email", made["id"])
    assert refused.status_code == 409
    # The person who wrote it cannot approve it.
    decide = site.path(f"/message-templates/{made['id']}/approval")
    mine = await call(api, "POST", decide, ADMIN, json={"decision": "approve", "version": 1})
    assert mine.status_code == 409


async def test_the_calendar_starts_completes_and_repeats(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    a = await lead(api, site, "+919876502031", "Lata", "lata@example.com")
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a])
    today = today_in("Asia/Kolkata")
    weekly = await campaign(
        api,
        site,
        name="Friday visits",
        channels=["email"],
        start_date=str(today - timedelta(days=1)),
        end_date=str(today - timedelta(days=1)),
        repeat_every_days=7,
        audience={"include_lists": [expo["id"]]},
    )
    await ok(await act(api, site, weekly, "schedule"))
    email = await template(api, site, channel="email", name="Visit", subject="Hi {first_name}")
    later = datetime.now(UTC) + timedelta(hours=1)
    body = {"channel": "email", "template_id": email["id"], "send_at": later.isoformat()}
    plan = site.path(f"/lead-campaigns/{weekly['id']}/sends")
    planned = await ok(await call(api, "POST", plan, ADMIN, json=body), 201)
    assert [s["status"] for s in planned["items"]] == ["planned"]

    settings = app_of(api).state.settings
    async with superuser(session, app_role):
        first = await run_campaign_schedule(session, settings)
    assert (first.started, first.completed, first.repeated) == (1, 1, 1)
    detail = await ok(await call(api, "GET", site.path(f"/lead-campaigns/{weekly['id']}")))
    assert (detail["status"], detail["audience_size"]) == ("completed", 1)
    page = await ok(await call(api, "GET", site.path("/lead-campaigns?limit=50")))
    nxt = next(c for c in page["items"] if c["id"] != weekly["id"])
    assert nxt["status"] == "scheduled"
    assert nxt["start_date"] == str(today + timedelta(days=6))
    assert nxt["series_id"] == weekly["id"]
    assert nxt["name"].startswith("Friday visits · ")
    # The planned send was copied a week later; the first one is cancelled (the campaign ended).
    copied = await ok(await call(api, "GET", site.path(f"/lead-campaigns/{nxt['id']}/sends")))
    assert len(copied["items"]) == 1
    async with superuser(session, app_role):
        await session.execute(
            update(ScheduledSend).values(send_at=func.now() - timedelta(minutes=1))
        )
        await session.commit()
        second = await run_campaign_schedule(session, settings)
    # The ended campaign's send is cancelled; the next occurrence's copy waits for its start.
    assert (second.started, second.repeated, second.sends_cancelled) == (0, 0, 1)
    waiting = await ok(await call(api, "GET", site.path(f"/lead-campaigns/{nxt['id']}/sends")))
    assert [s["status"] for s in waiting["items"]] == ["planned"]


async def test_a_due_planned_send_is_queued(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    a = await lead(api, site, None, "Mira", "mira@example.com")
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a])
    planned = await campaign(
        api, site, channels=["email"], audience={"include_lists": [expo["id"]]}
    )
    started = await ok(await act(api, site, planned, "start"))
    email = await template(api, site, channel="email", name="News", subject="Hi {first_name}")
    soon = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    body = {"channel": "email", "template_id": email["id"], "send_at": soon}
    await ok(await call(api, "POST", site.path(f"/lead-campaigns/{started['id']}/sends"), ADMIN,
                        json=body), 201)  # fmt: skip
    async with superuser(session, app_role):
        await session.execute(
            update(ScheduledSend).values(send_at=func.now() - timedelta(minutes=1))
        )
        await session.commit()
        report = await run_campaign_schedule(session, app_of(api).state.settings)
    assert report.sends_queued == 1
    queued = await messages(api, site, started["id"])
    assert sum(c["queued"] for c in queued["summary"]) == 1


async def test_new_segment_conditions(api: AsyncClient, site: Setup) -> None:
    _, rated = await add(api, site, phone="+919876502041", rating="Hot", budget="9000000")
    _, plain = await add(api, site, phone="+919876502042")
    assert await preview_count(api, site, {"rating": ["Unknown"]}) == 1
    assert await preview_count(api, site, {"rating": ["Unknown", "Hot"]}) == 2
    assert await preview_count(api, site, {"budget_known": "no"}) == 1
    assert await preview_count(api, site, {"booking": "no"}) == 2
    assert await preview_count(api, site, {"email_replied": "yes"}) == 0
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [rated["lead_id"]])
    planned = await campaign(api, site, audience={"include_lists": [expo["id"]]})
    await ok(await act(api, site, planned, "start"))
    assert await preview_count(api, site, {"in_campaigns": [planned["id"]]}) == 1
    bad = {"rules": {"in_campaigns": [str(uuid.uuid4())]}}
    path = site.path("/lead-segments/preview")
    assert (await call(api, "POST", path, ADMIN, json=bad)).status_code == 422
    counted = await ok(await call(api, "POST", path, ADMIN, json={"rules": {"rating": ["Hot"]}}))
    assert counted == {"count": 1, "of_total": 2}
    # The lead knows where it belongs.
    where = await ok(await call(api, "GET", site.path(f"/leads/{rated['lead_id']}/audiences")))
    assert [x["name"] for x in where["lists"]] == ["November Expo"]
    assert [x["id"] for x in where["campaigns"]] == [planned["id"]]
    assert plain["lead_id"] != rated["lead_id"]


async def test_segment_options_list_the_labels_in_use(api: AsyncClient, site: Setup) -> None:
    await add(api, site, phone="+919876502051", labels=["Re-engage"])
    options = await ok(await call(api, "GET", site.path("/lead-segments/options")))
    assert {"label": "Re-engage", "leads": 1} in options["labels"]


async def test_content_links_are_tracked_per_message(api: AsyncClient, site: Setup) -> None:
    video = await ok(
        await call(
            api,
            "POST",
            site.path("/campaign-assets/links"),
            ADMIN,
            json={"name": "Walkthrough", "kind": "video", "url": "https://example.com/tour"},
        ),
        201,
    )
    email = await template(api, site, channel="email", name="Tour", subject="Hi {first_name}")
    patch = {"version": email["version"], "asset_ids": [video["id"]]}
    path = site.path(f"/message-templates/{email['id']}")
    with_video = await ok(await call(api, "PATCH", path, ADMIN, json=patch))
    assert with_video["asset_ids"] == [video["id"]]
    a = await lead(api, site, None, "Nila", "nila@example.com")
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a])
    planned = await campaign(
        api, site, channels=["email"], audience={"include_lists": [expo["id"]]}
    )
    started = await ok(await act(api, site, planned, "start"))
    outbox = Outbox()
    app_of(api).state.email_sender = outbox
    await ok(await send(api, site, started["id"], "email", email["id"]))
    assert len(outbox.sent) == 1
    found = re.search(r"Walkthrough: http://localhost:5173/l/([A-Za-z0-9_-]+)", outbox.sent[0].text)
    assert found is not None
    opened = await call(api, "GET", f"/links/{found.group(1)}", None)
    assert (opened.status_code, opened.headers["location"]) == (302, "https://example.com/tour")
    await call(api, "GET", f"/links/{found.group(1)}", None)  # twice: still one person
    counted = await messages(api, site, started["id"])
    assert counted["clicks"] == [{"asset_id": video["id"], "name": "Walkthrough", "people": 1}]
    sent = await ok(await call(api, "GET", site.path(f"/leads/{a}/messages")))
    assert [m["campaign_id"] for m in sent["items"]] == [started["id"]]
    assert (await call(api, "GET", "/links/" + "A" * 70, None)).status_code == 404


async def test_new_automation_actions(api: AsyncClient, site: Setup) -> None:
    _, one = await add(api, site, phone="+919876502061", labels=["Cold list"])
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [one["lead_id"]])
    body = {
        "name": "Tidy up",
        "trigger_type": "lead_created",
        "include_existing": True,
        "actions": [
            {"type": "remove_label", "label": "cold list"},
            {"type": "remove_from_list", "list_id": expo["id"]},
            {"type": "set_qualification", "qualification": "Qualified"},
        ],
    }
    made = await ok(await call(api, "POST", site.path("/automations"), ADMIN, json=body), 201)
    assert [a["type"] for a in made["actions"]] == [
        "remove_label",
        "remove_from_list",
        "set_qualification",
    ]
    clash = {**body, "name": "Clash", "actions": [
        {"type": "add_to_list", "list_id": expo["id"]},
        {"type": "remove_from_list", "list_id": expo["id"]},
    ]}  # fmt: skip
    assert (
        await call(api, "POST", site.path("/automations"), ADMIN, json=clash)
    ).status_code == 422
    call_trigger = {
        "name": "After a call",
        "trigger_type": "ai_call_completed",
        "trigger_config": {"outcomes": ["connected"]},
        "actions": [{"type": "apply_call_answers"}],
    }
    await ok(await call(api, "POST", site.path("/automations"), ADMIN, json=call_trigger), 201)


async def test_analytics_revenue_linear_and_rates(api: AsyncClient, site: Setup) -> None:
    await add(api, site, phone="+919876502071")
    overview = await ok(await call(api, "GET", site.path("/analytics/overview")))
    current = overview["current"]
    assert (current["revenue"], current["roas"]) == ("0.00", None)
    assert current["visits"] == {"planned": 0, "no_shows": 0, "no_show_rate": None}
    assert current["contact_rate"] == "0.0000"
    linear = await ok(await call(api, "GET", site.path("/analytics/sources?attribution=linear")))
    assert linear["attribution"] == "linear"
    assert sum(r["leads"] for r in linear["rows"]) == linear["total"]["leads"] == 1
    rows = await ok(await call(api, "GET", site.path("/analytics/campaigns")))
    assert rows["items"] == []
