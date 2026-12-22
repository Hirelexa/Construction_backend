# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""RC4.1 additions: lenders, source mappings, source coverage, basis snapshots, debt evidence, cash state,
and the closed-period lock on the legacy money tables."""

import uuid
from datetime import date

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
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
