# ruff: noqa: S607 - fixed commands for a disposable database; long fixture lines
"""Real concurrency: independent connections, independent transactions, committed data.

The other planning tests share one transaction, which cannot show a race. These run against their
own disposable database (``<name>_c_test``, dropped and rebuilt for the module) through the real
application, with every request on its own connection, and fire the competing requests together.
Each asserts what the database and the locks guarantee: exactly one winner, no double posting, no
lost update, and the same answer for a retried key.
"""

import asyncio
import io
import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.clock import today_in
from app.core.config import get_settings
from app.core.security.passwords import PasswordService
from app.main import create_app
from app.modules.auth.service import IdentityService
from app.modules.automations.outbox import OutboxProcessor
from app.modules.forecast.service import process_pending
from tests import test_inventory_api as inv
from tests.support import GOOD_PASSWORD, SYSTEM

pytestmark = pytest.mark.concurrency
ADMIN, PM = inv.ADMIN, inv.PM
TODAY = today_in("Asia/Kolkata")


def _conc_url() -> str:
    url = make_url(os.environ["TEST_DATABASE_URL"])
    assert url.database is not None
    assert url.database.endswith("_test")
    return url.set(database=url.database.removesuffix("_test") + "_c_test").render_as_string(
        hide_password=False
    )


