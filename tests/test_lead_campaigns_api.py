# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Campaigns, planned and tracked: audiences counted once, starting fixes the members, results come
from the leads and from recorded numbers, status rules, acquisition tracking, merges, permissions and
tenancy. Each test runs as the superuser and as a plain role, where row level security applies.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient

from app.core.clock import today_in
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    api,
    call,
    ok,
    world,
)
from tests.test_lead_audiences_api import add_members, make_list, make_segment
from tests.test_leads_api import Setup, add, make_project, site  # noqa: F401  (fixtures)

TODAY = today_in("Asia/Kolkata")


async def lead(api: AsyncClient, site: Setup, n: int, **extra: Any) -> str:
    _, made = await add(api, site, phone=f"+9198765003{n:02d}", **extra)
    return str(made["lead_id"])


async def campaign(
    api: AsyncClient, site: Setup, *, who: str = ADMIN, status: int = 201, **fields: Any
) -> Any:
    body = {"name": "Weekend site visit", "kind": "engagement", "channels": ["whatsapp"], **fields}
    return await ok(await call(api, "POST", site.path("/lead-campaigns"), who, json=body), status)


async def act(api: AsyncClient, site: Setup, c: dict[str, Any], action: str) -> Any:
    path = site.path(f"/lead-campaigns/{c['id']}/actions")
    return await call(api, "POST", path, ADMIN, json={"action": action, "version": c["version"]})


async def patch(api: AsyncClient, site: Setup, c: dict[str, Any], **fields: Any) -> Any:
    path = site.path(f"/lead-campaigns/{c['id']}")
    return await call(api, "PATCH", path, ADMIN, json={"version": c["version"], **fields})


async def people(api: AsyncClient, site: Setup, c: dict[str, Any], who: str = ADMIN) -> list[str]:
    page = await ok(
        await call(api, "GET", site.path(f"/leads?limit=100&campaign_id={c['id']}"), who)
    )
    return sorted(r["id"] for r in page["items"])


async def detail(api: AsyncClient, site: Setup, c: dict[str, Any]) -> Any:
    return await ok(await call(api, "GET", site.path(f"/lead-campaigns/{c['id']}")))


async def audience_world(api: AsyncClient, site: Setup) -> dict[str, Any]:
    """Expo list: a, b. Hot segment: a, c. Lost lead d is in the expo list too."""
    a = await lead(api, site, 1, rating="Hot")
    b = await lead(api, site, 2, rating="Warm")
    c = await lead(api, site, 3, rating="Hot")
    d = await lead(api, site, 4, rating="Cold")
    await ok(
        await call(
            api, "POST", site.path("/leads/actions"), ADMIN,
            json={"action": "set_status", "lead_ids": [d], "status": "Lost",
                  "lost_reason": "Bought elsewhere"},
        )
    )  # fmt: skip
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b, d])
    hot = await make_segment(api, site, {"rating": ["Hot"]})
    return {"a": a, "b": b, "c": c, "d": d, "expo": expo["id"], "hot": hot["id"]}


# --- audiences: each person once ---------------------------------------------------------------


async def test_the_audience_counts_each_person_once(api: AsyncClient, site: Setup) -> None:
    w = await audience_world(api, site)
    body = {"include_lists": [w["expo"]], "include_segments": [w["hot"]]}
    preview = await ok(
        await call(api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN, json=body)
    )
    # Expo has a, b, d (3); Hot has a, c (2): 5 picked, a twice, so 4 people; d is Lost: skipped.
    assert (preview["picked"], preview["duplicates_removed"]) == (5, 1)
    assert (preview["excluded"], preview["total"]) == (1, 3)
    assert {(s["kind"], s["count"]) for s in preview["sources"]} == {("list", 3), ("segment", 2)}
    with_lost = await ok(
        await call(
            api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN,
            json={**body, "skip_lost": False},
        )
    )  # fmt: skip
    assert with_lost["total"] == 4
    left_out = await ok(
        await call(
            api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN,
            json={"include_segments": [w["hot"]], "exclude_lists": [w["expo"]]},
        )
    )  # fmt: skip
    assert left_out["total"] == 1  # c: hot and not at the expo


