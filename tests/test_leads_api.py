# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Leads: capture, duplicates, visibility, actions, merge, sources, round robin, intake, import,
export and tenancy. Each test runs as the superuser and as a plain role, where row level security
really applies.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.leads.intake import purge_intake_payloads
from app.modules.leads.repository import LeadRepository
from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    SALES2,
    VIEWER,
    api,
    call,
    ok,
    tamper,
    world,
)

PHONE = "+919876543210"


class Setup:
    def __init__(self, project: str, source: str) -> None:
        self.project, self.source = project, source

    def path(self, tail: str) -> str:
        return f"/projects/{self.project}{tail}"


async def make_project(api: AsyncClient, code: str = "cedar", who: str = ADMIN) -> str:
    project = await ok(
        await call(api, "POST", "/projects", who, json={"code": code, "name": code.title()}), 201
    )
    return str(project["id"])


async def make_source(api: AsyncClient, name: str = "Instagram", kind: str = "digital") -> str:
    source = await ok(
        await call(api, "POST", "/lead-sources", ADMIN, json={"name": name, "kind": kind}), 201
    )
    return str(source["id"])


@pytest.fixture
async def site(api: AsyncClient) -> Setup:
    return Setup(await make_project(api), await make_source(api))


async def add(
    api: AsyncClient, site: Setup, phone: str | None = PHONE, who: str = ADMIN, **extra: Any
) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {"source_id": site.source, "first_name": "Asha", **extra}
    if phone is not None:
        body["phone"] = phone
    response = await call(api, "POST", site.path("/leads"), who, json=body)
    assert response.status_code in (200, 201), response.text
    return response.status_code, response.json()


async def listing(api: AsyncClient, site: Setup, who: str = ADMIN, query: str = "") -> list[Any]:
    page = await ok(await call(api, "GET", site.path(f"/leads?limit=100{query}"), who))
    return list(page["items"])


# --- capture and duplicates ------------------------------------------------------------------------


async def test_a_lead_is_created_once_per_phone_per_project(api: AsyncClient, site: Setup) -> None:
    code, first = await add(api, site)
    assert code == 201
    assert first["outcome"] == "created"
    assert first["lead_number"] == "LD-000001"
    code, again = await add(api, site)
    assert code == 200
    assert again["outcome"] == "duplicate"
    assert again["lead_id"] == first["lead_id"]
    assert len(await listing(api, site)) == 1


async def test_the_same_phone_in_another_project_is_a_second_lead(
    api: AsyncClient, site: Setup
) -> None:
    other = Setup(await make_project(api, "elm"), site.source)
    _, first = await add(api, site)
    code, second = await add(api, other)
    assert code == 201
    assert second["lead_id"] != first["lead_id"]
    detail = await ok(await call(api, "GET", site.path(f"/leads/{first['lead_id']}")))
    assert [a["project_name"] for a in detail["also_enquired"]] == ["Elm"]


@pytest.mark.parametrize("variant", ["98765 43210", "+91 98765 43210", "09876543210", PHONE])
async def test_phone_variants_are_the_same_person(
    api: AsyncClient, site: Setup, variant: str
) -> None:
    _, first = await add(api, site)
    code, again = await add(api, site, phone=variant)
    assert code == 200
    assert again["lead_id"] == first["lead_id"]


async def test_an_email_match_with_a_different_phone_is_flagged_not_merged(
    api: AsyncClient, site: Setup
) -> None:
    _, first = await add(api, site, email="family@example.com")
    code, second = await add(api, site, phone="+919876500001", email="family@example.com")
    assert code == 201
    assert second["lead_id"] != first["lead_id"]
    detail = await ok(
        await call(
            api, "GET", site.path(f"/leads/{second['lead_id']}?include=duplicates,activities")
        )
    )
    assert [d["possible"] for d in detail["duplicates"]] == [True]
    assert detail["duplicates"][0]["other_lead_id"] == first["lead_id"]
    assert len(await listing(api, site)) == 2


async def test_first_touch_wins_and_the_repeat_is_logged(api: AsyncClient, site: Setup) -> None:
    google = await make_source(api, "Google Ads")
    _, first = await add(api, site)
    await call(
        api,
        "POST",
        site.path("/leads"),
        ADMIN,
        json={"source_id": google, "phone": PHONE, "campaign": "Diwali"},
    )
    detail = await ok(
        await call(api, "GET", site.path(f"/leads/{first['lead_id']}?include=duplicates"))
    )
    assert detail["source_name"] == "Instagram"
    assert [(d["source_name"], d["campaign"]) for d in detail["duplicates"]] == [
        ("Google Ads", "Diwali")
    ]


async def test_an_archived_lead_is_restored_when_the_person_enquires_again(
    api: AsyncClient, site: Setup
) -> None:
    _, first = await add(api, site)
    await ok(
        await call(
            api,
            "POST",
            site.path("/leads/actions"),
            ADMIN,
            json={"action": "archive", "lead_ids": [first["lead_id"]]},
        )
    )
    assert await listing(api, site) == []
    await add(api, site)
    assert [r["id"] for r in await listing(api, site)] == [first["lead_id"]]


