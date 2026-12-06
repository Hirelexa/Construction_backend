# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Automations: every trigger fires once per event however often the runner runs, baseline against
include_existing, conditions, every action (a consent-skipped message too), a failing action that
is recorded while the others run, switching on and off, previews that write nothing, permissions
and tenancy. Each API test runs as the superuser and as a plain role, where row level security
applies.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.models import AutomationRun
from app.modules.automations.runner import AutomationRunner
from app.modules.automations.schemas import RunReport
from app.modules.leads.models import LeadActivity
from app.modules.outreach.models import OutreachMessage
from app.modules.voice.models import VoiceCall
from tests.conftest import AppRole
from tests.test_flows_api import superuser
from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    PM,
    SALES,
    SALES2,
    VIEWER,
    Site,
    api,
    build_site,
    call,
    give_crm_role,
    ok,
    open_all,
    tamper,
    world,
)
from tests.test_lead_audiences_api import make_list, make_segment
from tests.test_leads_api import Setup, add, make_project, make_source, site  # noqa: F401
from tests.test_outreach_api import app_of, consent, template
from tests.test_sales_api import booked
from tests.test_voice_api import enable_sarvam

A = "/automations"
LABEL = {"type": "add_label", "label": "Auto"}


# --- helpers -------------------------------------------------------------------------------------


async def lead(
    api: AsyncClient, site: Any, n: int, who: str = ADMIN, source: str | None = None, **extra: Any
) -> str:
    body: dict[str, Any] = {
        "source_id": source or site.source,
        "phone": f"+9198765{n:05d}",
        "first_name": f"Lead{n}",
        "last_name": "Rao",
        **extra,
    }
    made = await ok(await call(api, "POST", site.path("/leads"), who, json=body), 201)
    return str(made["lead_id"])


async def make(
    api: AsyncClient,
    site: Any,
    *,
    trigger: str = "lead_created",
    config: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    conditions: dict[str, Any] | None = None,
    include_existing: bool = False,
    name: str = "Welcome",
    who: str = ADMIN,
    code: int = 201,
) -> Any:
    body: dict[str, Any] = {
        "name": name,
        "trigger_type": trigger,
        "trigger_config": config or {},
        # By default each automation adds its own name as a label, so two never meet.
        "actions": [{"type": "add_label", "label": name}] if actions is None else actions,
        "include_existing": include_existing,
    }
    if conditions is not None:
        body["conditions"] = conditions
    return await ok(await call(api, "POST", site.path(A), who, json=body), code)


async def switch(
    api: AsyncClient, site: Any, auto: Any, on: bool = True, who: str = ADMIN, code: int = 200
) -> Any:
    path = site.path(f"{A}/{auto['id']}/{'activate' if on else 'deactivate'}")
    return await ok(await call(api, "POST", path, who, json={"version": auto["version"]}), code)


async def on(api: AsyncClient, site: Any, **kw: Any) -> Any:
    return await switch(api, site, await make(api, site, **kw))


async def run_now(api: AsyncClient, site: Any, auto: Any, who: str = ADMIN) -> Any:
    return await ok(await call(api, "POST", site.path(f"{A}/{auto['id']}/run-now"), who))


async def history(api: AsyncClient, site: Any, auto: Any, query: str = "", who: str = ADMIN) -> Any:
    path = site.path(f"{A}/{auto['id']}/runs?limit=100{query}")
    return (await ok(await call(api, "GET", path, who)))["items"]


async def run_all(session: AsyncSession, app_role: AppRole, api: AsyncClient) -> RunReport:
    """What ``app.cli run-automations`` does, on the test session (a role that sees everyone)."""
    async with superuser(session, app_role):
        _, report = await AutomationRunner(session, app_of(api).state.settings).run_all()
        return report


async def detail(api: AsyncClient, site: Any, lead_id: str) -> Any:
    return await ok(await call(api, "GET", site.path(f"/leads/{lead_id}?include=activities")))


async def me(api: AsyncClient, who: str) -> str:
    return str((await ok(await call(api, "GET", "/auth/me", who)))["id"])


async def runs_in_db(session: AsyncSession, app_role: AppRole, **where: Any) -> list[AutomationRun]:
    async with superuser(session, app_role):
        return list(await session.scalars(select(AutomationRun).filter_by(**where)))


