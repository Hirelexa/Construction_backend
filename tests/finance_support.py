"""Shared fixtures and helpers for the Finance tests.

Every test runs as the superuser and as a plain role, where row level security really applies.
Bookings and leads have no API yet (Sales owns them), so the tests insert them directly, the way
the Owners tests do.
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import superuser

ADMIN, PM, SALES, VIEWER, BETA = inv.ADMIN, inv.PM, inv.SALES, inv.VIEWER, inv.BETA
ACCOUNTS, ACCOUNTS2 = "accounts@acme.test", "accounts2@acme.test"
call, ok = inv.call, inv.ok
world = inv.world

TODAY = today_in("Asia/Kolkata")
PLAN = [
    ("On booking", 30, "on_booking"),
    ("Foundation", 30, "on_stage"),
    ("Possession", 40, "on_registration"),
]


@pytest.fixture
async def accounts(world: None, identity: IdentityService, session: AsyncSession) -> None:
    """Two people with the Accounts role, so the two-person rule can be tested."""
    org = await session.scalar(text("select id from organizations where name = 'Acme Builders'"))
    for email in (ACCOUNTS, ACCOUNTS2):
        await identity.create_user(
            org, role_name="Accounts", email=email, name=email.split("@")[0].title() + " Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    accounts: None,
) -> AsyncClient:
    inv._TOKENS.clear()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


class Fin:
    """One project of one organization with a few flats, filled in by ``build``."""

    def __init__(self, site: inv.Site) -> None:
        self.site = site
        self.project = site.project
        self.units = site.units
        self.org = ""
        self.bookings: list[str] = []
        self.n = 0
        self.receipts_account: str | None = None  # made when a receipt first needs one

    def path(self, tail: str) -> str:
        return f"/projects/{self.project}{tail}"


async def build(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    who: str = ADMIN,
    code: str = "cedar",
) -> Fin:
    fin = Fin(await inv.build_site(api, who, code))
    async with inv.tamper(session, app_role):
        fin.org = str(
            await session.scalar(
                text("select organization_id::text from projects where id = :p"), {"p": fin.project}
            )
        )
    return fin


async def booking(
    session: AsyncSession,
    app_role: AppRole,
    fin: Fin,
    unit: str = "A-0101",
    *,
    price: str = "5000000.00",
    status: str = "booked",
    buyer: str = "Walk In Buyer",
    registered: bool = False,
    booked_days_ago: int = 0,
    cancelled_days_ago: int = 0,
) -> str:
    """A booking as Sales will create it, inserted directly. Its agreement value is the price."""
    fin.n += 1
    booking_id, lead_id = uuid.uuid4(), uuid.uuid4()
    registered = registered or status == "registered"
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) "
                "values (:id, :org, :p, :n, 'Lead', :phone)"
            ),
            {
                "id": lead_id, "org": fin.org, "p": fin.project, "n": fin.n,
                "phone": f"+9180000{fin.n:05d}",
            },
        )  # fmt: skip
        await session.execute(
            text(
                "insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, "
                "status, booked_on, buyer_name, base_price, registered_on, cancelled_at, cancel_reason) "
                "values (:id, :org, :p, :n, :u, :l, :s, :booked, :b, :price, :reg, :cat, :why)"
            ),
            {
                "id": booking_id, "org": fin.org, "p": fin.project, "n": fin.n, "u": fin.units[unit],
                "l": lead_id, "s": "registered" if registered else status, "b": buyer,
                "price": Decimal(price),
                "reg": TODAY if registered else None,
                "booked": TODAY - timedelta(days=booked_days_ago),
                "cat": datetime.now(UTC) - timedelta(days=cancelled_days_ago)
                if status == "cancelled"
                else None,
                "why": "x" if status == "cancelled" else None,
            },
        )  # fmt: skip
    fin.bookings.append(str(booking_id))
    return str(booking_id)


async def make_plan(
    api: AsyncClient,
    fin: Fin,
    items: list[tuple[str, float | int | str, str]] | None = None,
    *,
    name: str = "Standard",
    default: bool = True,
    who: str = ADMIN,
) -> dict[str, Any]:
    body = {
        "name": name,
        "is_default": default,
        "milestones": [
            {"name": n, "percent": str(p), "trigger": t, "due_in_days": 7}
            for n, p, t in (items or PLAN)
        ],
    }
    return dict(await ok(await call(api, "POST", fin.path("/payment-plans"), who, json=body), 201))


async def apply_plan(
    api: AsyncClient, fin: Fin, booking_id: str, who: str = ADMIN, **extra: Any
) -> list[dict[str, Any]]:
    response = await call(
        api, "POST", fin.path(f"/bookings/{booking_id}/payment-plan"), who, json=extra
    )
    return list(await ok(response))


async def raise_invoice(
    api: AsyncClient,
    fin: Fin,
    booking_id: str,
    amount: str = "100000.00",
    *,
    tax: str = "0",
    days: int = 30,
    who: str = ADMIN,
    key: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    body = {
        "booking_id": booking_id,
        "amount": amount,
        "due_date": str(TODAY + timedelta(days=days)),
        "tax_percent": tax,
        **extra,
    }
    return dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/invoices"),
                who,
                json=body,
                headers={"Idempotency-Key": key or uuid.uuid4().hex},
            ),
            201,
        )
    )


async def pay(
    api: AsyncClient,
    fin: Fin,
    booking_id: str,
    amount: str = "100000.00",
    *,
    mode: str = "bank_transfer",
    reference: str | None = None,
    day: date | None = None,
    who: str = ADMIN,
    key: str | None = None,
    expect: int = 201,
    **extra: Any,
) -> Any:
    body: dict[str, Any] = {
        "booking_id": booking_id,
        "amount": amount,
        "mode": mode,
        "received_on": str(day or TODAY),
        **extra,
    }
    if mode != "cash" and "bank_account_id" not in body:
        # Anything but cash names the account it was paid into (the server refuses it otherwise).
        if fin.receipts_account is None:
            fin.receipts_account = (await account(api, fin, "Receipts"))["id"]
        body["bank_account_id"] = fin.receipts_account
    if mode != "cash" and "reference" not in body:
        body["reference"] = reference or uuid.uuid4().hex[:12]
    if reference is not None:
        body["reference"] = reference
    if mode in ("cheque", "demand_draft") and "instrument_date" not in body:
        body["instrument_date"] = str(day or TODAY)
    response = await call(
        api,
        "POST",
        fin.path("/payments"),
        who,
        json=body,
        headers={"Idempotency-Key": key or uuid.uuid4().hex},
    )
    return await ok(response, expect) if expect in (200, 201) else response


async def get(api: AsyncClient, fin: Fin, tail: str, who: str = ADMIN, **params: Any) -> Any:
    return await ok(await call(api, "GET", fin.path(tail), who, params=params))


async def post(
    api: AsyncClient, fin: Fin, tail: str, body: dict[str, Any], who: str = ADMIN, expect: int = 200
) -> Any:
    return await ok(await call(api, "POST", fin.path(tail), who, json=body), expect)


async def account(
    api: AsyncClient,
    fin: Fin,
    name: str = "Collections",
    *,
    opening: str = "0.00",
    opening_date: date | None = None,
    who: str = ADMIN,
) -> dict[str, Any]:
    return dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/bank-accounts"),
                who,
                json={
                    "name": name,
                    "bank_name": "State Bank",
                    "account_last4": "1234",
                    "account_type": "current",
                    "opening_balance": opening,
                    "opening_date": str(opening_date or TODAY - timedelta(days=400)),
                },
            ),
            201,
        )
    )


async def head(
    api: AsyncClient, fin: Fin, name: str = "Construction", who: str = ADMIN
) -> dict[str, Any]:
    return dict(
        await ok(await call(api, "POST", fin.path("/expense-heads"), who, json={"name": name}), 201)
    )


async def expense(
    api: AsyncClient,
    fin: Fin,
    head_id: str,
    amount: str = "1000.00",
    *,
    day: date | None = None,
    account_id: str | None = None,
    who: str = ADMIN,
    **extra: Any,
) -> dict[str, Any]:
    body = {
        "head_id": head_id,
        "amount": amount,
        "expense_date": str(day or TODAY),
        "payee": "Acme Contractors",
        **({"bank_account_id": account_id} if account_id else {}),
        **extra,
    }
    return dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/expenses"),
                who,
                json=body,
                headers={"Idempotency-Key": uuid.uuid4().hex},
            ),
            201,
        )
    )


async def sql(session: AsyncSession, app_role: AppRole, statement: str, **params: Any) -> Any:
    """Run one statement as the superuser (to set up, or to try to tamper) and commit it."""
    async with inv.tamper(session, app_role):
        result = await session.execute(text(statement), params)
        return result.first() if result.cursor is not None and result.returns_rows else None  # type: ignore[attr-defined]


@asynccontextmanager
async def as_superuser(session: AsyncSession, app_role: AppRole) -> AsyncIterator[None]:
    async with superuser(session, app_role):
        yield


async def backdate_invoice(
    session: AsyncSession, app_role: AppRole, invoice_id: str, days: int
) -> None:
    """Make an invoice older, to test overdue. Invoices are records, so the freezing trigger is
    switched off for this one set-up statement only."""
    async with inv.tamper(session, app_role):
        await session.execute(text("alter table invoices disable trigger invoices_frozen"))
        await session.execute(
            text(
                "update invoices set issued_on = issued_on - CAST(:d AS integer), "
                "due_date = due_date - CAST(:d AS integer) where id = :i"
            ),
            {"d": days, "i": uuid.UUID(invoice_id)},
        )
        await session.execute(text("alter table invoices enable trigger invoices_frozen"))


async def run_due_milestones(session: AsyncSession, app_role: AppRole) -> int:
    """What ``python -m app.cli complete-milestones`` does: one bounded batch, outside any tenant."""
    from app.modules.finance.billing import BillingService

    async with inv.tamper(session, app_role):
        return await BillingService(session).complete_due(batch=200)


def body_of(response: Response) -> dict[str, Any]:
    return dict(response.json())


async def add_spend(
    session: AsyncSession, app_role: AppRole, fin: Fin, amount: str, days_ago: int = 3
) -> None:
    """Marketing spend, inserted directly (it has its own API in the marketing module)."""
    async with inv.tamper(session, app_role):
        source = await session.scalar(
            text(
                "insert into lead_sources (organization_id, name, kind) values (:o, :n, 'offline') "
                "on conflict (organization_id, name) do update set kind = 'offline' returning id"
            ),
            {"o": uuid.UUID(fin.org), "n": "Hoarding"},
        )
        await session.execute(
            text(
                "insert into spend_entries (organization_id, project_id, source_id, spend_date, amount, "
                "origin, created_by_label) values (:o, :p, :s, :d, :a, 'manual', 'test')"
            ),
            {
                "o": uuid.UUID(fin.org),
                "p": uuid.UUID(fin.project),
                "s": source,
                "d": TODAY - timedelta(days=days_ago),
                "a": Decimal(amount),
            },
        )


async def add_adjustment(
    session: AsyncSession,
    app_role: AppRole,
    fin: Fin,
    account_id: str,
    kind: str,
    amount: str,
    days_ago: int,
) -> None:
    """Bank interest or charges, inserted directly (the reconciliation actions create them too)."""
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into bank_adjustments (organization_id, bank_account_id, kind, amount, adj_date) "
                "values (:o, :a, :k, :m, :d)"
            ),
            {
                "o": uuid.UUID(fin.org),
                "a": uuid.UUID(account_id),
                "k": kind,
                "m": Decimal(amount),
                "d": TODAY - timedelta(days=days_ago),
            },
        )
