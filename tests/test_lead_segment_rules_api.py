# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Segment rules beyond "all of these": any of them, groups, leaving leads out, the new lead
fields, rules saved before groups existed, and campaign audiences built on such segments."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    SALES,
    api,
    call,
    ok,
    tamper,
    world,
)
from tests.test_lead_audiences_api import add_members, make_list, make_segment, members
from tests.test_leads_api import Setup, add, make_project, site  # noqa: F401  (fixtures)

CRORE = 10_000_000


async def lead(api: AsyncClient, site: Setup, n: int, who: str = ADMIN, **fields: Any) -> str:
    _, made = await add(api, site, phone=f"+91987650050{n}", who=who, **fields)
    return str(made["lead_id"])


async def count(api: AsyncClient, site: Setup, rules: dict[str, Any], who: str = ADMIN) -> int:
    path = site.path("/lead-segments/preview")
    return int((await ok(await call(api, "POST", path, who, json={"rules": rules})))["count"])


async def refused(api: AsyncClient, site: Setup, rules: Any) -> bool:
    path = site.path("/lead-segments/preview")
    return (await call(api, "POST", path, ADMIN, json={"rules": rules})).status_code == 422


async def buyers(api: AsyncClient, site: Setup) -> dict[str, str]:
    """hot_rich: Hot, 1.4 Cr, 3 BHK, Pune. hot_nri: Hot, NRI, Villa, Dubai. warm_rich: Warm, 2 Cr,
    immediate. cold: Cold, 2 BHK, Pune. blank: nothing set. lost: Hot, then Lost."""
    w = {
        "hot_rich": await lead(
            api, site, 1, rating="Hot", budget=14_000_000, property_types=["3 BHK"], city="Pune"
        ),
        "hot_nri": await lead(
            api, site, 2, rating="Hot", nri=True, property_types=["Villa"], city="Dubai"
        ),
        "warm_rich": await lead(
            api, site, 3, rating="Warm", budget=20_000_000, purchase_timeline="immediate"
        ),
        "cold": await lead(api, site, 4, rating="Cold", property_types=["2 BHK"], city="pune"),
        "blank": await lead(api, site, 5),
        "lost": await lead(api, site, 6, rating="Hot"),
    }
    await ok(
        await call(
            api, "POST", site.path("/leads/actions"), ADMIN,
            json={"action": "set_status", "lead_ids": [w["lost"]], "status": "Lost",
                  "lost_reason": "Bought elsewhere"},
        )
    )  # fmt: skip
    return w


def of(w: dict[str, str], *names: str) -> list[str]:
    return sorted(w[n] for n in names)


async def test_the_new_lead_fields_are_conditions(api: AsyncClient, site: Setup) -> None:
    w = await buyers(api, site)
    assert await count(api, site, {"property_types": ["3 BHK", "Villa"]}) == 2
    assert await count(api, site, {"purchase_timeline": ["immediate", "later"]}) == 1
    # Cities match ignoring case and surrounding spaces; one spelling of a city counts once.
    assert await count(api, site, {"cities": ["PUNE", " pune "]}) == 2
    assert await count(api, site, {"nri": "yes"}) == 1
    assert await count(api, site, {"nri": "no"}) == 5
    segment = await make_segment(api, site, {"cities": ["Pune", "pune", "Dubai"]}, "Cities")
    assert segment["rules"] == {"cities": ["Pune", "Dubai"]}
    assert await members(api, site, f"segment_id={segment['id']}") == of(
        w, "hot_rich", "hot_nri", "cold"
    )
    assert await refused(api, site, {"nri": "maybe"})
    assert await refused(api, site, {"property_types": ["Castle"]})


async def test_any_of_the_conditions(api: AsyncClient, site: Setup) -> None:
    w = await buyers(api, site)
    rules = {"match": "any", "rating": ["Hot"], "budget_min": CRORE}
    segment = await make_segment(api, site, rules, "Hot or rich")
    assert segment["rules"] == {"match": "any", "rating": ["Hot"], "budget_min": str(CRORE)}
    # hot_rich, hot_nri, lost (Hot) and warm_rich (2 Cr).
    expected = of(w, "hot_rich", "hot_nri", "warm_rich", "lost")
    assert await members(api, site, f"segment_id={segment['id']}") == expected
    assert segment["member_count"] == 4
    # A budget range is one condition, so "any" does not turn it into "either end".
    ranged = {"match": "any", "nri": "yes", "budget_min": CRORE, "budget_max": 15_000_000}
    assert await count(api, site, ranged) == 2  # hot_nri, hot_rich
    # "all" is the default and is not stored.
    both = await make_segment(api, site, {"match": "all", "rating": ["Hot"], "budget_min": CRORE})
    assert "match" not in both["rules"]
    assert await members(api, site, f"segment_id={both['id']}") == [w["hot_rich"]]


