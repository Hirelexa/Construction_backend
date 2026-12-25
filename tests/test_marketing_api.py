"""Marketing: the numbers, spend as a record, attachments, export and tenancy.

Each test runs as the superuser and as a plain role, where row level security really applies.
Leads and lead sources have no API yet, so the tests insert them as the superuser.
"""
# ruff: noqa: PT018, ASYNC240  (tests: compact asserts, and checking a temp folder from async code)

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.core.config import get_settings
from app.modules.marketing.service import MarketingService, SpendActor, purge_deleted_attachments
from app.modules.marketing.storage import LocalFileStorage
from tests import test_inventory_api as inventory
from tests.conftest import AppRole
from tests.test_flows_api import superuser

ADMIN, BETA, PM, SALES, VIEWER = (
    inventory.ADMIN,
    inventory.BETA,
    inventory.PM,
    inventory.SALES,
    inventory.VIEWER,
)
call, ok, tamper = inventory.call, inventory.ok, inventory.tamper
# The organizations, users and the `api` client (as superuser and as a plain role) are shared fixtures.
world = inventory.world
api = inventory.api

TODAY = today_in("Asia/Kolkata")
PDF = b"%PDF-1.4\n" + b"invoice " * 50
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
EXE = b"MZ\x90\x00" + b"\x00" * 64


