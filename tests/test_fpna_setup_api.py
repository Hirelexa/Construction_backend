# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""RC4.1 additions: lenders, source mappings, source coverage, basis snapshots, debt evidence, cash state,
and the closed-period lock on the legacy money tables."""

import uuid
from datetime import date, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call, key
from tests.test_fpna_treasury_api import TODAY, cash, terms


async def test_lenders_are_created_edited_and_listed_with_versions(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    made = await fp.post(api, fin, "/lenders", ADMIN, {"name": "HDFC Bank"}, 201)
    assert made["version"] == 1
    assert made["active"] is True
    dup = await call(
        api, "POST", fp.path(fin, "/lenders"), ADMIN, json={"name": "hdfc bank"}, headers=key()
    )
    assert dup.status_code == 409
    stale = await call(
        api,
        "PATCH",
        fp.path(fin, f"/lenders/{made['id']}"),
        ADMIN,
        json={"expected_version": 9, "name": "X Bank"},
        headers=key(),
    )
    assert stale.status_code == 409
    edited = await call(
        api,
        "PATCH",
        fp.path(fin, f"/lenders/{made['id']}"),
        ADMIN,
        json={"expected_version": 1, "active": False},
        headers=key(),
    )
    assert edited.status_code == 200
    assert edited.json()["version"] == 2
    page = await fp.get(api, fin, "/lenders", VIEWER, active="true")
    assert made["id"] not in [x["id"] for x in page["items"]]
    assert (
        await call(
            api, "POST", fp.path(fin, "/lenders"), VIEWER, json={"name": "Nope Bank"}, headers=key()
        )
    ).status_code == 403


async def test_source_mappings_are_validated_unique_and_versioned(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    body = {
        "module": "payroll",
        "department_id": ids["construction"],
        "cost_center_id": ids["centre"],
        "category_id": ids["cat_a"],
    }
    made = await fp.post(api, fin, "/source-mappings", ADMIN, body, 201)
    assert made["version"] == 1
    again = await call(
        api, "POST", fp.path(fin, "/source-mappings"), ADMIN, json=body, headers=key()
    )
    assert again.status_code == 409
    bad = await call(
        api,
        "POST",
        fp.path(fin, "/source-mappings"),
        ADMIN,
        json={**body, "module": "labour_cost", "category_id": str(uuid.uuid4())},
        headers=key(),
    )
    assert bad.status_code == 422
    changed = await call(
        api,
        "PUT",
        fp.path(fin, f"/source-mappings/{made['id']}"),
        ADMIN,
        json={**body, "category_id": ids["cat_b"], "expected_version": 1},
        headers=key(),
    )
    assert changed.status_code == 200
    assert changed.json()["version"] == 2
    stale = await call(
        api,
        "DELETE",
        fp.path(fin, f"/source-mappings/{made['id']}"),
        ADMIN,
        params={"expected_version": 1},
        headers=key(),
    )
    assert stale.status_code == 409
    gone = await call(
        api,
        "DELETE",
        fp.path(fin, f"/source-mappings/{made['id']}"),
        ADMIN,
        params={"expected_version": 2},
        headers=key(),
    )
    assert gone.status_code == 200
    assert (await fp.get(api, fin, "/source-mappings", VIEWER, module="payroll"))["items"] == []


async def test_sources_say_what_is_missing_and_never_pretend_it_is_zero(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    got = await fp.get(api, fin, "/sources", VIEWER)
    by = {s["source"]: s for s in got["items"]}
    for missing in ("procurement", "accounting_revenue"):
        assert by[missing]["status"] == "unavailable"
        assert by[missing]["dependency"]["missing_entities"]
        assert by[missing]["records"] == 0
    assert "payroll" in got["unmapped_modules"]


async def test_basis_snapshots_return_twelve_weights_that_sum_to_one(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    prev = date(fp.FY.year - 1, fp.FY.month, 5)
    head = await fs.head(api, fin)
    for amount, day in (("1000.00", prev), ("3000.00", date(prev.year, 6, 5))):
        await fp.sql(
            session, app_role,
            "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:o, :p, :h, :a, :d, 'V', 'manual', :r)",
            o=fin.org, p=fin.project, h=head["id"], a=amount, d=day, r=uuid.uuid4().hex[:8],
        )  # fmt: skip
    got = await fp.get(
        api, fin, "/basis-snapshots", VIEWER, method="history", fiscal_start=str(fp.FY)
    )
    assert len(got["items"]) == 1
    w = got["items"][0]["weights"]
    assert len(w) == 12
    assert (
        sum(float(x["weight"]) for x in w) == 1.0
        or abs(sum(float(x["weight"]) for x in w) - 1) < 1e-6
    )
    empty = await fp.get(
        api, fin, "/basis-snapshots", VIEWER, method="sales", fiscal_start=str(fp.FY)
    )
    assert empty["items"] == []


async def test_closed_months_refuse_legacy_money_changes_until_reopened(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    head = await fs.head(api, fin)
    month = date(fs.TODAY.year, fs.TODAY.month, 1)
    first = await fs.expense(api, fin, head["id"], "100.00", day=month)
    closure = uuid.uuid4()
    await fs.sql(
        session, app_role,
        "insert into fpna_closures (id, organization_id, project_id, month, status, version, reason, blockers, checks) values (:c, :o, :p, :m, 'closed', 1, 'Month end', '[]'::jsonb, '[]'::jsonb)",
        c=closure, o=fin.org, p=fin.project, m=month,
    )  # fmt: skip
    await fs.sql(
        session, app_role,
        "insert into fpna_period_locks (organization_id, project_id, month, closure_id, locked) values (:o, :p, :m, :c, true)",
        o=fin.org, p=fin.project, m=month, c=closure,
    )  # fmt: skip
    refused = await call(
        api, "POST", fin.path("/expenses"), ADMIN,
        json={"head_id": head["id"], "amount": "5.00", "expense_date": str(month), "payee": "Late"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )  # fmt: skip
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "locked_period"
    assert first["id"]
    await fs.sql(
        session,
        app_role,
        "update fpna_period_locks set locked = false where project_id = :p",
        p=fin.project,
    )
    ok_now = await call(
        api, "POST", fin.path("/expenses"), ADMIN,
        json={"head_id": head["id"], "amount": "5.00", "expense_date": str(month), "payee": "Late"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )  # fmt: skip
    assert ok_now.status_code == 201


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def test_debt_evidence_has_its_own_purpose_and_grant_and_cash_state_has_a_version(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    fac = await fp.post(
        api,
        fin,
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="50000.00", rate="0.100000", term=12),
        201,
    )
    files = {"file": ("sanction.png", PNG, "image/png")}
    up = await call(
        api,
        "POST",
        fp.path(fin, f"/facilities/{fac['id']}/evidence"),
        ADMIN,
        files=files,
        headers=key(),
    )
    assert up.status_code == 201, up.text
    assert up.json()["document_id"]
    denied = await call(
        api,
        "POST",
        fp.path(fin, f"/facilities/{fac['id']}/evidence"),
        VIEWER,
        files=files,
        headers=key(),
    )
    assert denied.status_code == 403
    cid = await cash(session, app_role, ids, "st", "out", "100.00", TODAY, hint="contractor")
    state = await fp.get(api, fin, f"/cash/{cid}/state", VIEWER)
    assert state["version"] >= 1
    assert state["remaining"] == "100.00"
    assert state["matched"] == "0.00"


async def test_every_module_a_mapping_can_hold_is_listed_and_other_projects_cannot_touch_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    # the forecast adapters key budget utilization by these; the list must show every one it can hold
    for module in ("expense", "marketing_plan", "marketing_spend", "contractor", "labour_cost"):
        body = {
            "module": module,
            "department_id": ids["marketing"],
            "cost_center_id": ids["centre"],
            "category_id": ids["cat_a"],
        }
        await fp.post(api, fin, "/source-mappings", ADMIN, body, 201)
    page = await fp.get(api, fin, "/source-mappings", VIEWER)
    assert sorted(m["module"] for m in page["items"]) == sorted(
        ["expense", "marketing_plan", "marketing_spend", "contractor", "labour_cost"]
    )
    # a stored value outside the known list is still shown, never a 500
    await fp.sql(
        session, app_role,
        "update fpna_source_mappings set module = 'legacy_kind' where project_id = :p and module = 'expense'",
        p=fin.project,
    )  # fmt: skip
    shown = await fp.get(api, fin, "/source-mappings", VIEWER)
    assert "legacy_kind" in [m["module"] for m in shown["items"]]
    other = await fs.build(api, session, app_role, code="other")
    mine = page["items"][0]
    for method, tail in (("DELETE", f"/source-mappings/{mine['id']}"),):
        response = await call(
            api, method, fp.path(other, tail), ADMIN, params={"expected_version": 1}, headers=key()
        )
        assert response.status_code == 404
    assert (await fp.get(api, other, "/source-mappings", ADMIN))["items"] == []
    denied = await call(api, "GET", fp.path(fin, "/source-mappings"), fs.SALES)
    assert denied.status_code == 403


async def test_an_unexpected_failure_still_answers_with_the_error_envelope_and_cors_headers() -> (
    None
):
    from fastapi import FastAPI
    from httpx import ASGITransport

    from app.core.errors import register_exception_handlers

    app = FastAPI()
    app.state.cors_origins = ("http://127.0.0.1:5173",)
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret detail")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        ok = await client.get("/boom", headers={"Origin": "http://127.0.0.1:5173"})
        other = await client.get("/boom", headers={"Origin": "http://evil.example"})
    assert ok.status_code == 500
    assert ok.json()["error"]["code"] == "internal_error"
    assert "secret" not in ok.text
    assert ok.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"
    assert "access-control-allow-origin" not in other.headers


async def test_closing_a_month_through_the_planning_flow_locks_the_legacy_money_apis_until_an_independent_reopen(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    from tests.sp_support import PM
    from tests.test_fpna_treasury_api import MONTH0

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    head = await fs.head(api, fin)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.pay(api, fin, booking, "1000.00")  # open month: allowed

    closure = await fp.post(
        api, fin, "/closures", ADMIN, {"month": f"{MONTH0:%Y-%m}", "reason": "Month end"}, 201
    )
    assert closure["blockers"] == []
    closed = await fp.decide(api, ids, "/closures", closure)
    assert closed["status"] == "closed"

    def refused(response: Any) -> None:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "locked_period"

    refused(await fs.pay(api, fin, booking, "1.00", expect=409))
    refused(
        await call(
            api, "POST", fin.path("/expenses"), ADMIN, headers={"Idempotency-Key": uuid.uuid4().hex},
            json={"head_id": head["id"], "amount": "5.00", "expense_date": str(fs.TODAY), "payee": "X"},
        )
    )  # fmt: skip
    refused(
        await call(
            api, "POST", fin.path("/invoices"), ADMIN, headers={"Idempotency-Key": uuid.uuid4().hex},
            json={
                "booking_id": booking, "amount": "100.00", "tax_percent": "0",
                "due_date": str(fs.TODAY + timedelta(days=10)),
            },
        )
    )  # fmt: skip
    refused(
        await call(
            api, "POST", fin.path("/investments"), ADMIN, headers={"Idempotency-Key": uuid.uuid4().hex},
            json={"kind": "equity", "source_name": "Founder", "amount": "100.00", "invested_on": str(fs.TODAY)},
        )
    )  # fmt: skip

    asked = await fp.post(
        api, fin, f"/closures/{closed['id']}/reopen-requests", ADMIN,
        {"expected_version": closed["version"], "reason": "A late receipt"},
    )  # fmt: skip
    refused(await fs.pay(api, fin, booking, "1.00", expect=409))  # still locked while undecided
    own = await call(
        api, "POST", fp.path(fin, f"/closures/{closed['id']}/actions"), ADMIN, headers=key(),
        json={
            "expected_version": asked["version"], "action": "approve", "reason": "mine",
            "approval_id": asked["approval_id"],
        },
    )  # fmt: skip
    assert own.status_code in (403, 409)
    await fp.post(
        api, fin, f"/closures/{closed['id']}/actions", PM,
        {
            "expected_version": asked["version"], "action": "approve", "reason": "Agreed",
            "approval_id": asked["approval_id"],
        },
    )  # fmt: skip
    await fs.pay(api, fin, booking, "1.00")  # the independent approval opened the month


async def test_a_viewer_reads_only_the_names_of_people_the_records_name(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    from sqlalchemy import text

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await fp.active_plan(api, ids)
    assert (
        await call(api, "GET", fp.path(fin, "/lookups"), VIEWER, params={"kind": "user"})
    ).status_code == 403  # the directory stays closed to a viewer
    async with inv.tamper(session, app_role):
        others = (
            await session.scalars(
                text("select id from users where organization_id = :o and id <> :a limit 3"),
                {"o": fin.org, "a": ids["admin_id"]},
            )
        ).all()
    asked = [ids["admin_id"], *[str(x) for x in others], str(uuid.uuid4())]
    got = await call(api, "GET", fp.path(fin, "/people"), VIEWER, params={"ids": asked})
    assert got.status_code == 200, got.text
    items = got.json()["items"]
    assert str(ids["admin_id"]) in [i["id"] for i in items]
    assert set(items[0]) == {"id", "name"}  # nothing but a display name
    named = {i["id"] for i in items}
    assert str(uuid.UUID(asked[-1])) not in named  # an unknown id is simply absent
    referenced = {str(ids["admin_id"])}
    async with inv.tamper(session, app_role):
        audit = {
            str(x)
            for x in (
                await session.scalars(
                    text("select distinct actor_id from planning_audit where project_id = :p"),
                    {"p": fin.project},
                )
            ).all()
            if x
        }
    assert named <= referenced | audit  # only people some record of the project names
    assert (
        await call(api, "GET", fp.path(fin, "/people"), fs.SALES, params={"ids": asked})
    ).status_code == 403