async def test_a_simultaneous_arrival_takes_the_duplicate_path(
    api: AsyncClient, site: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check passes (no lead yet), then the insert loses the race: still one lead."""
    _, first = await add(api, site)
    original = LeadRepository.lead_by_phone
    calls = {"n": 0}

    async def blind_once(self: LeadRepository, project: uuid.UUID, phone: str) -> Any:
        calls["n"] += 1
        return None if calls["n"] == 1 else await original(self, project, phone)

    monkeypatch.setattr(LeadRepository, "lead_by_phone", blind_once)
    code, again = await add(api, site)
    assert code == 200
    assert again["lead_id"] == first["lead_id"]
    assert len(await listing(api, site)) == 1


async def test_a_lead_needs_a_phone_or_an_email(api: AsyncClient, site: Setup) -> None:
    response = await call(
        api, "POST", site.path("/leads"), ADMIN, json={"source_id": site.source, "first_name": "X"}
    )
    assert response.status_code == 422
    response = await call(
        api,
        "POST",
        site.path("/leads"),
        ADMIN,
        json={"source_id": site.source, "phone": "12"},
    )
    assert response.status_code == 422


async def test_unknown_fields_and_inactive_sources_are_refused(
    api: AsyncClient, site: Setup
) -> None:
    bad = await call(
        api,
        "POST",
        site.path("/leads"),
        ADMIN,
        json={"source_id": site.source, "phone": PHONE, "status": "Lost"},
    )
    assert bad.status_code == 422
    await ok(
        await call(api, "PATCH", f"/lead-sources/{site.source}", ADMIN, json={"is_active": False})
    )
    refused = await call(
        api, "POST", site.path("/leads"), ADMIN, json={"source_id": site.source, "phone": PHONE}
    )
    assert refused.status_code == 422


# --- visibility and permissions -------------------------------------------------------------------


async def test_a_viewer_with_only_sales_view_sees_own_and_created_leads(
    api: AsyncClient, site: Setup
) -> None:
    _, mine = await add(api, site, phone="+919876500010", who=SALES)
    _, theirs = await add(api, site, phone="+919876500011", who=ADMIN)
    assert [r["id"] for r in await listing(api, site, SALES)] == [mine["lead_id"]]
    assert len(await listing(api, site, PM)) == 2  # view_all
    missing = await call(api, "GET", site.path(f"/leads/{theirs['lead_id']}"), SALES)
    assert missing.status_code == 404
    stats = await ok(await call(api, "GET", site.path("/leads/stats?group_by=status"), SALES))
    assert stats["total"] == 1
    export = await call(api, "GET", site.path("/leads/export"), SALES)
    assert export.status_code == 403  # sales executives cannot export


async def test_permissions_per_endpoint(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site)
    lead_id = lead["lead_id"]
    checks = [
        ("GET", site.path("/leads"), VIEWER, 200),
        ("POST", site.path("/leads"), VIEWER, 403),
        ("PATCH", site.path(f"/leads/{lead_id}"), VIEWER, 403),
        ("GET", site.path("/leads/export"), PM, 200),
        ("GET", "/leads/stats", SALES, 403),
        ("GET", "/leads/stats", PM, 200),
        ("POST", "/lead-sources", SALES, 403),
        ("GET", "/lead-sources", VIEWER, 200),
        ("GET", site.path("/lead-sources/rules"), VIEWER, 200),
    ]
    for method, path, who, expected in checks:
        body = {"version": 1, "first_name": "Z"} if method == "PATCH" else {}
        if method == "POST":
            body = (
                {"name": "New"}
                if path == "/lead-sources"
                else {"source_id": site.source, "phone": "+919876500099"}
            )
        response = await call(api, method, path, who, json=body or None)
        assert response.status_code == expected, (method, path, who, response.text)


async def test_choosing_an_owner_needs_the_assign_permission(api: AsyncClient, site: Setup) -> None:
    me = await ok(await call(api, "GET", "/auth/me", SALES))
    forbidden = await call(
        api,
        "POST",
        site.path("/leads"),
        SALES,
        json={"source_id": site.source, "phone": PHONE, "owner_id": me["id"]},
    )
    assert forbidden.status_code == 403


# --- edit ------------------------------------------------------------------------------------------


async def test_edit_needs_the_current_version_and_never_changes_status_or_owner(
    api: AsyncClient, site: Setup
) -> None:
    _, lead = await add(api, site)
    path = site.path(f"/leads/{lead['lead_id']}")
    edited = await ok(
        await call(
            api, "PATCH", path, ADMIN, json={"version": 1, "company": "Acme", "rating": "Hot"}
        )
    )
    assert edited["version"] == 2
    assert edited["company"] == "Acme"
    assert edited["rating"] == "Hot"
    stale = await call(api, "PATCH", path, ADMIN, json={"version": 1, "company": "Other"})
    assert stale.status_code == 409
    for forbidden in ({"status": "Lost"}, {"owner_id": str(uuid.uuid4())}, {"archived_at": None}):
        refused = await call(api, "PATCH", path, ADMIN, json={"version": 2, **forbidden})
        assert refused.status_code == 422


async def test_changing_the_source_by_hand_is_logged_and_audited(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    google = await make_source(api, "Google Ads")
    _, lead = await add(api, site)
    path = site.path(f"/leads/{lead['lead_id']}")
    changed = await ok(
        await call(api, "PATCH", path + "", ADMIN, json={"version": 1, "source_id": google})
    )
    assert changed["source_name"] == "Google Ads"
    detail = await ok(await call(api, "GET", path + "?include=activities"))
    assert any(a["type"] == "source_change" for a in detail["activities"])
    async with tamper(session, app_role):
        actions = (
            (await session.execute(text("select action from audit_log where category = 'Leads'")))
            .scalars()
            .all()
        )
    assert "Changed lead source" in actions


async def test_editing_a_phone_onto_another_lead_is_a_conflict(
    api: AsyncClient, site: Setup
) -> None:
    await add(api, site)
    _, second = await add(api, site, phone="+919876500002")
    clash = await call(
        api,
        "PATCH",
        site.path(f"/leads/{second['lead_id']}"),
        ADMIN,
        json={"version": 1, "phone": PHONE},
    )
    assert clash.status_code == 409


# --- actions ---------------------------------------------------------------------------------------


async def act(api: AsyncClient, site: Setup, who: str = ADMIN, **body: Any) -> Any:
    return await call(api, "POST", site.path("/leads/actions"), who, json=body)


async def test_assign_in_bulk_skips_and_reports(api: AsyncClient, site: Setup) -> None:
    ids = [(await add(api, site, phone=f"+91987650001{i}"))[1]["lead_id"] for i in range(3)]
    sales = await ok(await call(api, "GET", "/auth/me", SALES))
    result = await ok(await act(api, site, action="assign", lead_ids=ids, owner_id=sales["id"]))
    assert result == {"changed": 3, "skipped": []}
    again = await ok(
        await act(
            api, site, action="assign", lead_ids=[*ids, str(uuid.uuid4())], owner_id=sales["id"]
        )
    )
    assert again["changed"] == 0
    assert sorted(s["reason"] for s in again["skipped"]) == [
        "Already has this owner.",
        "Already has this owner.",
        "Already has this owner.",
        "Lead not found.",
    ]
    assert len(await listing(api, site, SALES)) == 3  # they own them now
    refused = await act(api, site, SALES, action="assign", lead_ids=ids, owner_id=sales["id"])
    assert refused.status_code == 403
    nobody = await act(api, site, action="assign", lead_ids=ids, owner_id=str(uuid.uuid4()))
    assert nobody.status_code == 422


async def test_status_rules(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site)
    ids = [lead["lead_id"]]
    assert (
        await act(api, site, action="set_status", lead_ids=ids, status="Lost")
    ).status_code == 422
    assert (
        await act(api, site, action="set_status", lead_ids=ids, status="Converted to Opportunity")
    ).status_code == 422
    done = await ok(
        await act(api, site, action="set_status", lead_ids=ids, status="Lost", lost_reason="Budget")
    )
    assert done["changed"] == 1
    detail = await ok(await call(api, "GET", site.path(f"/leads/{ids[0]}?include=activities")))
    assert detail["status"] == "Lost"
    assert detail["lost_reason"] == "Budget"
    assert [a["detail"] for a in detail["activities"] if a["type"] == "status_change"] == [
        "Status: Not Contacted to Lost"
    ]
    reopened = await ok(await act(api, site, action="set_status", lead_ids=ids, status="Active"))
    assert reopened["changed"] == 1


async def test_a_converted_lead_cannot_be_set_back_by_an_edit_or_an_action(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    _, lead = await add(api, site)
    async with tamper(session, app_role):
        await session.execute(
            text("update leads set status = 'Converted to Opportunity' where id = :i"),
            {"i": lead["lead_id"]},
        )
    result = await ok(
        await act(api, site, action="set_status", lead_ids=[lead["lead_id"]], status="Active")
    )
    assert result["changed"] == 0
    assert result["skipped"][0]["reason"] == "Already converted to an opportunity."


async def test_archive_restore_and_anonymise(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site, email="asha@example.com", company="Acme")
    ids = [lead["lead_id"]]
    await ok(await act(api, site, action="archive", lead_ids=ids))
    assert await listing(api, site) == []
    assert len(await listing(api, site, query="&archived=true")) == 1
    await ok(await act(api, site, action="restore", lead_ids=ids))
    assert len(await listing(api, site)) == 1
    assert (await act(api, site, SALES, action="archive", lead_ids=ids)).status_code == 403

    done = await ok(await act(api, site, action="anonymise", lead_ids=ids))
    assert done["changed"] == 1
    detail = await ok(await call(api, "GET", site.path(f"/leads/{ids[0]}")))
    assert detail["anonymized"] is True
    assert (detail["first_name"], detail["email"], detail["phone"], detail["company"]) == (
        "",
        None,
        None,
        None,
    )
    assert detail["lead_number"] == lead["lead_number"]  # the row and its counts stay
    again = await ok(await act(api, site, action="anonymise", lead_ids=ids))
    assert again["skipped"][0]["reason"] == "The lead is anonymised."
    # The number is free for a new lead.
    code, fresh = await add(api, site)
    assert code == 201
    assert fresh["lead_id"] != ids[0]


async def test_favourites_are_per_user(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site, phone="+919876500020", who=SALES)
    ids = [lead["lead_id"]]
    await ok(await act(api, site, SALES, action="favourite", lead_ids=ids))
    assert (await listing(api, site, SALES))[0]["is_favourite"] is True
    assert (await listing(api, site, ADMIN))[0]["is_favourite"] is False
    await ok(await act(api, site, SALES, action="unfavourite", lead_ids=ids))
    assert (await listing(api, site, SALES))[0]["is_favourite"] is False


async def test_a_bulk_action_on_a_filter_changes_exactly_what_the_list_shows(
    api: AsyncClient, site: Setup
) -> None:
    google = await make_source(api, "Google Ads")
    for i in range(3):
        await add(api, site, phone=f"+91987650003{i}")
    for i in range(2):
        await call(
            api, "POST", site.path("/leads"), ADMIN,
            json={"source_id": google, "phone": f"+91987650004{i}"},
        )  # fmt: skip
    shown = {r["id"] for r in await listing(api, site, query=f"&source_id={google}")}
    result = await ok(await act(api, site, action="archive", filters={"source_id": [google]}))
    assert result["changed"] == len(shown) == 2
    left = {r["id"] for r in await listing(api, site)}
    assert not left & shown
    assert len(left) == 3


async def test_the_selection_must_be_sent_one_way(api: AsyncClient, site: Setup) -> None:
    assert (await act(api, site, action="archive")).status_code == 422
    both = await act(api, site, action="archive", lead_ids=[str(uuid.uuid4())], filters={})
    assert both.status_code == 422


# --- activities and merge -------------------------------------------------------------------------


async def test_notes_and_follow_ups(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site)
    path = site.path(f"/leads/{lead['lead_id']}/activities")
    note = await ok(
        await call(api, "POST", path, ADMIN, json={"type": "note", "detail": "Called back"}), 201
    )
    assert note["type"] == "note"
    assert note["actor_label"]
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    await ok(
        await call(
            api,
            "POST",
            path,
            ADMIN,
            json={"type": "follow_up", "detail": "Ring", "follow_up_at": past},
        ),
        201,
    )
    due = await listing(api, site, query="&follow_up_due=true")
    assert [r["id"] for r in due] == [lead["lead_id"]]
    assert (
        await call(api, "POST", path, ADMIN, json={"type": "follow_up", "detail": "x"})
    ).status_code == 422


async def _follow_up(
    api: AsyncClient, site: Setup, lead_id: str, detail: str, due: datetime
) -> dict[str, Any]:
    made: dict[str, Any] = await ok(
        await call(
            api,
            "POST",
            site.path(f"/leads/{lead_id}/activities"),
            ADMIN,
            json={"type": "follow_up", "detail": detail, "follow_up_at": due.isoformat()},
        ),
        201,
    )
    return made


async def _next_follow_up(api: AsyncClient, site: Setup, lead_id: str) -> str | None:
    detail = await ok(await call(api, "GET", site.path(f"/leads/{lead_id}"), ADMIN))
    return detail["next_follow_up_at"]  # type: ignore[no-any-return]


async def test_a_follow_up_keeps_its_own_due_time(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site)
    due = datetime.now(UTC) + timedelta(days=2)
    made = await _follow_up(api, site, lead["lead_id"], "Send brochure", due)
    assert made["follow_up_at"] is not None
    assert made["ref_id"] is None
    detail = await ok(
        await call(api, "GET", site.path(f"/leads/{lead['lead_id']}?include=activities"), ADMIN)
    )
    entry = next(a for a in detail["activities"] if a["id"] == made["id"])
    assert entry["follow_up_at"] == made["follow_up_at"]


async def test_completing_a_follow_up_adds_an_entry_and_moves_the_next_one(
    api: AsyncClient, site: Setup
) -> None:
    _, lead = await add(api, site)
    lead_id = lead["lead_id"]
    soon = datetime.now(UTC) + timedelta(days=1)
    later = datetime.now(UTC) + timedelta(days=5)
    first = await _follow_up(api, site, lead_id, "Ring", soon)
    await _follow_up(api, site, lead_id, "Visit", later)
    # The lead's next follow-up is the earliest one, not the newest.
    assert (await _next_follow_up(api, site, lead_id)) is not None
    before = await _next_follow_up(api, site, lead_id)
    assert before == first["follow_up_at"]

    done = await ok(
        await call(
            api,
            "POST",
            site.path(f"/leads/{lead_id}/activities/{first['id']}/complete"),
            ADMIN,
        )
    )
    assert done["type"] == "follow_up_done"
    assert done["ref_id"] == first["id"]
    assert done["detail"] == "Ring"
    # Now the other one is next, and the lead is not "due" for the completed one.
    after = await _next_follow_up(api, site, lead_id)
    assert after is not None
    assert after != before


async def test_completing_the_only_follow_up_clears_the_lead_s_next_one(
    api: AsyncClient, site: Setup
) -> None:
    _, lead = await add(api, site)
    lead_id = lead["lead_id"]
    past = datetime.now(UTC) - timedelta(hours=1)
    made = await _follow_up(api, site, lead_id, "Ring", past)
    assert [r["id"] for r in await listing(api, site, query="&follow_up_due=true")] == [lead_id]
    await ok(
        await call(
            api, "POST", site.path(f"/leads/{lead_id}/activities/{made['id']}/complete"), ADMIN
        )
    )
    assert await _next_follow_up(api, site, lead_id) is None
    assert await listing(api, site, query="&follow_up_due=true") == []


async def test_completing_twice_returns_the_first_completion(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site)
    lead_id = lead["lead_id"]
    made = await _follow_up(api, site, lead_id, "Ring", datetime.now(UTC) + timedelta(days=1))
    path = site.path(f"/leads/{lead_id}/activities/{made['id']}/complete")
    one = await ok(await call(api, "POST", path, ADMIN))
    two = await ok(await call(api, "POST", path, ADMIN))
    assert one["id"] == two["id"]
    detail = await ok(
        await call(api, "GET", site.path(f"/leads/{lead_id}?include=activities"), ADMIN)
    )
    assert [a["type"] for a in detail["activities"]].count("follow_up_done") == 1


async def test_only_a_follow_up_of_this_lead_can_be_completed(
    api: AsyncClient, site: Setup
) -> None:
    _, lead = await add(api, site)
    _, other = await add(api, site, phone="+919876500006", email="x@example.com")
    note = await ok(
        await call(
            api,
            "POST",
            site.path(f"/leads/{lead['lead_id']}/activities"),
            ADMIN,
            json={"type": "note", "detail": "hello"},
        ),
        201,
    )
    note_path = site.path(f"/leads/{lead['lead_id']}/activities/{note['id']}/complete")
    assert (await call(api, "POST", note_path, ADMIN)).status_code == 422
    made = await _follow_up(
        api, site, other["lead_id"], "Ring", datetime.now(UTC) + timedelta(days=1)
    )
    wrong_lead = site.path(f"/leads/{lead['lead_id']}/activities/{made['id']}/complete")
    assert (await call(api, "POST", wrong_lead, ADMIN)).status_code == 404
    missing = site.path(f"/leads/{lead['lead_id']}/activities/{uuid.uuid4()}/complete")
    assert (await call(api, "POST", missing, ADMIN)).status_code == 404


async def test_completing_a_follow_up_needs_the_right_to_edit(
    api: AsyncClient, site: Setup
) -> None:
    _, lead = await add(api, site)
    made = await _follow_up(
        api, site, lead["lead_id"], "Ring", datetime.now(UTC) + timedelta(days=1)
    )
    path = site.path(f"/leads/{lead['lead_id']}/activities/{made['id']}/complete")
    assert (await call(api, "POST", path, VIEWER)).status_code == 403


async def test_merge_keeps_one_lead_and_its_history(api: AsyncClient, site: Setup) -> None:
    _, keep = await add(api, site)
    _, drop = await add(api, site, phone="+919876500005", email="other@example.com")
    await call(
        api, "POST", site.path(f"/leads/{drop['lead_id']}/activities"), ADMIN,
        json={"type": "note", "detail": "Likes east facing"},
    )  # fmt: skip
    path = site.path(f"/leads/{keep['lead_id']}/merge")
    assert (
        await call(api, "POST", path, SALES, json={"duplicate_id": drop["lead_id"]})
    ).status_code == 403
    merged = await ok(await call(api, "POST", path, ADMIN, json={"duplicate_id": drop["lead_id"]}))
    assert merged["email"] == "other@example.com"  # filled from the merged lead
    details = [a["detail"] for a in merged["activities"]]
    assert "Likes east facing" in details
    assert any("Merged LD-" in d for d in details)
    assert [r["id"] for r in await listing(api, site)] == [keep["lead_id"]]
    # The merged row still resolves, and cannot be merged again.
    assert (await call(api, "GET", site.path(f"/leads/{drop['lead_id']}"))).status_code == 200
    again = await call(api, "POST", path, ADMIN, json={"duplicate_id": drop["lead_id"]})
    assert again.status_code == 409
    same = await call(api, "POST", path, ADMIN, json={"duplicate_id": keep["lead_id"]})
    assert same.status_code == 422


async def test_leads_of_different_projects_cannot_be_merged(api: AsyncClient, site: Setup) -> None:
    other = Setup(await make_project(api, "elm"), site.source)
    _, keep = await add(api, site)
    _, drop = await add(api, other)
    response = await call(
        api, "POST", site.path(f"/leads/{keep['lead_id']}/merge"), ADMIN,
        json={"duplicate_id": drop["lead_id"]},
    )  # fmt: skip
    assert response.status_code == 404


# --- sources ---------------------------------------------------------------------------------------


async def test_sources_and_sub_sources(api: AsyncClient, site: Setup) -> None:
    sub = await ok(
        await call(
            api, "POST", f"/lead-sources/{site.source}/sub-sources", ADMIN, json={"name": "Story"}
        ),
        201,
    )
    dup = await call(api, "POST", "/lead-sources", ADMIN, json={"name": "instagram"})
    assert dup.status_code == 409  # names are case-insensitive
    assert (
        await call(
            api, "POST", f"/lead-sources/{site.source}/sub-sources", ADMIN, json={"name": "STORY"}
        )
    ).status_code == 409
    first = await call(api, "GET", "/lead-sources", VIEWER)
    assert first.status_code == 200
    assert first.json()["items"][0]["sub_sources"][0]["name"] == "Story"
    tag = first.headers["etag"]
    same = await call(api, "GET", "/lead-sources", VIEWER, headers={"If-None-Match": tag})
    assert same.status_code == 304
    await ok(
        await call(
            api,
            "PATCH",
            f"/lead-sources/{site.source}/sub-sources/{sub['id']}",
            ADMIN,
            json={"is_active": False},
        )
    )
    changed = await call(api, "GET", "/lead-sources", VIEWER, headers={"If-None-Match": tag})
    assert changed.status_code == 200
    # A sub-source of another source is refused on a lead.
    google = await make_source(api, "Google Ads")
    wrong = await call(
        api, "POST", site.path("/leads"), ADMIN,
        json={"source_id": google, "phone": PHONE, "sub_source_id": sub["id"]},
    )  # fmt: skip
    assert wrong.status_code == 422


async def test_another_organizations_data_is_invisible(api: AsyncClient, site: Setup) -> None:
    _, lead = await add(api, site)
    assert (await call(api, "GET", site.path(f"/leads/{lead['lead_id']}"), BETA)).status_code == 404
    assert (await call(api, "GET", site.path("/leads"), BETA)).status_code == 404  # no such project
    beta_sources = await ok(await call(api, "GET", "/lead-sources", BETA))
    assert beta_sources["items"] == []
    patch = await call(
        api, "PATCH", f"/lead-sources/{site.source}", BETA, json={"is_active": False}
    )
    assert patch.status_code == 404


async def test_the_database_refuses_a_cross_organization_link(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    await call(api, "POST", "/lead-sources", BETA, json={"name": "Walk-in", "kind": "offline"})
    async with tamper(session, app_role):
        foreign = (
            await session.execute(text("select id from lead_sources where name = 'Walk-in'"))
        ).scalar_one()
        with pytest.raises(IntegrityError, match="fk_leads_source_id_lead_sources"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "insert into leads (organization_id, project_id, lead_number, source_id, created_via, phone_e164) "
                        "select organization_id, id, 99, :s, 'manual', '+919000000000' from projects where id = :p"
                    ),
                    {"s": foreign, "p": site.project},
                )


# --- round robin -----------------------------------------------------------------------------------


async def test_round_robin_spreads_evenly_and_skips_suspended_users(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    ids = []
    for who in (SALES, SALES2):
        ids.append((await ok(await call(api, "GET", "/auth/me", who)))["id"])
    rule = await ok(
        await call(
            api, "PUT", site.path(f"/lead-sources/rules/{site.source}"), ADMIN,
            json={"auto_assign": True, "user_ids": ids},
        )
    )  # fmt: skip
    assert rule["user_ids"] == ids
    for i in range(6):
        await add(api, site, phone=f"+91987650005{i}")
    owners = [r["owner_id"] for r in await listing(api, site)]
    assert sorted(owners) == sorted(ids * 3)

    async with tamper(session, app_role):
        await session.execute(
            text("update users set status = 'suspended' where id = :u"), {"u": ids[1]}
        )
    await add(api, site, phone="+919876500060")
    # created_at is the transaction's time, which is the same for the whole test, so find the lead
    # by its number instead of relying on list order.
    latest = next(r for r in await listing(api, site) if r["phone"] == "+919876500060")
    assert latest["owner_id"] == ids[0]
    rules = await ok(await call(api, "GET", site.path("/lead-sources/rules"), ADMIN))
    assert rules["rules"][0]["auto_assign"] is True


async def test_rules_reject_members_outside_the_organization(api: AsyncClient, site: Setup) -> None:
    response = await call(
        api, "PUT", site.path(f"/lead-sources/rules/{site.source}"), ADMIN,
        json={"auto_assign": True, "user_ids": [str(uuid.uuid4())]},
    )  # fmt: skip
    assert response.status_code == 422
    empty = await call(
        api, "PUT", site.path(f"/lead-sources/rules/{site.source}"), ADMIN,
        json={"auto_assign": True, "user_ids": []},
    )  # fmt: skip
    assert empty.status_code == 422


# --- stats and pagination ---------------------------------------------------------------------------


async def test_stats_group_by_and_the_organization_view(api: AsyncClient, site: Setup) -> None:
    google = await make_source(api, "Google Ads")
    other = Setup(await make_project(api, "elm"), site.source)
    await add(api, site, phone="+919876500070")
    await add(api, site, phone="+919876500071")
    await call(
        api,
        "POST",
        site.path("/leads"),
        ADMIN,
        json={"source_id": google, "phone": "+919876500072"},
    )
    await add(api, other, phone="+919876500073")
    by_source = await ok(await call(api, "GET", site.path("/leads/stats?group_by=source"), ADMIN))
    assert [(r["label"], r["count"]) for r in by_source["rows"]] == [
        ("Instagram", 2),
        ("Google Ads", 1),
    ]
    by_project = await ok(await call(api, "GET", "/leads/stats", ADMIN))
    assert sorted((r["label"], r["count"]) for r in by_project["rows"]) == [
        ("Cedar", 3),
        ("Elm", 1),
    ]
    assert by_project["total"] == 4
    for group in ("sub_source", "campaign", "status", "owner", "day"):
        assert (
            await call(api, "GET", site.path(f"/leads/stats?group_by={group}"), ADMIN)
        ).status_code == 200
    assert (
        await call(api, "GET", site.path("/leads/stats?group_by=nope"), ADMIN)
    ).status_code == 422


async def test_keyset_pagination_covers_every_lead_once(api: AsyncClient, site: Setup) -> None:
    created = [(await add(api, site, phone=f"+9198765100{i:02d}"))[1]["lead_id"] for i in range(25)]
    seen: list[str] = []
    cursor = ""
    while True:
        page = await ok(
            await call(api, "GET", site.path(f"/leads?limit=10&cursor={cursor}"), ADMIN)
        )
        seen += [r["id"] for r in page["items"]]
        if not page["next_cursor"]:
            break
        cursor = page["next_cursor"]
    assert sorted(seen) == sorted(created)
    assert len(set(seen)) == 25
    assert (await call(api, "GET", site.path("/leads?cursor=garbage"), ADMIN)).status_code == 422


async def test_search_matches_name_phone_and_email(api: AsyncClient, site: Setup) -> None:
    await add(api, site, first_name="Meera", last_name="Iyer", email="meera@example.com")
    await add(api, site, phone="+919876500081", first_name="Ravi")
    assert len(await listing(api, site, query="&q=meera")) == 1
    assert len(await listing(api, site, query="&q=98765")) == 2
    assert len(await listing(api, site, query="&q=100%25")) == 0  # wildcard is literal
    assert len(await listing(api, site, query="&q=" + "ravi")) == 1


async def test_listing_runs_a_fixed_number_of_queries(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    counted: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        counted.append(statement)

    sync_engine = session.bind.engine.sync_engine  # type: ignore[union-attr]

    async def queries() -> int:
        counted.clear()
        event.listen(sync_engine, "before_cursor_execute", record)
        try:
            await ok(await call(api, "GET", site.path("/leads?limit=100"), ADMIN))
        finally:
            event.remove(sync_engine, "before_cursor_execute", record)
        return len([s for s in counted if "FROM leads" in s])

    await add(api, site, phone="+919876500090")
    few = await queries()
    for i in range(30):
        await add(api, site, phone=f"+9198765002{i:02d}")
    assert await queries() == few


# --- privacy ---------------------------------------------------------------------------------------


async def test_no_phone_or_email_reaches_the_audit_log_or_activity_text(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    _, lead = await add(api, site, email="private.person@example.com")
    await ok(await act(api, site, action="archive", lead_ids=[lead["lead_id"]]))
    await ok(await act(api, site, action="restore", lead_ids=[lead["lead_id"]]))
    async with tamper(session, app_role):
        text_blobs = (
            (
                await session.execute(
                    text(
                        "select detail from audit_log union all select detail from lead_activities"
                    )
                )
            )
            .scalars()
            .all()
        )
    joined = " ".join(text_blobs)
    assert "9876543210" not in joined
    assert "private.person" not in joined


async def test_activities_cannot_be_changed_or_deleted(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    await add(api, site)
    async with tamper(session, app_role):
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin_nested():
                await session.execute(text("update lead_activities set detail = 'x'"))
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin_nested():
                await session.execute(text("delete from lead_activities"))


# --- export ----------------------------------------------------------------------------------------


async def test_export_is_filtered_audited_and_safe_for_spreadsheets(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    await add(api, site, first_name="=HYPERLINK(1)", phone="+919876500101")
    await add(api, site, first_name="Plain", phone="+919876500102")
    response = await call(api, "GET", site.path("/leads/export?q=plain"), PM)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    lines = response.text.strip().splitlines()
    assert lines[0].startswith("lead_number,first_name")
    assert len(lines) == 2
    everything = (await call(api, "GET", site.path("/leads/export"), PM)).text
    assert "'=HYPERLINK(1)" in everything
    assert ",=HYPERLINK" not in everything
    async with tamper(session, app_role):
        audited = (
            (
                await session.execute(
                    text(
                        "select detail from audit_log where action = 'Exported leads' order by created_at"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert audited == ["filters: q", "filters: none"]  # the filter names, never the search text


# --- import ----------------------------------------------------------------------------------------

CSV = (
    "Name,Mobile,Email,Source,Campaign\n"
    "Asha Rao,98765 43210,asha@example.com,Instagram,Diwali\n"
    "Ravi Kumar,9876500201,,Instagram,\n"
    "Asha Again,+91 98765 43210,,Instagram,Dhanteras\n"
)


async def upload(
    api: AsyncClient,
    site: Setup,
    body: str,
    who: str = ADMIN,
    query: str = "",
    ctype: str = "text/csv",
) -> Any:
    return await call(
        api,
        "POST",
        site.path(f"/leads/import{query}"),
        who,
        content=body.encode(),
        headers={"Content-Type": ctype},
    )


async def test_import_dry_run_writes_nothing_then_the_real_run_loads_everything(
    api: AsyncClient, site: Setup
) -> None:
    dry = await ok(await upload(api, site, CSV))
    assert (dry["dry_run"], dry["total_rows"], dry["created"], dry["duplicates"]) == (True, 3, 2, 1)
    assert await listing(api, site) == []
    done = await ok(await upload(api, site, CSV, query="?dry_run=false"))
    assert (done["status"], done["created"], done["duplicates"]) == ("completed", 2, 1)
    leads = await listing(api, site)
    assert len(leads) == 2
    report = await ok(await call(api, "GET", site.path(f"/leads/imports/{done['import_id']}")))
    assert report["created"] == 2
    assert report["status"] == "completed"
    asha = next(r for r in leads if r["first_name"] == "Asha")
    detail = await ok(await call(api, "GET", site.path(f"/leads/{asha['id']}?include=duplicates")))
    assert asha["campaign"] == "Diwali"
    assert detail["created_via"] == "import"
    assert [d["campaign"] for d in detail["duplicates"]] == ["Dhanteras"]


async def test_import_is_all_or_nothing_and_names_the_bad_rows(
    api: AsyncClient, site: Setup
) -> None:
    bad = (
        "Name,Mobile,Email,Source\n"
        "Good One,9876500301,,Instagram\n"
        "No Contact,,,Instagram\n"
        "Bad Source,9876500303,,Nowhere\n"
        "Bad Phone,12345,,Instagram\n"
    )
    dry = await ok(await upload(api, site, bad))
    assert [(e["row"], e["field"]) for e in dry["errors"]] == [
        (3, "phone"),
        (4, "source"),
        (5, "phone"),
    ]
    real = await ok(await upload(api, site, bad, query="?dry_run=false"))
    assert real["status"] == "failed"
    assert real["created"] == 0
    assert await listing(api, site) == []
    stored = await ok(await call(api, "GET", site.path(f"/leads/imports/{real['import_id']}")))
    assert len(stored["errors"]) == 3
    assert "9876500303" not in json.dumps(stored)  # never the cell value


async def test_import_limits_and_defaults(api: AsyncClient, site: Setup) -> None:
    assert (await upload(api, site, CSV, ctype="application/json")).status_code == 415
    assert (await upload(api, site, CSV, who=SALES)).status_code == 403
    assert (await upload(api, site, "")).status_code == 422
    assert (
        await upload(api, site, "Name,Notes\nA,b\n")
    ).status_code == 422  # no phone or email column
    many = "Mobile\n" + "\n".join(f"98765{i:05d}" for i in range(5001))
    too_many = await upload(api, site, many, query=f"?source_id={site.source}")
    assert too_many.status_code == 422
    assert "5000" in too_many.text
    no_source = await ok(await upload(api, site, "Mobile\n9876500401\n"))
    assert no_source["errors"][0]["field"] == "source"
    with_default = await ok(
        await upload(
            api, site, "Mobile\n9876500401\n", query=f"?dry_run=false&source_id={site.source}"
        )
    )
    assert with_default["created"] == 1


# --- intake ----------------------------------------------------------------------------------------


async def intake_key(
    api: AsyncClient, site: Setup, name: str = "Instagram production"
) -> dict[str, Any]:
    return dict(
        await ok(
            await call(
                api,
                "POST",
                site.path(f"/lead-sources/{site.source}/intake-keys"),
                ADMIN,
                json={"name": name},
            ),
            201,
        )
    )


async def post_intake(
    api: AsyncClient, key: str | None, body: Any, raw: bytes | None = None
) -> Any:
    api.cookies.clear()
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-Intake-Key"] = key
    return await api.post(
        "/api/v1/intake/leads",
        headers=headers,
        content=raw if raw is not None else json.dumps(body).encode(),
    )


async def test_intake_creates_a_lead_in_the_keys_project_and_source(
    api: AsyncClient, site: Setup
) -> None:
    key = await intake_key(api, site)
    assert key["key"].startswith("mlk_")
    assert key["key_prefix"] == key["key"][:12]
    response = await post_intake(
        api,
        key["key"],
        {"external_id": "ig-1", "name": "Meera Iyer", "phone": "98765 43210", "campaign": "Diwali"},
    )
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"outcome", "reference"}
    assert body["outcome"] == "created"
    assert "Meera" not in response.text
    assert "9876543210" not in response.text
    lead = (await listing(api, site))[0]
    assert (lead["source_name"], lead["campaign"], lead["first_name"], lead["last_name"]) == (
        "Instagram", "Diwali", "Meera", "Iyer",
    )  # fmt: skip
    detail = await ok(await call(api, "GET", site.path(f"/leads/{lead['id']}?include=activities")))
    assert detail["created_via"] == "intake"
    assert detail["activities"][-1]["actor_label"] == "intake:Instagram"


async def test_intake_is_idempotent_by_external_id_and_dedupes_by_phone(
    api: AsyncClient, site: Setup
) -> None:
    key = (await intake_key(api, site))["key"]
    first = await post_intake(api, key, {"external_id": "ig-1", "phone": PHONE})
    again = await post_intake(api, key, {"external_id": "ig-1", "phone": PHONE})
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == {"outcome": "duplicate", "reference": first.json()["reference"]}
    repeat = await post_intake(api, key, {"external_id": "ig-2", "phone": PHONE})
    assert repeat.status_code == 200
    assert repeat.json()["outcome"] == "duplicate"
    assert len(await listing(api, site)) == 1
    detail_id = (await listing(api, site))[0]["id"]
    detail = await ok(await call(api, "GET", site.path(f"/leads/{detail_id}?include=duplicates")))
    assert len(detail["duplicates"]) == 1  # the retry did nothing; the new arrival was logged


async def test_intake_authentication(api: AsyncClient, site: Setup) -> None:
    key = await intake_key(api, site)
    generic = [
        await post_intake(api, None, {"phone": PHONE}),
        await post_intake(api, "mlk_not-a-real-key", {"phone": PHONE}),
    ]
    await ok(
        await call(
            api, "DELETE", site.path(f"/lead-sources/{site.source}/intake-keys/{key['id']}"), ADMIN
        ),
        204,
    )
    generic.append(await post_intake(api, key["key"], {"phone": PHONE}))
    assert {r.status_code for r in generic} == {401}
    assert len({json.dumps(r.json()["error"]["message"]) for r in generic}) == 1
    assert await listing(api, site) == []
    # A key is no credential anywhere else.
    other = await api.get(
        f"/api/v1/projects/{site.project}/leads", headers={"X-Intake-Key": key["key"]}
    )
    assert other.status_code == 401


async def test_intake_keeps_rejected_calls_and_never_loses_a_reachable_lead(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    key = (await intake_key(api, site))["key"]
    assert (await post_intake(api, key, None, raw=b"not json")).status_code == 422
    assert (await post_intake(api, key, [1, 2])).status_code == 422
    assert (await post_intake(api, key, {"name": "No contact"})).status_code == 422
    assert (await post_intake(api, key, {"phone": PHONE, "project_id": "x"})).status_code == 422
    stale = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    assert (await post_intake(api, key, {"phone": PHONE, "received_at": stale})).status_code == 422
    # A bad phone with a good email is accepted: a reachable person is never dropped.
    saved = await post_intake(api, key, {"phone": "garbage", "email": "ok@example.com"})
    assert saved.status_code == 201
    unknown_sub = await post_intake(api, key, {"phone": PHONE, "sub_source": "Mystery"})
    assert unknown_sub.status_code == 201
    async with tamper(session, app_role):
        rows = (
            await session.execute(
                text(
                    "select outcome, payload is not null from lead_intake_events order by received_at"
                )
            )
        ).all()
    assert [r[0] for r in rows] == ["rejected"] * 5 + ["created", "created"]
    assert [r[1] for r in rows] == [False, False, True, True, True, True, True]
    status = await ok(await call(api, "GET", site.path("/lead-sources/rules"), ADMIN))
    assert status["intake_keys"][0]["rejected_last_7_days"] == 5
    assert status["intake_keys"][0]["last_used_at"] is not None
    assert "key_hash" not in json.dumps(status)
    assert "mlk_" in status["intake_keys"][0]["key_prefix"]


async def test_intake_refuses_an_oversized_payload_and_a_deactivated_source(
    api: AsyncClient, site: Setup
) -> None:
    key = (await intake_key(api, site))["key"]
    big = await post_intake(api, key, {"phone": PHONE, "message": "x" * 40_000})
    assert big.status_code == 413
    await ok(
        await call(api, "PATCH", f"/lead-sources/{site.source}", ADMIN, json={"is_active": False})
    )
    closed = await post_intake(api, key, {"phone": PHONE})
    assert closed.status_code == 422
    assert "not accepting" in closed.text


async def test_intake_is_rate_limited_per_key(
    api: AsyncClient, site: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "intake_rate_per_minute", 2)
    key = (await intake_key(api, site))["key"]
    codes = [
        (await post_intake(api, key, {"phone": f"+91987650090{i}"})).status_code for i in range(4)
    ]
    assert codes[:2] == [201, 201]
    assert codes[2:] == [429, 429]


async def test_wrong_keys_are_throttled_by_address(api: AsyncClient, site: Setup) -> None:
    codes = {
        (await post_intake(api, f"mlk_guess{i}", {"phone": PHONE})).status_code for i in range(25)
    }
    assert codes == {401, 429}


async def test_intake_payloads_are_purged_after_the_retention_period(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    key = (await intake_key(api, site))["key"]
    await post_intake(api, key, {"external_id": "old", "phone": PHONE})
    await post_intake(api, key, {"external_id": "new", "phone": "+919876500111"})
    async with tamper(session, app_role):
        await session.execute(
            text(
                "update lead_intake_events set received_at = now() - interval '91 days' where external_id = 'old'"
            )
        )
        removed = await purge_intake_payloads(session, days=90, batch=1)
        rows = (
            await session.execute(
                text(
                    "select external_id, payload is null from lead_intake_events order by external_id"
                )
            )
        ).all()
    assert removed == 1
    assert [tuple(r) for r in rows] == [("new", False), ("old", True)]  # the row stays


async def test_anonymising_a_lead_erases_its_intake_payload(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    key = (await intake_key(api, site))["key"]
    await post_intake(api, key, {"external_id": "a", "phone": PHONE, "name": "Meera"})
    lead = (await listing(api, site))[0]
    await ok(await act(api, site, action="anonymise", lead_ids=[lead["id"]]))
    async with tamper(session, app_role):
        payloads = (
            (await session.execute(text("select payload from lead_intake_events"))).scalars().all()
        )
    assert payloads == [None]


# --- the partner who brought a lead -------------------------------------------------------------


async def _partner(api: AsyncClient, name: str, n: int, who: str = ADMIN) -> str:
    made = await ok(
        await call(
            api, "POST", "/partners", who, json={"name": name, "phone_e164": f"+9198000000{n:02d}"}
        ),
        201,
    )
    return str(made["id"])


async def test_a_lead_can_name_the_partner_who_brought_it(api: AsyncClient, site: Setup) -> None:
    ravi = await _partner(api, "Ravi Kumar", 1)
    sita = await _partner(api, "Sita Rao", 2)
    _, made = await add(api, site, partner_id=ravi)
    path = site.path(f"/leads/{made['lead_id']}")
    detail = await ok(await call(api, "GET", path))
    assert detail["partner_id"] == ravi
    assert detail["partner_name"] == "Ravi Kumar"

    changed = await ok(
        await call(
            api, "PATCH", path, ADMIN, json={"version": detail["version"], "partner_id": sita}
        )
    )
    assert changed["partner_id"] == sita
    assert changed["partner_name"] == "Sita Rao"
    cleared = await ok(
        await call(
            api, "PATCH", path, ADMIN, json={"version": changed["version"], "partner_id": None}
        )
    )
    assert cleared["partner_id"] is None
    assert cleared["partner_name"] is None


async def test_the_lead_list_shows_the_partner_and_filters_by_it(
    api: AsyncClient, site: Setup
) -> None:
    ravi = await _partner(api, "Ravi Kumar", 1)
    sita = await _partner(api, "Sita Rao", 2)
    await add(api, site, partner_id=ravi)
    await add(api, site, phone="+919800000002", partner_id=sita)
    await add(api, site, phone="+919800000003")

    rows = await listing(api, site)
    by_phone = {r["phone"]: (r["partner_id"], r["partner_name"]) for r in rows}
    assert by_phone == {
        PHONE: (ravi, "Ravi Kumar"),
        "+919800000002": (sita, "Sita Rao"),
        "+919800000003": (None, None),
    }
    brought = await listing(api, site, query=f"&partner_id={ravi}")
    assert [r["phone"] for r in brought] == [PHONE]
    both = await listing(api, site, query=f"&partner_id={ravi}&partner_id={sita}")
    assert len(both) == 2


async def test_a_lead_cannot_name_a_partner_that_is_not_in_the_organization(
    api: AsyncClient, site: Setup
) -> None:
    elsewhere = await _partner(api, "Ravi Elsewhere", 3, who=BETA)
    for partner in (str(uuid.uuid4()), elsewhere):
        response = await call(
            api,
            "POST",
            site.path("/leads"),
            ADMIN,
            json={"source_id": site.source, "phone": PHONE, "partner_id": partner},
        )
        assert response.status_code == 422, response.text
    assert await listing(api, site) == []
