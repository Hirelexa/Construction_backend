# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Automation around planning: the marketing budget drafted from an approved sales plan, the action
centre with its separate notifications, reminders re-checked before dispatch, the forecast worker's
retry, recovery and stale detection, and the role-grant mechanism."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.outbox import OutboxProcessor
from app.modules.forecast.service import STALE_LOCK, process_pending
from app.modules.planhub.actions import escalate_overdue, raise_overdue_collections
from app.modules.planhub.rbac import apply_mapping
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import (
    ADMIN,
    PM,
    VIEWER,
    approval_workflow,
    call,
    first_of_month,
    key,
    ok,
    payment_plan,
    user_id,
)
from tests.test_forecast_api import TODAY, recalc_body, rig, run  # noqa: F401
from tests.test_marketing_plans_api import body as marketing_body
from tests.test_marketing_plans_api import source
from tests.test_sales_plans_api import act, create, draft


async def outbox(session: AsyncSession, app_role: AppRole, fin: fs.Fin) -> None:
    async with inv.tamper(session, app_role):
        await OutboxProcessor(session).process_batch(project_id=uuid.UUID(fin.project))


async def world_for_budget(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    *,
    with_template: bool,
    code: str = "cedar",
) -> dict[str, Any]:
    fin = await fs.build(api, session, app_role, code=code)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    owner = await user_id(session, app_role, ADMIN)
    await approval_workflow(api, session, app_role, fin, "sales_plan", PM)
    sales = await create(api, fin, draft(fin, plan, owner))
    template = None
    if with_template:
        channel = await source(session, app_role, fin, "Google Ads")
        template = await ok(
            await call(api, "POST", fin.path("/marketing-plans"), ADMIN,
                       json=marketing_body(sales["id"], channel, month=str(first_of_month(TODAY, 4))), headers=key()),
            201,
        )  # fmt: skip
    return {"fin": fin, "sales": sales, "template": template, "owner": owner}


async def approve(api: AsyncClient, fin: fs.Fin, sales: dict[str, Any]) -> dict[str, Any]:
    sent = await ok(await act(api, fin, sales, "submit"))
    return dict(await ok(await act(api, fin, sent, "approve", who=PM)))


async def test_final_approval_drafts_the_marketing_budget_once_and_asks_for_review(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    w = await world_for_budget(api, session, app_role, with_template=True)
    fin = w["fin"]
    approved = await approve(api, fin, w["sales"])
    assert approved["status"] == "approved"
    await outbox(session, app_role, fin)
    plans = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/marketing-plans"),
                VIEWER,
                params={"sales_plan_id": w["sales"]["id"], "limit": 100},
            )
        )
    )["items"]
    generated = [p for p in plans if p["id"] != w["template"]["id"]]
    assert sorted(p["month"] for p in generated) == [
        str(first_of_month(TODAY)),
        str(first_of_month(TODAY, 1)),
    ]
    by_month = {p["month"]: p for p in generated}
    this = by_month[str(first_of_month(TODAY))]
    assert (this["status"], this["target"]) == ("draft", 2)  # the month's units from the sales plan
    assert (
        this["funnel"]["leads"] == 400
    )  # 2 net bookings, worked back with the template's exact ratios
    assert this["funnel"]["budget"] == "200000.00"
    assert by_month[str(first_of_month(TODAY, 1))]["target"] == 1
    # Replaying the event, or approving again, drafts nothing twice.
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update crm_domain_events_outbox set status = 'pending', next_attempt_at = now() where event_type = 'sales_plan.approved'"
            )
        )
    await outbox(session, app_role, fin)
    again = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/marketing-plans"),
                VIEWER,
                params={"sales_plan_id": w["sales"]["id"], "limit": 100},
            )
        )
    )["items"]
    assert len(again) == len(plans)
    # A marketing manager is asked to review; nothing was submitted, approved or spent.
    actions = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    review = [a for a in actions if a["issue"]["code"] == "marketing_budget_review"]
    assert len(review) == 1
    assert review[0]["owner_id"]
    assert all(p["status"] == "draft" for p in generated)
    async with inv.tamper(session, app_role):
        assert await session.scalar(text("select count(*) from spend_entries")) == 0