async def test_groups_add_a_term_each(api: AsyncClient, site: Setup) -> None:
    w = await buyers(api, site)
    # Hot, and (NRI or 3 BHK).
    rules = {
        "rating": ["Hot"],
        "groups": [{"match": "any", "nri": "yes", "property_types": ["3 BHK"]}],
    }
    segment = await make_segment(api, site, rules, "Hot and keen")
    assert segment["rules"] == rules
    assert await members(api, site, f"segment_id={segment['id']}") == of(w, "hot_rich", "hot_nri")
    # Any of: Warm, or (Pune and 2 BHK), or (Villa).
    either = {
        "match": "any",
        "rating": ["Warm"],
        "groups": [
            {"cities": ["Pune"], "property_types": ["2 BHK"]},
            {"property_types": ["Villa"]},
        ],
    }
    assert await count(api, site, either) == 3  # warm_rich, cold, hot_nri
    # Only groups: every group must hold when the top level is "all".
    only = {"groups": [{"rating": ["Hot"]}, {"match": "any", "cities": ["Dubai"], "nri": "yes"}]}
    assert await count(api, site, only) == 1  # hot_nri


async def test_leaving_leads_out(api: AsyncClient, site: Setup) -> None:
    w = await buyers(api, site)
    rules = {"rating": ["Hot"], "exclude": {"status": ["Lost", "Junk/Invalid"]}}
    segment = await make_segment(api, site, rules, "Hot, still open")
    assert await members(api, site, f"segment_id={segment['id']}") == of(w, "hot_rich", "hot_nri")
    # A lead with no rating or budget is not left out by a rule on that field.
    not_cold = {"exclude": {"match": "any", "rating": ["Cold"], "budget_min": 15_000_000}}
    kept = await make_segment(api, site, not_cold, "Not cold, not big")
    expected = of(w, "hot_rich", "hot_nri", "blank", "lost")
    assert await members(api, site, f"segment_id={kept['id']}") == expected
    # Any of (Hot, Pune), leaving out the lost one.
    mixed = {
        "match": "any",
        "rating": ["Hot"],
        "cities": ["pune"],
        "exclude": {"status": ["Lost"]},
    }
    assert await count(api, site, mixed) == 3  # hot_rich, hot_nri, cold


async def test_rules_are_checked(api: AsyncClient, site: Setup) -> None:
    group = {"rating": ["Hot"]}
    # Fifty owners and twenty long labels in each of five groups: more than a segment can store.
    many = {
        "owner_id": [str(uuid.uuid4()) for _ in range(50)],
        "labels": [f"{n:02d}".ljust(40, "x") for n in range(20)],
    }
    wrong: tuple[dict[str, Any], ...] = (
        {"match": "some", "rating": ["Hot"]},
        {"rating": ["Hot"], "groups": [{}]},  # an empty group
        {"rating": ["Hot"], "groups": [{"match": "any"}]},
        {"rating": ["Hot"], "groups": [{"groups": [group]}]},  # no nesting
        {"rating": ["Hot"], "groups": [group] * 6},  # at most five
        {"rating": ["Hot"], "exclude": {}},
        {"rating": ["Hot"], "exclude": {"exclude": group}},
        {"match": "any"},  # no condition at all
        {"groups": []},
        {"groups": [{"unassigned": True, "owner_id": [str(uuid.uuid4())]}]},
        {"exclude": {"budget_min": 2 * CRORE, "budget_max": CRORE}},
        {"cities": ["x" * 81]},
        {"groups": [many] * 5},
    )
    for rules in wrong:
        assert await refused(api, site, rules), rules
    # Empty values are dropped; a segment of "everyone but" is allowed.
    segment = await make_segment(
        api, site, {"groups": [], "status": [], "exclude": {"rating": ["Cold"], "match": "all"}}
    )
    assert segment["rules"] == {"exclude": {"rating": ["Cold"]}}


