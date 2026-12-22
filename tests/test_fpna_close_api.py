# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Revenue, approvals, insights, close, isolation, consolidation and exports (F10, F17 to F23)."""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal as D

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key, ok
from tests.test_fpna_treasury_api import MONTH0, TODAY, cash, nxt, run_forecast


async def test_f10_revenue_measures_stay_apart_and_recognition_is_unavailable(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    booking = await fs.booking(session, app_role, fin, "A-0101", price="10000000.00")
    await fs.raise_invoice(api, fin, booking, "4500000.00", days=30)
    await fs.pay(api, fin, booking, "3000000.00", auto_allocate=True)
    rows = await fp.get(
        api,
        fin,
        "/revenue",
        VIEWER,
        start=str(MONTH0),
        end=str(MONTH0.replace(day=28)),
        scope="project",
    )
    row = rows["items"][0]
    assert (row["bookings"], row["billed"], row["collected"]) == (
        "10000000.00",
        "4500000.00",
        "3000000.00",
    )
    assert row["recognized_revenue"] is None
    assert any(
        c["source"] == "recognized_revenue" and c["status"] == "unavailable"
        for c in row["coverage"]
    )
    # A plan is approved separately from what has happened.
    months = [
        {"month": f"{d.year}-{d.month:02d}", "amount": "1000000.00"}
        for d in (
            date(fp.FY.year + (fp.FY.month + i - 1) // 12, (fp.FY.month + i - 1) % 12 + 1, 1)
            for i in range(12)
        )
    ]
    plan = await fp.post(
        api,
        fin,
        "/revenue-plans",
        ADMIN,
        {
            "name": "Revenue FY",
            "fiscal_start": str(fp.FY),
            "months": months,
            "reason": "Board target",
            "source": {
                "module": "sales",
                "entity_type": "board_target",
                "entity_id": str(uuid.uuid4()),
                "project_id": fin.project,
                "version": 1,
                "reference": "Board",
            },
        },
        201,
    )
    plan = await fp.decide(api, ids, "/revenue-plans", plan)
    assert plan["status"] == "approved"
    after = await fp.get(
        api,
        fin,
        "/revenue",
        VIEWER,
        start=str(MONTH0),
        end=str(MONTH0.replace(day=28)),
        scope="project",
    )
    assert after["items"][0]["planned_revenue"] == "1000000.00"
    assert (await fp.get(api, fin, "/revenue-plans", VIEWER, fiscal_start=str(fp.FY)))["items"][0][
        "id"
    ] == plan["id"]
    inflow = await fp.get(
        api,
        fin,
        "/cash",
        VIEWER,
        start=str(TODAY - timedelta(days=60)),
        end=str(TODAY + timedelta(days=400)),
        scope="project",
        direction="in",
    )
    assert any(
        D(c["remaining"]) == D("1500000.00") for c in inflow["items"]
    )  # 45 lakh demanded, 30 lakh in


async def test_f19_reading_a_notification_never_decides_and_self_approval_is_refused(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.make_plan(api, ids)
    sent = await fp.post(
        api,
        fin,
        f"/budgets/{plan['id']}/actions",
        ADMIN,
        {"expected_version": plan["version"], "action": "submit", "reason": "Please review"},
    )
    assert sent["status"] == "submitted"
    notes = (await ok(await call(api, "GET", "/notifications", PM)))["items"]
    mine = next(n for n in notes if n["kind"] == "fpna_budget_review")
    await ok(await call(api, "POST", f"/notifications/{mine['id']}/read", PM))
    assert (await fp.get(api, fin, f"/budgets/{plan['id']}", VIEWER))[
        "status"
    ] == "submitted"  # reading decided nothing
    self_ok = await call(
        api,
        "POST",
        fp.path(fin, f"/budgets/{plan['id']}/actions"),
        ADMIN,
        json={
            "expected_version": sent["version"],
            "action": "approve",
            "reason": "my own",
            "approval_id": sent["approval_id"],
        },
        headers=key(),
    )
    assert self_ok.status_code == 403
    returned = await fp.post(
        api,
        fin,
        f"/budgets/{plan['id']}/actions",
        PM,
        {
            "expected_version": sent["version"],
            "action": "return",
            "reason": "Add the sales split",
            "approval_id": sent["approval_id"],
        },
    )
    assert returned["status"] == "returned"
    again = await fp.post(
        api,
        fin,
        f"/budgets/{plan['id']}/actions",
        ADMIN,
        {"expected_version": returned["version"], "action": "submit", "reason": "Fixed"},
    )
    assert again["approval_id"] != sent["approval_id"]  # a new request for the new version
    stale = await call(
        api,
        "POST",
        fp.path(fin, f"/budgets/{plan['id']}/actions"),
        PM,
        json={
            "expected_version": returned["version"],
            "action": "approve",
            "reason": "old",
            "approval_id": sent["approval_id"],
        },
        headers=key(),
    )
    assert stale.status_code == 409
    final = await fp.post(
        api,
        fin,
        f"/budgets/{plan['id']}/actions",
        PM,
        {
            "expected_version": again["version"],
            "action": "approve",
            "reason": "Good",
            "approval_id": again["approval_id"],
        },
    )
    assert final["status"] == "approved"
    queue = await fp.get(api, fin, "/approvals", ADMIN, mine="true")
    assert {a["subject"]["entity_type"] for a in queue["items"]} == {"fpna_plan"}
    assert all(a["allowed_actions"] == [] for a in queue["items"] if a["status"] != "pending")
    history = await fp.get(
        api, fin, "/audit", ADMIN, start=str(TODAY), end=str(TODAY), subject_id=plan["id"]
    )
    assert {"submit", "return", "approved"} <= {x["action"] for x in history["items"]}
    assert any(x["reason"] == "Add the sales split" for x in history["items"])  # reasons are kept
    versions = await fp.get(api, fin, f"/budgets/{plan['id']}/versions", VIEWER)
    assert [v["id"] for v in versions["items"]] == [plan["id"]]


async def test_f17_f18_insights_cite_evidence_and_convert_at_most_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.active_plan(api, ids)
    await cash(session, app_role, ids, "spend", "out", "8000000.00", nxt(1), hint="contractor")
    await cash(
        session,
        app_role,
        ids,
        "loan",
        "in",
        "5000000.00",
        nxt(1),
        hint="financing_in",
        klass="financing",
    )
    fc = await run_forecast(api, session, app_role, ids, reserve="1000000.00")
    month = f"{fp.FY:%Y-%m}"
    out = await fp.post(
        api,
        fin,
        "/insights/analyse",
        ADMIN,
        {"forecast_id": fc["id"], "month": month, "plan_id": plan["id"]},
    )
    kinds = {i["kind"] for i in out["items"]}
    assert {"underspend", "debt_dependency"} <= kinds
    assert "channel_cost" not in kinds  # no bookings: no invented cost per booking
    again = await fp.post(
        api, fin, "/insights/analyse", ADMIN, {"forecast_id": fc["id"], "month": month}
    )
    assert {i["id"] for i in again["items"]} == {
        i["id"] for i in out["items"]
    }  # the same finding is one insight
    for i in out["items"]:
        assert i["generated_by"] == "rules"
        assert i["evidence"]
        assert i["evidence"][0]["source"]["project_id"] == fin.project
    under = next(i for i in out["items"] if i["kind"] == "underspend" and i["suggested"])
    dependency = next(i for i in out["items"] if i["kind"] == "debt_dependency")
    assert dependency["suggested"] is None
    reviewed = await fp.post(
        api,
        fin,
        f"/insights/{dependency['id']}/review",
        ADMIN,
        {"expected_version": dependency["version"], "action": "dismiss", "reason": "Known"},
    )
    assert reviewed["status"] == "dismissed"
    # Convert the suggestion through the ordinary preview and approval; a second conversion is refused.
    pv = await fp.post(
        api, fin, "/adjustments/preview", ADMIN, {**under["suggested"], "insight_id": under["id"]}
    )
    adj = await fp.post(
        api,
        fin,
        "/adjustments",
        ADMIN,
        {"data": {**under["suggested"], "insight_id": under["id"]}, "digest": pv["digest"]},
        201,
    )
    assert (await fp.get(api, fin, f"/insights/{under['id']}", VIEWER))["linked_request_id"] == adj[
        "id"
    ]
    clash = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments/preview"),
        ADMIN,
        json={**under["suggested"], "insight_id": under["id"]},
        headers=key(),
    )
    assert clash.status_code in (200, 409)
    twice = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments"),
        ADMIN,
        json={"data": {**under["suggested"], "insight_id": under["id"]}, "digest": pv["digest"]},
        headers=key(),
    )
    assert twice.status_code == 409
    await fp.sql(
        session,
        app_role,
        "update fpna_insights set expires_at = now() - interval '1 day' where id = :i",
        i=under["id"],
    )
    expired = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments/preview"),
        ADMIN,
        json={**under["suggested"], "insight_id": under["id"]},
        headers=key(),
    )
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "stale_preview"
    # Shortage cites the first breach.
    short = await run_forecast(
        api, session, app_role, ids, reserve="900000000.00", include_financing=True
    )
    found = await fp.post(
        api, fin, "/insights/analyse", ADMIN, {"forecast_id": short["id"], "month": month}
    )
    sh = next(i for i in found["items"] if i["kind"] == "shortage")
    assert {e["metric"] for e in sh["evidence"]} == {"first_breach", "peak_gap"}