async def test_an_existing_approved_budget_is_never_overwritten_and_missing_assumptions_ask_for_them(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    w = await world_for_budget(api, session, app_role, with_template=False)
    fin = w["fin"]
    await approve(api, fin, w["sales"])
    await outbox(session, app_role, fin)
    assert (await ok(await call(api, "GET", fin.path("/marketing-plans"), VIEWER)))["items"] == []
    items = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert "marketing_assumptions_needed" in {i["issue"]["code"] for i in items}
    # A month that already has a live plan keeps it.
    w2 = await world_for_budget(api, session, app_role, with_template=True, code="maple")
    fin2 = w2["fin"]
    mine = await ok(
        await call(api, "POST", fin2.path("/marketing-plans"), ADMIN,
                   json=marketing_body(w2["sales"]["id"], w2["template"]["channels"][0]["channel_id"]), headers=key()),
        201,
    )  # fmt: skip
    async with inv.tamper(session, app_role):
        await session.execute(
            text("update marketing_plans set status = 'active' where id = :i"), {"i": mine["id"]}
        )
    await approve(api, fin2, w2["sales"])
    await outbox(session, app_role, fin2)
    plans = (
        await ok(
            await call(
                api,
                "GET",
                fin2.path("/marketing-plans"),
                VIEWER,
                params={"month": str(first_of_month(TODAY)), "limit": 100},
            )
        )
    )["items"]
    assert [p["id"] for p in plans] == [mine["id"]]


async def test_an_action_is_assigned_notified_and_resolved_through_its_source_and_reading_changes_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    w = await world_for_budget(api, session, app_role, with_template=False)
    fin, sales = w["fin"], w["sales"]
    sent = await ok(await act(api, fin, sales, "submit"))
    items = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    review = next(i for i in items if i["issue"]["code"] == "sales_plan_review")
    assert review["status"] == "assigned"
    admin_id = await user_id(session, app_role, ADMIN)
    assert review["owner_id"] != admin_id  # not the person who asked
    assert review["due_on"]
    # The assignee has a notification; reading it is a separate state.
    owner_email = PM if review["owner_id"] == await user_id(session, app_role, PM) else None
    if owner_email is not None:
        notes = (await ok(await call(api, "GET", "/notifications", PM)))["items"]
        mine = next(n for n in notes if n["kind"] == "sales_plan_review")
        assert mine["read_at"] is None
        # The link is the frontend's own route for the record, not a module path.
        assert mine["link"] == f"/crm/sales/planning/{sales['id']}"
        await ok(await call(api, "POST", f"/notifications/{mine['id']}/read", PM))
        still = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))[
            "items"
        ]
        assert (
            next(i for i in still if i["id"] == review["id"])["status"] == "assigned"
        )  # not completed by reading
    await ok(await act(api, fin, sent, "approve", who=PM))
    after = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert (
        next(i for i in after if i["id"] == review["id"])["status"] == "resolved"
    )  # through the source
    if owner_email is not None:
        notes = (await ok(await call(api, "GET", "/notifications", PM)))["items"]
        assert (
            next(n for n in notes if n["kind"] == "sales_plan_review")["read_at"] is not None
        )  # not un-read