async def test_rules_saved_before_groups_read_the_same(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    w = await buyers(api, site)
    segment = await make_segment(api, site, {"rating": ["Hot"]})
    # Rules stored exactly as the first version of segments wrote them.
    old = '{"rating": ["Hot"], "budget_min": "10000000.00", "site_visit": "none"}'
    async with tamper(session, app_role):
        await session.execute(
            text("update lead_segments set rules = cast(:r as jsonb) where id = :i"),
            {"r": old, "i": segment["id"]},
        )
    again = await ok(await call(api, "GET", site.path(f"/lead-segments/{segment['id']}")))
    assert again["rules"] == {"rating": ["Hot"], "budget_min": "10000000.00", "site_visit": "none"}
    assert await members(api, site, f"segment_id={segment['id']}") == [w["hot_rich"]]


async def test_members_follow_what_the_caller_may_see(api: AsyncClient, site: Setup) -> None:
    mine = await lead(api, site, 1, who=SALES, city="Pune")
    await lead(api, site, 2, city="Pune", rating="Hot")
    rules = {"match": "any", "cities": ["Pune"], "rating": ["Hot"]}
    segment = await make_segment(api, site, rules, "Pune or hot")
    assert segment["member_count"] == 2
    assert await members(api, site, f"segment_id={segment['id']}", SALES) == [mine]


async def test_a_list_in_a_group_or_left_out_is_in_use(api: AsyncClient, site: Setup) -> None:
    w = await buyers(api, site)
    expo = await make_list(api, site)
    await add_members(api, site, expo["id"], [w["hot_rich"], w["cold"]])
    rules = {"rating": ["Hot"], "exclude": {"list_id": expo["id"]}}
    segment = await make_segment(api, site, rules, "Hot, not at the expo")
    assert await members(api, site, f"segment_id={segment['id']}") == of(w, "hot_nri", "lost")
    blocked = await call(api, "DELETE", site.path(f"/lead-lists/{expo['id']}"), ADMIN)
    assert blocked.status_code == 409
    grouped = await make_list(api, site, "Walk-ins")
    await make_segment(api, site, {"groups": [{"list_id": grouped["id"]}]}, "Walk-ins")
    blocked = await call(api, "DELETE", site.path(f"/lead-lists/{grouped['id']}"), ADMIN)
    assert blocked.status_code == 409
    # A list from another project is refused wherever it appears.
    other = Setup(await make_project(api, "elm"), site.source)
    elsewhere = await make_list(api, other)
    foreign: list[dict[str, Any]] = [
        {"rating": ["Hot"], "groups": [{"list_id": elsewhere["id"]}]},
        {"rating": ["Hot"], "exclude": {"list_id": elsewhere["id"]}},
    ]
    for rules in foreign:
        bad = await call(
            api, "POST", site.path("/lead-segments"), ADMIN, json={"name": "Bad", "rules": rules}
        )
        assert bad.status_code == 422


async def test_a_campaign_reaches_such_a_segment(api: AsyncClient, site: Setup) -> None:
    w = await buyers(api, site)
    rules = {
        "match": "any",
        "nri": "yes",
        "groups": [{"cities": ["Pune"], "property_types": ["3 BHK", "2 BHK"]}],
        "exclude": {"rating": ["Cold"]},
    }
    segment = await make_segment(api, site, rules, "NRI or Pune flats")
    assert segment["member_count"] == 2  # hot_nri; hot_rich (Pune, 3 BHK); not cold
    body = {
        "name": "NRI weekend",
        "kind": "engagement",
        "channels": ["whatsapp"],
        "audience": {"include_segments": [segment["id"]]},
    }
    made = await ok(await call(api, "POST", site.path("/lead-campaigns"), ADMIN, json=body), 201)
    assert made["audience_size"] == 2
    page = await ok(await call(api, "GET", site.path(f"/leads?limit=100&campaign_id={made['id']}")))
    assert sorted(r["id"] for r in page["items"]) == of(w, "hot_rich", "hot_nri")
    preview = await ok(
        await call(
            api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN,
            json={"include_segments": [segment["id"]]},
        )
    )  # fmt: skip
    assert (preview["total"], preview["sources"][0]["count"]) == (2, 2)