@pytest.fixture(autouse=True)
def storage_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Files go to a temporary folder, never the real one."""
    monkeypatch.setenv("MARKETING_STORAGE_DIR", str(tmp_path / "files"))
    get_settings.cache_clear()
    return tmp_path / "files"


class Mk:
    """One project of one organization, with channels, filled in by ``build``."""

    def __init__(self, org: str, project: str) -> None:
        self.org = org
        self.project = project
        self.src: dict[str, str] = {}

    def path(self, tail: str) -> str:
        return f"/projects/{self.project}/marketing{tail}"


SOURCES = (
    ("Google Ads", "digital", True),
    ("Hoarding", "offline", True),
    ("AI calling", "built_in", True),
    ("Old channel", "digital", False),
)


async def build(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    *,
    who: str = ADMIN,
    org_name: str = "Acme Builders",
    code: str = "cedar",
) -> Mk:
    project = await ok(
        await call(api, "POST", "/projects", who, json={"code": code, "name": "Cedar"}), 201
    )
    async with tamper(session, app_role):
        org = await session.scalar(
            text("select id::text from organizations where name = :n"), {"n": org_name}
        )
        mk = Mk(str(org), project["id"])
        for i, (name, kind, active) in enumerate(SOURCES):
            mk.src[name] = str(
                await session.scalar(
                    text(
                        "insert into lead_sources (organization_id, name, kind, is_active, sort_order) "
                        "values (:o, :n, :k, :a, :i) returning id::text"
                    ),
                    {"o": mk.org, "n": name, "k": kind, "a": active, "i": i},
                )
            )
    return mk


async def lead(
    session: AsyncSession,
    app_role: AppRole,
    mk: Mk,
    source: str | None,
    *,
    when: datetime | None = None,
    count: int = 1,
    status: str = "Not Contacted",
    qualification: str = "Qualification Pending",
    rating: str | None = None,
    visits: int = 0,
    campaign: str | None = None,
    merged_into: str | None = None,
) -> str:
    """Insert ``count`` leads as the superuser. Returns the id of the last one."""
    last = ""
    async with tamper(session, app_role):
        for _ in range(count):
            last = str(
                await session.scalar(
                    text(
                        "insert into leads (organization_id, project_id, lead_number, phone_e164, source_id, "
                        "campaign, created_at, status, qualification_status, rating, "
                        "site_visit_count, merged_into_id) "
                        "select :o, :p, n, '+919' || lpad(n::text, 9, '0'), :s, :c, :w, :st, :q, "
                        ":r, :v, :m from (select coalesce(max(lead_number), 0) + 1 as n from leads "
                        "where organization_id = :o) next returning id::text"
                    ),
                    {
                        "o": mk.org,
                        "p": mk.project,
                        "s": mk.src[source] if source else None,
                        "c": campaign,
                        "w": when or datetime.now(UTC) - timedelta(days=2),
                        "st": status,
                        "q": qualification,
                        "r": rating,
                        "v": visits,
                        "m": merged_into,
                    },
                )
            )
    return last


async def add_spend(
    api: AsyncClient,
    mk: Mk,
    source: str,
    amount: str = "1000.00",
    *,
    days_ago: int = 3,
    who: str = ADMIN,
    key: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    body = {
        "source_id": mk.src[source],
        "spend_date": str(TODAY - timedelta(days=days_ago)),
        "amount": amount,
        **extra,
    }
    return await ok(  # type: ignore[no-any-return]
        await call(
            api,
            "POST",
            mk.path("/spend"),
            who,
            json=body,
            headers={"Idempotency-Key": key or uuid.uuid4().hex},
        ),
        201,
    )


async def summary(api: AsyncClient, mk: Mk, who: str = ADMIN, **params: Any) -> dict[str, Any]:
    params.setdefault("from", str(TODAY - timedelta(days=30)))
    params.setdefault("to", str(TODAY + timedelta(days=1)))
    return await ok(await call(api, "GET", mk.path("/summary"), who, params=params))  # type: ignore[no-any-return]


def row(data: dict[str, Any], label: str) -> dict[str, Any]:
    return next(r for r in data["rows"] if r["label"] == label)


# --- the numbers ---------------------------------------------------------------------------------


async def test_spend_and_leads_are_not_multiplied_by_the_join(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", count=10)
    for amount in ("1000.10", "2000.20", "3000.30"):
        await add_spend(api, mk, "Google Ads", amount)
    data = await summary(api, mk)
    google = row(data, "Google Ads")
    assert google["leads"] == 10
    assert google["spend"] == "6000.60"  # not 30 rows' worth
    assert google["cost_per_lead"] == "600.06"
    assert data["total"]["leads"] == 10
    assert data["funnel"] == {"leads": 10, "site_visits": 0, "bookings": 0, "spend": "6000.60"}


async def test_money_is_exact_and_rounds_half_up_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads")
    await add_spend(api, mk, "Google Ads", "0.10")
    await add_spend(api, mk, "Google Ads", "0.20")
    await lead(session, app_role, mk, "Hoarding", count=8)
    await add_spend(api, mk, "Hoarding", "1.00")
    data = await summary(api, mk)
    assert row(data, "Google Ads")["spend"] == "0.30"  # not 0.30000000000000004
    assert isinstance(row(data, "Google Ads")["spend"], str)
    assert row(data, "Hoarding")["cost_per_lead"] == "0.13"  # 0.125 rounds up, not to even


async def test_spend_with_no_leads_is_null_not_zero_and_not_hidden(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await add_spend(api, mk, "Hoarding", "5000.00")
    hoarding = row(await summary(api, mk), "Hoarding")
    assert hoarding["leads"] == 0
    assert hoarding["spend"] == "5000.00"
    assert hoarding["cost_per_lead"] is None
    assert hoarding["cost_per_booking"] is None
    assert hoarding["visit_rate"] is None
    assert hoarding["no_leads_yet"] is True


async def test_voided_spend_is_in_no_total_but_stays_in_the_log(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    kept = await add_spend(api, mk, "Google Ads", "1000.00")
    wrong = await add_spend(api, mk, "Google Ads", "9999.00")
    await ok(
        await call(
            api,
            "POST",
            mk.path(f"/spend/{wrong['id']}/void"),
            json={"reason": "Typed the wrong amount"},
        )
    )
    assert row(await summary(api, mk), "Google Ads")["spend"] == "1000.00"
    log = await ok(await call(api, "GET", mk.path("/spend")))
    assert {e["id"] for e in log["items"]} == {kept["id"], wrong["id"]}
    assert log["total_amount"] == "1000.00"
    assert log["entry_count"] == 1
    voided = next(e for e in log["items"] if e["id"] == wrong["id"])
    assert voided["voided_at"] and voided["void_reason"] == "Typed the wrong amount"


async def test_unattributed_leads_have_a_row_and_merged_leads_are_not_counted(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    winner = await lead(session, app_role, mk, "Google Ads")
    await lead(session, app_role, mk, "Google Ads", merged_into=winner)
    await lead(session, app_role, mk, None, count=3)
    data = await summary(api, mk)
    assert row(data, "Google Ads")["leads"] == 1
    unattributed = row(data, "Unattributed")
    assert unattributed["leads"] == 3 and unattributed["key"] is None
    assert data["total"]["leads"] == sum(r["leads"] for r in data["rows"]) == 4


async def test_the_counts_and_rates_follow_the_definitions(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", status="Junk/Invalid")
    await lead(session, app_role, mk, "Google Ads", qualification="Qualified", visits=2)
    await lead(session, app_role, mk, "Google Ads", qualification="Qualified", visits=1)
    await lead(session, app_role, mk, "Google Ads", status="Converted to Opportunity", visits=1)
    await lead(session, app_role, mk, "Google Ads", rating="Booked")  # rated, but not booked
    await lead(session, app_role, mk, "Google Ads")
    await add_spend(api, mk, "Google Ads", "6000.00")
    google = row(await summary(api, mk), "Google Ads")
    assert (google["leads"], google["junk_leads"], google["qualified_leads"]) == (6, 1, 2)
    assert (google["site_visit_leads"], google["converted_leads"], google["booked_leads"]) == (
        3,
        1,
        0,
    )
    assert google["visit_rate"] == "0.5000"
    assert google["cost_per_lead"] == "1000.00"
    assert google["cost_per_qualified_lead"] == "3000.00"
    assert google["cost_per_site_visit"] == "2000.00"
    assert google["cost_per_booking"] is None


async def test_a_channel_with_few_leads_is_flagged_low_volume(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", count=4)
    await lead(session, app_role, mk, "Hoarding", count=5)
    data = await summary(api, mk)
    assert row(data, "Google Ads")["low_volume"] is True
    assert row(data, "Hoarding")["low_volume"] is False
    assert data["low_volume_threshold"] == 5


async def test_a_turned_off_channel_shows_only_while_it_has_history_in_the_range(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    assert "Old channel" not in {r["label"] for r in (await summary(api, mk))["rows"]}
    await lead(session, app_role, mk, "Old channel")
    assert row(await summary(api, mk), "Old channel")["leads"] == 1


async def test_the_channel_state_is_computed_never_stored(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    states = {r["label"]: r["state"] for r in (await summary(api, mk))["rows"]}
    assert states == {"Google Ads": "Not connected", "Hoarding": "Manual", "AI calling": "Built in"}
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into intake_keys (organization_id, project_id, source_id, name, key_prefix, key_hash) "
                "values (:o, :p, :s, 'prod', 'abc', :h)"
            ),
            {"o": mk.org, "p": mk.project, "s": mk.src["Google Ads"], "h": "a" * 64},
        )
    assert row(await summary(api, mk), "Google Ads")["state"] == "Connected"
    async with tamper(session, app_role):
        await session.execute(text("update intake_keys set revoked_at = now()"))
    assert row(await summary(api, mk), "Google Ads")["state"] == "Not connected"


async def test_days_follow_the_projects_timezone_and_the_end_is_exclusive(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    # India is UTC+5:30: 18:29:59Z is still the 19th there, 18:30:00Z is already the 20th.
    for stamp in (
        "2026-11-19T18:29:59+00:00",
        "2026-11-19T18:30:00+00:00",
        "2026-11-20T18:30:00+00:00",
    ):
        await lead(session, app_role, mk, "Google Ads", when=datetime.fromisoformat(stamp))
    data = await summary(api, mk, **{"from": "2026-11-20", "to": "2026-11-21"})
    assert row(data, "Google Ads")["leads"] == 1  # only the one at 00:00:00 on the 20th
    assert data["timezone"] == "Asia/Kolkata"
    earlier = await summary(api, mk, **{"from": "2026-11-19", "to": "2026-11-20"})
    assert row(earlier, "Google Ads")["leads"] == 1  # the one at 23:59:59 on the 19th


async def test_the_previous_period_is_an_equal_length_range(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", when=datetime.now(UTC) - timedelta(days=2))
    await lead(
        session, app_role, mk, "Google Ads", when=datetime.now(UTC) - timedelta(days=12), count=2
    )
    start, end = TODAY - timedelta(days=9), TODAY + timedelta(days=1)
    data = await summary(api, mk, compare="previous", **{"from": str(start), "to": str(end)})
    assert data["total"]["leads"] == 1
    assert data["previous_to"] == str(start)
    assert data["previous_from"] == str(start - (end - start))
    assert data["previous"]["leads"] == 2


async def test_campaigns_match_by_a_normalised_key(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", campaign="  Diwali   Offer ")
    await lead(session, app_role, mk, "Google Ads", campaign="diwali offer")
    await add_spend(api, mk, "Google Ads", "400.00", campaign="DIWALI offer")
    data = await summary(api, mk, group_by="campaign")
    assert len(data["rows"]) == 1
    only = data["rows"][0]
    assert (only["key"], only["leads"], only["spend"]) == ("diwali offer", 2, "400.00")
    filtered = await summary(api, mk, campaign="Diwali Offer")
    assert row(filtered, "Google Ads")["leads"] == 2


async def test_grouping_by_month_uses_the_same_numbers(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", when=datetime(2026, 9, 15, 6, tzinfo=UTC))
    await lead(
        session, app_role, mk, "Google Ads", when=datetime(2026, 10, 15, 6, tzinfo=UTC), count=2
    )
    data = await summary(api, mk, group_by="month", **{"from": "2026-09-01", "to": "2026-11-01"})
    assert [(r["key"], r["leads"]) for r in data["rows"]] == [("2026-09", 1), ("2026-10", 2)]
    assert data["total"]["leads"] == 3


async def test_one_channel_can_be_asked_for_on_its_own(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", count=3, campaign="Diwali")
    await lead(session, app_role, mk, "Hoarding", count=2)
    await add_spend(api, mk, "Google Ads", "900.00", campaign="Diwali")
    await add_spend(api, mk, "Hoarding", "500.00")
    google = mk.src["Google Ads"]

    only = await summary(api, mk, source_id=google, compare="previous")
    assert only["total"]["leads"] == 3
    assert only["total"]["spend"] == "900.00"
    assert only["funnel"]["leads"] == 3
    assert only["previous"]["leads"] == 0
    assert {r["label"] for r in only["rows"] if r["leads"] or r["spend"] != "0.00"} == {
        "Google Ads"
    }

    by_campaign = await summary(api, mk, source_id=google, group_by="campaign")
    assert [(r["key"], r["leads"], r["spend"]) for r in by_campaign["rows"]] == [
        ("diwali", 3, "900.00")
    ]


async def test_the_range_is_limited(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    for params in (
        {"from": "2026-11-20", "to": "2026-11-20"},
        {"from": "2026-11-21", "to": "2026-11-20"},
        {"from": "2025-01-01", "to": "2026-11-20"},
    ):
        response = await call(api, "GET", mk.path("/summary"), params=params)
        assert response.status_code == 422, params


# --- spend is a record ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "why"),
    [
        ({"amount": "0"}, "zero"),
        ({"amount": "-5.00"}, "negative"),
        ({"amount": "1000000000.01"}, "too large"),
        ({"amount": "10.005"}, "three decimals"),
        ({"spend_date": str(TODAY + timedelta(days=3))}, "future"),
        ({"spend_date": str(TODAY - timedelta(days=900))}, "far past"),
        ({"spend_date": "2062-01-01"}, "typo year"),
    ],
)
async def test_bad_spend_is_rejected(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    override: dict[str, str],
    why: str,
) -> None:
    mk = await build(api, session, app_role)
    body = {
        "source_id": mk.src["Google Ads"],
        "spend_date": str(TODAY),
        "amount": "100.00",
    } | override
    response = await call(
        api, "POST", mk.path("/spend"), json=body, headers={"Idempotency-Key": uuid.uuid4().hex}
    )
    assert response.status_code == 422, why


async def test_the_channel_must_exist_in_the_organization_and_be_active(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    other = await build(api, session, app_role, who=BETA, org_name="Beta Builders", code="beta")
    body = {"spend_date": str(TODAY), "amount": "100.00"}
    key = {"Idempotency-Key": uuid.uuid4().hex}
    old = await call(
        api,
        "POST",
        mk.path("/spend"),
        json=body | {"source_id": mk.src["Old channel"]},
        headers=key,
    )
    assert old.status_code == 422  # turned off
    foreign = await call(
        api,
        "POST",
        mk.path("/spend"),
        json=body | {"source_id": other.src["Google Ads"]},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert foreign.status_code == 404  # another organization's channel
    missing = await call(
        api,
        "POST",
        mk.path("/spend"),
        json=body | {"source_id": str(uuid.uuid4())},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert missing.status_code == 404


async def test_channel_date_and_amount_cannot_be_edited(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads", "1000.00", note="first")
    path = mk.path(f"/spend/{entry['id']}")
    for field, value in (
        ("amount", "1.00"),
        ("spend_date", str(TODAY)),
        ("source_id", mk.src["Hoarding"]),
        ("origin", "synced"),
    ):
        response = await call(api, "PATCH", path, json={"version": 1, field: value})
        assert response.status_code == 422, field
    assert (await ok(await call(api, "GET", path)))["amount"] == "1000.00"


async def test_the_note_and_campaign_can_be_edited_with_the_version(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads", note="first")
    path = mk.path(f"/spend/{entry['id']}")
    edited = await ok(
        await call(api, "PATCH", path, json={"version": 1, "note": "second", "campaign": "Search"})
    )
    assert (edited["note"], edited["campaign"], edited["version"]) == ("second", "Search", 2)
    stale = await call(api, "PATCH", path, json={"version": 1, "note": "third"})
    assert stale.status_code == 409
    cleared = await ok(await call(api, "PATCH", path, json={"version": 2, "note": None}))
    assert cleared["note"] is None and cleared["campaign"] == "Search"
    assert (await call(api, "PATCH", path, json={"version": 3})).status_code == 422


async def test_a_void_needs_a_reason_and_cannot_be_undone(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads")
    path = mk.path(f"/spend/{entry['id']}")
    assert (await call(api, "POST", f"{path}/void", json={})).status_code == 422
    assert (await call(api, "POST", f"{path}/void", json={"reason": "no"})).status_code == 422
    done = await ok(await call(api, "POST", f"{path}/void", json={"reason": "Entered twice"}))
    assert done["voided_at"] and done["void_reason"] == "Entered twice"
    assert (await call(api, "POST", f"{path}/void", json={"reason": "Again"})).status_code == 409
    assert (await call(api, "PATCH", path, json={"version": 1, "note": "x"})).status_code == 409
    assert (await call(api, "DELETE", path)).status_code == 405  # there is no hard delete


# --- idempotency ------------------------------------------------------------------------------------


async def test_a_repeated_idempotency_key_creates_one_entry(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    body = {"source_id": mk.src["Google Ads"], "spend_date": str(TODAY), "amount": "250.00"}
    headers = {"Idempotency-Key": "double-click-0001"}
    first = await ok(await call(api, "POST", mk.path("/spend"), json=body, headers=headers), 201)
    again = await ok(await call(api, "POST", mk.path("/spend"), json=body, headers=headers), 200)
    assert again["id"] == first["id"]
    log = await ok(await call(api, "GET", mk.path("/spend")))
    assert log["entry_count"] == 1 and log["total_amount"] == "250.00"
    different = await call(
        api, "POST", mk.path("/spend"), json=body | {"amount": "999.00"}, headers=headers
    )
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "idempotency_key_reused"


@pytest.mark.parametrize("key", [None, "short", "has spaces in it", "x" * 101])
async def test_creating_spend_needs_a_valid_idempotency_key(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, key: str | None
) -> None:
    mk = await build(api, session, app_role)
    body = {"source_id": mk.src["Google Ads"], "spend_date": str(TODAY), "amount": "1.00"}
    headers = {"Idempotency-Key": key} if key else {}
    assert (
        await call(api, "POST", mk.path("/spend"), json=body, headers=headers)
    ).status_code == 422


async def test_a_repeated_external_reference_creates_one_entry(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, storage_dir: Path
) -> None:
    mk = await build(api, session, app_role)
    async with tamper(session, app_role):
        service = MarketingService(session, LocalFileStorage(storage_dir))
        actor = SpendActor(uuid.UUID(mk.org), None, "connector:google")
        args: dict[str, Any] = {
            "source_id": uuid.UUID(mk.src["Google Ads"]),
            "spend_date": TODAY,
            "amount": 12,
            "origin": "synced",
            "external_ref": "G-1001",
        }
        first, created = await service.record_spend(actor, uuid.UUID(mk.project), **args)
        second, again = await service.record_spend(actor, uuid.UUID(mk.project), **args)
        await session.commit()
    assert created is True and again is False and first.id == second.id
    log = await ok(await call(api, "GET", mk.path("/spend")))
    assert log["entry_count"] == 1
    synced = log["items"][0]
    assert synced["origin"] == "synced" and synced["created_by_label"] == "connector:google"
    edit = await call(
        api, "PATCH", mk.path(f"/spend/{synced['id']}"), json={"version": 1, "note": "x"}
    )
    assert edit.status_code == 409  # a person cannot edit a synced entry
    voided = await call(
        api, "POST", mk.path(f"/spend/{synced['id']}/void"), json={"reason": "Wrong account"}
    )
    assert voided.status_code == 200  # but can void it


# --- the spend log ------------------------------------------------------------------------------------


async def test_the_log_pages_by_keyset_without_repeats_or_gaps(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    made = [
        await add_spend(api, mk, "Google Ads", f"{i}00.00", days_ago=i % 3 + 1) for i in range(1, 6)
    ]
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        page = await ok(
            await call(
                api,
                "GET",
                mk.path("/spend"),
                params={"limit": 2} | ({"cursor": cursor} if cursor else {}),
            )
        )
        seen += [e["id"] for e in page["items"]]
        assert page["total_amount"] == "1500.00" and page["entry_count"] == 5
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(m["id"] for m in made) and len(seen) == 5
    dates = [
        e["spend_date"] for e in (await ok(await call(api, "GET", mk.path("/spend"))))["items"]
    ]
    assert dates == sorted(dates, reverse=True)
    assert (
        await call(api, "GET", mk.path("/spend"), params={"cursor": "garbage"})
    ).status_code == 422
    assert (await call(api, "GET", mk.path("/spend"), params={"limit": 101})).status_code == 422


async def test_the_log_filters_and_its_total_agree(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await add_spend(api, mk, "Google Ads", "100.00", campaign="Search")
    await add_spend(api, mk, "Hoarding", "200.00", campaign="search ")
    gone = await add_spend(api, mk, "Hoarding", "400.00")
    await call(api, "POST", mk.path(f"/spend/{gone['id']}/void"), json={"reason": "Mistake"})

    async def log(**params: Any) -> dict[str, Any]:
        return await ok(await call(api, "GET", mk.path("/spend"), params=params))  # type: ignore[no-any-return]

    assert (await log(source_id=mk.src["Hoarding"]))["total_amount"] == "200.00"
    assert (await log(campaign="SEARCH"))["total_amount"] == "300.00"
    assert [e["amount"] for e in (await log(voided="true"))["items"]] == ["400.00"]
    assert (await log(voided="false"))["entry_count"] == 2
    assert (await log(origin="invoice"))["items"] == []
    assert (await log(**{"from": str(TODAY - timedelta(days=1))}))["items"] == []


# --- attachments ----------------------------------------------------------------------------------------


async def upload(
    api: AsyncClient,
    mk: Mk,
    entry: str,
    data: bytes | AsyncIterator[bytes] = PDF,
    *,
    kind: str = "application/pdf",
    name: str = "invoice.pdf",
    who: str = ADMIN,
) -> Any:
    return await call(
        api,
        "POST",
        mk.path(f"/spend/{entry}/attachments"),
        who,
        content=data,
        headers={"Content-Type": kind, "X-File-Name": name},
    )


async def upload_asset(
    api: AsyncClient,
    mk: Mk,
    data: bytes = PDF,
    *,
    name: str = "brochure.pdf",
    kind: str = "application/pdf",
    who: str = ADMIN,
    source: str | None = None,
) -> Any:
    return await call(
        api,
        "POST",
        mk.path("/assets"),
        who,
        content=data,
        headers={"Content-Type": kind, "X-File-Name": quote(name, safe="")},
        params={"source_id": mk.src[source]} if source else None,
    )


async def test_an_invoice_is_attached_and_downloaded_as_an_attachment(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads")
    assert entry["origin"] == "manual"
    made = await ok(await upload(api, mk, entry["id"]), 201)
    assert made["content_type"] == "application/pdf" and made["size_bytes"] == len(PDF)
    detail = await ok(await call(api, "GET", mk.path(f"/spend/{entry['id']}")))
    assert detail["origin"] == "invoice" and detail["attachment_count"] == 1
    assert [a["file_name"] for a in detail["attachments"]] == ["invoice.pdf"]
    download = await call(api, "GET", mk.path(f"/spend/{entry['id']}/attachments/{made['id']}"))
    assert download.status_code == 200 and download.content == PDF
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["x-content-type-options"] == "nosniff"
    assert download.headers["content-type"] == "application/pdf"
    assert "no-store" in download.headers["cache-control"]


async def test_the_type_is_checked_by_content_not_by_name_or_header(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = (await add_spend(api, mk, "Google Ads"))["id"]
    assert (
        await upload(api, mk, entry, EXE, name="invoice.pdf")
    ).status_code == 415  # renamed .exe
    assert (await upload(api, mk, entry, PDF, kind="image/png", name="a.png")).status_code == 415
    assert (await upload(api, mk, entry, PNG, kind="image/gif", name="a.gif")).status_code == 415
    assert (await upload(api, mk, entry, b"", name="empty.pdf")).status_code == 422
    assert (await upload(api, mk, entry, PNG, kind="image/png", name="a.png")).status_code == 201


async def test_a_file_over_10_mb_is_refused_even_without_a_declared_length(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, storage_dir: Path
) -> None:
    mk = await build(api, session, app_role)
    entry = (await add_spend(api, mk, "Google Ads"))["id"]
    big = b"%PDF-" + b"0" * (10 * 1024 * 1024)
    assert (await upload(api, mk, entry, big)).status_code == 413

    async def chunks() -> AsyncIterator[bytes]:
        yield b"%PDF-"
        for _ in range(11):
            yield b"0" * (1024 * 1024)

    streamed = await upload(api, mk, entry, chunks())  # chunked: no Content-Length to check
    assert streamed.status_code == 413
    assert not list(storage_dir.rglob("*")) or all(p.is_dir() for p in storage_dir.rglob("*"))
    assert (await ok(await call(api, "GET", mk.path(f"/spend/{entry}"))))["attachment_count"] == 0


async def test_at_most_five_files_and_an_invoice_keeps_its_last(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = (await add_spend(api, mk, "Google Ads"))["id"]
    files = [await ok(await upload(api, mk, entry, name=f"{i}.pdf"), 201) for i in range(5)]
    assert (await upload(api, mk, entry, name="sixth.pdf")).status_code == 409
    for made in files[:-1]:
        await ok(
            await call(api, "DELETE", mk.path(f"/spend/{entry}/attachments/{made['id']}")), 204
        )
    last = await call(api, "DELETE", mk.path(f"/spend/{entry}/attachments/{files[-1]['id']}"))
    assert last.status_code == 409  # an invoice entry cannot lose its last file
    gone = await call(api, "GET", mk.path(f"/spend/{entry}/attachments/{files[0]['id']}"))
    assert gone.status_code == 404


async def test_a_hostile_file_name_cannot_reach_the_storage_key(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, storage_dir: Path
) -> None:
    mk = await build(api, session, app_role)
    entry = (await add_spend(api, mk, "Google Ads"))["id"]
    made = await ok(await upload(api, mk, entry, name="..%2F..%2Fetc%2Fpasswd%00.pdf"), 201)
    assert "/" not in made["file_name"] and "\\" not in made["file_name"]
    written = [p for p in storage_dir.rglob("*") if p.is_file()]
    assert len(written) == 1
    assert written[0].resolve().is_relative_to(storage_dir.resolve())
    assert len(written[0].relative_to(storage_dir).parts) == 3  # org/entry/random: no name in it


async def test_a_voided_entry_takes_no_new_files(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = (await add_spend(api, mk, "Google Ads"))["id"]
    await call(api, "POST", mk.path(f"/spend/{entry}/void"), json={"reason": "Entered twice"})
    assert (await upload(api, mk, entry)).status_code == 409


async def test_removed_files_are_purged_later_in_bounded_batches(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, storage_dir: Path
) -> None:
    mk = await build(api, session, app_role)
    entry = (await add_spend(api, mk, "Google Ads"))["id"]
    keep = await ok(await upload(api, mk, entry, name="keep.pdf"), 201)
    drop = await ok(await upload(api, mk, entry, name="drop.pdf"), 201)
    await ok(await call(api, "DELETE", mk.path(f"/spend/{entry}/attachments/{drop['id']}")), 204)
    async with tamper(session, app_role):
        assert (
            await purge_deleted_attachments(session, LocalFileStorage(storage_dir)) == 0
        )  # too soon
        await session.execute(
            text(
                "update spend_attachments set deleted_at = now() - interval '3 days' where deleted_at is not null"
            )
        )
    assert sum(1 for p in storage_dir.rglob("*") if p.is_file()) == 2
    async with tamper(session, app_role):
        assert await purge_deleted_attachments(session, LocalFileStorage(storage_dir), batch=1) == 1
        remaining = await session.scalar(text("select count(*) from spend_attachments"))
    assert remaining == 1
    assert sum(1 for p in storage_dir.rglob("*") if p.is_file()) == 1
    ok_download = await call(api, "GET", mk.path(f"/spend/{entry}/attachments/{keep['id']}"))
    assert ok_download.status_code == 200


async def test_marketing_assets_can_be_uploaded_listed_downloaded_and_removed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, storage_dir: Path
) -> None:
    mk = await build(api, session, app_role)
    made = await ok(
        await upload_asset(api, mk, name="Brochure #1 é.pdf"),
        201,
    )
    assert made["file_name"] == "Brochure #1 é.pdf"
    assert made["content_type"] == "application/pdf" and made["size_bytes"] == len(PDF)

    page = await ok(await call(api, "GET", mk.path("/assets")))
    assert page["total"] == 1
    assert [item["id"] for item in page["items"]] == [made["id"]]

    download = await call(api, "GET", mk.path(f"/assets/{made['id']}/file"))
    assert download.status_code == 200 and download.content == PDF
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in download.headers["cache-control"]

    await ok(await call(api, "DELETE", mk.path(f"/assets/{made['id']}")), 204)
    assert (await ok(await call(api, "GET", mk.path("/assets"))))["total"] == 0
    assert (await call(api, "GET", mk.path(f"/assets/{made['id']}/file"))).status_code == 404

    async with tamper(session, app_role):
        await session.execute(
            text(
                "update marketing_assets set deleted_at = now() - interval '3 days' where id = :id"
            ),
            {"id": made["id"]},
        )
    assert sum(1 for path in storage_dir.rglob("*") if path.is_file()) == 1
    async with tamper(session, app_role):
        assert await purge_deleted_attachments(session, LocalFileStorage(storage_dir)) == 1
        remaining = await session.scalar(text("select count(*) from marketing_assets"))
    assert remaining == 0
    assert not [path for path in storage_dir.rglob("*") if path.is_file()]


async def test_marketing_assets_validate_content_and_size(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    assert (
        await upload_asset(api, mk, EXE, name="brochure.pdf", kind="application/pdf")
    ).status_code == 415
    assert (
        await upload_asset(api, mk, PNG, name="brochure.png", kind="image/jpeg")
    ).status_code == 415
    too_big = b"%PDF-" + b"0" * (10 * 1024 * 1024)
    assert (await upload_asset(api, mk, too_big)).status_code == 413
    assert (await ok(await call(api, "GET", mk.path("/assets"))))["total"] == 0


async def test_marketing_assets_keep_read_and_manage_permissions_separate(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    made = await ok(await upload_asset(api, mk), 201)
    assert (await call(api, "GET", mk.path("/assets"), VIEWER)).status_code == 200
    assert (
        await call(api, "GET", mk.path(f"/assets/{made['id']}/file"), VIEWER)
    ).status_code == 200
    assert (await upload_asset(api, mk, who=VIEWER)).status_code == 403
    assert (await call(api, "DELETE", mk.path(f"/assets/{made['id']}"), VIEWER)).status_code == 403


async def test_each_channel_keeps_its_own_assets(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    google = await ok(await upload_asset(api, mk, name="google.pdf", source="Google Ads"), 201)
    hoarding = await ok(await upload_asset(api, mk, PNG, name="hoarding.png", kind="image/png", source="Hoarding"), 201)  # fmt: skip
    shared = await ok(await upload_asset(api, mk, name="shared.pdf"), 201)
    assert google["source_id"] == mk.src["Google Ads"] and shared["source_id"] is None

    async def names(**params: Any) -> list[str]:
        page = await ok(await call(api, "GET", mk.path("/assets"), params=params))
        assert page["total"] == len(page["items"])
        return [item["file_name"] for item in page["items"]]

    assert sorted(await names()) == ["google.pdf", "hoarding.png", "shared.pdf"]
    assert await names(source_id=mk.src["Google Ads"]) == ["google.pdf"]
    assert await names(source_id=mk.src["Hoarding"]) == ["hoarding.png"]
    assert await names(source_id=mk.src["AI calling"]) == []

    # Removing a channel's asset leaves the others where they are.
    await ok(await call(api, "DELETE", mk.path(f"/assets/{hoarding['id']}")), 204)
    assert await names(source_id=mk.src["Hoarding"]) == []
    assert await names(source_id=mk.src["Google Ads"]) == ["google.pdf"]


async def test_an_asset_cannot_be_filed_under_a_channel_that_does_not_exist(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    mk.src["Ghost"] = str(uuid.uuid4())
    assert (await upload_asset(api, mk, source="Ghost")).status_code == 404
    assert (await ok(await call(api, "GET", mk.path("/assets"))))["total"] == 0


# --- return on spend --------------------------------------------------------------------------------


async def book(
    session: AsyncSession,
    app_role: AppRole,
    mk: Mk,
    lead_id: str,
    unit_id: str,
    *,
    cancelled: bool = False,
) -> None:
    """A booking of ``lead_id`` worth 50,00,000, inserted directly."""
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into bookings (organization_id, project_id, booking_number, unit_id, lead_id, "
                "status, booked_on, buyer_name, base_price, cancelled_at, cancel_reason) "
                "select :o, :p, coalesce(max(booking_number), 0) + 1, :u, :l, :s, current_date, "
                "'Buyer', 5000000, :cat, :why from bookings where organization_id = :o"
            ),
            {
                "o": mk.org,
                "p": mk.project,
                "u": unit_id,
                "l": lead_id,
                "s": "cancelled" if cancelled else "booked",
                "cat": datetime.now(UTC) if cancelled else None,
                "why": "changed their mind" if cancelled else None,
            },
        )


async def test_the_summary_values_the_bookings_and_works_out_the_return_on_spend(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    site = await inventory.build_site(api)
    async with tamper(session, app_role):
        org = await session.scalar(
            text("select organization_id::text from projects where id = :p"), {"p": site.project}
        )
        mk = Mk(str(org), site.project)
        for i, (name, kind, active) in enumerate(SOURCES):
            mk.src[name] = str(
                await session.scalar(
                    text(
                        "insert into lead_sources (organization_id, name, kind, is_active, sort_order) "
                        "values (:o, :n, :k, :a, :i) returning id::text"
                    ),
                    {"o": mk.org, "n": name, "k": kind, "a": active, "i": i},
                )
            )
    units = list(site.units.values())
    first = await lead(session, app_role, mk, "Google Ads", rating="Booked")
    second = await lead(session, app_role, mk, "Google Ads", rating="Hot")  # edited since
    third = await lead(session, app_role, mk, "Google Ads", rating="Booked")
    await lead(session, app_role, mk, "Hoarding")
    await lead(session, app_role, mk, "AI calling")
    await book(session, app_role, mk, first, units[0])
    await book(session, app_role, mk, second, units[1])
    await book(session, app_role, mk, third, units[2], cancelled=True)  # worth nothing
    await add_spend(api, mk, "Google Ads", "2500000.00")
    await add_spend(api, mk, "Hoarding", "1000.00")

    data = await summary(api, mk)
    google = row(data, "Google Ads")
    # Two live bookings of 50,00,000 on 25,00,000 spent: the money made back is three times the spend.
    assert google["booking_value"] == "10000000.00"
    assert google["roi"] == "3.0000"
    # The same two are the bookings counted: by the booking, not by what the lead is rated.
    assert google["booked_leads"] == 2
    assert google["cost_per_booking"] == "1250000.00"
    # Spend and nothing booked loses all of it; no spend gives no ratio, never zero.
    hoarding = row(data, "Hoarding")
    assert (hoarding["booking_value"], hoarding["roi"]) == ("0.00", "-1.0000")
    calling = row(data, "AI calling")
    assert (calling["booking_value"], calling["roi"]) == ("0.00", None)
    assert data["total"]["booking_value"] == "10000000.00"
    assert data["total"]["roi"] == "2.9984"  # (10,000,000 - 2,501,000) / 2,501,000

    # It follows the channel filter and the comparison period too.
    only = await summary(api, mk, source_id=mk.src["Google Ads"], compare="previous")
    assert only["total"]["roi"] == "3.0000"
    assert only["previous"]["booking_value"] == "0.00" and only["previous"]["roi"] is None


# --- export ---------------------------------------------------------------------------------------------


async def test_the_export_is_the_filtered_log_and_neutralises_formulas(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await add_spend(api, mk, "Google Ads", "100.00", note='=HYPERLINK("http://evil")')
    await add_spend(api, mk, "Hoarding", "200.00", note="+1 call")
    await add_spend(api, mk, "Hoarding", "300.00", note="@sum")
    response = await call(
        api, "GET", mk.path("/spend/export"), params={"source_id": mk.src["Hoarding"]}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    lines = response.text.strip().splitlines()
    assert lines[0].startswith("Date,Channel,Campaign,Amount")
    assert len(lines) == 3  # the header and the two Hoarding entries, not the Google one
    assert "'+1 call" in response.text and "'@sum" in response.text
    everything = await call(api, "GET", mk.path("/spend/export"))
    assert "'=HYPERLINK" in everything.text and "\n=HYPERLINK" not in everything.text
    assert len(everything.text.strip().splitlines()) == 4


# --- audit, permissions, tenancy -----------------------------------------------------------------------


async def test_every_write_and_export_is_audited_without_free_text(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads", "100.00", note="secret note text")
    path = mk.path(f"/spend/{entry['id']}")
    await call(api, "PATCH", path, json={"version": 1, "note": "other secret"})
    await upload(api, mk, entry["id"])
    await call(api, "POST", f"{path}/void", json={"reason": "private reason"})
    await call(api, "GET", mk.path("/spend/export"))
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Marketing&limit=100"))
    actions = [e["action"] for e in log["items"]]
    assert sorted(actions) == sorted(
        ["Recorded spend", "Edited spend", "Added attachment", "Voided spend", "Exported spend"]
    )
    text_of_log = " ".join(e["detail"] for e in log["items"])
    assert "secret" not in text_of_log and "private reason" not in text_of_log
    assert "100.00" in text_of_log


async def test_each_endpoint_needs_its_permission(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads")
    path = mk.path(f"/spend/{entry['id']}")
    body = {"source_id": mk.src["Google Ads"], "spend_date": str(TODAY), "amount": "1.00"}
    for who in (VIEWER, PM, ADMIN):  # marketing:view
        assert (await call(api, "GET", mk.path("/summary"), who)).status_code == 200
        assert (await call(api, "GET", mk.path("/spend"), who)).status_code == 200
    assert (await call(api, "GET", mk.path("/summary"), SALES)).status_code == 403
    assert (await call(api, "GET", mk.path("/spend/export"), SALES)).status_code == 403
    assert (await call(api, "GET", path, SALES)).status_code == 403
    assert (await call(api, "GET", mk.path("/summary"), None)).status_code == 401
    # marketing:spend: the Viewer can read but not write
    key = {"Idempotency-Key": uuid.uuid4().hex}
    assert (
        await call(api, "POST", mk.path("/spend"), VIEWER, json=body, headers=key)
    ).status_code == 403
    assert (
        await call(api, "PATCH", path, VIEWER, json={"version": 1, "note": "x"})
    ).status_code == 403
    assert (
        await call(api, "POST", f"{path}/void", VIEWER, json={"reason": "no way"})
    ).status_code == 403
    assert (await upload(api, mk, entry["id"], who=VIEWER)).status_code == 403
    assert (
        await call(api, "POST", mk.path("/spend"), PM, json=body, headers=key)
    ).status_code == 201


async def test_another_organization_sees_nothing_and_gets_404(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    entry = await add_spend(api, mk, "Google Ads")
    made = await ok(await upload(api, mk, entry["id"]), 201)
    path = mk.path(f"/spend/{entry['id']}")
    await build(api, session, app_role, who=BETA, org_name="Beta Builders", code="beta")
    assert (await call(api, "GET", mk.path("/summary"), BETA)).status_code == 404
    assert (await call(api, "GET", mk.path("/spend"), BETA)).status_code == 404
    assert (await call(api, "GET", path, BETA)).status_code == 404
    assert (await call(api, "GET", f"{path}/attachments/{made['id']}", BETA)).status_code == 404
    assert (
        await call(api, "POST", f"{path}/void", BETA, json={"reason": "not yours"})
    ).status_code == 404
    assert (await upload(api, mk, entry["id"], who=BETA)).status_code == 404
    assert (await call(api, "GET", mk.path("/spend/export"), BETA)).status_code == 404


async def test_the_database_refuses_a_cross_organization_spend_link(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    other = await build(api, session, app_role, who=BETA, org_name="Beta Builders", code="beta")
    async with tamper(session, app_role):
        with pytest.raises(IntegrityError, match="fk_spend_entries_source_id_lead_sources"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "insert into spend_entries (organization_id, project_id, source_id, spend_date, amount, "
                        "origin, created_by_label) values (:o, :p, :s, current_date, 5, 'manual', 'x')"
                    ),
                    {"o": other.org, "p": other.project, "s": mk.src["Google Ads"]},
                )


async def test_rows_are_hidden_by_row_level_security(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await add_spend(api, mk, "Google Ads")
    await lead(session, app_role, mk, "Google Ads")
    other = await build(api, session, app_role, who=BETA, org_name="Beta Builders", code="beta")
    await add_spend(api, other, "Google Ads", who=BETA)
    async with superuser(session, app_role):
        assert await session.scalar(text("select count(*) from spend_entries")) == 2
    await call(
        api, "GET", other.path("/summary"), BETA
    )  # binds Beta's organization on this connection
    is_superuser = await session.scalar(
        text("select rolsuper from pg_roles where rolname = current_user")
    )
    for table in ("spend_entries", "lead_sources", "leads"):
        visible = await session.scalar(text(f"select count(*) from {table}"))  # noqa: S608
        total = {"spend_entries": 2, "lead_sources": 8, "leads": 1}[table]
        beta_rows = {"spend_entries": 1, "lead_sources": 4, "leads": 0}[table]
        assert visible == (total if is_superuser else beta_rows), table


async def test_the_database_enforces_the_spend_rules_itself(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    base = (
        "insert into spend_entries (organization_id, project_id, source_id, spend_date, amount, "
        "origin, created_by_label{extra}) values (:o, :p, :s, current_date, {amount}, '{origin}', 'x'{vals})"
    )
    cases = [
        (base.format(extra="", amount="0", origin="manual", vals=""), "ck_spend_entries_amount"),
        (
            base.format(extra="", amount="1000000001", origin="manual", vals=""),
            "ck_spend_entries_amount",
        ),
        (
            base.format(extra="", amount="5", origin="synced", vals=""),
            "ck_spend_entries_synced_needs_ref",
        ),
        (base.format(extra="", amount="5", origin="other", vals=""), "ck_spend_entries_origin"),
        (
            base.format(extra=", voided_at", amount="5", origin="manual", vals=", now()"),
            "ck_spend_entries_void_complete",
        ),
    ]
    async with tamper(session, app_role):
        for statement, constraint in cases:
            with pytest.raises(IntegrityError, match=constraint):
                async with session.begin_nested():
                    await session.execute(
                        text(statement), {"o": mk.org, "p": mk.project, "s": mk.src["Google Ads"]}
                    )


async def test_the_summary_runs_a_fixed_number_of_queries(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    await lead(session, app_role, mk, "Google Ads", count=3)
    counted: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        counted.append(statement)

    sync_engine = session.bind.engine.sync_engine  # type: ignore[union-attr]

    async def queries() -> int:
        counted.clear()
        event.listen(sync_engine, "before_cursor_execute", record)
        try:
            await ok(await call(api, "GET", mk.path("/summary")))
        finally:
            event.remove(sync_engine, "before_cursor_execute", record)
        return len(counted)

    few = await queries()
    async with tamper(session, app_role):
        await session.execute(
            text(
                "insert into lead_sources (organization_id, name, kind) "
                "select :o, 'Channel ' || g, 'offline' from generate_series(1, 40) g"
            ),
            {"o": mk.org},
        )
        await session.execute(
            text(
                "insert into leads (organization_id, project_id, lead_number, phone_e164, source_id) "
                "select :o, :p, 1000 + g, '+919' || lpad((1000 + g)::text, 9, '0'), "
                "(select id from lead_sources where organization_id = :o "
                "order by name limit 1 offset g % 40) from generate_series(1, 300) g"
            ),
            {"o": mk.org, "p": mk.project},
        )
    many = await queries()
    assert few == many
    assert len((await summary(api, mk))["rows"]) > 40


# --- direct links ----------------------------------------------------------------------------------


async def test_a_marketing_asset_gets_a_direct_link_in_the_bucket(
    fake_s3: str, api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    made = await ok(await upload_asset(api, mk, name="Brochure é.pdf"), 201)
    link = await ok(await call(api, "GET", mk.path(f"/assets/{made['id']}/link")))
    assert fake_s3 in link["url"] and "/marketing/" in link["url"]
    assert "response-content-disposition=inline" in link["url"]
    assert "response-content-disposition=attachment" in link["download_url"]
    assert link["content_type"] == "application/pdf" and link["file_name"] == "Brochure é.pdf"
    # The viewer permission is enough to look, as for the download.
    assert (
        await call(api, "GET", mk.path(f"/assets/{made['id']}/link"), VIEWER)
    ).status_code == 200


async def test_a_marketing_asset_link_is_refused_for_a_removed_or_unknown_asset(
    fake_s3: str, api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    made = await ok(await upload_asset(api, mk), 201)
    await ok(await call(api, "DELETE", mk.path(f"/assets/{made['id']}")), 204)
    gone = await call(api, "GET", mk.path(f"/assets/{made['id']}/link"))
    assert gone.status_code == 404
    unknown = await call(api, "GET", mk.path(f"/assets/{uuid.uuid4()}/link"))
    assert unknown.status_code == 404


async def test_without_a_bucket_a_marketing_asset_is_streamed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    mk = await build(api, session, app_role)
    made = await ok(await upload_asset(api, mk), 201)
    link = await ok(await call(api, "GET", mk.path(f"/assets/{made['id']}/link")))
    assert link["url"] is None
    assert (await call(api, "GET", mk.path(f"/assets/{made['id']}/file"))).content == PDF