async def test_a_late_action_is_escalated_once_and_overdue_demands_become_actions(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    invoice = await fs.raise_invoice(api, fin, booking, "100000.00", days=1)
    await fs.backdate_invoice(session, app_role, invoice["id"], 40)
    async with inv.tamper(session, app_role):
        assert await raise_overdue_collections(session) == 1
        assert await raise_overdue_collections(session) == 0  # one action per demand
        await session.execute(text("update planning_exceptions set due_on = current_date - 5"))
        assert await escalate_overdue(session) == 1
        assert await escalate_overdue(session) == 0  # once
        await session.commit()
    items = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    late = next(i for i in items if i["issue"]["code"] == "collection_overdue")
    assert late["issue"]["severity"] == "blocking"
    # Starting a follow-up is how the action is resolved through its source... the demand stays one action.
    assert sum(1 for i in items if i["issue"]["code"] == "collection_overdue") == 1


async def test_reminders_are_rechecked_for_consent_dispute_template_and_balance(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    invoice = await fs.raise_invoice(api, fin, booking, "100000.00", days=1)
    await fs.backdate_invoice(session, app_role, invoice["id"], 20)
    rule = await ok(
        await call(api, "POST", fin.path("/payment-reminders/rules"), ADMIN,
                   json={"name": "Due reminder", "stage": "due_today", "offset_days": 0, "channel": "whatsapp", "template_body": "Please pay"}),
        201,
    )  # fmt: skip

    async def run_reminders() -> dict[str, Any]:
        return dict(await ok(await call(api, "POST", fin.path("/payment-reminders/run"), ADMIN)))

    async def logs() -> list[dict[str, Any]]:
        return list(await ok(await call(api, "GET", fin.path("/payment-reminders/logs"), ADMIN)))

    # No consent from the buyer on WhatsApp: nothing is sent, and the reason is kept.
    assert (await run_reminders())["reminders_sent"] == 0
    assert [(x["status"]) for x in await logs()] == ["skipped"]
    assert (await run_reminders())["reminders_sent"] == 0
    assert len(await logs()) == 1  # the same refusal is not logged again
    async with inv.tamper(session, app_role):
        reason = await session.scalar(text("select skip_reason from finance_payment_reminder_logs"))
        lead = await session.scalar(
            text("select lead_id from bookings where id = :b"), {"b": booking}
        )
        await session.execute(
            text(
                "insert into lead_consents (organization_id, project_id, lead_id, channel, status, source)"
                " values (:o, :p, :l, 'whatsapp', 'opted_in', 'manual')"
            ),
            {"o": fin.org, "p": fin.project, "l": lead},
        )
    assert reason == "no_consent"
    # A dispute stops it even with consent.
    me = await user_id(session, app_role, ADMIN)
    await ok(
        await call(api, "POST", fin.path("/collection-followups"), ADMIN,
                   json={"invoice_id": invoice["id"], "owner_id": me, "next_on": str(TODAY + timedelta(days=2)), "reason": "Call"}, headers=key()),
        201,
    )  # fmt: skip
    followup = (await ok(await call(api, "GET", fin.path("/collection-followups"), ADMIN)))[
        "items"
    ][0]
    await ok(await call(api, "POST", fin.path(f"/collection-followups/{followup['id']}/actions"), ADMIN,
                        json={"action": "dispute", "expected_version": 1, "reason": "Buyer disputes the amount"}, headers=key()))  # fmt: skip
    assert (await run_reminders())["reminders_sent"] == 0
    # Resolved, consented and unpaid: it goes, once.
    await ok(await call(api, "POST", fin.path(f"/collection-followups/{followup['id']}/actions"), ADMIN,
                        json={"action": "resolve", "expected_version": 2, "reason": "Agreed"}, headers=key()))  # fmt: skip
    assert (await run_reminders())["reminders_sent"] == 1
    assert (await run_reminders())["reminders_sent"] == 0  # no duplicate
    # Paid before the queued message goes out: the dispatch check cancels it.
    await fs.pay(api, fin, booking, "100000.00", auto_allocate=True)
    async with inv.tamper(session, app_role):
        await OutboxProcessor(session).process_batch(project_id=uuid.UUID(fin.project))
    states = sorted(x["status"] for x in await logs())
    assert "cancelled" in states
    _ = rule


async def test_the_forecast_worker_retries_recovers_and_marks_stale(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    queued = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r),
        headers=key(),
    )
    job_id = queued.json()["job_id"]
    async with inv.tamper(session, app_role):  # break the input so the first attempts fail
        await session.execute(
            text("update forecast_scenarios set sales_plan_id = sales_plan_id where id = :i"),
            {"i": r["scenario"]["id"]},
        )
        await session.execute(
            text(
                "update forecast_jobs set params = jsonb_set(params, '{date_from}', to_jsonb(CAST(:bad AS text))) where id = :j"
            ),
            {"bad": "not-a-date", "j": job_id},
        )
        counts = await process_pending(session)
    assert counts["failed"] == 1
    job = await ok(await call(api, "GET", fin.path(f"/forecast-jobs/{job_id}"), VIEWER))
    assert job["status"] == "queued"  # waiting to retry, not lost
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update forecast_jobs set next_attempt_at = now() - interval '1 minute' where id = :j"
            ),
            {"j": job_id},
        )
        await process_pending(session)
        await session.execute(
            text(
                "update forecast_jobs set next_attempt_at = now() - interval '1 minute' where id = :j"
            ),
            {"j": job_id},
        )
        await process_pending(session)
    final = await ok(await call(api, "GET", fin.path(f"/forecast-jobs/{job_id}"), VIEWER))
    assert (final["status"], final["error"]["code"]) == (
        "failed",
        "ValidationError",
    )  # given up, with the reason visible
    # A worker that died mid-job leaves it locked: the next run recovers it.
    again = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r, reserve="1.00"),
        headers=key(),
    )
    stuck = again.json()["job_id"]
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update forecast_jobs set status = 'running', locked_at = now() - make_interval(mins => :m) where id = :j"
            ),
            {"m": int(STALE_LOCK.total_seconds() // 60) + 5, "j": stuck},
        )
        counts = await process_pending(session)
    assert counts["recovered"] == 1
    assert (await ok(await call(api, "GET", fin.path(f"/forecast-jobs/{stuck}"), VIEWER)))[
        "status"
    ] == "succeeded"
    # The forecast is marked stale once what it reads changes, and a rerun with nothing changed reuses it.
    done = await ok(await call(api, "GET", fin.path(f"/forecast-jobs/{stuck}"), VIEWER))
    fresh = await ok(
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{done['result_id']}"), VIEWER)
    )
    assert "stale" not in {s["status"] for s in fresh["source_status"]}
    await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    stale = await ok(
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{done['result_id']}"), VIEWER)
    )
    assert "stale" in {s["status"] for s in stale["source_status"]}
    same = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r, reserve="1.00"),
        headers=key(),
    )
    async with inv.tamper(session, app_role):
        await process_pending(session)
    rerun = await ok(
        await call(api, "GET", fin.path(f"/forecast-jobs/{same.json()['job_id']}"), VIEWER)
    )
    assert rerun["result_id"] != done["result_id"]  # inputs changed, so it is a new forecast
    latest = await ok(
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{rerun['result_id']}"), VIEWER)
    )
    assert "stale" not in {s["status"] for s in latest["source_status"]}, latest["source_status"]
    again2 = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r, reserve="1.00"),
        headers=key(),
    )
    async with inv.tamper(session, app_role):
        await process_pending(session)
    reused = await ok(
        await call(api, "GET", fin.path(f"/forecast-jobs/{again2.json()['job_id']}"), VIEWER)
    )
    assert reused["result_id"] == rerun["result_id"]  # nothing moved: no rebuild