async def test_an_audience_source_cannot_be_both_in_and_out(api: AsyncClient, site: Setup) -> None:
    w = await audience_world(api, site)
    body = {"include_lists": [w["expo"]], "exclude_lists": [w["expo"]]}
    response = await call(
        api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN, json=body
    )
    assert response.status_code == 422
    other = Setup(await make_project(api, "elm"), site.source)
    elsewhere = await make_list(api, other)
    foreign = await call(
        api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN,
        json={"include_lists": [elsewhere["id"]]},
    )  # fmt: skip
    assert foreign.status_code == 422


# --- starting fixes the members ------------------------------------------------------------------


async def test_starting_fixes_the_members_and_results_follow_them(
    api: AsyncClient, site: Setup
) -> None:
    w = await audience_world(api, site)
    c = await campaign(
        api, site, audience={"include_lists": [w["expo"]], "include_segments": [w["hot"]]}
    )
    assert (c["status"], c["audience_size"]) == ("draft", 3)
    assert await people(api, site, c) == sorted([w["a"], w["b"], w["c"]])
    started = await ok(await act(api, site, c, "start"))
    assert (started["status"], started["audience_size"]) == ("running", 3)
    assert started["started_at"] is not None
    # A lead who turns hot after the start is not added: the audience is fixed.
    late = await lead(api, site, 9, rating="Hot")
    assert late not in await people(api, site, started)
    assert (await detail(api, site, started))["audience_size"] == 3
    # Results follow the members.
    await ok(
        await call(
            api, "POST", site.path("/leads/actions"), ADMIN,
            json={"action": "set_status", "lead_ids": [w["a"]], "status": "Interested"},
        )
    )  # fmt: skip
    current = await ok(await call(api, "GET", site.path(f"/leads/{w['b']}")))
    await ok(
        await call(
            api, "PATCH", site.path(f"/leads/{w['b']}"), ADMIN,
            json={"version": current["version"], "qualification_status": "Qualified"},
        )
    )  # fmt: skip
    performance = (await detail(api, site, started))["performance"]
    assert performance["people"] == 3
    assert performance["contacted"] == 1
    assert (performance["qualified"], performance["new_qualified"]) == (1, 1)
    assert performance["new_site_visits"] == 0


async def test_an_empty_audience_cannot_start(api: AsyncClient, site: Setup) -> None:
    c = await campaign(api, site)
    response = await act(api, site, c, "start")
    assert response.status_code == 422
    assert "list or segment" in response.json()["error"]["message"]


# --- status rules --------------------------------------------------------------------------------


async def test_the_status_moves_and_what_can_change(api: AsyncClient, site: Setup) -> None:
    w = await audience_world(api, site)
    c = await campaign(api, site, audience={"include_lists": [w["expo"]]})
    assert (await act(api, site, c, "schedule")).status_code == 422  # needs a start date
    c = await ok(await patch(api, site, c, start_date=str(TODAY + timedelta(days=2))))
    c = await ok(await act(api, site, c, "schedule"))
    assert c["status"] == "scheduled"
    c = await ok(await act(api, site, c, "start"))
    # Running: the audience is fixed; other details and recorded numbers can change.
    locked = await patch(api, site, c, audience={"include_segments": [w["hot"]]})
    assert locked.status_code == 409
    c = await ok(await patch(api, site, c, objective="Get 20 site visits"))
    c = await ok(await patch(api, site, c, recorded={"sent": 3, "delivered": 3, "responded": 2}))
    assert c["recorded"]["responded"] == 2
    wrong = await patch(api, site, c, recorded={"responded": 5})
    assert wrong.status_code == 422  # more responses than deliveries
    assert (await call(api, "DELETE", site.path(f"/lead-campaigns/{c['id']}"))).status_code == 409
    c = await ok(await act(api, site, c, "complete"))
    assert c["status"] == "completed"
    assert (await patch(api, site, c, name="Renamed")).status_code == 409
    c = await ok(await patch(api, site, c, recorded={"actual_spend": "4500"}))
    assert Decimal(c["recorded"]["actual_spend"]) == Decimal(4500)
    assert (await act(api, site, c, "start")).status_code == 409


