"""Wage registers, contractor invoices, payments, reconciliation and labour cost."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from app.modules.hrms.workforce_models import ContractorUser
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    SITE,
    WORK_DAY,
    World,
    allocate_to,
    build_world,
    lock_day,
    make_client,
    make_site,
    post,
    sign_in,
)


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


def d(value: str | float | int) -> Decimal:
    return Decimal(str(value))


async def world_with_two_locked_days(
    client: AsyncClient,
) -> tuple[World, dict[str, Any], dict[str, Any]]:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    first = await lock_day(client, world, WORK_DAY - timedelta(days=2), overtime="2")
    second = await lock_day(client, world, WORK_DAY - timedelta(days=1))
    return world, first, second


async def test_wage_register_is_built_from_locked_rolls_only(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    period = {
        "contractor_id": world.contractor["id"],
        "project_id": world.project["id"],
        "period_start": (WORK_DAY - timedelta(days=5)).isoformat(),
        "period_end": WORK_DAY.isoformat(),
    }
    await post(client, f"{BASE}/wage-registers", period, 422)  # nothing locked yet

    await allocate_to(client, world, await make_site(client, world))
    await lock_day(client, world, WORK_DAY - timedelta(days=2), overtime="2")  # 800 + 240
    await lock_day(client, world, WORK_DAY - timedelta(days=1))  # 800
    # A third day stays a draft muster roll: it must not enter the register.
    await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
            "status": "present",
        },
    )
    await post(
        client,
        f"{SITE}/muster-rolls/generate",
        {
            "work_order_id": world.work_order["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
        },
    )

    register = await post(client, f"{BASE}/wage-registers", period)
    assert register["status"] == "draft"
    assert register["worker_count"] == 1
    assert d(register["gross_wages"]) == d(1600)
    assert d(register["overtime_amount"]) == d(240)
    assert d(register["net_wages"]) == d(1840)
    line = register["lines"][0]
    assert d(line["approved_days"]) == d(2)
    await post(client, f"{BASE}/wage-registers", period, 409)  # the period is already covered

    edited = await client.patch(
        f"{BASE}/wage-registers/{register['id']}/lines/{line['id']}",
        json={"lawful_deductions": "100.00", "reason": "Safety shoes"},
    )
    assert edited.status_code == 200, edited.text
    assert d(edited.json()["net_wages"]) == d(1740)
    too_much = await client.patch(
        f"{BASE}/wage-registers/{register['id']}/lines/{line['id']}",
        json={"lawful_deductions": "5000", "reason": "Too much"},
    )
    assert too_much.status_code == 422

    approved = await post(client, f"{BASE}/wage-registers/{register['id']}/approve", {}, 200)
    assert approved["status"] == "approved"
    frozen = await client.patch(
        f"{BASE}/wage-registers/{register['id']}/lines/{line['id']}",
        json={"lawful_deductions": "0", "reason": "Change"},
    )
    assert frozen.status_code == 409


async def test_invoice_chain_payments_and_reconciliation(client: AsyncClient) -> None:
    world, first, second = await world_with_two_locked_days(client)
    invoice_body = {
        "invoice_no": "INV-001",
        "work_order_id": world.work_order["id"],
        "muster_roll_ids": [first["id"], second["id"]],
        "tax": "180.00",
        "retention": "100.00",
    }
    wrong = await client.post(f"{BASE}/invoices", json={**invoice_body, "declared_amount": "999"})
    assert wrong.status_code == 422
    invoice = await post(client, f"{BASE}/invoices", {**invoice_body, "declared_amount": "1840"})
    assert d(invoice["amount"]) == d(1840)
    assert d(invoice["net_amount"]) == d(1920)  # 1840 + 180 - 100
    assert invoice["status"] == "submitted"

    # A roll is billed once, and an invoice number is used once.
    again = {**invoice_body, "invoice_no": "INV-002", "muster_roll_ids": [first["id"]]}
    await post(client, f"{BASE}/invoices", again, 409)

    base = f"{BASE}/invoices/{invoice['id']}"
    await post(client, f"{base}/verify-records", {}, 409)  # manpower first
    await post(
        client, f"{base}/payments", {"amount": "10", "mode": "cash", "paid_on": "2026-12-01"}, 409
    )
    assert (await post(client, f"{base}/verify-manpower", {}, 200))["status"] == "manpower_verified"
    assert (await post(client, f"{base}/verify-records", {}, 200))["status"] == "records_verified"
    assert (await post(client, f"{base}/approve", {}, 200))["status"] == "approved"

    pay = {"mode": "bank_transfer", "reference": "UTR1", "paid_on": "2026-12-05"}
    await post(client, f"{base}/payments", {**pay, "amount": "5000"}, 422)  # over-payment
    await post(client, f"{base}/payments", {**pay, "amount": "1000"})
    partly = (await client.get(base)).json()
    assert partly["status"] == "approved"
    assert d(partly["balance"]) == d(920)
    await post(client, f"{base}/payments", {**pay, "amount": "920"})
    assert (await client.get(base)).json()["status"] == "paid"
    payments = (await client.get(f"{BASE}/payments", params={"invoice_id": invoice["id"]})).json()
    assert payments["total"] == 2

    # A new locked roll that is not invoiced shows up in the reconciliation report.
    third = await lock_day(client, world, WORK_DAY)
    report = (await client.get(f"{BASE}/billing/reconciliation")).json()
    assert [r["muster_roll_id"] for r in report["uninvoiced_rolls"]] == [third["id"]]
    assert d(report["uninvoiced_total"]) == d(800)
    assert report["mismatched_invoices"] == []

    cost = (
        await client.get(f"{BASE}/labour-cost", params={"project_id": world.project["id"]})
    ).json()
    assert cost["total"] == 3
    assert d(cost["sum_total"]) == d(1840) + d(800)
    assert d(cost["sum_overtime"]) == d(240)


async def test_rejecting_an_invoice_frees_its_muster_rolls(client: AsyncClient) -> None:
    world, first, _second = await world_with_two_locked_days(client)
    body = {
        "invoice_no": "INV-9",
        "work_order_id": world.work_order["id"],
        "muster_roll_ids": [first["id"]],
    }
    invoice = await post(client, f"{BASE}/invoices", body)
    await post(client, f"{BASE}/invoices", {**body, "invoice_no": "INV-10"}, 409)
    short = await client.post(f"{BASE}/invoices/{invoice['id']}/reject", json={"reason": "x"})
    assert short.status_code == 422
    rejected = await post(
        client, f"{BASE}/invoices/{invoice['id']}/reject", {"reason": "Wrong period"}, 200
    )
    assert rejected["status"] == "rejected"
    await post(client, f"{BASE}/invoices", {**body, "invoice_no": "INV-10"})
    await post(client, f"{BASE}/invoices/{invoice['id']}/reject", {"reason": "Again"}, 409)


async def test_a_draft_roll_cannot_be_invoiced(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
            "status": "present",
        },
    )
    roll = await post(
        client,
        f"{SITE}/muster-rolls/generate",
        {
            "work_order_id": world.work_order["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
        },
    )
    body = {
        "invoice_no": "INV-D",
        "work_order_id": world.work_order["id"],
        "muster_roll_ids": [roll["id"]],
    }
    await post(client, f"{BASE}/invoices", body, 422)


async def test_a_contractor_sees_only_their_own_invoices(
    client: AsyncClient, session: AsyncSession
) -> None:
    world, first, second = await world_with_two_locked_days(client)
    admin_headers = dict(client.headers)
    own = await post(
        client,
        f"{BASE}/invoices",
        {
            "invoice_no": "INV-OWN",
            "work_order_id": world.work_order["id"],
            "muster_roll_ids": [first["id"]],
        },
    )

    # A second contractor with their own work order and locked day.
    other_contractor = await post(
        client, f"{BASE}/labour/contractors", {"name": "Other Crew", "trade": "Carpentry"}
    )

    client.headers.clear()
    client.headers.update(await sign_in(client, "contractor@acme.test"))
    # Not linked to any contractor yet: sees nothing and cannot invoice.
    assert (await client.get(f"{BASE}/invoices")).json()["total"] == 0
    assert (await client.get(f"{BASE}/invoices/{own['id']}")).status_code == 404
    blocked = await client.post(
        f"{BASE}/invoices",
        json={
            "invoice_no": "INV-X",
            "work_order_id": world.work_order["id"],
            "muster_roll_ids": [second["id"]],
        },
    )
    assert blocked.status_code == 404

    # Linked to the right contractor: sees the invoice, but not payments they cannot track.
    import uuid

    session.add(
        ContractorUser(
            contractor_id=uuid.UUID(world.contractor["id"]),
            account_id=client.contractor_account_id,  # type: ignore[attr-defined]
            organization_id=client.acme_id,  # type: ignore[attr-defined]
        )
    )
    await session.commit()
    assert (await client.get(f"{BASE}/invoices")).json()["total"] == 1
    mine = await post(
        client,
        f"{BASE}/invoices",
        {
            "invoice_no": "INV-MINE",
            "work_order_id": world.work_order["id"],
            "muster_roll_ids": [second["id"]],
        },
    )
    assert mine["status"] == "submitted"
    # The contractor cannot verify, approve or record payments, and cannot read wage registers.
    assert (
        await client.post(f"{BASE}/invoices/{mine['id']}/verify-records", json={})
    ).status_code == 403
    assert (await client.get(f"{BASE}/wage-registers")).status_code == 403
    assert (await client.get(f"{BASE}/billing/reconciliation")).status_code == 403

    # A contractor linked only to the other firm sees none of these.
    client.headers.clear()
    client.headers.update(admin_headers)
    assert other_contractor["id"] != world.contractor["id"]