async def test_f20_a_month_closes_only_when_clean_stays_locked_and_reopens_on_an_independent_decision(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.active_plan(api, ids)
    cid = await cash(session, app_role, ids, "pay", "out", "50000.00", TODAY, hint="contractor")
    stmt, line = uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', 'h', 1)",
        s=stmt,
        o=fin.org,
        a=ids["account"],
        d=TODAY,
    )
    await fp.sql(
        session,
        app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Payment', 'lh', 50000, 0, 'UTR7654321')",
        l=line,
        o=fin.org,
        a=ids["account"],
        s=stmt,
        d=TODAY,
    )
    closure = await fp.post(
        api, fin, "/closures", ADMIN, {"month": f"{MONTH0:%Y-%m}", "reason": "Month end"}, 201
    )
    assert closure["blockers"]
    assert any("Bank rows" in b for b in closure["blockers"])
    refused = await call(
        api,
        "POST",
        fp.path(fin, f"/closures/{closure['id']}/actions"),
        ADMIN,
        json={"expected_version": closure["version"], "action": "submit", "reason": "Try"},
        headers=key(),
    )
    assert refused.status_code == 409
    repeat = await fp.post(
        api, fin, "/closures", ADMIN, {"month": f"{MONTH0:%Y-%m}", "reason": "Month end"}, 201
    )
    assert repeat["id"] == closure["id"]  # preparing again is safe
    excs = await fp.get(
        api, fin, "/exceptions", ADMIN, start=str(MONTH0), end=str(MONTH0), kind="bank"
    )
    assert excs["items"][0]["blocking"] is True
    still = await call(
        api,
        "POST",
        fp.path(fin, f"/exceptions/{excs['items'][0]['id']}/actions"),
        ADMIN,
        json={
            "expected_version": excs["items"][0]["version"],
            "action": "resolve",
            "reason": "Ignore",
            "source": excs["items"][0]["source"],
        },
        headers=key(),
    )
    assert still.status_code == 409  # a difference closes only when its cause is corrected
    row = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    m = await fp.post(
        api,
        fin,
        "/matches",
        ADMIN,
        {
            "bank_row_id": row["id"],
            "bank_version": row["version"],
            "reason": "Payment",
            "allocations": [{"cash_id": str(cid), "version": 1, "amount": "50000.00"}],
        },
        201,
    )
    await fp.decide(api, ids, "/matches", m)
    excs = await fp.get(
        api, fin, "/exceptions", ADMIN, start=str(MONTH0), end=str(MONTH0), kind="bank"
    )
    resolved = await fp.post(
        api,
        fin,
        f"/exceptions/{excs['items'][0]['id']}/actions",
        ADMIN,
        {
            "expected_version": excs["items"][0]["version"],
            "action": "resolve",
            "reason": "Matched",
            "source": excs["items"][0]["source"],
        },
    )
    assert resolved["state"] == "resolved"
    closure = await fp.post(
        api, fin, "/closures", ADMIN, {"month": f"{MONTH0:%Y-%m}", "reason": "Month end"}, 201
    )
    assert [b for b in closure["blockers"] if "Bank" in b or "exception" in b] == []
    closed = await fp.decide(api, ids, "/closures", closure)
    assert closed["status"] == "closed"
    assert closed["snapshot_id"]
    line_key = plan["data"]["lines"][0]["key"]
    move = {
        "kind": "reserve",
        "reason": "Into a closed month",
        "reserve_delta": "1000.00",
        "authority_delta": "0.00",
        "legs": [
            {
                "plan_id": plan["id"],
                "line_key": line_key,
                "month": f"{MONTH0:%Y-%m}",
                "delta": "-1000.00",
                "expected_version": plan["version"],
            }
        ],
    }
    locked = await call(
        api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=move, headers=key()
    )
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "locked_period"
    again = await call(
        api,
        "POST",
        fp.path(fin, "/closures"),
        ADMIN,
        json={"month": f"{MONTH0:%Y-%m}", "reason": "Again"},
        headers=key(),
    )
    assert again.status_code == 409
    asked = await fp.post(
        api,
        fin,
        f"/closures/{closed['id']}/reopen-requests",
        ADMIN,
        {"expected_version": closed["version"], "reason": "A late invoice"},
    )
    assert asked["reopen_pending"] is True
    assert (
        await call(
            api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=move, headers=key()
        )
    ).status_code == 409  # still locked while it is decided
    self_try = await call(
        api,
        "POST",
        fp.path(fin, f"/closures/{closed['id']}/actions"),
        ADMIN,
        json={
            "expected_version": asked["version"],
            "action": "approve",
            "reason": "my own",
            "approval_id": asked["approval_id"],
        },
        headers=key(),
    )
    assert self_try.status_code in (403, 409)
    reopened = await fp.post(
        api,
        fin,
        f"/closures/{closed['id']}/actions",
        PM,
        {
            "expected_version": asked["version"],
            "action": "approve",
            "reason": "Agreed",
            "approval_id": asked["approval_id"],
        },
    )
    assert reopened["reopen_pending"] is False
    assert reopened["snapshot_id"] == closed["snapshot_id"]  # the original snapshot survives
    assert (
        await call(
            api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=move, headers=key()
        )
    ).status_code == 200