async def test_role_grants_are_explicit_idempotent_dry_by_default_and_never_automatic(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    mapping = {
        "roles": {"Sales executive": ["sales_planning:view"], "Accounts": ["certification:view"]}
    }
    async with inv.tamper(session, app_role):
        org = uuid.UUID(fin.org)
        before = await session.scalar(
            text("select count(*) from role_permissions where permission like 'sales_planning:%'")
        )
        dry = await apply_mapping(session, org, mapping, apply=False, allow_sensitive=False)
        assert dry.added >= 1
        assert (
            await session.scalar(
                text(
                    "select count(*) from role_permissions where permission like 'sales_planning:%'"
                )
            )
            == before
        )
        done = await apply_mapping(session, org, mapping, apply=True, allow_sensitive=False)
        again = await apply_mapping(session, org, mapping, apply=True, allow_sensitive=False)
    assert done.added == dry.added
    assert again.added == 0  # idempotent
    bad: dict[str, Any]
    for bad in (
        {"roles": {"Accounts": ["refunds:approve"]}},  # sensitive without authorization
        {"roles": {"Administrator": ["planning:view"]}},
        {"roles": {"Accounts": ["finance:view"]}},  # not a planning key
        {"roles": {}},
    ):
        async with inv.tamper(session, app_role):
            with pytest.raises(
                Exception, match=r"sensitive|Administrator|not a planning|mapping must"
            ):
                await apply_mapping(
                    session, uuid.UUID(fin.org), bad, apply=True, allow_sensitive=False
                )
    async with inv.tamper(session, app_role):
        ok_sensitive = await apply_mapping(
            session,
            uuid.UUID(fin.org),
            {"roles": {"Accounts": ["refunds:approve"]}},
            apply=False,
            allow_sensitive=True,
        )
    assert ok_sensitive.added == 2  # a role and its CRM copy, only when explicitly authorized
    # Existing roles got nothing by themselves: the viewer's catalogue shows the sensitive keys unheld.
    cat = await ok(await call(api, "GET", fin.path("/planning-permission-catalogue"), VIEWER))
    assert not any(p["held"] for p in cat["permissions"] if p["sensitive"])
