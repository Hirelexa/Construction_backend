# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Analytics: the funnel and its costs, first response time, first and last touch attribution
whose rows add up to the totals, the trend, campaign rows, permissions and tenancy.

Each test runs as the superuser and as a plain role, where row level security really applies.
Leads, visits, conversions, bookings and spend are made through the real endpoints; only the
timing of an answer and a lead's creation day are set directly, because no endpoint sets them.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.modules.analytics import service as analytics_service
from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    SALES,
    VIEWER,
    Site,
    api,
    call,
    ok,
    tamper,
    world,
)
from tests.test_sales_api import booked, convert, site  # noqa: F401  (fixtures)

TODAY = today_in("Asia/Kolkata")
FUNNEL = ("leads", "contacted", "qualified", "site_visits", "opportunities", "bookings")


async def source(api: AsyncClient, name: str, kind: str = "digital") -> str:
    made = await ok(
        await call(api, "POST", "/lead-sources", ADMIN, json={"name": name, "kind": kind}), 201
    )
    return str(made["id"])


async def lead(api: AsyncClient, site: Site, source_id: str, phone: str, **extra: Any) -> str:
    body = {"source_id": source_id, "phone": phone, "first_name": "Asha", **extra}
    response = await call(api, "POST", site.path("/leads"), ADMIN, json=body)
    assert response.status_code in (200, 201), response.text
    return str(response.json()["lead_id"])


async def lead_action(api: AsyncClient, site: Site, **body: Any) -> None:
    await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=body))


async def qualify(api: AsyncClient, site: Site, lead_id: str) -> None:
    current = await ok(await call(api, "GET", site.path(f"/leads/{lead_id}")))
    await ok(
        await call(
            api, "PATCH", site.path(f"/leads/{lead_id}"), ADMIN,
            json={"version": current["version"], "qualification_status": "Qualified"},
        )
    )  # fmt: skip


async def visit(api: AsyncClient, site: Site, lead_id: str) -> None:
    body = {"lead_id": lead_id, "scheduled_at": "2030-01-10T10:00:00+00:00"}
    made = await ok(await call(api, "POST", site.path("/site-visits"), ADMIN, json=body), 201)
    await ok(
        await call(
            api, "PATCH", site.path(f"/site-visits/{made['id']}"), ADMIN,
            json={"version": made["version"], "status": "completed"},
        )
    )  # fmt: skip


async def spend(
    api: AsyncClient, site: Site, source_id: str, amount: str, days_ago: int = 3, **extra: Any
) -> dict[str, Any]:
    body = {
        "source_id": source_id,
        "spend_date": str(TODAY - timedelta(days=days_ago)),
        "amount": amount,
        **extra,
    }
    return dict(
        await ok(
            await call(
                api, "POST", site.path("/marketing/spend"), ADMIN, json=body,
                headers={"Idempotency-Key": uuid.uuid4().hex},
            ),
            201,
        )
    )  # fmt: skip


async def answer(
    session: AsyncSession,
    app_role: AppRole,
    lead_id: str,
    kind: str,
    after: timedelta,
    *,
    by_a_person: bool = True,
) -> None:
    """An activity ``after`` the lead's creation. Only its timing needs setting by hand."""
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into lead_activities (id, organization_id, lead_id, type, actor_id, "
                "actor_label, detail, created_at) select gen_random_uuid(), l.organization_id, "
                "l.id, :kind, case when :person then (select id from users where email = :email) "
                "end, 'Admin Person', '', l.created_at + :after from leads l where l.id = :lead"
            ),
            {
                "kind": kind,
                "person": by_a_person,
                "email": ADMIN,
                "after": after,
                "lead": uuid.UUID(lead_id),
            },
        )


async def get(api: AsyncClient, site: Site, tail: str, who: str = ADMIN, **params: Any) -> Any:
    return await ok(await call(api, "GET", site.path(f"/analytics{tail}"), who, params=params))


def by_label(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["label"]: row for row in data["rows"]}


