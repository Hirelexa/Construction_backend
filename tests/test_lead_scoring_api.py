# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Lead scoring: the defaults, every factor, Lost and Junk at 0, the clamp, a project's own model
(save, preview, stale saves, reset), score conditions in the list, segments and campaigns,
permissions and tenancy. Each test runs as the superuser and as a plain role, where row level
security really applies."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.repository import score_factors
from app.modules.leads.schemas import ScoringWeights
from app.modules.leads.scoring import DEFAULT_WEIGHTS, LABELS
from tests.conftest import AppRole
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    VIEWER,
    api,
    call,
    ok,
    tamper,
    world,
)
from tests.test_lead_audiences_api import make_segment, members
from tests.test_leads_api import Setup, add, listing, make_project, site  # noqa: F401  (fixtures)

CRORE = 10_000_000
LAKH = 100_000


async def lead(api: AsyncClient, site: Setup, n: int, who: str = ADMIN, **fields: Any) -> str:
    _, made = await add(api, site, phone=f"+9198765007{n:02d}", who=who, **fields)
    return str(made["lead_id"])


async def set_status(api: AsyncClient, site: Setup, ids: list[str], status: str) -> None:
    body: dict[str, Any] = {"action": "set_status", "lead_ids": ids, "status": status}
    if status == "Lost":
        body["lost_reason"] = "Bought elsewhere"
    await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=body))


async def settle(
    session: AsyncSession,
    app_role: AppRole,
    site: Setup,
    *,
    recent: tuple[str, ...] = (),
    stale: tuple[str, ...] = (),
    visited: tuple[str, ...] = (),
) -> None:
    """Every lead of the project last active 10 days ago (neither recent nor inactive), except
    ``recent`` (active now) and ``stale`` (nothing for 31 days); ``visited`` had a site visit."""
    async with tamper(session, app_role):
        await session.execute(
            text("update leads set activity_at = now() - interval '10 days' where project_id = :p"),
            {"p": site.project},
        )
        for ids, change in (
            (recent, "activity_at = now()"),
            (stale, "activity_at = now() - interval '31 days'"),
            (visited, "site_visit_count = 1"),
        ):
            for lead_id in ids:
                await session.execute(
                    text(f"update leads set {change} where id = :i"),  # noqa: S608  (fixed text)
                    {"i": lead_id},
                )


async def scores(
    api: AsyncClient, site: Setup, who: str = ADMIN, query: str = ""
) -> dict[str, Any]:
    return {r["id"]: (r["score"], r["score_band"]) for r in await listing(api, site, who, query)}


async def why(api: AsyncClient, site: Setup, lead_id: str) -> list[tuple[str, int]]:
    detail = await ok(await call(api, "GET", site.path(f"/leads/{lead_id}")))
    return [(p["factor"], p["points"]) for p in detail["score_breakdown"]]


async def scoring(api: AsyncClient, site: Setup, who: str = ADMIN) -> Any:
    return await ok(await call(api, "GET", site.path("/lead-scoring"), who))


async def save(
    api: AsyncClient,
    site: Setup,
    version: int,
    who: str = ADMIN,
    high_from: int = 70,
    medium_from: int = 40,
    **weights: Any,
) -> Any:
    body = {
        "weights": {**DEFAULT_WEIGHTS, **weights},
        "high_from": high_from,
        "medium_from": medium_from,
        "version": version,
    }
    return await call(api, "PUT", site.path("/lead-scoring"), who, json=body)


def test_every_factor_has_a_default_a_label_a_condition_and_a_field() -> None:
    names = list(DEFAULT_WEIGHTS)
    assert names == list(LABELS) == list(score_factors()) == list(ScoringWeights.model_fields)
    assert all(-50 <= points <= 50 for points in DEFAULT_WEIGHTS.values())


# --- the defaults and each factor ------------------------------------------------------------------


