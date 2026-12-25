"""Shared steps of the acceptance fixture builders (synthetic data only, through a ``Runtime``).

Every step either finds what an earlier run made (by a fixed project code and fixed synthetic names)
or makes it; nothing existing outside the fixture's own project is changed, and nothing is deleted.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

from scripts.fixture_runtime import Runtime

TODAY = datetime.now(UTC).date()
# The fiscal year (April to March) that contains the day the fixture is built.
FY = date(TODAY.year if TODAY.month >= 4 else TODAY.year - 1, 4, 1)
FY_LABEL = f"FY {FY.year}-{(FY.year + 1) % 100:02d}"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class FixtureError(SystemExit):
    """A fixture cannot be built or does not hold its expected figures; nothing more is written."""


def month_start(day: date, add: int = 0) -> date:
    k = day.year * 12 + day.month - 1 + add
    return date(k // 12, k % 12 + 1, 1)


def money(value: Any) -> str:
    return f"{D(str(value)):.2f}"


async def project(rt: Runtime, code: str, name: str) -> tuple[str, bool]:
    """The fixture project with this fixed code: (id, made now)."""
    found = await rt.scalar(
        "select id from projects where organization_id = :o and code = :c", c=code
    )
    if found is not None:
        return str(found), False
    made = await rt.call("maker", "POST", "/projects", {"code": code, "name": name})
    return str(made["id"]), True


async def employee_of(rt: Runtime, who: str) -> uuid.UUID:
    """The checker's employee record (made, as "(synthetic)", only when the account has none)."""
    email = rt.email(who)
    found = await rt.scalar(
        "select e.id from employees e join users u on u.id = e.user_id where u.email = :e and e.organization_id = :o",
        e=email,
    )
    if found is not None:
        return uuid.UUID(str(found))
    user = await rt.scalar(
        "select id from users where email = :e and organization_id = :o", e=email
    )
    if user is None:
        raise FixtureError(f"the {who} account ({email}) does not exist in this organization")
    made = uuid.uuid4()
    await rt.execute(
        "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Fixture approver (synthetic)', current_date)",
        i=made,
        c=f"FX{made.hex[:6].upper()}",
        u=user,
    )
    return made