def assert_rows_add_up(data: dict[str, Any], totals: dict[str, Any]) -> None:
    for name in FUNNEL:
        assert sum(r[name] for r in data["rows"]) == totals[name] == data["total"][name], name
    spent = sum((Decimal(r["spend"]) for r in data["rows"]), Decimal(0))
    assert spent == Decimal(totals["spend"]) == Decimal(data["total"]["spend"])


# --- the funnel, its costs and first response ----------------------------------------------------


async def test_the_funnel_counts_each_step_once(
    api: AsyncClient, site: Site, session: AsyncSession, app_role: AppRole
) -> None:
    google = await source(api, "Google Ads")
    walk_in = await source(api, "Walk-in", "offline")
    # a: answered at once, qualified, visited, converted and booked.
    a = await lead(api, site, google, "+919876500001", campaign="Diwali Expo")
    await lead_action(api, site, action="set_status", lead_ids=[a], status="Interested")
    await qualify(api, site, a)
    await visit(api, site, a)
    await convert(api, site, a)
    await booked(api, site, a, "A-0101")
    # b: answered at once, no further.
    b = await lead(api, site, google, "+919876500002")
    await lead_action(api, site, action="set_status", lead_ids=[b], status="Interested")
    # c: a call three hours later. d: merged into c, so it never counts.
    c = await lead(api, site, walk_in, "+919876500003")
    await answer(session, app_role, c, "call", timedelta(hours=3))
    d = await lead(api, site, walk_in, "+919876500004")
    await ok(await call(api, "POST", site.path(f"/leads/{c}/merge"), json={"duplicate_id": d}))
    # e: archived (still counts), with no answer from a person: an assignment and an automated
    # call are not answers.
    e = await lead(api, site, walk_in, "+919876500005")
    await answer(session, app_role, e, "assignment", timedelta(minutes=5))
    await answer(session, app_role, e, "call", timedelta(minutes=6), by_a_person=False)
    await lead_action(api, site, action="archive", lead_ids=[e])
    # f: booked and then cancelled: not a booking.
    f = await lead(api, site, google, "+919876500006")
    made = await booked(api, site, f, "A-0102")
    await ok(
        await call(
            api, "POST", site.path("/bookings/actions"), ADMIN,
            json={"action": "cancel", "booking_id": made["id"], "version": made["version"],
                  "reason": "Loan refused"},
        )
    )  # fmt: skip
    # g: created long ago, so it belongs to the previous period.
    g = await lead(api, site, google, "+919876500007")
    async with tamper(session, app_role):
        await session.execute(
            text("update leads set created_at = created_at - interval '120 days' where id = :id"),
            {"id": uuid.UUID(g)},
        )
    await spend(api, site, google, "3000.00")
    await spend(api, site, walk_in, "1000.00")
    wrong = await spend(api, site, google, "500.00")
    await ok(
        await call(
            api, "POST", site.path(f"/marketing/spend/{wrong['id']}/void"), ADMIN,
            json={"reason": "Typed twice"},
        )
    )  # fmt: skip
    await spend(api, site, google, "700.00", days_ago=100)

    data = await get(api, site, "/overview")
    now = data["current"]
    assert data["date_to"] > str(TODAY)
    assert data["timezone"] == "Asia/Kolkata"
    assert (date.fromisoformat(data["date_to"]) - date.fromisoformat(data["date_from"])).days == 90
    assert {name: now[name] for name in FUNNEL} == {
        "leads": 5,  # a, b, c, e, f
        "contacted": 3,  # a, b, and f (a booking, even a cancelled one, moves the lead on)
        "qualified": 1,
        "site_visits": 1,
        "opportunities": 1,
        "bookings": 1,
    }
    assert now["spend"] == "4000.00"  # voided and earlier spend left out
    assert (now["cost_per_lead"], now["cost_per_qualified_lead"]) == ("800.00", "4000.00")
    assert (now["cost_per_booking"], now["lead_to_booking_rate"]) == ("4000.00", "0.2000")
    # Answers: a, b and f (the booking note) at once, c after 3 hours; e never. The note that
    # records a lead's creation is not an answer.
    response = now["first_response"]
    assert (response["responded"], response["within_hour"]) == (4, 3)
    assert response["within_hour_rate"] == "0.6000"
    # Leads are created at the test transaction's start, so "at once" is a few seconds here.
    assert Decimal(response["median_hours"]) < Decimal("0.05")
    assert Decimal("0.75") <= Decimal(response["average_hours"]) < Decimal("0.80")
    # The previous period has the same length and ends where this one starts.
    assert data["previous_to"] == data["date_from"]
    assert data["previous"]["leads"] == 1
    assert data["previous"]["spend"] == "700.00"
    assert data["previous"]["first_response"]["median_hours"] is None

    # The trend covers the same leads and spend, every week of the period listed.
    weekly = await get(api, site, "/trend", interval="week")
    points = weekly["points"]
    assert (points[0]["start"], points[-1]["end"]) == (data["date_from"], data["date_to"])
    assert all(p["end"] == q["start"] for p, q in pairwise(points))
    assert sum(p["leads"] for p in points) == 5
    assert sum(p["bookings"] for p in points) == 1
    assert sum(Decimal(p["spend"]) for p in points) == Decimal(4000)
    monthly = await get(api, site, "/trend", interval="month")
    assert 3 <= len(monthly["points"]) <= 4
    assert sum(p["qualified"] for p in monthly["points"]) == 1