async def test_f21_f22_isolation_and_consolidation_with_an_internal_transfer(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    other = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": "birch", "name": "Birch"}), 201
    )
    acc2 = await ok(
        await call(
            api,
            "POST",
            f"/projects/{other['id']}/bank-accounts",
            ADMIN,
            json={
                "name": "Birch",
                "bank_name": "SBI",
                "account_last4": "9999",
                "account_type": "current",
                "opening_balance": "1000000.00",
                "opening_date": str(TODAY - timedelta(days=100)),
            },
        ),
        201,
    )
    for pid, direction in ((fin.project, "out"), (other["id"], "in")):
        src = {
            "module": "fpna",
            "entity_type": "transfer",
            "entity_id": str(uuid.uuid4()),
            "project_id": pid,
            "version": 1,
            "reference": "T1",
            "hint": "other_receipts",
        }
        await fp.sql(
            session,
            app_role,
            "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (gen_random_uuid(), :o, :p, 'transfer:T1', cast(:s as jsonb), :d, 'operating', 'invoiced', 500000, 500000, :due, :due, 'x')",
            o=fin.org,
            p=pid,
            s=json.dumps(src),
            d=direction,
            due=nxt(1),
        )
    await cash(session, app_role, ids, "sales", "in", "2000000.00", nxt(1))
    org = await run_forecast(api, session, app_role, ids, scope="organization")
    assert sorted(org["scope_projects"]) == sorted([fin.project, other["id"]])
    assert D(org["periods"][-1]["closing"]) == D("5000000.00") + D("1000000.00") + D(
        "2000000.00"
    )  # the 5 lakh moved between projects adds nothing
    assert D(org["periods"][1]["other_in"]) == 0
    denied = await call(
        api,
        "POST",
        fp.path(fin, "/forecasts/run"),
        VIEWER,
        json={
            "scope": "organization",
            "as_of": str(TODAY),
            "start": str(MONTH0),
            "months": 3,
            "grain": "month",
            "opening_source_id": ids["account"],
            "reserve": "0.00",
            "include_financing": True,
        },
        headers=key(),
    )
    assert denied.status_code in (403,)
    assert (
        await call(api, "GET", fp.path(fin, "/forecasts"), PM, params={"scope": "organization"})
    ).status_code == 200
    # Another organization sees nothing of this one, by any route.
    for tail in ("/context", f"/forecasts/{org['id']}", f"/budgets/{uuid.uuid4()}", "/overview"):
        r = await call(
            api,
            "GET",
            fp.path(fin, tail),
            inv.BETA,
            params={
                "start": str(TODAY),
                "end": str(TODAY),
                "scope": "project",
                "as_of": str(TODAY),
            },
        )
        assert r.status_code in (403, 404), tail
    assert (await call(api, "GET", fp.path(fin, f"/jobs/{uuid.uuid4()}"), SALES)).status_code == 403
    _ = acc2