async def backdate_leads(
    session: AsyncSession, app_role: AppRole, ids: list[str], hours: int = 2
) -> None:
    """Leads created ``hours`` ago (the test's transaction freezes now())."""
    async with tamper(session, app_role):
        await session.execute(
            text(
                "update leads set created_at = now() - make_interval(hours => :h) where id = any(:ids)"
            ),
            {"h": hours, "ids": [uuid.UUID(i) for i in ids]},
        )


def statuses(items: list[Any]) -> dict[str, str]:
    return {r["lead_id"]: r["status"] for r in items}


@pytest.fixture
async def estate(api: AsyncClient) -> Site:
    """A project with towers and open units (site visits and bookings), with a lead source."""
    built = await build_site(api)
    await open_all(api, built)
    built.source = await make_source(api, "Walk-in", "offline")  # type: ignore[attr-defined]
    return built


# --- triggers ------------------------------------------------------------------------------------


async def test_a_new_lead_fires_once_however_often_the_runner_runs(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    before = await lead(api, site, 1)
    await backdate_leads(session, app_role, [before])  # arrived before it was switched on
    auto = await on(api, site, name="Welcome")
    assert auto["active"]
    assert auto["activated_at"]
    new = await lead(api, site, 2)

    first = await run_now(api, site, auto)
    assert first == {"handled": 1, "done": 1, "partial": 0, "failed": 0, "skipped": 0}
    await run_all(session, app_role, api)
    again = await run_now(api, site, auto)
    assert again["handled"] == 0  # the same event never fires twice

    rows = await history(api, site, auto)
    assert [(r["lead_id"], r["trigger_key"], r["trigger_type"]) for r in rows] == [
        (new, "created", "lead_created")
    ]
    assert rows[0]["outcome"] == [{"action": "add_label", "result": "ok", "reason": "Label added."}]
    assert rows[0]["lead_name"] == "Lead2 Rao"
    assert rows[0]["lead_number"].startswith("LD-")
    got = await detail(api, site, new)
    assert got["labels"] == ["Welcome"]
    note = next(a for a in got["activities"] if a["detail"] == "Label added: Welcome")
    assert note["actor_label"] == "Automation: Welcome"
    assert (await detail(api, site, before))["labels"] == []
    listed = (await ok(await call(api, "GET", site.path(A))))["items"]
    assert listed[0]["runs_last_7_days"] == 1
    assert listed[0]["last_run_at"]


async def test_no_response_baseline_and_include_existing(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    quiet, answered = await lead(api, site, 1), await lead(api, site, 2)
    note = {"type": "note", "detail": "Spoke briefly"}
    await ok(await call(api, "POST", site.path(f"/leads/{answered}/activities"), json=note), 201)
    await backdate_leads(session, app_role, [quiet, answered])
    left_alone = await on(api, site, trigger="no_response", config={"hours": 1}, name="Nudge")
    catch_up = await on(
        api, site, trigger="no_response", config={"hours": 1}, include_existing=True, name="All"
    )
    # Switching on recorded the lead that already matched as baseline: it never fires.
    baseline = await runs_in_db(session, app_role, automation_id=uuid.UUID(left_alone["id"]))
    assert [(str(r.lead_id), r.status, r.trigger_key) for r in baseline] == [
        (quiet, "baseline", "no_response")
    ]
    later = await lead(api, site, 3)
    young = await lead(api, site, 4)  # created now: not quiet for an hour yet
    await backdate_leads(session, app_role, [later])

    for _ in range(2):
        await run_all(session, app_role, api)
    assert statuses(await history(api, site, left_alone)) == {later: "done"}
    assert statuses(await history(api, site, catch_up)) == {quiet: "done", later: "done"}
    assert young not in statuses(await history(api, site, catch_up))
    assert answered not in statuses(await history(api, site, catch_up))
    # The baseline rows are never listed in the history.
    assert all(r["status"] != "baseline" for r in await history(api, site, left_alone))


async def test_call_attempts_count_logged_and_missed_ai_calls(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    auto = await on(api, site, trigger="call_attempts", config={"count": 3}, name="Missed")
    logged, mixed, reached, active, short = [await lead(api, site, n) for n in range(1, 6)]
    call_log = {"type": "call", "detail": "No answer"}
    for lead_id, calls in ((logged, 3), (mixed, 2), (reached, 3), (active, 3), (short, 2)):
        for _ in range(calls):
            path = site.path(f"/leads/{lead_id}/activities")
            await ok(await call(api, "POST", path, json=call_log), 201)
    async with tamper(session, app_role):
        org = await session.scalar(text("select organization_id from projects where id = :p"),
                                   {"p": uuid.UUID(site.project)})  # fmt: skip
        for lead_id, outcome in ((mixed, "no_answer"), (reached, "connected")):
            session.add(
                VoiceCall(
                    organization_id=org,
                    project_id=uuid.UUID(site.project),
                    lead_id=uuid.UUID(lead_id),
                    status="completed",
                    outcome=outcome,
                    consent_confirmed_at=datetime.now(UTC),
                )
            )
    status = {"action": "set_status", "lead_ids": [active], "status": "Active"}
    await ok(await call(api, "POST", site.path("/leads/actions"), json=status))

    await run_now(api, site, auto)
    await run_now(api, site, auto)
    rows = await history(api, site, auto)
    assert statuses(rows) == {logged: "done", mixed: "done"}
    assert {r["trigger_key"] for r in rows} == {"calls:3"}


async def test_a_status_change_by_a_person_fires_once_per_change(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    one, two = await lead(api, site, 1), await lead(api, site, 2)

    async def set_status(lead_id: str, value: str) -> None:
        body = {"action": "set_status", "lead_ids": [lead_id], "status": value}
        await ok(await call(api, "POST", site.path("/leads/actions"), json=body))

    await set_status(one, "Interested")  # before it was switched on
    watcher = await on(
        api, site, trigger="status_changed", config={"statuses": ["Interested"]}, name="Hot now"
    )
    # A status change an automation makes never fires another automation.
    await on(
        api, site, name="Mover", actions=[{"type": "set_status", "status": "Interested"}],
    )  # fmt: skip
    async with tamper(session, app_role):  # what came before the switch is in the past
        await session.execute(
            text("update automations set activated_at = clock_timestamp() where id = :a"),
            {"a": uuid.UUID(watcher["id"])},
        )
    await set_status(two, "Active")  # not a watched status
    await set_status(two, "Interested")
    await set_status(two, "Active")
    await set_status(two, "Interested")  # a second change: a second event

    for _ in range(2):
        await run_now(api, site, watcher)
    rows = await history(api, site, watcher)
    assert [r["lead_id"] for r in rows] == [two, two]
    assert all(r["trigger_key"].startswith("status:") for r in rows)
    assert len({r["trigger_key"] for r in rows}) == 2

    three = await lead(api, site, 3)  # the Mover sets it to Interested: not a person's change
    await run_all(session, app_role, api)
    assert (await detail(api, site, three))["status"] == "Interested"
    assert three not in statuses(await history(api, site, watcher))


async def test_score_and_segment_triggers_leave_existing_leads_alone(
    api: AsyncClient, site: Setup
) -> None:
    strong = {
        "rating": "Hot",
        "qualification_status": "Qualified",
        "purchase_timeline": "immediate",
    }
    already = await lead(api, site, 1, **strong)  # 30 + 20 + 20 + 10 (active) = 80
    almost = await lead(
        api, site, 2, rating="Warm", qualification_status="Qualified", purchase_timeline="immediate"
    )  # 65
    scorer = await on(api, site, trigger="score_reached", config={"min_score": 70}, name="High")
    everyone = await on(
        api, site, trigger="score_reached", config={"min_score": 70}, include_existing=True,
        name="High, all",
    )  # fmt: skip
    hot = await make_segment(api, site, {"rating": ["Hot"]})
    joined = await on(
        api, site, trigger="joined_segment", config={"segment_id": hot["id"]}, name="Joined"
    )

    await run_now(api, site, scorer)
    await run_now(api, site, everyone)
    await run_now(api, site, joined)
    assert statuses(await history(api, site, scorer)) == {}
    assert statuses(await history(api, site, everyone)) == {already: "done"}
    assert statuses(await history(api, site, joined)) == {}

    version = (await detail(api, site, almost))["version"]
    patch = {"version": version, "rating": "Hot"}
    await ok(await call(api, "PATCH", site.path(f"/leads/{almost}"), json=patch))
    for auto in (scorer, everyone, joined, scorer):
        await run_now(api, site, auto)
    assert statuses(await history(api, site, scorer)) == {almost: "done"}
    assert statuses(await history(api, site, everyone)) == {already: "done", almost: "done"}
    rows = await history(api, site, joined)
    assert statuses(rows) == {almost: "done"}
    assert rows[0]["trigger_key"] == f"segment:{hot['id']}"
    assert (await history(api, site, scorer))[0]["trigger_key"] == "score:70"


async def test_site_visit_and_booking_triggers(
    api: AsyncClient, estate: Site, session: AsyncSession, app_role: AppRole
) -> None:
    kinds = {
        "site_visit_scheduled": {},
        "site_visit_upcoming": {"hours_before": 24},
        "site_visit_completed": {},
        "site_visit_missed": {},
        "booking_confirmed": {},
    }
    autos = {k: await on(api, estate, trigger=k, config=c, name=k) for k, c in kinds.items()}
    soon, later, buyer = [await lead(api, estate, n) for n in (1, 2, 3)]

    async def visit(lead_id: str, when: datetime) -> Any:
        body = {"lead_id": lead_id, "scheduled_at": when.isoformat()}
        return await ok(await call(api, "POST", estate.path("/site-visits"), json=body), 201)

    near = await visit(soon, datetime.now(UTC) + timedelta(hours=2))
    far = await visit(later, datetime.now(UTC) + timedelta(days=10))
    done = await visit(later, datetime.now(UTC) + timedelta(days=11))
    for row, value in ((far, "no_show"), (done, "completed")):
        path = estate.path(f"/site-visits/{row['id']}")
        await ok(await call(api, "PATCH", path, json={"version": 1, "status": value}))
    await booked(api, estate, buyer)

    for _ in range(2):
        await run_all(session, app_role, api)
    keys = {k: {r["trigger_key"] for r in await history(api, estate, a)} for k, a in autos.items()}
    assert keys["site_visit_scheduled"] == {
        f"visit_scheduled:{near['id']}", f"visit_scheduled:{far['id']}",
        f"visit_scheduled:{done['id']}",
    }  # fmt: skip
    assert keys["site_visit_upcoming"] == {f"visit_upcoming:{near['id']}"}
    assert keys["site_visit_completed"] == {f"visit_completed:{done['id']}"}
    assert keys["site_visit_missed"] == {f"visit_missed:{far['id']}"}
    assert len(keys["booking_confirmed"]) == 1
    assert next(iter(keys["booking_confirmed"])).startswith("booking:")
    assert statuses(await history(api, estate, autos["booking_confirmed"])) == {buyer: "done"}


# --- conditions ----------------------------------------------------------------------------------


async def test_conditions_use_the_segment_rules(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    nri_only = await on(api, site, conditions={"labels": ["NRI"]}, name="NRI welcome")
    # A state trigger's conditions are part of the state: a lead fires once it matches both.
    scorer = await on(
        api, site, trigger="score_reached", config={"min_score": 70},
        conditions={"match": "any", "cities": ["Pune"], "nri": "yes"}, name="High NRI",
    )  # fmt: skip
    strong = {
        "rating": "Hot",
        "qualification_status": "Qualified",
        "purchase_timeline": "immediate",
    }
    yes = await lead(api, site, 1, labels=["NRI"], **strong)
    no = await lead(api, site, 2, **strong)

    await run_all(session, app_role, api)
    rows = {r["lead_id"]: r for r in await history(api, site, nri_only)}
    assert rows[yes]["status"] == "done"
    assert (rows[no]["status"], rows[no]["error"], rows[no]["outcome"]) == (
        "skipped",
        "Did not match the conditions.",
        [],
    )
    assert statuses(await history(api, site, scorer)) == {}
    version = (await detail(api, site, no))["version"]
    await ok(
        await call(
            api, "PATCH", site.path(f"/leads/{no}"), json={"version": version, "city": "pune"}
        )
    )
    await run_all(session, app_role, api)
    assert statuses(await history(api, site, scorer)) == {no: "done"}
    # The skipped event is used up: running again changes nothing.
    assert statuses(await history(api, site, nri_only)) == {yes: "done", no: "skipped"}

    bad = await make(api, site, conditions={"rating": ["Lukewarm"]}, name="Bad", code=422)
    assert bad["error"]["code"] == "unprocessable"
    elsewhere = await make_project(api, "elm")
    foreign = await make_list(api, Setup(elsewhere, site.source))
    wrong = await make(api, site, conditions={"list_id": foreign["id"]}, name="Bad2", code=422)
    assert "list" in wrong["error"]["message"]


# --- actions -------------------------------------------------------------------------------------


async def test_every_action_and_a_consent_skipped_message(
    api: AsyncClient, site: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_sarvam(api, monkeypatch)
    whatsapp = await template(api, site, channel="whatsapp", name="Hello")
    sms = await template(api, site, channel="sms", name="Text", body="Hi {first_name}")
    expo = await make_list(api, site, name="Automated")
    pm, sales = await me(api, PM), await me(api, SALES)
    first = await on(
        api,
        site,
        name="Welcome pack",
        actions=[
            {"type": "send_message", "channel": "whatsapp", "template_id": whatsapp["id"]},
            {"type": "send_message", "channel": "sms", "template_id": sms["id"]},
            {"type": "assign_owner", "round_robin": [pm, sales]},
            {"type": "add_to_list", "list_id": expo["id"]},
            {"type": "create_follow_up", "title": "Call back", "due_in_hours": 4},
        ],
    )
    second = await on(
        api,
        site,
        name="Close out",
        actions=[
            {"type": "set_status", "status": "Lost", "lost_reason": "Bought elsewhere"},
            {"type": "set_rating", "rating": "Cold"},
            {"type": "add_label", "label": "Closed"},
            {"type": "ai_call"},
        ],
    )
    agreed, silent = await lead(api, site, 1), await lead(api, site, 2)
    await ok(await consent(api, site, agreed, "whatsapp", "opted_in"))
    await ok(await consent(api, site, agreed, "call", "opted_in"))

    assert (await run_now(api, site, first))["done"] == 2
    assert (await run_now(api, site, second))["done"] == 2
    outcome = {r["lead_id"]: r["outcome"] for r in await history(api, site, first)}
    assert [o["result"] for o in outcome[agreed]] == ["ok"] * 5
    assert outcome[silent][0] == {
        "action": "send_message",
        "result": "skipped",
        "reason": "No WhatsApp consent recorded.",
    }
    assert outcome[silent][1]["result"] == "ok"  # SMS goes out unless the lead opted out
    owners = {o[2]["reason"] for o in outcome.values()}
    assert owners == {"Assigned to Pm Person.", "Assigned to Sales Person."}  # taking turns

    got = await detail(api, site, agreed)
    assert got["owner_id"] in (pm, sales)
    assert got["next_follow_up_at"] is not None
    assert (got["status"], got["lost_reason"], got["rating"]) == (
        "Lost",
        "Bought elsewhere",
        "Cold",
    )
    assert got["labels"] == ["Closed"]
    actors = {a["actor_label"] for a in got["activities"] if a["actor_label"].startswith("Auto")}
    assert actors == {"Automation: Welcome pack", "Automation: Close out"}
    members = await ok(await call(api, "GET", site.path(f"/leads?list_id={expo['id']}")))
    assert {r["id"] for r in members["items"]} == {agreed, silent}
    second_outcome = {r["lead_id"]: r["outcome"] for r in await history(api, site, second)}
    assert second_outcome[agreed][3] == {
        "action": "ai_call",
        "result": "ok",
        "reason": "Call queued.",
    }
    assert second_outcome[silent][3]["reason"] == "No AI calling consent recorded."


async def test_queued_messages_go_through_the_dispatcher_and_stop_messages_cancels_them(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    whatsapp = await template(api, site, channel="whatsapp", name="Hello")
    sender = await on(
        api, site, name="Send",
        actions=[{"type": "send_message", "channel": "whatsapp", "template_id": whatsapp["id"]}],
    )  # fmt: skip
    stopper = await on(
        api, site, trigger="status_changed", config={"statuses": ["Lost"]}, name="Stop",
        actions=[{"type": "stop_messages"}],
    )  # fmt: skip
    one = await lead(api, site, 1)
    await ok(await consent(api, site, one, "whatsapp", "opted_in"))
    await run_now(api, site, sender)
    async with superuser(session, app_role):
        queued = list(await session.scalars(select(OutreachMessage)))
    assert [(m.status, str(m.automation_id), m.campaign_id) for m in queued] == [
        ("queued", sender["id"], None)
    ]
    body = {"action": "set_status", "lead_ids": [one], "status": "Lost", "lost_reason": "Gone"}
    await ok(await call(api, "POST", site.path("/leads/actions"), json=body))
    await run_now(api, site, stopper)
    rows = await history(api, site, stopper)
    assert rows[0]["outcome"] == [
        {"action": "stop_messages", "result": "ok", "reason": "Stopped 1 queued message(s)."}
    ]
    async with superuser(session, app_role):
        await session.refresh(queued[0])
    assert (queued[0].status, queued[0].skip_reason) == ("skipped", "cancelled")


async def test_a_failing_action_is_recorded_and_the_others_still_run(
    api: AsyncClient, site: Setup
) -> None:
    gone = await make_list(api, site, name="Soon gone")
    auto = await on(
        api, site, name="Two steps",
        actions=[{"type": "add_to_list", "list_id": gone["id"]}, LABEL],
    )  # fmt: skip
    await ok(await call(api, "DELETE", site.path(f"/lead-lists/{gone['id']}")), 204)
    one = await lead(api, site, 1)
    report = await run_now(api, site, auto)
    assert report["partial"] == 1
    row = (await history(api, site, auto))[0]
    assert row["status"] == "partial"
    assert row["outcome"] == [
        {"action": "add_to_list", "result": "failed", "reason": "The list no longer exists."},
        {"action": "add_label", "result": "ok", "reason": "Label added."},
    ]
    assert (await detail(api, site, one))["labels"] == ["Auto"]
    assert statuses(await history(api, site, auto, "&status=failed")) == {}
    # Renaming it does not check the actions it keeps; switching it on again checks everything.
    rename = {"version": auto["version"], "name": "Two steps, renamed"}
    auto = await ok(await call(api, "PATCH", site.path(f"{A}/{auto['id']}"), json=rename))
    off = await switch(api, site, auto, on=False)
    refused = await switch(api, site, off, code=422)
    assert refused["error"]["message"] == "Choose a list of this project."


# --- switching on and off, editing, preview ------------------------------------------------------


async def test_switching_on_and_off_and_versions(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    auto = await make(api, site)
    assert (auto["active"], auto["activated_at"], auto["version"]) == (False, None, 1)
    await lead(api, site, 1)
    assert (await call(api, "POST", site.path(f"{A}/{auto['id']}/run-now"))).status_code == 409
    await run_all(session, app_role, api)
    assert await history(api, site, auto) == []  # switched off: never runs

    stale = {**auto, "version": 7}
    assert (await switch(api, site, stale, code=409))["error"]["code"] == "conflict"
    running = await switch(api, site, auto)
    assert (running["active"], running["version"]) == (True, 2)
    assert (await switch(api, site, running))["version"] == 2  # already on: nothing changes
    off = await switch(api, site, running, on=False)
    assert (off["active"], off["version"]) == (False, 3)
    await lead(api, site, 2)
    await run_all(session, app_role, api)
    assert await history(api, site, auto) == []

    patch = {
        "version": 3,
        "name": "Renamed",
        "actions": [LABEL, {"type": "set_rating", "rating": "Warm"}],
    }
    changed = await ok(await call(api, "PATCH", site.path(f"{A}/{auto['id']}"), json=patch))
    assert (changed["name"], len(changed["actions"]), changed["version"]) == ("Renamed", 2, 4)
    again = await call(api, "PATCH", site.path(f"{A}/{auto['id']}"), json=patch)
    assert again.status_code == 409  # stale version
    await make(api, site, name="Other")
    taken = {"version": 4, "name": "other"}
    clash = await call(api, "PATCH", site.path(f"{A}/{auto['id']}"), json=taken)
    assert clash.status_code == 409
    assert "name" in clash.json()["error"]["message"]
    assert (await make(api, site, name="RENAMED", code=409))["error"]["code"] == "conflict"

    gone = await call(api, "DELETE", site.path(f"{A}/{auto['id']}"))
    assert gone.status_code == 204
    assert (await call(api, "GET", site.path(f"{A}/{auto['id']}"))).status_code == 404


async def test_changing_the_trigger_of_an_active_automation_starts_it_afresh(
    api: AsyncClient, site: Setup
) -> None:
    strong = {
        "rating": "Hot",
        "qualification_status": "Qualified",
        "purchase_timeline": "immediate",
    }
    high = await lead(api, site, 1, **strong)  # 80
    auto = await on(api, site, trigger="score_reached", config={"min_score": 90}, name="Top")
    patch = {"version": auto["version"], "trigger_config": {"min_score": 70}}
    lowered = await ok(await call(api, "PATCH", site.path(f"{A}/{auto['id']}"), json=patch))
    assert lowered["trigger_config"] == {"min_score": 70}
    await run_now(api, site, lowered)
    assert await history(api, site, lowered) == []  # the lead matched already: left alone
    wider = {"version": lowered["version"], "include_existing": True,
             "trigger_config": {"min_score": 75}}  # fmt: skip
    await ok(await call(api, "PATCH", site.path(f"{A}/{auto['id']}"), json=wider))
    await run_now(api, site, lowered)
    assert statuses(await history(api, site, lowered)) == {high: "done"}


async def test_preview_says_who_would_be_caught_and_writes_nothing(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    whatsapp = await template(api, site, channel="whatsapp", name="Hello")
    strong = {
        "rating": "Hot",
        "qualification_status": "Qualified",
        "purchase_timeline": "immediate",
    }
    one = await lead(api, site, 1, **strong)
    two = await lead(api, site, 2, **strong)
    await ok(await consent(api, site, one, "whatsapp", "opted_in"))
    actions: list[dict[str, Any]] = [
        {"type": "send_message", "channel": "whatsapp", "template_id": whatsapp["id"]},
        LABEL,
    ]
    rule = {
        "trigger_type": "score_reached",
        "trigger_config": {"min_score": 70},
        "actions": actions,
    }

    async def counted() -> tuple[int, int, int]:
        async with superuser(session, app_role):
            return (
                int(await session.scalar(select(func.count()).select_from(AutomationRun)) or 0),
                int(await session.scalar(select(func.count()).select_from(OutreachMessage)) or 0),
                int(await session.scalar(select(func.count()).select_from(LeadActivity)) or 0),
            )

    before = await counted()
    draft = await ok(await call(api, "POST", site.path(f"{A}/preview"), json=rule))
    assert (draft["count"], draft["already_matching"]) == (0, 2)  # off: they would be left alone
    everyone = await ok(
        await call(api, "POST", site.path(f"{A}/preview"), json={**rule, "include_existing": True})
    )
    assert (everyone["count"], everyone["more"]) == (2, False)
    assert {p["lead_id"] for p in everyone["leads"]} == {one, two}
    assert everyone["actions"][0] == {
        "type": "send_message",
        "will_do": 1,
        "skipped": [{"reason": "No WhatsApp consent recorded.", "count": 1}],
    }
    assert everyone["actions"][1] == {"type": "add_label", "will_do": 2, "skipped": []}
    saved = await make(
        api,
        site,
        name="Preview me",
        trigger="score_reached",
        config={"min_score": 70},
        actions=actions,
        include_existing=True,
    )
    path = site.path(f"{A}/{saved['id']}/preview")
    # A marketing executive may preview, but sees only the leads they may open (none of these).
    await give_crm_role(api, VIEWER, "marketing_executive")
    assert (await ok(await call(api, "POST", path, VIEWER)))["count"] == 2
    arrivals = {**rule, "trigger_type": "lead_created", "trigger_config": {}}
    events = await ok(await call(api, "POST", site.path(f"{A}/preview"), json=arrivals))
    assert (events["count"], events["last_7_days"]) == (0, 2)  # nothing yet; 2 new this week
    assert await counted() == before

    # A viewer who may not open the leads sees their numbers only.
    hidden = await ok(await call(api, "POST", path, VIEWER))
    assert all(p["lead_name"] is None and p["lead_number"] for p in hidden["leads"])
    shown = await ok(await call(api, "POST", path, ADMIN))
    assert {p["lead_name"] for p in shown["leads"]} == {"Lead1 Rao", "Lead2 Rao"}


# --- who may, and whose ----------------------------------------------------------------------------


async def test_permissions(api: AsyncClient, site: Setup) -> None:
    auto = await make(api, site)
    path = site.path(f"{A}/{auto['id']}")
    for who in (ADMIN, PM, VIEWER):  # marketing:view
        assert (await call(api, "GET", site.path(A), who)).status_code == 200
        assert (await call(api, "GET", f"{path}/runs", who)).status_code == 200
        assert (await call(api, "POST", f"{path}/preview", who)).status_code == 200
    assert (await call(api, "GET", site.path(A), SALES)).status_code == 403
    body = {"name": "Nope", "trigger_type": "lead_created", "actions": [LABEL]}
    for method, url, data in (
        ("POST", site.path(A), body),
        ("PATCH", path, {"version": 1, "name": "x"}),
        ("POST", f"{path}/activate", {"version": 1}),
        ("POST", f"{path}/deactivate", {"version": 1}),
        ("POST", f"{path}/run-now", None),
        ("DELETE", path, None),
    ):
        response = await call(api, method, url, VIEWER, json=data)
        assert response.status_code == 403, (method, url)
    assert (await call(api, "POST", site.path(A), PM, json=body)).status_code == 201


async def test_another_organization_and_project_see_nothing(api: AsyncClient, site: Setup) -> None:
    auto = await make(api, site)
    path = site.path(f"{A}/{auto['id']}")
    assert (await call(api, "GET", path, BETA)).status_code == 404
    assert (await call(api, "GET", site.path(A), BETA)).status_code == 404
    elm = Setup(await make_project(api, "elm"), site.source)
    assert (await call(api, "GET", elm.path(f"{A}/{auto['id']}"))).status_code == 404
    assert (await ok(await call(api, "GET", elm.path(A))))["items"] == []
    # What an automation points at must be of this project (or organization).
    elm_list = await make_list(api, elm, name="Elm list")
    elm_template = await template(api, elm, name="Elm hello")
    for action in (
        {"type": "add_to_list", "list_id": elm_list["id"]},
        {"type": "send_message", "channel": "whatsapp", "template_id": elm_template["id"]},
        {"type": "assign_owner", "user_id": await me(api, BETA)},
        {"type": "assign_owner", "user_id": str(uuid.uuid4())},
    ):
        refused = await make(api, site, name="Cross", actions=[action], code=422)
        assert refused["error"]["code"] == "unprocessable"
    elm_segment = await make_segment(api, elm, {"rating": ["Hot"]})
    await make(api, site, trigger="joined_segment", config={"segment_id": elm_segment["id"]},
               name="Cross", code=422)  # fmt: skip
    sms = await template(api, site, channel="sms", name="Text", body="Hi")
    mismatch = {"type": "send_message", "channel": "whatsapp", "template_id": sms["id"]}
    assert (
        "SMS template" in (await make(api, site, actions=[mismatch], code=422))["error"]["message"]
    )


async def test_input_is_checked(api: AsyncClient, site: Setup) -> None:
    for config, trigger in (
        ({"hours": 0}, "no_response"),
        ({}, "score_reached"),
        ({"statuses": []}, "status_changed"),
        ({"min_score": 70, "extra": 1}, "score_reached"),
    ):
        await make(api, site, trigger=trigger, config=config, code=422)
    for actions in (
        [],
        [LABEL] * 2,
        [{"type": "set_status", "status": "Lost"}],
        [{"type": "set_status", "status": "Converted to Opportunity"}],
        [{"type": "assign_owner"}],
        [{"type": "send_message", "channel": "call", "template_id": str(uuid.uuid4())}],
        [{"type": "launch_rocket"}],
        [
            LABEL,
            {"type": "set_rating", "rating": "Hot"},
            {"type": "ai_call"},
            {"type": "stop_messages"},
            {"type": "add_label", "label": "B"},
            {"type": "add_label", "label": "C"},
        ],
    ):
        await make(api, site, actions=actions, code=422)
    plain = await make(api, site, include_existing=True)
    assert plain["include_existing"] is False  # only state triggers have leads that already match
    assert plain["conditions"] is None


async def test_run_history_names_follow_lead_visibility(api: AsyncClient, site: Setup) -> None:
    auto = await on(api, site)
    mine = await lead(api, site, 1, who=SALES)
    theirs = await lead(api, site, 2, who=SALES2)
    await run_now(api, site, auto)
    by_admin = {r["lead_id"]: r["lead_name"] for r in await history(api, site, auto)}
    assert by_admin == {mine: "Lead1 Rao", theirs: "Lead2 Rao"}
    await give_crm_role(api, VIEWER, "marketing_executive")  # may not see everyone's leads
    by_viewer = {r["lead_id"]: r["lead_name"] for r in await history(api, site, auto, who=VIEWER)}
    assert by_viewer == {mine: None, theirs: None}  # no lead of the viewer's own


async def test_the_database_keeps_one_run_per_lead_and_event(
    api: AsyncClient, site: Setup, session: AsyncSession, app_role: AppRole
) -> None:
    auto = await on(api, site)
    one = await lead(api, site, 1)
    runner = AutomationRunner(session, app_of(api).state.settings)
    async with superuser(session, app_role):
        row = {
            "organization_id": (
                await session.scalar(
                    text("select organization_id from projects where id = :p"),
                    {"p": uuid.UUID(site.project)},
                )
            ),
            "project_id": uuid.UUID(site.project),
            "automation_id": uuid.UUID(auto["id"]),
            "lead_id": uuid.UUID(one),
            "trigger_key": "created",
            "status": "done",
            "outcome": [],
            "error": None,
        }
        # A second runner racing the first: its insert of the same event returns nothing.
        assert len(await runner.repo.insert_runs([row])) == 1
        assert await runner.repo.insert_runs([row]) == []
        await session.commit()
    assert (await run_now(api, site, auto))["handled"] == 0