async def test_the_defaults_apply_until_a_model_is_saved(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    hot = await lead(api, site, 1, rating="Hot", qualification_status="Qualified")
    await lead(api, site, 2)
    await settle(session, app_role, site, recent=(hot,))
    got = await scoring(api, site)
    assert got["weights"] == DEFAULT_WEIGHTS
    assert (got["high_from"], got["medium_from"]) == (70, 40)
    assert (got["is_default"], got["version"]) == (True, 0)
    assert (got["updated_at"], got["updated_by_name"]) == (None, None)
    # Hot 30 + Qualified 20 + recent activity 10 = 60: Medium. The blank lead scores 0: Low.
    assert got["distribution"] == {"high": 0, "medium": 1, "low": 1}
    assert (await scores(api, site))[hot] == (60, "Medium")


async def test_each_factor_gives_its_points(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    w = {
        "blank": await lead(api, site, 1),
        "hot": await lead(api, site, 2, rating="Hot"),
        "warm": await lead(api, site, 3, rating="Warm"),
        "cold": await lead(api, site, 4, rating="Cold"),
        "hold": await lead(api, site, 5, rating="Hold"),
        "qualified": await lead(api, site, 6, qualification_status="Qualified"),
        "crore": await lead(api, site, 7, budget=CRORE),
        "rich": await lead(api, site, 8, budget=14 * CRORE // 10),
        "fifty_lakh": await lead(api, site, 9, budget=50 * LAKH),
        "under_crore": await lead(api, site, 10, budget=99 * LAKH),
        "modest": await lead(api, site, 11, budget=20 * LAKH),
        "immediate": await lead(api, site, 12, purchase_timeline="immediate"),
        "days_30": await lead(api, site, 13, purchase_timeline="30_days"),
        "days_90": await lead(api, site, 14, purchase_timeline="90_days"),
        "months_6": await lead(api, site, 15, purchase_timeline="6_months"),
        "later": await lead(api, site, 16, purchase_timeline="later"),
        "typed": await lead(api, site, 17, property_types=["2 BHK", "Villa"]),
        "visited": await lead(api, site, 18),
        "interested": await lead(api, site, 19),
        "callback": await lead(api, site, 20),
        "active": await lead(api, site, 21),
        "recent": await lead(api, site, 22),
        "stale": await lead(api, site, 23, rating="Hot"),
        "replied": await lead(api, site, 24),
    }
    await set_status(api, site, [w["interested"]], "Interested")
    await set_status(api, site, [w["callback"]], "Requested Callback")
    await set_status(api, site, [w["active"]], "Active")
    detail = await ok(await call(api, "GET", site.path(f"/leads/{w['replied']}")))
    path = site.path(f"/leads/{w['replied']}")
    body = {"version": detail["version"], "email_replied": True}
    await ok(await call(api, "PATCH", path, ADMIN, json=body))
    await settle(
        session, app_role, site, recent=(w["recent"],), stale=(w["stale"],), visited=(w["visited"],)
    )
    expected = {
        "blank": 0, "hot": 30, "warm": 15, "cold": 0, "hold": 0, "qualified": 20, "crore": 15,
        "rich": 15, "fifty_lakh": 10, "under_crore": 10, "modest": 5, "immediate": 20,
        "days_30": 15, "days_90": 10, "months_6": 5, "later": 0, "typed": 5, "visited": 20,
        "interested": 10, "callback": 10, "active": 5, "recent": 10, "stale": 20, "replied": 5,
    }  # fmt: skip
    got = await scores(api, site)
    assert {name: got[lead_id][0] for name, lead_id in w.items()} == expected
    assert await why(api, site, w["blank"]) == []
    assert await why(api, site, w["stale"]) == [("rating_hot", 30), ("inactive_30_days", -10)]
    assert await why(api, site, w["callback"]) == [("status_interested", 10)]
    detail = await ok(await call(api, "GET", site.path(f"/leads/{w['rich']}")))
    assert detail["score_breakdown"] == [
        {"factor": "budget_1cr_plus", "label": "Budget ₹1 Cr or more", "points": 15}
    ]
    assert (detail["score"], detail["score_band"]) == (15, "Low")


async def test_lost_and_junk_leads_always_score_0(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    fields: dict[str, Any] = {
        "rating": "Hot",
        "qualification_status": "Qualified",
        "budget": 2 * CRORE,
    }
    lost = await lead(api, site, 1, **fields)
    junk = await lead(api, site, 2, **fields)
    kept = await lead(api, site, 3, **fields)
    await set_status(api, site, [lost], "Lost")
    await set_status(api, site, [junk], "Junk/Invalid")
    await settle(session, app_role, site, recent=(lost, junk, kept))
    got = await scores(api, site)
    assert got[lost] == got[junk] == (0, "Low")
    assert got[kept] == (75, "High")  # 30 + 20 + 15 + 10
    detail = await ok(await call(api, "GET", site.path(f"/leads/{lost}")))
    assert detail["score_breakdown"] == [
        {"factor": "closed", "label": "Lost leads always score 0", "points": 0}
    ]
    assert await why(api, site, junk) == [("closed", 0)]


async def test_the_score_stays_between_0_and_100(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    everything = await lead(
        api, site, 1, rating="Hot", qualification_status="Qualified", budget=2 * CRORE,
        purchase_timeline="immediate", property_types=["3 BHK"],
    )  # fmt: skip
    nothing = await lead(api, site, 2)
    await set_status(api, site, [everything], "Interested")
    await settle(
        session, app_role, site, recent=(everything,), stale=(nothing,), visited=(everything,)
    )
    got = await scores(api, site)
    # 30 + 20 + 15 + 20 + 5 + 20 + 10 + 10 = 130 points; no activity for 31 days is -10.
    assert got[everything] == (100, "High")
    assert got[nothing] == (0, "Low")
    lines = await why(api, site, everything)
    assert lines[-1] == ("cap", -30)
    assert sum(points for _, points in lines) == 100
    assert await why(api, site, nothing) == [("inactive_30_days", -10), ("floor", 10)]


# --- a project's own model ----------------------------------------------------------------------------


async def test_custom_weights_change_scores_and_bands(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    hot = await lead(api, site, 1, rating="Hot")
    warm = await lead(api, site, 2, rating="Warm")
    blank = await lead(api, site, 3)
    await settle(session, app_role, site)
    assert await scores(api, site) == {hot: (30, "Low"), warm: (15, "Low"), blank: (0, "Low")}
    saved = await ok(
        await save(api, site, 0, high_from=50, medium_from=20, rating_hot=50, rating_warm=25)
    )
    assert saved["weights"]["rating_hot"] == 50
    assert (saved["is_default"], saved["version"]) == (False, 1)
    assert (saved["high_from"], saved["medium_from"]) == (50, 20)
    assert saved["updated_by_name"] == "Admin Person"
    assert saved["updated_at"] is not None
    assert saved["distribution"] == {"high": 1, "medium": 1, "low": 1}
    assert await scores(api, site) == {hot: (50, "High"), warm: (25, "Medium"), blank: (0, "Low")}
    assert await why(api, site, warm) == [("rating_warm", 25)]
    again = await scoring(api, site)
    assert {k: again[k] for k in ("version", "is_default", "weights")} == {
        k: saved[k] for k in ("version", "is_default", "weights")
    }
    # Another project of the organization keeps the defaults.
    other = Setup(await make_project(api, "maple"), site.source)
    assert (await scoring(api, other))["is_default"] is True


async def test_a_preview_saves_nothing(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    hot = await lead(api, site, 1, rating="Hot")
    await lead(api, site, 2, rating="Warm")
    await settle(session, app_role, site)
    proposed = {
        "weights": {**DEFAULT_WEIGHTS, "rating_hot": 50},
        "high_from": 45,
        "medium_from": 10,
    }
    preview = await ok(await call(api, "POST", site.path("/lead-scoring/preview"), json=proposed))
    assert preview == {"high": 1, "medium": 1, "low": 0}
    got = await scoring(api, site)
    assert (got["is_default"], got["version"], got["weights"]) == (True, 0, DEFAULT_WEIGHTS)
    assert got["distribution"] == {"high": 0, "medium": 0, "low": 2}
    assert (await scores(api, site))[hot] == (30, "Low")
    # A preview is checked like a save.
    bad = {**proposed, "medium_from": 45}
    assert (
        await call(api, "POST", site.path("/lead-scoring/preview"), json=bad)
    ).status_code == 422


async def test_a_stale_or_invalid_save_changes_nothing(api: AsyncClient, site: Setup) -> None:
    first = await ok(await save(api, site, 0, rating_hot=40))
    assert first["version"] == 1
    # Someone else saved meanwhile: saving over the defaults again is stale.
    stale = await save(api, site, 0, rating_hot=10)
    assert stale.status_code == 409, stale.text
    assert "changed the scoring" in stale.json()["error"]["message"]
    assert (await save(api, site, 7, rating_hot=10)).status_code == 409
    second = await ok(await save(api, site, 1, rating_hot=45))
    assert (second["version"], second["weights"]["rating_hot"]) == (2, 45)
    missing = {k: v for k, v in DEFAULT_WEIGHTS.items() if k != "email_replied"}
    for body in (
        {"weights": missing, "high_from": 70, "medium_from": 40, "version": 2},
        {"weights": {**DEFAULT_WEIGHTS, "age": 5}, "high_from": 70, "medium_from": 40, "version": 2},
        {"weights": {**DEFAULT_WEIGHTS, "rating_hot": 51}, "high_from": 70, "medium_from": 40,
         "version": 2},
        {"weights": {**DEFAULT_WEIGHTS, "rating_hot": "30"}, "high_from": 70, "medium_from": 40,
         "version": 2},
        {"weights": {**DEFAULT_WEIGHTS, "rating_hot": 30.5}, "high_from": 70, "medium_from": 40,
         "version": 2},
        {"weights": DEFAULT_WEIGHTS, "high_from": 40, "medium_from": 40, "version": 2},
        {"weights": DEFAULT_WEIGHTS, "high_from": 101, "medium_from": 40, "version": 2},
        {"weights": DEFAULT_WEIGHTS, "high_from": 70, "medium_from": 0, "version": 2},
        {"weights": DEFAULT_WEIGHTS, "high_from": 70, "medium_from": 40},
    ):  # fmt: skip
        response = await call(api, "PUT", site.path("/lead-scoring"), ADMIN, json=body)
        assert response.status_code == 422, body
    got = await scoring(api, site)
    assert (got["version"], got["weights"]["rating_hot"]) == (2, 45)


async def test_reset_goes_back_to_the_defaults(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    hot = await lead(api, site, 1, rating="Hot")
    await settle(session, app_role, site)
    await ok(await save(api, site, 0, rating_hot=50, high_from=50))
    assert (await scores(api, site))[hot] == (50, "High")
    reset = await ok(await call(api, "DELETE", site.path("/lead-scoring")))
    assert (reset["is_default"], reset["version"], reset["weights"]) == (True, 2, DEFAULT_WEIGHTS)
    assert (reset["high_from"], reset["medium_from"]) == (70, 40)
    assert reset["distribution"] == {"high": 0, "medium": 0, "low": 1}
    assert (await scores(api, site))[hot] == (30, "Low")
    # Resetting the defaults again changes nothing.
    assert (await ok(await call(api, "DELETE", site.path("/lead-scoring"))))["version"] == 2
    # A page opened before the reset still holds version 1: its save is refused, not applied.
    assert (await save(api, site, 1)).status_code == 409
    assert (await ok(await save(api, site, 2)))["version"] == 3


# --- the score as a condition ------------------------------------------------------------------------


async def scored_leads(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> dict[str, str]:
    """With the defaults, none of them active lately: high 75 (Hot, Qualified, 30 days, 60 L),
    mid 40 (Hot, 5+ BHK, Active), low 15 (Warm), nri 0 (NRI), lost 0 (Hot, but Lost)."""
    w = {
        "high": await lead(
            api, site, 1, rating="Hot", qualification_status="Qualified",
            purchase_timeline="30_days", budget=60 * LAKH,
        ),  # 30 + 20 + 15 + 10 = 75
        "mid": await lead(api, site, 2, rating="Hot", property_types=["5+ BHK"]),  # 35, +5 Active
        "low": await lead(api, site, 3, rating="Warm"),  # 15
        "nri": await lead(api, site, 4, nri=True),  # 0
        "lost": await lead(api, site, 5, rating="Hot"),  # 0
    }  # fmt: skip
    await set_status(api, site, [w["mid"]], "Active")
    await set_status(api, site, [w["lost"]], "Lost")
    await settle(session, app_role, site)
    got = await scores(api, site)
    assert {name: got[i][0] for name, i in w.items()} == {
        "high": 75, "mid": 40, "low": 15, "nri": 0, "lost": 0,
    }  # fmt: skip
    return w


def of(w: dict[str, str], *names: str) -> list[str]:
    return sorted(w[n] for n in names)


async def count(api: AsyncClient, site: Setup, rules: dict[str, Any]) -> int:
    path = site.path("/lead-segments/preview")
    return int((await ok(await call(api, "POST", path, ADMIN, json={"rules": rules})))["count"])


async def test_the_list_filters_on_the_score(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    w = await scored_leads(api, site, session, app_role)
    assert sorted(await scores(api, site, query="&score_min=40")) == of(w, "high", "mid")
    assert sorted(await scores(api, site, query="&score_max=15")) == of(w, "low", "nri", "lost")
    between = await scores(api, site, query="&score_min=15&score_max=40")
    assert sorted(between) == of(w, "mid", "low")
    assert (await call(api, "GET", site.path("/leads?score_min=101"))).status_code == 422
    stats = await ok(await call(api, "GET", site.path("/leads/stats?score_min=40")))
    assert stats["total"] == 2
    # Across projects a score means nothing: each project has its own model.
    refused = await call(api, "GET", "/leads/stats?score_min=40")
    assert refused.status_code == 422, refused.text
    # "Everything on this filter" selects what the list showed.
    body = {"action": "favourite", "filters": {"score_min": 70}}
    done = await ok(await call(api, "POST", site.path("/leads/actions"), ADMIN, json=body))
    assert done["changed"] == 1


async def test_segments_use_the_score_everywhere(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    w = await scored_leads(api, site, session, app_role)
    assert await count(api, site, {"score_min": 70}) == 1
    assert await count(api, site, {"score_min": 15, "score_max": 40}) == 2
    segment = await make_segment(api, site, {"score_min": 40}, "Promising")
    assert segment["rules"] == {"score_min": 40}
    assert segment["member_count"] == 2
    assert await members(api, site, f"segment_id={segment['id']}") == of(w, "high", "mid")
    # In a group, left out, and under "any" (a score range is one condition there).
    grouped = {"rating": ["Hot"], "groups": [{"match": "any", "score_min": 70, "nri": "yes"}]}
    assert await count(api, site, grouped) == 1  # high
    assert await count(api, site, {"rating": ["Hot"], "exclude": {"score_max": 39}}) == 2
    assert await count(api, site, {"match": "any", "score_min": 70, "nri": "yes"}) == 2
    ranged = {"match": "any", "nri": "yes", "score_min": 10, "score_max": 20}
    assert await count(api, site, ranged) == 2  # nri, low
    left_out = {"exclude": {"match": "any", "score_min": 70, "rating": ["Warm"]}}
    assert await count(api, site, left_out) == 3  # mid, nri, lost
    # The score is worked out when read: a new model moves the members at once.
    await ok(await save(api, site, 0, rating_warm=40))
    assert await members(api, site, f"segment_id={segment['id']}") == of(w, "high", "mid", "low")
    # Checked like a budget range.
    for rules in ({"score_min": 50, "score_max": 40}, {"score_min": 101}, {"score_max": -1}):
        path = site.path("/lead-segments/preview")
        response = await call(api, "POST", path, ADMIN, json={"rules": rules})
        assert response.status_code == 422, rules


async def test_campaign_audiences_see_the_score(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    w = await scored_leads(api, site, session, app_role)
    segment = await make_segment(api, site, {"score_min": 15}, "Warm and up")
    body = {"include_segments": [segment["id"]]}
    preview = await ok(
        await call(api, "POST", site.path("/lead-campaigns/audience-preview"), ADMIN, json=body)
    )
    assert preview["total"] == 3
    made = await ok(
        await call(
            api, "POST", site.path("/lead-campaigns"), ADMIN,
            json={"name": "Hot push", "kind": "engagement", "channels": ["whatsapp"],
                  "audience": body},
        ),
        201,
    )  # fmt: skip
    page = await ok(await call(api, "GET", site.path(f"/leads?limit=100&campaign_id={made['id']}")))
    assert sorted(r["id"] for r in page["items"]) == of(w, "high", "mid", "low")


# --- permissions and tenancy -------------------------------------------------------------------------


async def test_permissions(api: AsyncClient, site: Setup) -> None:
    body = {"weights": DEFAULT_WEIGHTS, "high_from": 70, "medium_from": 40}
    checks = [
        ("GET", "/lead-scoring", VIEWER, None, 200),
        ("POST", "/lead-scoring/preview", VIEWER, body, 200),
        ("PUT", "/lead-scoring", VIEWER, {**body, "version": 0}, 403),
        ("DELETE", "/lead-scoring", VIEWER, None, 403),
        ("GET", "/lead-scoring", SALES, None, 403),
        ("PUT", "/lead-scoring", SALES, {**body, "version": 0}, 403),
        ("DELETE", "/lead-scoring", SALES, None, 403),
        ("PUT", "/lead-scoring", PM, {**body, "version": 0}, 200),
        ("DELETE", "/lead-scoring", PM, None, 200),
        ("GET", "/lead-scoring", None, None, 401),
    ]
    for method, tail, who, json, expected in checks:
        response = await call(api, method, site.path(tail), who, json=json)
        assert response.status_code == expected, (method, tail, who, response.text)


async def test_a_sales_executive_sees_scores_on_the_leads_they_see(
    api: AsyncClient, site: Setup
) -> None:
    mine = await lead(api, site, 1, who=SALES, rating="Hot")
    await lead(api, site, 2, rating="Hot")
    rows = await scores(api, site, SALES)
    assert list(rows) == [mine]
    assert rows[mine][0] == 40  # Hot 30, active today 10
    detail = await ok(await call(api, "GET", site.path(f"/leads/{mine}"), SALES))
    assert [p["factor"] for p in detail["score_breakdown"]] == ["rating_hot", "active_7_days"]


async def test_another_organization_cannot_reach_the_scoring(api: AsyncClient, site: Setup) -> None:
    await ok(await save(api, site, 0, rating_hot=50))
    body = {"weights": DEFAULT_WEIGHTS, "high_from": 70, "medium_from": 40}
    for method, tail, json in (
        ("GET", "/lead-scoring", None),
        ("POST", "/lead-scoring/preview", body),
        ("PUT", "/lead-scoring", {**body, "version": 1}),
        ("DELETE", "/lead-scoring", None),
    ):
        response = await call(api, method, site.path(tail), BETA, json=json)
        assert response.status_code == 404, (method, tail, response.text)
    got = await scoring(api, site)
    assert (got["version"], got["weights"]["rating_hot"]) == (1, 50)
