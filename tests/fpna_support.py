"""Shared set-up for the financial planning (RC4) tests: a project with departments, cost codes, a
lender, a bank account, approval workflows for every subject and a few source records."""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.sp_support import ADMIN, PM, approval_workflow, call, key, ok

TODAY = fs.TODAY
# The fiscal year that contains today (April to March), so utilization of dated records is in range.
FY = date(TODAY.year if TODAY.month >= 4 else TODAY.year - 1, 4, 1)
SUBJECTS = (
    "fpna_budget",
    "fpna_adjustment",
    "fpna_revenue",
    "fpna_facility",
    "fpna_debt_event",
    "fpna_match",
    "fpna_closure",
    "fpna_transfer",
)
P = "/fpna"


def path(fin: fs.Fin, tail: str) -> str:
    return fin.path(P + tail)


async def sql(session: AsyncSession, app_role: AppRole, statement: str, **params: Any) -> None:
    async with inv.tamper(session, app_role):
        await session.execute(text(statement), params)


async def world(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> dict[str, Any]:
    fin = await fs.build(api, session, app_role)
    ids: dict[str, Any] = {"fin": fin}
    for name in ("marketing", "construction", "sales"):
        ids[name] = str(uuid.uuid4())
    ids["centre"], ids["cat_a"], ids["cat_b"] = (
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )
    ids["lender"] = str(uuid.uuid4())
    async with inv.tamper(session, app_role):
        for name in ("marketing", "construction", "sales"):
            await session.execute(
                text("insert into departments (id, organization_id, name) values (:i, :o, :n)"),
                {"i": ids[name], "o": fin.org, "n": name.title()},
            )
        await session.execute(
            text(
                "insert into cost_codes (id, organization_id, project_id, code, name, cost_type) values (:i, :o, :p, 'CC1', 'Centre', 'direct')"
            ),
            {"i": ids["centre"], "o": fin.org, "p": fin.project},
        )
        for k, code in (("cat_a", "CA"), ("cat_b", "CB")):
            await session.execute(
                text(
                    "insert into cost_codes (id, organization_id, project_id, code, name, cost_type, parent_id) values (:i, :o, :p, :c, :c, 'direct', :par)"
                ),
                {"i": ids[k], "o": fin.org, "p": fin.project, "c": code, "par": ids["centre"]},
            )
        await session.execute(
            text(
                "insert into fpna_lenders (id, organization_id, name) values (:i, :o, 'State Bank')"
            ),
            {"i": ids["lender"], "o": fin.org},
        )
    for subject in SUBJECTS:
        await approval_workflow(api, session, app_role, fin, subject, PM)
    ids["account"] = (
        await fs.account(
            api, fin, "Escrow", opening="5000000.00", opening_date=TODAY - timedelta(days=200)
        )
    )["id"]
    ids["admin_id"] = str(
        await session.scalar(text("select id from users where email = :e"), {"e": ADMIN})
    )
    return ids


def dims(ids: dict[str, Any], dept: str = "marketing", cat: str = "cat_a") -> dict[str, str]:
    return {"department_id": ids[dept], "cost_center_id": ids["centre"], "category_id": ids[cat]}


def plan_input(
    ids: dict[str, Any],
    *,
    annual: str = "12000000.00",
    method: str = "equal",
    name: str = "FY budget",
    lines: list[dict[str, Any]] | None = None,
    fiscal: date = FY,
) -> dict[str, Any]:
    return {
        "name": name, "fiscal_start": str(fiscal), "owner_id": ids["admin_id"], "currency": "INR", "policy": "approval",
        "lines": lines or [{"key": str(uuid.uuid4()), "dimensions": dims(ids), "annual": annual, "method": method, "months": []}],
    }  # fmt: skip


async def post(
    api: AsyncClient, fin: fs.Fin, tail: str, who: str, body: Any, expect: int = 200
) -> Any:
    response = await call(api, "POST", path(fin, tail), who, json=body, headers=key())
    assert response.status_code == expect, f"{tail}: {response.status_code} {response.text[:600]}"
    return response.json()


async def get(
    api: AsyncClient, fin: fs.Fin, tail: str, who: str = ADMIN, expect: int = 200, **params: Any
) -> Any:
    response = await call(api, "GET", path(fin, tail), who, params=params)
    assert response.status_code == expect, f"{tail}: {response.status_code} {response.text[:600]}"
    return response.json()


async def make_plan(
    api: AsyncClient, ids: dict[str, Any], data: dict[str, Any] | None = None, who: str = ADMIN
) -> dict[str, Any]:
    fin = ids["fin"]
    data = data or plan_input(ids)
    pv = await post(api, fin, "/budgets/preview", who, data)
    return dict(
        await post(
            api, fin, "/budgets", who, {"data": pv["normalized"], "digest": pv["digest"]}, 201
        )
    )


async def decide(
    api: AsyncClient,
    ids: dict[str, Any],
    base: str,
    rec: dict[str, Any],
    steps: tuple[str, ...] = ("submit", "approve"),
) -> dict[str, Any]:
    """Submit as the maker, decide as the checker; ``activate`` is by the checker too."""
    fin = ids["fin"]
    for action in steps:
        who = ADMIN if action in ("submit", "cancel") else PM
        body = {
            "expected_version": rec["version"],
            "action": action,
            "reason": f"{action} for the test",
        }
        if action in ("approve", "return", "reject"):
            body["approval_id"] = rec["approval_id"]
        rec = dict(await post(api, fin, f"{base}/{rec['id']}/actions", who, body))
    return rec


async def active_plan(
    api: AsyncClient, ids: dict[str, Any], data: dict[str, Any] | None = None
) -> dict[str, Any]:
    plan = await make_plan(api, ids, data)
    return await decide(api, ids, "/budgets", plan, ("submit", "approve", "activate"))


async def map_sources(
    session: AsyncSession,
    app_role: AppRole,
    ids: dict[str, Any],
    *modules: str,
    dept: str = "marketing",
    cat: str = "cat_a",
) -> None:
    fin = ids["fin"]
    for module in modules:
        await sql(
            session,
            app_role,
            "insert into fpna_source_mappings (id, organization_id, project_id, module, key_id, department_id, cost_center_id, category_id) values (gen_random_uuid(), :o, :p, :m, null, :d, :c, :t)",
            o=fin.org,
            p=fin.project,
            m=module,
            d=ids[dept],
            c=ids["centre"],
            t=ids[cat],
        )


async def expense(
    session: AsyncSession,
    app_role: AppRole,
    ids: dict[str, Any],
    amount: str,
    day: date,
    ref: str = "ref",
) -> None:
    fin = ids["fin"]
    head = await session.scalar(
        text("select id from expense_heads where organization_id = :o limit 1"), {"o": fin.org}
    )
    if head is None:
        head = uuid.uuid4()
        await sql(
            session,
            app_role,
            "insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site', 'operating')",
            h=head,
            o=fin.org,
        )
    await sql(
        session,
        app_role,
        "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:o, :p, :h, :a, :d, 'Vendor', 'manual', :r)",
        o=fin.org,
        p=fin.project,
        h=head,
        a=Decimal(amount),
        d=day,
        r=f"{ref}-{uuid.uuid4().hex[:6]}",
    )


def month_of(plan: dict[str, Any], index: int) -> str:
    return str(plan["data"]["lines"][0]["months"][index]["month"])


__all__ = ["ADMIN", "FY", "PM", "TODAY", "ok"]


async def fingerprint_of(session: AsyncSession, app_role: AppRole, org: str, project: str) -> str:
    """What the planning forecast stamps on a snapshot: it changes when any record it reads changes."""
    from app.modules.fpna.svc_forecast import ForecastMixin

    async with inv.tamper(session, app_role):
        return await ForecastMixin(session)._fingerprint(uuid.UUID(org), uuid.UUID(project))