async def test_a_stale_edit_and_a_taken_name_are_refused(api: AsyncClient, site: Setup) -> None:
    c = await campaign(api, site)
    clash = await campaign(api, site, name="  WEEKEND site visit ", status=409)
    assert clash["error"]["message"] == "A campaign with this name already exists."
    await ok(await patch(api, site, c, objective="New"))
    assert (await patch(api, site, c, objective="Late")).status_code == 409
    bad_dates = await campaign(
        api, site, name="Backwards", start_date="2026-12-10", end_date="2026-12-01", status=422
    )
    assert bad_dates["error"]["code"] == "validation_error"


async def test_only_a_draft_or_cancelled_campaign_is_deleted(api: AsyncClient, site: Setup) -> None:
    w = await audience_world(api, site)
    c = await campaign(api, site, audience={"include_lists": [w["expo"]]})
    c = await ok(await act(api, site, c, "start"))
    c = await ok(await act(api, site, c, "cancel"))
    assert c["status"] == "cancelled"
    gone = await call(api, "DELETE", site.path(f"/lead-campaigns/{c['id']}"))
    assert gone.status_code == 204
    assert (await call(api, "GET", site.path(f"/lead-campaigns/{c['id']}"))).status_code == 404


# --- lists and segments a campaign needs --------------------------------------------------------


async def test_a_list_a_planned_campaign_needs_cannot_be_deleted(
    api: AsyncClient, site: Setup
) -> None:
    w = await audience_world(api, site)
    c = await campaign(
        api, site, audience={"include_lists": [w["expo"]], "exclude_segments": [w["hot"]]}
    )
    blocked = await call(api, "DELETE", site.path(f"/lead-lists/{w['expo']}"))
    assert blocked.status_code == 409
    assert "Weekend site visit" in blocked.json()["error"]["message"]
    seg = await call(api, "DELETE", site.path(f"/lead-segments/{w['hot']}"))
    assert seg.status_code == 409
    # Once started the members are fixed, so the list may go; the campaign keeps its people.
    c = await ok(await act(api, site, c, "start"))
    assert (await call(api, "DELETE", site.path(f"/lead-lists/{w['expo']}"))).status_code == 204
    after = await detail(api, site, c)
    assert after["audience_size"] == c["audience_size"]
    assert [s["kind"] for s in after["sources"]] == ["segment"]


async def test_merging_duplicates_keeps_one_membership(api: AsyncClient, site: Setup) -> None:
    keep = await lead(api, site, 1)
    drop = await lead(api, site, 2)
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [keep, drop])
    c = await campaign(api, site, audience={"include_lists": [expo["id"]]})
    c = await ok(await act(api, site, c, "start"))
    assert c["audience_size"] == 2
    path = site.path(f"/leads/{keep}/merge")
    await ok(await call(api, "POST", path, ADMIN, json={"duplicate_id": drop}))
    assert await people(api, site, c) == [keep]
    assert (await detail(api, site, c))["audience_size"] == 1


# --- acquisition ---------------------------------------------------------------------------------


