# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""The F10 acceptance project, in a LOCAL database: its own synthetic project with

    a Rs 1 crore sale, Rs 45 lakh demanded, Rs 30 lakh cleared by the bank, Rs 5 lakh recorded and not yet
    cleared, Rs 55 lakh not yet billed  ->  unreceived Rs 10 lakh + pending Rs 5 lakh + unbilled Rs 55 lakh
    = Rs 70 lakh of future collections; recognized revenue unavailable.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_f10_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --out ../Implementation_References/RC4_runtime/f10-synthetic.json

The site, the bank account, the invoice and the receipts go through the API; the booking, its two payment
stages and the bank confirmation are inserted as the sales and reconciliation modules would write them.
The script reads the numbers back from the API and refuses to write the file unless they are the expected
ones. One login only (the throttle is untouched). Refuses outside local/test.
"""

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard

TODAY = datetime.now(UTC).date()


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--as", dest="who", default="pm")
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=120)
    login = await http.post("/auth/login", json=creds[args.who])
    login.raise_for_status()
    auth = {"Authorization": f"Bearer {login.json()['access_token']}"}

    async def call(method: str, tail: str, body: Any = None, params: Any = None) -> Any:
        r = await http.request(
            method, tail, json=body, params=params,
            headers={**auth, "Idempotency-Key": uuid.uuid4().hex},
        )  # fmt: skip
        if r.status_code >= 300:
            raise SystemExit(f"{method} {tail} -> {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    project = await call(
        "POST",
        "/projects",
        {"code": f"f10-{uuid.uuid4().hex[:4]}", "name": "F10 Acceptance (synthetic)"},
    )
    pid = project["id"]
    tower = await call("POST", f"/projects/{pid}/towers", {"name": "A", "floors": 5})
    kind = await call("POST", f"/projects/{pid}/unit-types", {"name": "2 BHK", "bedrooms": 2})
    unit = await call(
        "POST", f"/projects/{pid}/units",
        {"tower_id": tower["id"], "unit_type_id": kind["id"], "number": "A-0101", "floor": 1, "position": 1,
         "facing": "East", "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "10000.00",
         "floor_rise_amount": "0.00", "view_charge_amount": "0.00"},
    )  # fmt: skip
    account = await call(
        "POST", f"/projects/{pid}/bank-accounts",
        {"name": "F10 escrow (synthetic)", "bank_name": "Synthetic Bank", "account_last4": "1010", "account_type": "current",
         "opening_balance": "0.00", "opening_date": str(TODAY - timedelta(days=90))},
    )  # fmt: skip
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        booking, lead = uuid.uuid4(), uuid.uuid4()
        number = int(
            await session.scalar(
                text(
                    "select greatest((select coalesce(max(lead_number), 0) from leads where organization_id = :o), (select coalesce(max(booking_number), 0) from bookings where organization_id = :o)) + 1"
                ),
                {"o": org},
            )
            or 1
        )
        phone = f"+9180{uuid.uuid4().int % 10**8:08d}"
        await session.execute(
            text("insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) values (:i, :o, :p, :n, 'F10', :ph)"),
            {"i": lead, "o": org, "p": pid, "n": number, "ph": phone},
        )  # fmt: skip
        await session.execute(
            text("insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, status, booked_on, buyer_name, base_price) values (:i, :o, :p, :n, :u, :l, 'booked', :d, 'F10 Buyer (synthetic)', 10000000)"),
            {"i": booking, "o": org, "p": pid, "n": number, "u": unit["id"], "l": lead, "d": TODAY},
        )  # fmt: skip
        mids: dict[int, Any] = {}
        for seq, name, amount, trigger in (
            (1, "Booking", "4500000.00", "booking"),
            (2, "Construction linked", "5500000.00", "tower_construction"),
        ):
            mids[seq] = await session.scalar(
                text("insert into booking_milestones (organization_id, project_id, booking_id, seq, name, percent, amount, trigger, due_in_days, due_date) values (:o, :p, :b, :s, :n, :pc, :a, :t, 30, :d) returning id"),
                {"o": org, "p": pid, "b": booking, "s": seq, "n": name, "pc": 45 if seq == 1 else 55, "a": amount, "t": trigger, "d": TODAY + timedelta(days=90 * seq)},
            )  # fmt: skip
        await session.commit()
    invoice = await call(
        "POST", f"/projects/{pid}/invoices",
        {"booking_id": str(booking), "milestone_id": str(mids[1]), "due_date": str(TODAY + timedelta(days=30)), "tax_percent": "0"},
    )  # fmt: skip
    cleared = await call(
        "POST", f"/projects/{pid}/payments",
        {"booking_id": str(booking), "amount": "3000000.00", "mode": "bank_transfer", "received_on": str(TODAY),
         "reference": "F10-CLEARED", "auto_allocate": True, "bank_account_id": account["id"]},
    )  # fmt: skip
    pending = await call(
        "POST", f"/projects/{pid}/payments",
        {"booking_id": str(booking), "amount": "500000.00", "mode": "bank_transfer", "received_on": str(TODAY),
         "reference": "F10-PENDING", "auto_allocate": True},
    )  # fmt: skip
    async with create_session_factory(engine)() as session:
        await bind_tenant(session, org)
        stmt, line = uuid.uuid4(), uuid.uuid4()
        await session.execute(
            text("insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'f10.csv', :h, 1)"),
            {"s": stmt, "o": org, "a": account["id"], "d": TODAY, "h": uuid.uuid4().hex},
        )  # fmt: skip
        await session.execute(
            text("insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'F10 receipt', :h, 0, 3000000, 'F10-UTR')"),
            {"l": line, "o": org, "a": account["id"], "s": stmt, "d": TODAY, "h": uuid.uuid4().hex},
        )  # fmt: skip
        await session.execute(
            text("insert into reconciliation_matches (organization_id, bank_line_id, kind, payment_id, status, decided_by, decided_at) values (:o, :l, 'payment', :p, 'confirmed', (select id from users where organization_id = :o limit 1), now())"),
            {"o": org, "l": line, "p": cleared["id"]},
        )  # fmt: skip
        await session.commit()
    await engine.dispose()
    rows = (
        await call(
            "GET", f"/projects/{pid}/fpna/cash",
            params={"start": str(TODAY - timedelta(days=60)), "end": str(TODAY + timedelta(days=800)), "scope": "project", "direction": "in", "limit": 100},
        )
    )["items"]  # fmt: skip

    def part(fragment: str) -> D:
        return sum((D(c["remaining"]) for c in rows if fragment in c["source"]["reference"]), D(0))

    got = {
        "cleared": sum((D(c["amount"]) for c in rows if c["stage"] == "cleared"), D(0)),
        "unreceived_demanded": part("unpaid balance"),
        "pending": part("awaiting the bank"),
        "unbilled": part("not yet billed"),
    }
    want = {
        "cleared": D("3000000"),
        "unreceived_demanded": D("1000000"),
        "pending": D("500000"),
        "unbilled": D("5500000"),
    }
    if got != want:
        raise SystemExit(f"unexpected F10 numbers: {got}")
    revenue = await call(
        "GET", f"/projects/{pid}/fpna/revenue",
        params={"start": str(TODAY.replace(day=1)), "end": str(TODAY.replace(day=28)), "scope": "project"},
    )  # fmt: skip
    if revenue["items"][0]["recognized_revenue"] is not None:
        raise SystemExit("recognized revenue must be unavailable")
    Path(args.out).write_text(
        json.dumps(
            {
                "project_id": pid,
                "organization_id": str(org),
                "booking_id": str(booking),
                "unit_id": unit["id"],
                "bank_account_id": account["id"],
                "invoice_id": invoice["id"],
                "cleared_payment_id": cleared["id"],
                "pending_payment_id": pending["id"],
                "milestone_ids": {str(k): str(v) for k, v in mids.items()},
                "sale": "10000000.00",
                "demanded": "4500000.00",
                "cleared": "3000000.00",
                "pending": "500000.00",
                "unreceived_demanded": "1000000.00",
                "unbilled": "5500000.00",
                "future_collections": "7000000.00",
                "recognized_revenue": None,
            },
            indent=1,
        )
    )
    print(
        f"F10 project {pid}: unreceived 10 lakh + pending 5 lakh + unbilled 55 lakh = 70 lakh; revenue unavailable."
    )


if __name__ == "__main__":
    asyncio.run(main())