async def test_a_ratio_without_a_denominator_is_null(api: AsyncClient, site: Site) -> None:
    google = await source(api, "Google Ads")
    await spend(api, site, google, "2500.00")
    now = (await get(api, site, "/overview"))["current"]
    assert (now["leads"], now["spend"]) == (0, "2500.00")
    assert (now["cost_per_lead"], now["lead_to_booking_rate"]) == (None, None)
    assert now["first_response"]["within_hour_rate"] is None


# --- attribution ---------------------------------------------------------------------------------


async def test_first_and_last_touch_credit_each_lead_once(api: AsyncClient, site: Site) -> None:
    google = await source(api, "Google Ads")
    walk_in = await source(api, "Walk-in", "offline")
    # x came from a Google campaign, then walked in after seeing the site board.
    x = await lead(
        api, site, google, "+919876500011", campaign="Diwali Expo", email="rao@example.com"
    )
    again = await lead(api, site, walk_in, "+919876500011", campaign="Site  board")
    assert again == x
    await qualify(api, site, x)
    await booked(api, site, x, "A-0101")
    await lead(api, site, walk_in, "+919876500012")  # y
    # w shares x's email only: a possible duplicate, a different person, so w keeps its source.
    await lead(api, site, google, "+919876500013", email="rao@example.com")
    await spend(api, site, google, "5000.00", campaign="Diwali expo")
    await spend(api, site, walk_in, "1000.00")
    totals = (await get(api, site, "/overview"))["current"]
    assert (totals["leads"], totals["bookings"], totals["spend"]) == (3, 1, "6000.00")

    first = await get(api, site, "/sources", attribution="first", group_by="source")
    rows = by_label(first)
    assert (rows["Google Ads"]["leads"], rows["Google Ads"]["bookings"]) == (2, 1)
    assert (rows["Walk-in"]["leads"], rows["Walk-in"]["bookings"]) == (1, 0)
    assert rows["Google Ads"]["key"] == google
    assert (rows["Google Ads"]["spend"], rows["Google Ads"]["cost_per_lead"]) == (
        "5000.00",
        "2500.00",
    )
    assert rows["Google Ads"]["cost_per_booking"] == "5000.00"
    assert_rows_add_up(first, totals)

    last = await get(api, site, "/sources", attribution="last", group_by="source")
    rows = by_label(last)
    assert (rows["Google Ads"]["leads"], rows["Google Ads"]["bookings"]) == (1, 0)
    assert (rows["Walk-in"]["leads"], rows["Walk-in"]["bookings"]) == (2, 1)
    assert rows["Walk-in"]["qualified"] == 1
    # Spend stays where the money went, whatever the attribution.
    assert rows["Google Ads"]["spend"] == "5000.00"
    assert rows["Google Ads"]["cost_per_booking"] is None
    assert_rows_add_up(last, totals)

    first_campaigns = await get(api, site, "/sources", attribution="first", group_by="campaign")
    rows = by_label(first_campaigns)
    assert set(rows) == {"Diwali Expo", "Other / not set"}
    assert (rows["Diwali Expo"]["key"], rows["Diwali Expo"]["leads"]) == ("diwali expo", 1)
    assert rows["Diwali Expo"]["spend"] == "5000.00"
    other = rows["Other / not set"]
    assert (other["key"], other["leads"], other["spend"]) == (None, 2, "1000.00")
    assert first_campaigns["rows"][-1]["key"] is None  # the catch-all row comes last
    assert_rows_add_up(first_campaigns, totals)

    last_campaigns = await get(api, site, "/sources", attribution="last", group_by="campaign")
    board = next(r for r in last_campaigns["rows"] if r["key"] == "site board")
    assert (board["label"].split(), board["leads"], board["bookings"]) == (["Site", "board"], 1, 1)
    # The campaign still shows its spend once its lead is credited elsewhere: no leads yet.
    diwali = next(r for r in last_campaigns["rows"] if r["key"] == "diwali expo")
    assert (diwali["leads"], diwali["spend"], diwali["cost_per_lead"]) == (0, "5000.00", None)
    assert last_campaigns["folded"] == 0
    assert_rows_add_up(last_campaigns, totals)