async def workflows(rt: Runtime, pid: str, subjects: tuple[str, ...]) -> None:
    """A one-level approval workflow per subject, decided by the checker (never the maker)."""
    emp = await employee_of(rt, "checker")
    for subject in subjects:
        role = uuid.uuid4()
        await rt.execute(
            "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)",
            i=role,
            p=pid,
            n=f"{subject} approver (synthetic)",
        )
        await rt.execute(
            "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')",
            p=pid,
            r=role,
            e=emp,
        )
        flow = await rt.call(
            "maker",
            "POST",
            f"/projects/{pid}/approval-workflows",
            {"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
        await rt.call(
            "maker",
            "POST",
            f"/projects/{pid}/approval-levels",
            {
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": str(role),
            },
        )
        await rt.call(
            "maker",
            "PUT",
            f"/projects/{pid}/approval-workflows/{flow['id']}",
            {"name": f"{subject} flow", "subject_type": subject, "status": "active"},
        )


async def decide(
    rt: Runtime, pid: str, base: str, rec: dict[str, Any], steps: tuple[str, ...]
) -> dict[str, Any]:
    """Submit as the maker; approve and activate as the checker."""
    for action in steps:
        who = "maker" if action in ("submit", "cancel") else "checker"
        body: dict[str, Any] = {
            "expected_version": rec["version"],
            "action": action,
            "reason": f"{action}: synthetic fixture",
        }
        if action in ("approve", "return", "reject"):
            body["approval_id"] = rec["approval_id"]
        rec = await rt.call(who, "POST", f"/projects/{pid}/fpna/{base}/{rec['id']}/actions", body)
    return dict(rec)


async def department(rt: Runtime, name: str = "Marketing") -> uuid.UUID:
    found = await rt.scalar(
        "select id from departments where organization_id = :o and name = :n limit 1", n=name
    )
    if found is not None:
        return uuid.UUID(str(found))
    made = uuid.uuid4()
    await rt.execute(
        "insert into departments (id, organization_id, name) values (:i, :o, :n)", i=made, n=name
    )
    return made


async def cost_codes(
    rt: Runtime, pid: str, names: tuple[str, ...]
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A cost centre 'CC1' and one category per name ('MK1', 'MK2', ...) in the fixture project."""
    centre, cats = uuid.uuid4(), [uuid.uuid4() for _ in names]
    await rt.execute(
        "insert into cost_codes (id, organization_id, project_id, code, name, cost_type) values (:i, :o, :p, 'CC1', 'Marketing centre (synthetic)', 'direct')",
        i=centre,
        p=pid,
    )
    for n, (c, name) in enumerate(zip(cats, names, strict=True)):
        await rt.execute(
            "insert into cost_codes (id, organization_id, project_id, code, name, cost_type, parent_id) values (:i, :o, :p, :c, :n, 'direct', :par)",
            i=c,
            p=pid,
            c=f"MK{n + 1}",
            n=name,
            par=centre,
        )
    return centre, cats


async def budget(
    rt: Runtime,
    pid: str,
    name: str,
    dept: uuid.UUID,
    centre: uuid.UUID,
    cats: list[uuid.UUID],
    annual: str,
) -> dict[str, Any]:
    """An approved, active annual budget with one equal-spread line per category."""
    owner = await rt.scalar("select id from users where email = :e", e=rt.email("maker"))
    lines = [
        {"key": str(uuid.uuid4()), "dimensions": {"department_id": str(dept), "cost_center_id": str(centre), "category_id": str(c)}, "annual": annual, "method": "equal", "months": []}
        for c in cats
    ]  # fmt: skip
    data = {
        "name": name,
        "fiscal_start": str(FY),
        "owner_id": str(owner),
        "currency": "INR",
        "policy": "approval",
        "lines": lines,
    }
    pv = await rt.call("maker", "POST", f"/projects/{pid}/fpna/budgets/preview", data)
    plan = await rt.call(
        "maker",
        "POST",
        f"/projects/{pid}/fpna/budgets",
        {"data": pv["normalized"], "digest": pv["digest"]},
    )
    return await decide(rt, pid, "budgets", plan, ("submit", "approve", "activate"))


async def plan_by_name(rt: Runtime, pid: str, name: str) -> dict[str, Any]:
    """The active budget an earlier run made, and its line keys by category code."""
    rows = await rt.rows(
        "select p.id, p.version, l.key, c.code from fpna_plans p join fpna_plan_lines l on l.plan_id = p.id join cost_codes c on c.id = l.category_id where p.project_id = :p and p.name = :n and p.status = 'active' order by c.code",
        p=pid,
        n=name,
    )
    if not rows:
        raise FixtureError(
            f"project {pid} exists but has no active budget '{name}' (an interrupted run?). Nothing was changed; build it in a fresh disposable database."
        )
    return {
        "id": str(rows[0].id),
        "version": rows[0].version,
        "lines": {r.code: str(r.key) for r in rows},
    }


async def map_module(
    rt: Runtime, pid: str, module: str, dept: uuid.UUID, centre: uuid.UUID, cat: uuid.UUID
) -> None:
    await rt.execute(
        "insert into fpna_source_mappings (id, organization_id, project_id, module, key_id, department_id, cost_center_id, category_id) values (gen_random_uuid(), :o, :p, :m, null, :d, :c, :t)",
        p=pid,
        m=module,
        d=dept,
        c=centre,
        t=cat,
    )


async def expense(rt: Runtime, pid: str, amount: str, day: date, payee: str, ref: str) -> None:
    """A paid expense row (an isolated synthetic fixture; the expense API belongs to another module)."""
    head = await rt.scalar(
        "select id from expense_heads where organization_id = :o and name = 'Site' limit 1"
    )
    if head is None:
        head = uuid.uuid4()
        await rt.execute(
            "insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site', 'operating')",
            h=head,
        )
    await rt.execute(
        "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:o, :p, :h, :a, :d, :y, 'manual', :r)",
        p=pid,
        h=head,
        a=D(amount),
        d=day,
        y=payee,
        r=ref,
    )


async def bank_account(
    rt: Runtime, pid: str, name: str, last4: str, opening: str, opened: date
) -> str:
    made = await rt.call(
        "maker",
        "POST",
        f"/projects/{pid}/bank-accounts",
        {
            "name": name,
            "bank_name": "Synthetic Bank",
            "account_last4": last4,
            "account_type": "current",
            "opening_balance": opening,
            "opening_date": str(opened),
        },
    )
    return str(made["id"])


async def account_by_name(rt: Runtime, pid: str, name: str) -> str:
    found = await rt.scalar(
        "select id from bank_accounts where project_id = :p and name = :n", p=pid, n=name
    )
    if found is None:
        raise FixtureError(f"project {pid} has no bank account '{name}' (an interrupted run?)")
    return str(found)


async def cash_assumption(
    rt: Runtime,
    pid: str,
    key: str,
    direction: str,
    amount: str,
    due: date,
    *,
    klass: str = "operating",
    hint: str = "booking",
    stage: str = "invoiced",
    cleared: bool = False,
) -> None:
    """A cash-plan line (the way the forecast tests make one). Made once per key and project."""
    import json

    have = await rt.scalar(
        "select count(*) from fpna_cash where project_id = :p and obligation_key = :k",
        p=pid,
        k=f"assumption:{key}",
    )
    if have:
        return
    src = {
        "module": "sales",
        "entity_type": "manual",
        "entity_id": str(uuid.uuid4()),
        "project_id": pid,
        "version": 1,
        "reference": f"{key} (synthetic)",
        "hint": hint,
    }
    await rt.execute(
        "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, cleared_on, forecast_on, digest) values (gen_random_uuid(), :o, :p, :k, cast(:s as jsonb), :d, :c, :st, :a, :r, :due, :cl, :due, 'fixture')",
        p=pid,
        k=f"assumption:{key}",
        s=json.dumps(src),
        d=direction,
        c=klass,
        st="cleared" if cleared else stage,
        a=D(amount),
        r=D(0) if cleared else D(amount),
        due=due,
        cl=due if cleared else None,
    )


async def forecast(
    rt: Runtime,
    pid: str,
    account: str,
    *,
    reserve: str = "0.00",
    include: bool = True,
    months: int = 3,
) -> dict[str, Any]:
    """Run a forecast through the API (a snapshot whose inputs have not moved is reused)."""
    body = {
        "scope": "project",
        "as_of": str(TODAY),
        "start": str(month_start(TODAY)),
        "months": months,
        "grain": "month",
        "opening_source_id": account,
        "reserve": reserve,
        "include_financing": include,
    }
    job = await rt.call("maker", "POST", f"/projects/{pid}/fpna/forecasts/run", body)
    state: dict[str, Any] = {}
    for _ in range(60):
        state = await rt.call("maker", "GET", f"/projects/{pid}/fpna/jobs/{job['id']}")
        if state["state"] in ("succeeded", "failed"):
            break
        await rt.settle()
    if state.get("state") != "succeeded":
        raise FixtureError(f"the forecast did not finish: {state}")
    result: dict[str, Any] = await rt.call(
        "maker", "GET", f"/projects/{pid}/fpna/forecasts/{state['result_id']}"
    )
    return result


async def version_of(rt: Runtime, pid: str, forecast_id: str) -> dict[str, Any]:
    got: dict[str, Any] = await rt.call(
        "maker", "GET", f"/projects/{pid}/fpna/forecast-versions/{forecast_id}"
    )
    return got