@pytest_asyncio.fixture(scope="module")
async def conc() -> AsyncIterator[dict[str, Any]]:
    """A rebuilt disposable database, the application on it, and a signed-in world."""
    url = _conc_url()
    name = make_url(url).database
    admin = create_async_engine(
        make_url(url).set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    async with admin.connect() as c:
        await c.execute(text(f'drop database if exists "{name}" with (force)'))
        await c.execute(text(f'create database "{name}"'))
    await admin.dispose()
    env = {**os.environ, "DATABASE_URL": url, "ENVIRONMENT": "test"}
    subprocess.run(  # noqa: ASYNC221 - one-off blocking setup before any traffic
        ["uv", "run", "alembic", "upgrade", "head"], env=env, check=True, capture_output=True
    )
    settings = get_settings().model_copy(update={"database_url": url})
    app = create_app(settings)
    engine: AsyncEngine = create_async_engine(url, pool_size=20)
    async with app.router.lifespan_context(app):
        async with engine.begin():  # the organization and its people, committed
            pass
        passwords = PasswordService(time_cost=1, memory_kib=1024, parallelism=1)
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(engine, expire_on_commit=False) as s:
            identity = IdentityService(s, passwords)
            org = await identity.create_organization("Acme Builders", SYSTEM)
            for role, email in (("Administrator", ADMIN), ("Project manager", PM)):
                await identity.create_user(
                    org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
                    password=GOOD_PASSWORD, context=SYSTEM,
                )  # fmt: skip
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            inv._TOKENS.clear()
            site = await inv.build_site(client, ADMIN, "cedar")
            yield {"client": client, "engine": engine, "site": site, "org": str(org.id), "n": 0}
    await engine.dispose()


async def sql(conc: dict[str, Any], statement: str, **params: Any) -> Any:
    async with conc["engine"].begin() as conn:
        result = await conn.execute(text(statement), params)
        return result.all() if result.returns_rows else None


async def scalar(conc: dict[str, Any], statement: str, **params: Any) -> Any:
    rows = await sql(conc, statement, **params)
    return rows[0][0] if rows else None


def key() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


async def api(conc: dict[str, Any], method: str, tail: str, who: str = ADMIN, **kw: Any) -> Any:
    return await inv.call(
        conc["client"], method, f"/projects/{conc['site'].project}{tail}", who, **kw
    )


async def new_booking(
    conc: dict[str, Any], unit: str, price: str = "5000000.00", status: str = "booked"
) -> str:
    conc["n"] += 1
    n = 1000 + conc["n"] + int(uuid.uuid4().int % 100000)
    booking, lead = uuid.uuid4(), uuid.uuid4()
    p = conc["site"].project
    await sql(conc, "insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) values (:i, :o, :p, :n, 'Lead', :ph)",
              i=lead, o=conc["org"], p=p, n=n, ph=f"+91{n:010d}"[:13])  # fmt: skip
    await sql(conc, "insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, status, booked_on, buyer_name, base_price)"
                    " values (:i, :o, :p, :n, :u, :l, :s, current_date, 'Buyer', :price)",
              i=booking, o=conc["org"], p=p, n=n, u=conc["site"].units[unit], l=lead, s=status, price=Decimal(price))  # fmt: skip
    return str(booking)


async def fresh_unit(conc: dict[str, Any]) -> str:
    conc["n"] += 1
    number = f"Z-{conc['n']:04d}"
    made = await api(conc, "POST", "/units", json={"tower_id": conc["site"].towers["A"], "unit_type_id": next(iter(conc["site"].types.values())), "number": number, "floor": 3 + conc["n"] % 6, "position": 5 + conc["n"], "facing": "East", "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00", "floor_rise_amount": "0.00", "view_charge_amount": "0.00"})  # fmt: skip
    assert made.status_code == 201, made.text
    conc["site"].units[number] = made.json()["id"]
    return number


async def clean_file(conc: dict[str, Any], purpose: str = "payment_proof") -> str:
    made = await api(conc, "POST", "/planning-files", data={"purpose": purpose},
                     files={"file": ("p.pdf", io.BytesIO(b"%PDF-1.4\n" + uuid.uuid4().bytes * 8), "application/pdf")}, headers=key())  # fmt: skip
    assert made.status_code == 201, made.text
    await sql(
        conc,
        "update planning_files set scan_status = 'clean' where id = :i",
        i=made.json()["document_id"],
    )
    return str(made.json()["document_id"])


async def invoice_for(conc: dict[str, Any], booking: str, amount: str = "100000.00") -> str:
    made = await api(
        conc,
        "POST",
        "/invoices",
        json={
            "booking_id": booking,
            "amount": amount,
            "due_date": str(TODAY + timedelta(days=5)),
            "tax_percent": "0",
        },
        headers=key(),
    )
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


async def pay(conc: dict[str, Any], booking: str, amount: str, **extra: Any) -> Any:
    return await api(conc, "POST", "/payments", json={"booking_id": booking, "amount": amount, "mode": "bank_transfer", "reference": uuid.uuid4().hex[:12], "received_on": str(TODAY), **extra}, headers=key())  # fmt: skip


async def test_two_sessions_cannot_both_book_one_unit(conc: dict[str, Any]) -> None:
    """The database refuses the second live booking of a unit, even when both insert together."""
    unit = conc["site"].units["B-0101"]
    p = conc["site"].project
    gate = asyncio.Event()
    outcomes: list[str] = []

    async def attempt(n: int) -> None:
        lead = uuid.uuid4()
        async with conc["engine"].connect() as conn:
            trans = await conn.begin()
            await conn.execute(text("insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) values (:i, :o, :p, :n, 'L', :ph)"),
                               {"i": lead, "o": conc["org"], "p": p, "n": 9000 + n, "ph": f"+9170000{n:05d}"})  # fmt: skip
            await gate.wait()
            try:
                await conn.execute(text("insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, status, booked_on, buyer_name, base_price)"
                                        " values (gen_random_uuid(), :o, :p, :n, :u, :l, 'booked', current_date, 'B', 1000)"),
                                   {"o": conc["org"], "p": p, "n": 9000 + n, "u": unit, "l": lead})  # fmt: skip
                await trans.commit()
                outcomes.append("booked")
            except IntegrityError:
                await trans.rollback()
                outcomes.append("refused")

    tasks = [asyncio.create_task(attempt(n)) for n in (1, 2, 3)]
    await asyncio.sleep(0.2)
    gate.set()
    await asyncio.gather(*tasks)
    assert sorted(outcomes) == ["booked", "refused", "refused"]
    assert (
        await scalar(
            conc,
            "select count(*) from bookings where unit_id = :u and status <> 'cancelled'",
            u=unit,
        )
        == 1
    )


async def test_the_same_proof_is_submitted_once_when_sent_together(conc: dict[str, Any]) -> None:
    booking = await new_booking(conc, "A-0101")
    proof = await clean_file(conc)
    body = {
        "booking_id": booking,
        "amount": "40000.00",
        "mode": "bank_transfer",
        "reference": "UTRSAME00001",
        "received_on": str(TODAY),
        "proof_id": proof,
        "auto_allocate": True,
    }
    results = await asyncio.gather(
        *[api(conc, "POST", "/payment-submissions", json=body, headers=key()) for _ in range(5)]
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 409, 409, 409, 409], [r.text[:120] for r in results]
    assert (
        await scalar(conc, "select count(*) from payment_submissions where proof_id = :p", p=proof)
        == 1
    )
    # The same key sent together returns one answer.
    other = await clean_file(conc)
    body2 = {**body, "proof_id": other, "reference": "UTRSAME00002"}
    same = {"Idempotency-Key": "same-key-for-all-001"}
    answers = await asyncio.gather(
        *[api(conc, "POST", "/payment-submissions", json=body2, headers=same) for _ in range(5)]
    )
    assert {r.status_code for r in answers} == {201}
    assert len({r.json()["id"] for r in answers}) == 1
    assert (
        await scalar(
            conc, "select count(*) from payment_submissions where reference = 'UTRSAME00002'"
        )
        == 1
    )


async def test_verifying_together_records_one_receipt(conc: dict[str, Any]) -> None:
    booking = await new_booking(conc, "A-0102")
    await invoice_for(conc, booking)
    proof = await clean_file(conc)
    made = await api(conc, "POST", "/payment-submissions", json={"booking_id": booking, "amount": "30000.00", "mode": "bank_transfer", "reference": "UTRVERIFY0001", "received_on": str(TODAY), "proof_id": proof, "auto_allocate": True}, headers=key())  # fmt: skip
    sub = made.json()
    results = await asyncio.gather(*[
        api(conc, "POST", f"/payment-submissions/{sub['id']}/actions", PM, json={"action": "verify", "expected_version": sub["version"]}, headers=key())
        for _ in range(4)
    ])  # fmt: skip
    assert sorted(r.status_code for r in results).count(200) == 1, [
        (r.status_code, r.text[:100]) for r in results
    ]
    assert await scalar(conc, "select count(*) from payments where booking_id = :b", b=booking) == 1


async def test_two_payments_cannot_allocate_more_than_an_invoice_owes(conc: dict[str, Any]) -> None:
    booking = await new_booking(conc, "A-0201")
    invoice = await invoice_for(conc, booking, "100000.00")
    results = await asyncio.gather(
        *[pay(conc, booking, "80000.00", auto_allocate=True) for _ in range(3)]
    )
    assert all(r.status_code == 201 for r in results), [r.text[:120] for r in results]
    received = await scalar(conc, "select received_amount from invoices where id = :i", i=invoice)
    allocated = await scalar(
        conc,
        "select coalesce(sum(amount), 0) from payment_allocations where invoice_id = :i and voided_at is null",
        i=invoice,
    )
    assert (
        Decimal(received) == Decimal("100000.00") == Decimal(allocated)
    )  # never more than owed, no lost update
    assert await scalar(
        conc,
        "select coalesce(sum(allocated_amount), 0) from payments where booking_id = :b",
        b=booking,
    ) == Decimal("100000.00")


async def test_two_refund_requests_cannot_exceed_the_settlement(conc: dict[str, Any]) -> None:
    booking = await new_booking(conc, "A-0202")
    await invoice_for(conc, booking)
    paid = await pay(conc, booking, "100000.00", auto_allocate=True)
    await sql(
        conc,
        "update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' where id = :b",
        b=booking,
    )
    settlement = await api(
        conc,
        "POST",
        f"/bookings/{booking}/settlement",
        json={"forfeited_amount": "20000.00", "reason": "Charge"},
    )
    assert settlement.status_code == 201, settlement.text
    body = {
        "settlement_id": settlement.json()["id"],
        "payment_id": paid.json()["id"],
        "currency": "INR",
        "amount": "80000.00",
        "reason": "Refund",
    }
    results = await asyncio.gather(
        *[api(conc, "POST", "/refund-requests", json=body, headers=key()) for _ in range(4)]
    )
    assert sorted(r.status_code for r in results) == [201, 422, 422, 422], [
        r.text[:100] for r in results
    ]
    assert (
        await scalar(
            conc, "select count(*) from refund_requests where payment_id = :p", p=paid.json()["id"]
        )
        == 1
    )


async def make_workflow(conc: dict[str, Any], subject: str) -> None:
    p, org = conc["site"].project, conc["org"]
    approver = await scalar(
        conc,
        "select u.id from users u join accounts a on a.id = u.account_id where a.email = :e",
        e=PM,
    )
    role, employee = (
        uuid.uuid4(),
        await scalar(conc, "select id from employees where user_id = :u", u=approver),
    )
    await sql(
        conc,
        "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)",
        i=role,
        o=org,
        p=p,
        n=f"{subject} approver",
    )
    if employee is None:
        employee = uuid.uuid4()
        await sql(conc, "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Approver', current_date)", i=employee, o=org, c=f"E{employee.hex[:6]}", u=approver)  # fmt: skip
    await sql(conc, "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')", o=org, p=p, r=role, e=employee)  # fmt: skip
    flow = (
        await api(
            conc,
            "POST",
            "/approval-workflows",
            json={"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
    ).json()
    await api(
        conc,
        "POST",
        "/approval-levels",
        json={
            "workflow_id": flow["id"],
            "level_order": 1,
            "name": "Checker",
            "approver_role_id": str(role),
        },
    )
    await api(
        conc,
        "PUT",
        f"/approval-workflows/{flow['id']}",
        json={"name": f"{subject} flow", "subject_type": subject, "status": "active"},
    )


async def plan_world(conc: dict[str, Any]) -> tuple[dict[str, Any], str]:
    plan = (
        await api(
            conc,
            "POST",
            "/payment-plans",
            json={
                "name": f"Std {uuid.uuid4().hex[:5]}",
                "is_default": False,
                "milestones": [
                    {"name": "Booking", "percent": "10", "trigger": "on_booking", "due_in_days": 0},
                    {
                        "name": "Agreement",
                        "percent": "10",
                        "trigger": "on_agreement",
                        "due_in_days": 30,
                    },
                    {"name": "Plinth", "percent": "25", "trigger": "on_stage", "due_in_days": 7},
                    {"name": "Slab", "percent": "30", "trigger": "on_stage", "due_in_days": 7},
                    {
                        "name": "Possession",
                        "percent": "25",
                        "trigger": "on_registration",
                        "due_in_days": 7,
                    },
                ],
            },
        )
    ).json()
    owner = await scalar(
        conc,
        "select u.id::text from users u join accounts a on a.id = u.account_id where a.email = :e",
        e=ADMIN,
    )
    return plan, owner


def month0() -> str:
    return str(date(TODAY.year, TODAY.month, 1))


async def test_two_approvers_deciding_together_approve_once(conc: dict[str, Any]) -> None:
    await make_workflow(conc, "sales_plan")
    plan, owner = await plan_world(conc)
    body = {"name": "Race plan", "date_from": month0(), "date_to": str(TODAY + timedelta(days=150)), "currency": "INR", "owner_id": owner, "method": "tower",
            "lines": [{"month": month0(), "tower_id": conc["site"].towers["A"], "quantity": 1, "area_per_unit_sqft": "1000", "rate_per_sqft": "5000", "premium_per_unit": "0.00", "discount_per_unit": "0.00", "payment_plan_id": plan["id"]}]}  # fmt: skip
    made = (await api(conc, "POST", "/sales-plans", json=body, headers=key())).json()
    sent = (
        await api(
            conc,
            "POST",
            f"/sales-plans/{made['id']}/actions",
            json={"action": "submit", "expected_version": made["version"]},
            headers=key(),
        )
    ).json()
    approve = {
        "action": "approve",
        "expected_version": sent["version"],
        "approval_request_id": sent["approval_id"],
    }
    results = await asyncio.gather(
        *[
            api(conc, "POST", f"/sales-plans/{sent['id']}/actions", PM, json=approve, headers=key())
            for _ in range(4)
        ]
    )
    assert sorted(r.status_code for r in results).count(200) == 1, [
        (r.status_code, r.text[:90]) for r in results
    ]
    assert (
        await scalar(conc, "select status from sales_plans where id = :i", i=sent["id"])
        == "approved"
    )
    assert (
        await scalar(
            conc,
            "select count(*) from sales_plan_versions where plan_id = :i and status = 'approved'",
            i=sent["id"],
        )
        == 1
    )
    assert (
        await scalar(
            conc,
            "select count(*) from approval_actions where request_id = :r and kind = 'approved'",
            r=sent["approval_id"],
        )
        == 1
    )
    # Two concurrent activations of overlapping plans: the exclusion constraint lets one through.
    rival = (
        await api(conc, "POST", "/sales-plans", json={**body, "name": "Rival"}, headers=key())
    ).json()
    rival_sent = (
        await api(
            conc,
            "POST",
            f"/sales-plans/{rival['id']}/actions",
            json={"action": "submit", "expected_version": 1},
            headers=key(),
        )
    ).json()
    await api(conc, "POST", f"/sales-plans/{rival['id']}/actions", PM, json={"action": "approve", "expected_version": rival_sent["version"], "approval_request_id": rival_sent["approval_id"]}, headers=key())  # fmt: skip
    approved = (await api(conc, "GET", f"/sales-plans/{sent['id']}")).json()
    rival_ok = (await api(conc, "GET", f"/sales-plans/{rival['id']}")).json()
    both = await asyncio.gather(
        api(conc, "POST", f"/sales-plans/{approved['id']}/actions", PM, json={"action": "activate", "expected_version": approved["version"]}, headers=key()),
        api(conc, "POST", f"/sales-plans/{rival_ok['id']}/actions", PM, json={"action": "activate", "expected_version": rival_ok["version"]}, headers=key()),
    )  # fmt: skip
    assert sorted(r.status_code for r in both) == [200, 409], [r.text[:100] for r in both]
    assert (
        await scalar(
            conc,
            "select count(*) from sales_plans where project_id = :p and status = 'active'",
            p=conc["site"].project,
        )
        == 1
    )


async def test_a_billing_batch_issued_together_raises_each_invoice_once(
    conc: dict[str, Any],
) -> None:
    await make_workflow(conc, "billing_batch")
    plan, _ = await plan_world(conc)
    booking = await new_booking(conc, "B-0201", "15000000.00")
    applied = await api(
        conc, "POST", f"/bookings/{booking}/payment-plan", json={"plan_id": plan["id"]}
    )
    assert applied.status_code == 200, applied.text
    ms = uuid.uuid4()
    await sql(conc, "insert into unit_milestones (id, organization_id, project_id, tower_id, unit_id, seq, code, name, trigger_type, status) select :i, :o, :p, u.tower_id, u.id, 1, 'M1', 'Slab', 'tower_construction', 'approved' from units u where u.id = :u",
              i=ms, o=conc["org"], p=conc["site"].project, u=conc["site"].units["B-0201"])  # fmt: skip
    version = (await api(conc, "GET", f"/payment-plans/{plan['id']}/version")).json()[
        "plan_version"
    ]
    for seq, pct, off in ((3, "25.00", 7), (4, "30.00", 7)):
        made = await api(conc, "POST", "/payment-milestone-mappings", json={"payment_plan_id": plan["id"], "plan_version": version, "sequence": seq, "trigger": "on_stage", "scope": {"kind": "project"}, "offset_days": off, "certificate_policy": "required", "milestone_id": str(ms), "percentage": pct}, headers=key())  # fmt: skip
        assert made.status_code == 201, made.text
    cert = (
        await api(
            conc,
            "POST",
            "/billing-certificates",
            json={
                "milestone_id": str(ms),
                "scope": {"kind": "project"},
                "reference": "C-1",
                "certified_on": str(TODAY),
            },
            headers=key(),
        )
    ).json()
    # Two previews of the same certificate, made together, both describe the same bill.
    previews = await asyncio.gather(
        *[
            api(
                conc,
                "POST",
                "/billing-batches/preview",
                json={
                    "certificate_id": cert["id"],
                    "certificate_version": 1,
                    "scope": {"kind": "project"},
                },
                headers=key(),
            )
            for _ in range(3)
        ]
    )
    assert len({r.json()["source_digest"] for r in previews}) == 1
    pv = previews[0].json()
    both = await asyncio.gather(
        *[
            api(
                conc,
                "POST",
                "/billing-batches",
                json={"preview_id": pv["preview_id"], "source_digest": pv["source_digest"]},
                headers=key(),
            )
            for _ in range(4)
        ]
    )
    assert {r.status_code for r in both} == {201}
    assert len({r.json()["id"] for r in both}) == 1  # one batch per preview
    batch = both[0].json()
    sent = (
        await api(
            conc,
            "POST",
            f"/billing-batches/{batch['id']}/actions",
            json={
                "action": "submit",
                "expected_version": batch["version"],
                "source_digest": batch["source_digest"],
            },
            headers=key(),
        )
    ).json()
    approved = (
        await api(
            conc,
            "POST",
            f"/billing-batches/{batch['id']}/actions",
            PM,
            json={
                "action": "approve",
                "expected_version": sent["version"],
                "source_digest": sent["source_digest"],
                "approval_request_id": sent["approval_request_id"],
            },
            headers=key(),
        )
    ).json()
    issue = {
        "action": "issue",
        "expected_version": approved["version"],
        "source_digest": approved["source_digest"],
    }
    results = await asyncio.gather(
        *[
            api(conc, "POST", f"/billing-batches/{batch['id']}/actions", json=issue, headers=key())
            for _ in range(4)
        ]
    )
    assert sorted(r.status_code for r in results).count(200) == 1, [
        (r.status_code, r.text[:90]) for r in results
    ]
    assert await scalar(conc, "select count(*) from billing_obligation_invoices") == 2
    taxable = await scalar(
        conc,
        "select sum(i.taxable_amount) from invoices i join billing_obligation_invoices oi on oi.invoice_id = i.id",
    )
    assert Decimal(taxable) == Decimal("8250000.00")


async def test_demand_reminders_run_together_send_once(conc: dict[str, Any]) -> None:
    booking = await new_booking(conc, await fresh_unit(conc), "5000000.00")
    invoice = await invoice_for(conc, booking)
    await sql(conc, "alter table invoices disable trigger invoices_frozen")
    await sql(
        conc,
        "update invoices set issued_on = issued_on - 20, due_date = due_date - 20 where id = :i",
        i=invoice,
    )
    await sql(conc, "alter table invoices enable trigger invoices_frozen")
    lead = await scalar(conc, "select lead_id from bookings where id = :b", b=booking)
    await sql(conc, "insert into lead_consents (organization_id, project_id, lead_id, channel, status, source) values (:o, :p, :l, 'whatsapp', 'opted_in', 'manual')", o=conc["org"], p=conc["site"].project, l=lead)  # fmt: skip
    rule = await api(
        conc,
        "POST",
        "/payment-reminders/rules",
        json={
            "name": "Due",
            "stage": "due_today",
            "offset_days": 0,
            "channel": "whatsapp",
            "template_body": "Please pay",
        },
    )
    assert rule.status_code == 201, rule.text
    runs = await asyncio.gather(*[api(conc, "POST", "/payment-reminders/run") for _ in range(5)])
    assert all(r.status_code == 200 for r in runs)
    sent = sum(r.json()["reminders_sent"] for r in runs)
    assert sent == 1, [r.json() for r in runs]
    assert (
        await scalar(
            conc,
            "select count(*) from finance_payment_reminder_logs where invoice_id = :i and status = 'sent'",
            i=invoice,
        )
        == 1
    )


async def test_forecast_recalculations_requested_together_share_one_job_and_run_once(
    conc: dict[str, Any],
) -> None:
    _plan, _owner = await plan_world(conc)
    sales_plan = await scalar(
        conc,
        "select id::text from sales_plans where project_id = :p limit 1",
        p=conc["site"].project,
    )
    account = (
        await api(
            conc,
            "POST",
            "/bank-accounts",
            json={
                "name": "Escrow",
                "bank_name": "SBI",
                "account_last4": "1234",
                "account_type": "current",
                "opening_balance": "1000000.00",
                "opening_date": str(TODAY - timedelta(days=40)),
            },
        )
    ).json()
    scenario = (
        await api(
            conc,
            "POST",
            "/forecast-scenarios",
            json={
                "name": "Base",
                "kind": "base",
                "sales_plan_id": sales_plan,
                "price_multiplier": "1",
                "units_per_month": 0,
                "cancellation": "0",
                "cpl": "0.00",
                "conversion": "0",
                "collection_lag_days": 0,
                "loan_lag_days": 0,
                "milestone_delay_days": 0,
                "cost_multiplier": "1",
                "payable_shift_days": 0,
                "financing": "0.00",
                "currency": "INR",
            },
            headers=key(),
        )
    ).json()
    body = {"sales_plan_id": sales_plan, "as_of": str(TODAY), "date_from": month0(), "date_to": str(TODAY + timedelta(days=120)), "grain": "month", "reserve": "0.00", "opening_source_id": account["id"], "currency": "INR", "scenario_id": scenario["id"]}  # fmt: skip
    results = await asyncio.gather(
        *[
            api(conc, "POST", "/cashflow-forecasts/recalculate", json=body, headers=key())
            for _ in range(6)
        ]
    )
    assert {r.status_code for r in results} == {202}, [r.text[:100] for r in results]
    assert len({r.json()["job_id"] for r in results}) == 1  # one job, however many asked at once
    job = results[0].json()["job_id"]

    async def worker() -> dict[str, int]:
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(conc["engine"], expire_on_commit=False) as s:
            return await process_pending(s)

    runs = await asyncio.gather(*[worker() for _ in range(3)])  # three workers at once
    assert sum(r["succeeded"] for r in runs) == 1, runs
    assert (
        await scalar(
            conc, "select count(*) from cashflow_forecasts where scenario_id = :s", s=scenario["id"]
        )
        == 1
    )
    status = (await api(conc, "GET", f"/forecast-jobs/{job}")).json()
    assert status["status"] == "succeeded"
    # A record another module owns changes (a loan is entered): no event is raised, the workers find
    # it. Three workers sweeping together queue and run exactly one fresh forecast.
    await sql(
        conc,
        "insert into investments (organization_id, project_id, kind, source_name, amount, invested_on, interest_rate)"
        " select organization_id, id, 'loan', 'Late Bank', 5000000, current_date, 9 from projects where id = :p",
        p=conc["site"].project,
    )
    swept = await asyncio.gather(*[worker() for _ in range(3)])
    assert sum(r["refreshed"] for r in swept) == 1, swept
    assert sum(r["succeeded"] for r in swept) == 1, swept
    forecasts = await scalar(
        conc, "select count(*) from cashflow_forecasts where scenario_id = :s", s=scenario["id"]
    )
    assert forecasts == 2
    again = await asyncio.gather(
        *[worker() for _ in range(3)]
    )  # nothing moved since: nothing to do
    assert sum(r["refreshed"] + r["succeeded"] for r in again) == 0, again


async def test_outbox_events_are_consumed_once_by_concurrent_processors(
    conc: dict[str, Any],
) -> None:
    (
        await new_booking(conc, "A-0201", "5000000.00")
        if False
        else await new_booking(conc, "B-0201", "5000000.00")
        if False
        else None
    )
    event = uuid.uuid4()
    await sql(conc, "insert into crm_domain_events_outbox (id, organization_id, project_id, event_type, entity_type, entity_id, payload, status, next_attempt_at) values (:i, :o, :p, 'planning.changed', 'invoice', gen_random_uuid(), '{\"version\": 1}'::jsonb, 'pending', now())", i=event, o=conc["org"], p=conc["site"].project)  # fmt: skip

    async def processor() -> int:
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(conc["engine"], expire_on_commit=False) as s:
            report = await OutboxProcessor(s).process_batch(
                project_id=uuid.UUID(conc["site"].project)
            )
            return report.processed

    done = await asyncio.gather(*[processor() for _ in range(4)])
    assert sum(done) >= 1
    # SKIP LOCKED: one processor took it; none of the planning events failed.
    assert (
        await scalar(conc, "select status from crm_domain_events_outbox where id = :e", e=event)
        == "processed"
    )
    assert (
        await scalar(
            conc,
            "select count(*) from crm_domain_events_outbox where status = 'failed' and event_type like 'planning.%'",
        )
        == 0
    )
    assert (
        await scalar(
            conc, "select count(*) from planning_event_ledger where event_id = :e", e=event
        )
        == 1
    )
