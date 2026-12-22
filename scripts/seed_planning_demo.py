# ruff: noqa: ASYNC240 - a local seeding script: long lines, fixed SQL, blocking file writes, printed output
"""Synthetic data for the sales planning, payments and cash flow screens, in a LOCAL database.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_planning_demo --api http://127.0.0.1:8099 \\
      --credentials-file /private/tmp/claude-501/demo_credentials.json --ids-file docs/sales-planning/synthetic-ids.json

Refuses to run unless the environment is local/test and the database is on this machine with "demo" or
"test" in its name. Everything goes through the running API except what the API cannot create (users,
bookings, the approval team and a construction milestone), which is inserted like the test suite does.
Passwords are generated here, written only to ``--credentials-file`` (mode 0600) and never printed; the
ids file holds identifiers only.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.core.security.passwords import PasswordService
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.service import AuditContext, IdentityService
from app.modules.leads.seed import ensure_default_sources

CONTEXT = AuditContext(actor_label="seed:planning-demo")
TODAY = datetime.now(UTC).date()
ORG = "Synthetic Builders"
ROLES = {
    "admin": ("Administrator", "admin"),
    "pm": ("Project manager", "project.manager"),
    "accounts": ("Accounts", "accounts.maker"),
    "accounts_checker": ("Accounts", "accounts.checker"),
    "sales": ("Sales executive", "sales.exec"),
    "viewer": ("Viewer", "viewer"),
}
UNITS = [
    ("A-0101", "A", 1, 1, "2 BHK", "East", "800.00", "1000.00", "5000.00"),
    ("A-0102", "A", 1, 2, "3 BHK", "West", "1100.00", "1400.00", "5000.00"),
    ("A-0201", "A", 2, 1, "2 BHK", "East", "800.00", "1000.00", "5100.00"),
    ("A-0202", "A", 2, 2, "3 BHK", "North", "1100.00", "1400.00", "5100.00"),
    ("B-0101", "B", 1, 1, "2 BHK", "South", "800.00", "1000.00", "4800.00"),
    ("B-0201", "B", 2, 1, "3 BHK", "East", "1100.00", "1400.00", "4900.00"),
    ("B-0301", "B", 3, 1, "2 BHK", "East", "800.00", "1000.00", "4900.00"),
    ("B-0302", "B", 3, 2, "3 BHK", "West", "1100.00", "1400.00", "4900.00"),
]


def first_of_month(add: int = 0) -> date:
    n = TODAY.year * 12 + TODAY.month - 1 + add
    return date(n // 12, n % 12 + 1, 1)


def guard(api: str) -> str:
    settings = get_settings()
    url = os.environ.get("DATABASE_URL", settings.database_url)
    host = urlparse(url).hostname or ""
    name = urlparse(url).path.rsplit("/", 1)[-1]
    if settings.environment not in ("local", "test"):
        sys.exit("Refusing: this only runs in the local and test environments.")
    if host not in ("localhost", "127.0.0.1", "::1") or not any(
        w in name for w in ("demo", "test")
    ):
        sys.exit(f"Refusing: '{name}' on '{host}' is not a local disposable demo/test database.")
    if (urlparse(api).hostname or "") not in ("localhost", "127.0.0.1", "::1"):
        sys.exit("Refusing: the API must be on this machine.")
    return url


class Client:
    def __init__(self, base: str) -> None:
        self.http = httpx.AsyncClient(base_url=base.rstrip("/") + "/api/v1", timeout=120)
        self.tokens: dict[str, str] = {}

    async def login(self, who: str, email: str, password: str) -> None:
        r = await self.http.post("/auth/login", json={"email": email, "password": password})
        r.raise_for_status()
        self.tokens[who] = r.json()["access_token"]

    async def call(
        self,
        who: str,
        method: str,
        path: str,
        body: Any = None,
        expect: tuple[int, ...] = (200, 201),
    ) -> Any:
        r = await self.http.request(
            method,
            path,
            json=body,
            headers={
                "Authorization": f"Bearer {self.tokens[who]}",
                "Idempotency-Key": uuid.uuid4().hex,
            },
        )
        if r.status_code not in expect:
            sys.exit(f"{method} {path} -> {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--ids-file", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    settings = get_settings().model_copy(update={"database_url": url})
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    cred_path = Path(args.credentials_file)
    credentials: dict[str, dict[str, str]] = {}
    if cred_path.exists():
        credentials = json.loads(cred_path.read_text())
    org_id: uuid.UUID
    async with factory() as session:
        identity = IdentityService(session, PasswordService.from_settings(settings))
        found = await session.scalar(
            text("select id from organizations where name = :n"), {"n": ORG}
        )
        if found is None:
            org = await identity.create_organization(ORG, CONTEXT)
            org_id = org.id
            await bind_tenant(session, org_id)
            await ensure_default_sources(session, org_id)
            for key, (role, local) in ROLES.items():
                password = secrets.token_urlsafe(18)
                email = f"{local}@synthetic.test"
                await identity.create_user(
                    org_id, role_name=role, email=email, name=local.replace(".", " ").title(),
                    password=password, context=CONTEXT,
                )  # fmt: skip
                credentials[key] = {"email": email, "password": password}
            await session.commit()
            cred_path.parent.mkdir(parents=True, exist_ok=True)
            cred_path.write_text(json.dumps(credentials, indent=1))
            cred_path.chmod(0o600)
        else:
            org_id = found
            if not credentials:
                sys.exit(
                    "The organization exists but the credentials file does not; start from a fresh database."
                )
    api = Client(args.api)
    for who, cred in credentials.items():
        await api.login(who, cred["email"], cred["password"])
    ids: dict[str, Any] = {
        "organization_id": str(org_id),
        "users": {},
        "bookings": [],
        "invoices": [],
    }
    me = await api.call("admin", "GET", "/auth/me")
    async with engine.begin() as conn:
        for who, cred in credentials.items():
            ids["users"][who] = {
                "id": str(
                    await conn.scalar(
                        text("select id from users where email = :e"), {"e": cred["email"]}
                    )
                ),
                "email": cred["email"],
                "role": ROLES[who][0],
            }
    _ = me
    project = await api.call(
        "admin", "POST", "/projects", {"code": "cedar", "name": "Cedar (synthetic)"}
    )
    pid = project["id"]
    p = f"/projects/{pid}"
    ids["project_id"] = pid
    towers: dict[str, str] = {}
    types: dict[str, str] = {}
    units: dict[str, str] = {}
    for name, floors in (("A", 10), ("B", 6)):
        towers[name] = (
            await api.call("admin", "POST", f"{p}/towers", {"name": name, "floors": floors})
        )["id"]
    for name, beds in (("2 BHK", 2), ("3 BHK", 3)):
        types[name] = (
            await api.call("admin", "POST", f"{p}/unit-types", {"name": name, "bedrooms": beds})
        )["id"]
    for number, tower, floor, pos, kind, facing, carpet, saleable, rate in UNITS:
        units[number] = (
            await api.call(
                "admin", "POST", f"{p}/units",
                {"tower_id": towers[tower], "unit_type_id": types[kind], "number": number, "floor": floor,
                 "position": pos, "facing": facing, "carpet_area": carpet, "saleable_area": saleable,
                 "base_rate": rate, "floor_rise_amount": "0.00", "view_charge_amount": "0.00"},
            )
        )["id"]  # fmt: skip
    ids.update(towers=towers, unit_types=types, units=units)
    plan = await api.call(
        "admin", "POST", f"{p}/payment-plans",
        {"name": "Construction linked", "is_default": True, "milestones": [
            {"name": "Booking", "percent": "10", "trigger": "on_booking", "due_in_days": 0},
            {"name": "Agreement", "percent": "10", "trigger": "on_agreement", "due_in_days": 30},
            {"name": "Plinth", "percent": "25", "trigger": "on_stage", "due_in_days": 7,
             "expected_on": str(first_of_month(2))},
            {"name": "Possession", "percent": "55", "trigger": "on_registration", "due_in_days": 7}]},
    )  # fmt: skip
    ids["payment_plan_id"] = plan["id"]
    account = await api.call(
        "admin", "POST", f"{p}/bank-accounts",
        {"name": "Collections", "bank_name": "Synthetic Bank", "account_last4": "0001",
         "account_type": "current", "opening_balance": "2500000.00",
         "opening_date": str(TODAY - timedelta(days=90))},
    )  # fmt: skip
    ids["bank_account_id"] = account["id"]
    # Bookings, one milestone and the approval team: inserted directly, as Sales and Project Management would.
    team_roles: dict[str, uuid.UUID] = {}
    async with engine.begin() as conn:
        await conn.execute(text("select set_config('app.org_id', :o, true)"), {"o": str(org_id)})
        for n, (number, buyer, price) in enumerate(
            (("A-0101", "Asha Verma", "5000000.00"), ("A-0102", "Bharat Rao", "7000000.00"),
             ("B-0101", "Chitra Iyer", "4800000.00"), ("B-0201", "Dev Malhotra", "6860000.00")),
            start=1,
        ):  # fmt: skip
            booking_id, lead_id = uuid.uuid4(), uuid.uuid4()
            await conn.execute(
                text("insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) values (:i, :o, :p, :n, :f, :ph)"),
                {"i": lead_id, "o": org_id, "p": pid, "n": n, "f": buyer.split()[0], "ph": f"+91800000{n:04d}"},
            )  # fmt: skip
            await conn.execute(
                text("insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, status, booked_on, buyer_name, base_price) values (:i, :o, :p, :n, :u, :l, 'booked', :d, :b, :price)"),
                {"i": booking_id, "o": org_id, "p": pid, "n": n, "u": units[number], "l": lead_id,
                 "d": TODAY - timedelta(days=20), "b": buyer, "price": Decimal(price)},
            )  # fmt: skip
            ids["bookings"].append(
                {"id": str(booking_id), "unit": number, "buyer": buyer, "price": price}
            )
        milestone = uuid.uuid4()
        await conn.execute(
            text("insert into unit_milestones (id, organization_id, project_id, tower_id, unit_id, seq, code, name, trigger_type, status) select :i, :o, :p, u.tower_id, u.id, 1, 'M1', 'Plinth', 'tower_construction', 'approved' from units u where u.id = :u"),
            {"i": milestone, "o": org_id, "p": pid, "u": units["A-0101"]},
        )  # fmt: skip
        ids["milestone_id"] = str(milestone)
        checker = uuid.UUID(ids["users"]["pm"]["id"])
        for subject in ("sales_plan", "marketing_plan", "billing_batch", "refund_request"):
            team_role = uuid.uuid4()
            employee: uuid.UUID = uuid.uuid4()
            await conn.execute(
                text(
                    "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)"
                ),
                {"i": team_role, "o": org_id, "p": pid, "n": f"{subject} approver"},
            )
            known = await conn.scalar(
                text("select id from employees where user_id = :u"), {"u": checker}
            )
            if known:
                employee = known
            else:
                await conn.execute(
                    text(
                        "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Approver', current_date)"
                    ),
                    {"i": employee, "o": org_id, "c": f"E{str(employee)[:6]}", "u": checker},
                )
            await conn.execute(
                text(
                    "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')"
                ),
                {"o": org_id, "p": pid, "r": team_role, "e": employee},
            )
            team_roles[subject] = team_role
    for subject in team_roles:
        flow = await api.call(
            "admin",
            "POST",
            f"{p}/approval-workflows",
            {"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
        await api.call(
            "admin",
            "POST",
            f"{p}/approval-levels",
            {
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": str(team_roles[subject]),
            },
        )
        await api.call(
            "admin",
            "PUT",
            f"{p}/approval-workflows/{flow['id']}",
            {"name": f"{subject} flow", "subject_type": subject, "status": "active"},
        )
    # Agreements: the plan applied to each booking, one demand and one verified-style receipt on the first.
    for b in ids["bookings"]:
        await api.call("admin", "POST", f"{p}/bookings/{b['id']}/payment-plan", {})
    first = ids["bookings"][0]["id"]
    invoice = await api.call(
        "accounts",
        "POST",
        f"{p}/invoices",
        {
            "booking_id": first,
            "amount": "500000.00",
            "due_date": str(TODAY + timedelta(days=15)),
            "tax_percent": "0",
        },
    )
    ids["invoices"].append(invoice["id"])
    payment = await api.call(
        "accounts",
        "POST",
        f"{p}/payments",
        {
            "booking_id": first,
            "amount": "200000.00",
            "mode": "bank_transfer",
            "received_on": str(TODAY),
            "reference": "SYN-UTR-0001",
        },
    )
    ids["payment_id"] = payment["id"]
    sales = await api.call(
        "admin", "POST", f"{p}/sales-plans",
        {"name": "Synthetic plan", "date_from": str(first_of_month()), "date_to": str(first_of_month(5)),
         "currency": "INR", "owner_id": ids["users"]["admin"]["id"], "method": "tower",
         "lines": [{"month": str(first_of_month(i)), "tower_id": towers["A" if i % 2 == 0 else "B"],
                    "quantity": 2, "area_per_unit_sqft": "1000", "rate_per_sqft": "5000",
                    "premium_per_unit": "0.00", "discount_per_unit": "0.00", "payment_plan_id": plan["id"]}
                   for i in range(4)]},
    )  # fmt: skip
    ids["sales_plan_id"] = sales["id"]
    scenario = await api.call(
        "admin", "POST", f"{p}/forecast-scenarios",
        {"name": "Baseline", "kind": "baseline", "sales_plan_id": sales["id"], "price_multiplier": "1",
         "units_per_month": 0, "cancellation": "0", "cpl": "0.00", "conversion": "0",
         "collection_lag_days": 0, "loan_lag_days": 0, "milestone_delay_days": 0, "cost_multiplier": "1",
         "payable_shift_days": 0, "financing": "0.00", "currency": "INR"},
    )  # fmt: skip
    ids["scenario_id"] = scenario["id"]
    job = await api.call(
        "admin", "POST", f"{p}/cashflow-forecasts/recalculate",
        {"sales_plan_id": sales["id"], "as_of": str(TODAY), "date_from": str(first_of_month()),
         "date_to": str(first_of_month(6)), "grain": "month", "reserve": "0.00",
         "opening_source_id": account["id"], "currency": "INR", "scenario_id": scenario["id"]},
        expect=(200, 202),
    )  # fmt: skip
    ids["forecast_job_id"] = job["job_id"]
    Path(args.ids_file).write_text(json.dumps(ids, indent=1) + "\n")
    await api.http.aclose()
    await engine.dispose()
    print(f"Seeded {ORG}: project {pid}, {len(ids['bookings'])} bookings. Ids: {args.ids_file}")


if __name__ == "__main__":
    asyncio.run(main())