async def test_an_acquisition_campaign_follows_its_campaign_name(
    api: AsyncClient, site: Setup
) -> None:
    a = await lead(api, site, 1, campaign="Diwali Expo")
    b = await lead(api, site, 2, campaign="  diwali   expo ")  # same name, written differently
    await lead(api, site, 3, campaign="Diwali Expo 2")
    spend = {
        "source_id": site.source,
        "spend_date": str(TODAY - timedelta(days=3)),
        "amount": "12000.00",
        "campaign": "Diwali expo",
    }
    await ok(
        await call(
            api, "POST", site.path("/marketing/spend"), ADMIN, json=spend,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        201,
    )  # fmt: skip
    preview = await ok(
        await call(
            api, "POST", site.path("/lead-campaigns/tracking-preview"), ADMIN,
            json={"tracking_name": "DIWALI EXPO"},
        )
    )  # fmt: skip
    assert (preview["leads"], Decimal(preview["spend"])) == (2, Decimal(12000))
    c = await campaign(
        api, site, name="Diwali expo ads", kind="acquisition", channels=["google_ads"],
        tracking_name="Diwali Expo",
    )  # fmt: skip
    assert c["audience_size"] == 2
    assert await people(api, site, c) == sorted([a, b])
    performance = (await detail(api, site, c))["performance"]
    assert performance["people"] == 2
    assert Decimal(performance["tracked_spend"]) == Decimal(12000)
    assert performance["new_qualified"] is None
    started = await ok(await act(api, site, c, "start"))
    assert started["status"] == "running"


async def test_an_acquisition_campaign_needs_its_name_to_start(
    api: AsyncClient, site: Setup
) -> None:
    c = await campaign(api, site, kind="acquisition", channels=["meta_ads"])
    assert c["audience_size"] == 0
    assert (await act(api, site, c, "start")).status_code == 422


async def test_the_campaigns_a_new_lead_can_come_from(api: AsyncClient, site: Setup) -> None:
    """Sales cannot open campaigns but adds leads, so it may read the names to choose from."""
    path = site.path("/lead-campaigns/options")
    assert await ok(await call(api, "GET", path, SALES)) == []

    async def acquisition(name: str, tracking: str | None, *actions: str) -> None:
        c = await campaign(
            api, site, name=name, kind="acquisition", channels=["print"], tracking_name=tracking
        )
        for action in actions:
            c = await ok(await act(api, site, c, action))

    await acquisition("Diwali hoardings", "Diwali Launch 2026", "start")
    await acquisition("Summer hoardings", "Summer 2026", "start", "complete")
    await acquisition("Still a draft", "Draft 2026")
    await acquisition("Called off", "Called off 2026", "start", "cancel")
    await campaign(api, site, name="Message to old leads")  # reaches leads, brings none in
    offered = await ok(await call(api, "GET", path, SALES))
    # One transaction per test, so they all have the same creation time: the order is not checked.
    assert sorted(offered, key=lambda c: c["name"]) == [
        {"name": "Diwali hoardings", "tracking_name": "Diwali Launch 2026", "channels": ["print"]},
        {"name": "Summer hoardings", "tracking_name": "Summer 2026", "channels": ["print"]},
    ]
    assert (await call(api, "GET", path, BETA)).status_code == 404


# --- permissions and tenancy ---------------------------------------------------------------------


async def test_permissions(api: AsyncClient, site: Setup) -> None:
    w = await audience_world(api, site)
    path = site.path("/lead-campaigns")
    assert (await call(api, "GET", path, SALES)).status_code == 403
    assert (await call(api, "GET", path, VIEWER)).status_code == 200
    body = {"name": "Viewer's", "kind": "engagement", "channels": ["sms"]}
    assert (await call(api, "POST", path, VIEWER, json=body)).status_code == 403
    c = await campaign(api, site, who=PM, audience={"include_lists": [w["expo"]]})
    assert c["owner_id"] is None
    # The viewer sees the campaign's size, but only the leads they may open.
    assert (await detail(api, site, c))["audience_size"] == 2
    assert await people(api, site, c, VIEWER) == []


async def test_another_organization_sees_nothing(api: AsyncClient, site: Setup) -> None:
    c = await campaign(api, site)
    assert (await call(api, "GET", site.path("/lead-campaigns"), BETA)).status_code == 404
    own = await make_project(api, "birch", who=BETA)
    foreign = await call(api, "GET", f"/projects/{own}/lead-campaigns/{c['id']}", BETA)
    assert foreign.status_code == 404
    leads = await call(api, "GET", f"/projects/{own}/leads?campaign_id={c['id']}", BETA)
    assert leads.status_code == 404