async def test_f23_exports_are_scoped_inert_and_expire(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.make_plan(api, ids)
    await fp.post(
        api,
        fin,
        f"/budgets/{plan['id']}/actions",
        ADMIN,
        {
            "expected_version": plan["version"],
            "action": "submit",
            "reason": '=HYPERLINK("http://x","hi")',
        },
    )
    body = {
        "report": "audit",
        "scope": "project",
        "start": str(TODAY),
        "end": str(TODAY),
        "format": "csv",
    }
    assert (
        await call(api, "POST", fp.path(fin, "/exports"), VIEWER, json=body, headers=key())
    ).status_code == 403
    file = await fp.post(api, fin, "/exports", ADMIN, body, 201)
    dl = await call(api, "GET", fin.path(f"/planning-files/{file['document_id']}/download"), ADMIN)
    assert dl.status_code == 200
    assert "'=HYPERLINK" in dl.text  # a formula-like cell is stored as text
    assert "\n=HYPERLINK" not in dl.text
    assert (
        await call(api, "GET", fin.path(f"/planning-files/{file['document_id']}/download"), VIEWER)
    ).status_code == 403
    await fp.sql(
        session,
        app_role,
        "update fpna_export_files set expires_at = now() - interval '1 minute' where document_id = :d",
        d=file["document_id"],
    )
    assert (
        await call(api, "GET", fin.path(f"/planning-files/{file['document_id']}/download"), ADMIN)
    ).status_code == 404
    org_denied = await call(
        api,
        "POST",
        fp.path(fin, "/exports"),
        PM if False else VIEWER,
        json={**body, "scope": "organization"},
        headers=key(),
    )
    assert org_denied.status_code in (403,)
    cash_csv = await fp.post(
        api, fin, "/exports", ADMIN, {**body, "report": "cash", "format": "xlsx"}, 201
    )
    assert cash_csv["name"].endswith(".xlsx")
