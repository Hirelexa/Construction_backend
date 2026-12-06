# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Lists and segments: duplicates, names, permissions, visibility, live segment membership, import
into a list, merge and tenancy. Each test runs as the superuser and as a plain role, where row level
security really applies.
"""

import uuid
from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    api,
    call,
    give_crm_role,
    ok,
    world,
)
from tests.test_leads_api import (  # noqa: F401  (fixtures)
    CSV,
    PHONE,
    Setup,
    add,
    make_project,
    site,
    upload,
)


async def make_list(
    api: AsyncClient, site: Setup, name: str = "November Expo", who: str = ADMIN
) -> dict[str, Any]:
    body = {"name": name, "category": "event", "description": "Stall 14"}
    return dict(await ok(await call(api, "POST", site.path("/lead-lists"), who, json=body), 201))


async def add_members(
    api: AsyncClient, site: Setup, list_id: str, ids: list[str], who: str = ADMIN
) -> dict[str, Any]:
    path = site.path(f"/lead-lists/{list_id}/members")
    return dict(await ok(await call(api, "POST", path, who, json={"lead_ids": ids})))


async def members(api: AsyncClient, site: Setup, query: str, who: str = ADMIN) -> list[str]:
    page = await ok(await call(api, "GET", site.path(f"/leads?limit=100&{query}"), who))
    return sorted(r["id"] for r in page["items"])


async def get_list(api: AsyncClient, site: Setup, list_id: str, who: str = ADMIN) -> Any:
    return await ok(await call(api, "GET", site.path(f"/lead-lists/{list_id}"), who))


async def three_leads(api: AsyncClient, site: Setup) -> list[str]:
    ids = []
    for n, (rating, labels) in enumerate([("Hot", ["NRI"]), ("Warm", []), ("Hot", [])], start=1):
        _, made = await add(api, site, phone=f"+91987650010{n}", rating=rating, labels=labels)
        ids.append(made["lead_id"])
    return ids


# --- lists: duplicates -------------------------------------------------------------------------------


async def test_a_lead_is_in_a_list_once(api: AsyncClient, site: Setup) -> None:
    a, b, _ = await three_leads(api, site)
    expo = await make_list(api, site)
    assert expo["member_count"] == 0
    # The same id twice in one request counts once.
    first = await add_members(api, site, expo["id"], [a, a, b])
    assert first == {"added": 2, "already_in_list": 0, "skipped": 0}
    # Adding again is reported, not doubled; an unknown id is skipped.
    again = await add_members(api, site, expo["id"], [a, str(uuid.uuid4())])
    assert again == {"added": 0, "already_in_list": 1, "skipped": 1}
    assert await members(api, site, f"list_id={expo['id']}") == sorted([a, b])
    assert (await get_list(api, site, expo["id"]))["member_count"] == 2
    page = await ok(await call(api, "GET", site.path("/lead-lists")))
    assert [(i["name"], i["member_count"]) for i in page["items"]] == [("November Expo", 2)]


async def test_a_lead_can_be_in_many_lists(api: AsyncClient, site: Setup) -> None:
    a, _, _ = await three_leads(api, site)
    expo = await make_list(api, site)
    vip = await make_list(api, site, "Premium Investors")
    await add_members(api, site, expo["id"], [a])
    await add_members(api, site, vip["id"], [a])
    assert await members(api, site, f"list_id={expo['id']}") == [a]
    assert await members(api, site, f"list_id={vip['id']}") == [a]
    # Still one lead in the leads list.
    assert len(await members(api, site, "")) == 3


async def test_list_names_are_unique_per_project_ignoring_case(
    api: AsyncClient, site: Setup
) -> None:
    await make_list(api, site)
    clash = await call(
        api, "POST", site.path("/lead-lists"), ADMIN,
        json={"name": "  november EXPO ", "category": "event"},
    )  # fmt: skip
    assert clash.status_code == 409
    assert clash.json()["error"]["message"] == "A list with this name already exists."
    other = Setup(await make_project(api, "elm"), site.source)
    await make_list(api, other)  # the same name in another project is fine
    vip = await make_list(api, site, "Premium Investors")
    rename = await call(
        api, "PATCH", site.path(f"/lead-lists/{vip['id']}"), ADMIN,
        json={"version": vip["version"], "name": "November Expo"},
    )  # fmt: skip
    assert rename.status_code == 409


async def test_a_stale_list_edit_is_refused(api: AsyncClient, site: Setup) -> None:
    expo = await make_list(api, site)
    path = site.path(f"/lead-lists/{expo['id']}")
    changed = await ok(
        await call(api, "PATCH", path, ADMIN, json={"version": 1, "category": "vip"})
    )
    assert (changed["category"], changed["version"]) == ("vip", 2)
    stale = await call(api, "PATCH", path, ADMIN, json={"version": 1, "name": "Late"})
    assert stale.status_code == 409


async def test_removing_members_and_deleting_a_list_keep_the_leads(
    api: AsyncClient, site: Setup
) -> None:
    a, b, c = await three_leads(api, site)
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b, c])
    path = site.path(f"/lead-lists/{expo['id']}/members/remove")
    removed = await ok(await call(api, "POST", path, ADMIN, json={"lead_ids": [a, a]}))
    assert removed == {"removed": 1}
    assert await members(api, site, f"list_id={expo['id']}") == sorted([b, c])
    gone = await call(api, "DELETE", site.path(f"/lead-lists/{expo['id']}"), ADMIN)
    assert gone.status_code == 204
    assert len(await members(api, site, "")) == 3
    assert (await call(api, "GET", site.path(f"/lead-lists/{expo['id']}"))).status_code == 404
    lost = await call(api, "GET", site.path(f"/leads?list_id={expo['id']}"))
    assert lost.status_code == 404


async def test_archived_leads_do_not_count(api: AsyncClient, site: Setup) -> None:
    a, b, _ = await three_leads(api, site)
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b])
    await ok(
        await call(
            api, "POST", site.path("/leads/actions"), ADMIN,
            json={"action": "archive", "lead_ids": [a]},
        )
    )  # fmt: skip
    assert (await get_list(api, site, expo["id"]))["member_count"] == 1
    # An archived lead cannot be added.
    vip = await make_list(api, site, "Premium Investors")
    assert (await add_members(api, site, vip["id"], [a]))["skipped"] == 1


# --- import and merge --------------------------------------------------------------------------------


async def test_import_into_a_list_matches_known_people_instead_of_creating_them(
    api: AsyncClient, site: Setup
) -> None:
    _, known = await add(api, site)  # Asha, already a lead before the expo
    expo = await make_list(api, site)
    query = f"?dry_run=false&list_id={expo['id']}"
    done = await ok(await upload(api, site, CSV, query=query))
    # Asha twice in the file and once in the database: one lead, one membership.
    assert (done["created"], done["duplicates"]) == (1, 2)
    assert (done["list_added"], done["list_already"]) == (2, 0)
    leads = await members(api, site, "")
    assert len(leads) == 2
    assert known["lead_id"] in leads
    assert await members(api, site, f"list_id={expo['id']}") == leads
    # The same file again adds nobody.
    again = await ok(await upload(api, site, CSV, query=query))
    assert (again["created"], again["list_added"], again["list_already"]) == (0, 0, 2)
    assert (await get_list(api, site, expo["id"]))["member_count"] == 2


async def test_import_into_a_missing_list_writes_nothing(api: AsyncClient, site: Setup) -> None:
    missing = await upload(api, site, CSV, query=f"?dry_run=false&list_id={uuid.uuid4()}")
    assert missing.status_code == 404
    assert await members(api, site, "") == []


async def test_merging_duplicates_keeps_one_membership(api: AsyncClient, site: Setup) -> None:
    _, keep = await add(api, site)
    _, drop = await add(api, site, phone="+919876500005")
    expo = await make_list(api, site)
    vip = await make_list(api, site, "Premium Investors")
    await add_members(api, site, expo["id"], [keep["lead_id"], drop["lead_id"]])
    await add_members(api, site, vip["id"], [drop["lead_id"]])
    path = site.path(f"/leads/{keep['lead_id']}/merge")
    await ok(await call(api, "POST", path, ADMIN, json={"duplicate_id": drop["lead_id"]}))
    assert await members(api, site, f"list_id={expo['id']}") == [keep["lead_id"]]
    assert (await get_list(api, site, expo["id"]))["member_count"] == 1
    assert await members(api, site, f"list_id={vip['id']}") == [keep["lead_id"]]


# --- segments ----------------------------------------------------------------------------------------


async def make_segment(
    api: AsyncClient, site: Setup, rules: dict[str, Any], name: str = "Hot leads"
) -> Any:
    body = {"name": name, "rules": rules}
    return await ok(await call(api, "POST", site.path("/lead-segments"), ADMIN, json=body), 201)


async def test_a_segment_follows_the_leads(api: AsyncClient, site: Setup) -> None:
    a, _, c = await three_leads(api, site)
    preview = site.path("/lead-segments/preview")
    count = await ok(await call(api, "POST", preview, ADMIN, json={"rules": {"rating": ["Hot"]}}))
    assert count == {"count": 2, "of_total": 3}
    hot = await make_segment(api, site, {"rating": ["Hot"], "status": []})
    assert hot["rules"] == {"rating": ["Hot"]}  # empty conditions are not stored
    assert hot["member_count"] == 2
    assert await members(api, site, f"segment_id={hot['id']}") == sorted([a, c])
    # A lead that cools down leaves the segment by itself.
    detail = await ok(await call(api, "GET", site.path(f"/leads/{c}")))
    await ok(
        await call(
            api, "PATCH", site.path(f"/leads/{c}"), ADMIN,
            json={"version": detail["version"], "rating": "Cold"},
        )
    )  # fmt: skip
    assert await members(api, site, f"segment_id={hot['id']}") == [a]
    again = await ok(await call(api, "GET", site.path(f"/lead-segments/{hot['id']}")))
    assert again["member_count"] == 1


async def test_segment_conditions_combine(api: AsyncClient, site: Setup) -> None:
    a, b, c = await three_leads(api, site)
    nri = await make_segment(api, site, {"rating": ["Hot"], "labels": ["NRI"]}, "Hot NRI")
    assert await members(api, site, f"segment_id={nri['id']}") == [a]
    either = await make_segment(api, site, {"rating": ["Hot", "Warm"]}, "Hot or warm")
    assert either["member_count"] == 3
    fresh = await make_segment(api, site, {"created_within_days": 7}, "This week")
    assert fresh["member_count"] == 3
    quiet = await make_segment(api, site, {"inactive_for_days": 30}, "Quiet a month")
    assert quiet["member_count"] == 0
    no_visit = await make_segment(api, site, {"site_visit": "none"}, "No visit yet")
    assert no_visit["member_count"] == 3
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [b, c])
    hot_expo = await make_segment(
        api, site, {"list_id": expo["id"], "rating": ["Hot"]}, "Hot from the expo"
    )
    assert await members(api, site, f"segment_id={hot_expo['id']}") == [c]
    # Segment filters combine with the leads list's own filters.
    assert await members(api, site, f"segment_id={either['id']}&rating=Warm") == [b]


async def test_segment_rules_are_checked(api: AsyncClient, site: Setup) -> None:
    path = site.path("/lead-segments")
    other = Setup(await make_project(api, "elm"), site.source)
    elsewhere = await make_list(api, other)
    for rules in (
        {},
        {"status": [], "unassigned": False},
        {"colour": ["red"]},
        {"unassigned": True, "owner_id": [str(uuid.uuid4())]},
        {"created_within_days": 0},
    ):
        bad = await call(api, "POST", path, ADMIN, json={"name": "Bad", "rules": rules})
        assert bad.status_code == 422, rules
    foreign = await call(
        api, "POST", path, ADMIN, json={"name": "Bad", "rules": {"list_id": elsewhere["id"]}}
    )
    assert foreign.status_code == 422
    await make_segment(api, site, {"rating": ["Hot"]})
    clash = await call(
        api, "POST", path, ADMIN, json={"name": "HOT LEADS", "rules": {"rating": ["Warm"]}}
    )
    assert clash.status_code == 409


async def test_a_list_used_by_a_segment_cannot_be_deleted(api: AsyncClient, site: Setup) -> None:
    expo = await make_list(api, site)
    segment = await make_segment(api, site, {"list_id": expo["id"]}, "From the expo")
    blocked = await call(api, "DELETE", site.path(f"/lead-lists/{expo['id']}"), ADMIN)
    assert blocked.status_code == 409
    assert "From the expo" in blocked.json()["error"]["message"]
    gone = await call(api, "DELETE", site.path(f"/lead-segments/{segment['id']}"), ADMIN)
    assert gone.status_code == 204
    assert (await call(api, "DELETE", site.path(f"/lead-lists/{expo['id']}"))).status_code == 204


async def test_a_segment_edit_needs_the_current_version(api: AsyncClient, site: Setup) -> None:
    hot = await make_segment(api, site, {"rating": ["Hot"]})
    path = site.path(f"/lead-segments/{hot['id']}")
    changed = await ok(
        await call(api, "PATCH", path, ADMIN, json={"version": 1, "rules": {"rating": ["Warm"]}})
    )
    assert (changed["rules"], changed["version"]) == ({"rating": ["Warm"]}, 2)
    stale = await call(api, "PATCH", path, ADMIN, json={"version": 1, "name": "Late"})
    assert stale.status_code == 409


# --- permissions, visibility and tenancy -----------------------------------------------------------


async def test_permissions(api: AsyncClient, site: Setup) -> None:
    a, _, _ = await three_leads(api, site)
    lists = site.path("/lead-lists")
    # Sales executives have no marketing access.
    assert (await call(api, "GET", lists, SALES)).status_code == 403
    # Viewers see lists and segments but cannot change them.
    assert (await call(api, "GET", lists, VIEWER)).status_code == 200
    body = {"name": "Viewer list", "category": "other"}
    assert (await call(api, "POST", lists, VIEWER, json=body)).status_code == 403
    preview = site.path("/lead-segments/preview")
    rules = {"rules": {"rating": ["Hot"]}}
    assert (await call(api, "POST", preview, VIEWER, json=rules)).status_code == 200
    # Project managers can.
    expo = await make_list(api, site, who=PM)
    assert (await add_members(api, site, expo["id"], [a], who=PM))["added"] == 1
    members_path = site.path(f"/lead-lists/{expo['id']}/members")
    denied = await call(api, "POST", members_path, VIEWER, json={"lead_ids": [a]})
    assert denied.status_code == 403


async def test_counts_follow_lead_visibility(api: AsyncClient, site: Setup) -> None:
    a, b, _ = await three_leads(api, site)
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [a, b])
    # A marketing executive owns none of these leads and may not see all leads.
    await give_crm_role(api, VIEWER, "marketing_executive")
    assert (await get_list(api, site, expo["id"], VIEWER))["member_count"] == 0
    await give_crm_role(api, VIEWER, "presales")  # sales access, but only their own leads
    assert await members(api, site, f"list_id={expo['id']}", VIEWER) == []
    assert (await get_list(api, site, expo["id"]))["member_count"] == 2


async def test_another_organization_sees_nothing(api: AsyncClient, site: Setup) -> None:
    expo = await make_list(api, site)
    hot = await make_segment(api, site, {"rating": ["Hot"]})
    assert (await call(api, "GET", site.path("/lead-lists"), BETA)).status_code == 404
    assert (await call(api, "GET", site.path(f"/lead-lists/{expo['id']}"), BETA)).status_code == 404
    path = site.path(f"/lead-segments/{hot['id']}")
    assert (await call(api, "GET", path, BETA)).status_code == 404
    own = await make_project(api, "birch", who=BETA)
    foreign = await call(api, "GET", f"/projects/{own}/lead-lists/{expo['id']}", BETA)
    assert foreign.status_code == 404
    assert (
        await call(api, "GET", f"/projects/{own}/leads?list_id={expo['id']}", BETA)
    ).status_code == 404


async def test_a_phone_is_still_one_lead_across_lists(api: AsyncClient, site: Setup) -> None:
    # Entering the same person again while building a list does not create a second lead.
    _, first = await add(api, site)
    _, again = await add(api, site, phone=PHONE)
    assert again["lead_id"] == first["lead_id"]
    expo = await make_list(api, site)
    result = await add_members(api, site, expo["id"], [first["lead_id"], again["lead_id"]])
    assert result == {"added": 1, "already_in_list": 0, "skipped": 0}


async def test_source_kind_label_filters_multi_list_segment_and_engagement_fields(
    api: AsyncClient, site: Setup
) -> None:
    offline = await ok(
        await call(
            api, "POST", "/lead-sources", ADMIN, json={"name": "Expo Stall", "kind": "offline"}
        ),
        201,
    )
    _, lead_a = await add(
        api, site, phone="+919876500201", source_id=offline["id"], labels=["VIP", "Physical"]
    )
    _, lead_b = await add(api, site, phone="+919876500202", labels=["DigitalOnly"])
    await ok(
        await call(
            api,
            "POST",
            site.path(f"/leads/{lead_a['lead_id']}/activities"),
            ADMIN,
            json={"type": "note", "detail": "Replied on WhatsApp for Sunday visit"},
        ),
        201,
    )

    assert await members(api, site, "source_kind=offline") == [lead_a["lead_id"]]
    assert await members(api, site, "label=VIP") == [lead_a["lead_id"]]

    rows = (await ok(await call(api, "GET", site.path("/leads?source_kind=offline"), ADMIN)))[
        "items"
    ]
    assert len(rows) == 1
    assert rows[0]["source_kind"] == "offline"
    assert rows[0]["latest_note"] == "Replied on WhatsApp for Sunday visit"
    assert rows[0]["email_replied"] is False

    l1 = await make_list(api, site, "Expo Batch 1")
    l2 = await make_list(api, site, "Expo Batch 2")
    await add_members(api, site, l1["id"], [lead_a["lead_id"]])
    await add_members(api, site, l2["id"], [lead_b["lead_id"]])
    combined = await make_segment(
        api,
        site,
        {"in_lists": [l1["id"], l2["id"]], "source_kind": ["offline"]},
        "Combined Physical",
    )
    assert await members(api, site, f"segment_id={combined['id']}") == [lead_a["lead_id"]]
    in_use = await call(api, "DELETE", site.path(f"/lead-lists/{l1['id']}"), ADMIN)
    assert in_use.status_code == 409