async def test_rows_past_the_limit_fold_into_other(
    api: AsyncClient, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(analytics_service, "MAX_ROWS", 2)
    google = await source(api, "Google Ads")
    for n, name in enumerate(("Alpha", "alpha ", "Beta", "Gamma", None)):
        await lead(api, site, google, f"+91987650004{n}", campaign=name)
    totals = (await get(api, site, "/overview"))["current"]
    data = await get(api, site, "/sources", group_by="campaign")
    # The "none" row and the biggest campaign are kept; Beta and Gamma are added into "Other".
    assert [(r["key"], r["leads"]) for r in data["rows"]] == [("alpha", 2), (None, 3)]
    assert data["rows"][1]["label"] == "Other / not set"
    assert data["folded"] == 2
    assert_rows_add_up(data, totals)


# --- campaigns -----------------------------------------------------------------------------------


async def make_campaign(api: AsyncClient, site: Site, **fields: Any) -> dict[str, Any]:
    body = {"kind": "engagement", "channels": ["whatsapp"], **fields}
    made = await ok(await call(api, "POST", site.path("/lead-campaigns"), ADMIN, json=body), 201)
    return dict(made)


async def campaign_step(
    api: AsyncClient, site: Site, c: dict[str, Any], **body: Any
) -> dict[str, Any]:
    if "action" in body:
        path, method = site.path(f"/lead-campaigns/{c['id']}/actions"), "POST"
    else:
        path, method = site.path(f"/lead-campaigns/{c['id']}"), "PATCH"
    return dict(await ok(await call(api, method, path, json={"version": c["version"], **body})))


async def test_campaign_rows_follow_their_people(api: AsyncClient, site: Site) -> None:
    google = await source(api, "Google Ads")
    walk_in = await source(api, "Walk-in", "offline")
    l1 = await lead(api, site, google, "+919876500021", campaign="Diwali Expo")
    await lead(api, site, google, "+919876500022", campaign=" diwali   expo ")
    l3 = await lead(api, site, walk_in, "+919876500023")
    l4 = await lead(api, site, walk_in, "+919876500024")
    await qualify(api, site, l3)
    await qualify(api, site, l1)
    await booked(api, site, l1, "A-0101")
    await spend(api, site, google, "12000.00", campaign="Diwali expo")
    expo = await ok(
        await call(
            api, "POST", site.path("/lead-lists"), ADMIN,
            json={"name": "November Expo", "category": "event"},
        ),
        201,
    )  # fmt: skip
    await ok(
        await call(
            api, "POST", site.path(f"/lead-lists/{expo['id']}/members"), ADMIN,
            json={"lead_ids": [l3, l4]},
        )
    )  # fmt: skip
    audience = {"include_lists": [expo["id"]]}
    weekend = await make_campaign(api, site, name="Weekend visit", audience=audience)
    weekend = await campaign_step(api, site, weekend, action="start")
    await campaign_step(api, site, weekend, recorded={"actual_spend": "2000"})
    await make_campaign(api, site, name="Draft calls", audience=audience)
    await make_campaign(
        api, site, name="Diwali ads", kind="acquisition", channels=["google_ads"],
        tracking_name="Diwali Expo",
    )  # fmt: skip
    await make_campaign(api, site, name="Portal push", kind="acquisition", channels=["website"])

    page = await get(api, site, "/campaigns")
    assert page["total"] == 4
    rows = {r["name"]: r for r in page["items"]}
    assert set(rows) == {"Weekend visit", "Draft calls", "Diwali ads", "Portal push"}
    weekend_row = rows["Weekend visit"]
    assert (weekend_row["people_basis"], weekend_row["people"]) == ("members", 2)
    assert (weekend_row["qualified"], weekend_row["booked"]) == (1, 0)
    assert (weekend_row["spend"], weekend_row["spend_basis"]) == ("2000.00", "recorded")
    assert weekend_row["cost_per_qualified_lead"] == "2000.00"
    assert weekend_row["cost_per_booking"] is None
    draft = rows["Draft calls"]
    assert (draft["people_basis"], draft["people"], draft["spend"]) == ("not_started", 0, None)
    ads = rows["Diwali ads"]
    assert (ads["people_basis"], ads["people"]) == ("tracking_name", 2)
    # A booking counts as every step before it, so the booked lead is also "converted".
    assert (ads["qualified"], ads["booked"], ads["converted"]) == (1, 1, 1)
    assert (ads["spend"], ads["spend_basis"]) == ("12000.00", "tracked")
    assert (ads["cost_per_qualified_lead"], ads["cost_per_booking"]) == ("12000.00", "12000.00")
    portal = rows["Portal push"]
    assert (portal["people_basis"], portal["people"]) == ("no_tracking_name", 0)
    assert (portal["spend"], portal["spend_basis"]) == (None, None)
    # Pages follow one order (newest first), so two pages hold every campaign once.
    first = await get(api, site, "/campaigns", limit=2)
    second = await get(api, site, "/campaigns", limit=2, offset=2)
    assert [r["name"] for r in first["items"] + second["items"]] == [
        r["name"] for r in page["items"]
    ]


# --- who may see it ------------------------------------------------------------------------------

ENDPOINTS = ("/overview", "/sources", "/trend", "/campaigns")


async def test_permissions(api: AsyncClient, site: Site) -> None:
    for tail in ENDPOINTS:
        path = site.path(f"/analytics{tail}")
        assert (await call(api, "GET", path, SALES)).status_code == 403
        assert (await call(api, "GET", path, VIEWER)).status_code == 200
        assert (await call(api, "GET", path, None)).status_code == 401


async def test_another_organization_sees_nothing(api: AsyncClient, site: Site) -> None:
    google = await source(api, "Google Ads")
    await lead(api, site, google, "+919876500031")
    await spend(api, site, google, "900.00")
    for tail in ENDPOINTS:
        response = await call(api, "GET", site.path(f"/analytics{tail}"), BETA)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    own = await ok(
        await call(api, "POST", "/projects", BETA, json={"code": "birch", "name": "Birch"}), 201
    )
    mine = await ok(await call(api, "GET", f"/projects/{own['id']}/analytics/overview", BETA))
    assert (mine["current"]["leads"], mine["current"]["spend"]) == (0, "0.00")


async def test_the_period_is_checked(api: AsyncClient, site: Site) -> None:
    path = site.path("/analytics/overview")
    backwards = await call(api, "GET", path, params={"from": "2026-11-10", "to": "2026-11-01"})
    assert backwards.status_code == 422
    too_long = await call(api, "GET", path, params={"from": "2025-01-01", "to": "2026-01-03"})
    assert too_long.status_code == 422
    assert "366" in too_long.json()["error"]["message"]
    year = await ok(await call(api, "GET", path, params={"from": "2025-01-01", "to": "2026-01-01"}))
    assert (year["previous_from"], year["previous_to"]) == ("2024-01-02", "2025-01-01")
    wrong = await call(api, "GET", site.path("/analytics/sources"), params={"attribution": "any"})
    assert wrong.status_code == 422
    daily = await call(api, "GET", site.path("/analytics/trend"), params={"interval": "day"})
    assert daily.status_code == 422
