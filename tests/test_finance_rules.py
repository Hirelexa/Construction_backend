# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Rules on money records: cancelled bookings, loans, follow-ups, expenses and plan previews."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finance.rcv_position import close_paid_followups
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import ADMIN, VIEWER, call, key, ok, user_id
from tests.test_collections_api import api, proof, with_invoice  # noqa: F401  (fixtures)
from tests.test_sales_plans_api import draft, setup

TODAY = fs.TODAY


def followup_body(invoice: str, owner: str, **over: Any) -> dict[str, Any]:
    return {
        "invoice_id": invoice,
        "owner_id": owner,
        "next_on": str(TODAY + timedelta(days=3)),
        "reason": "Call the buyer",
        **over,
    }


# --- a cancelled booking leaves the money still to come -----------------------------------------


async def test_a_cancelled_booking_leaves_ageing_follow_ups_and_the_pending_tiles(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, invoice = await with_invoice(api, session, app_role, days=1)
    me = await user_id(session, app_role, ADMIN)
    made = await ok(
        await call(
            api,
            "POST",
            fin.path("/collection-followups"),
            ADMIN,
            json=followup_body(invoice["id"], me),
            headers=key(),
        ),
        201,
    )
    before = await fs.get(api, fin, "/invoices/stats")
    assert before["pending"] == "100000.00"
    ageing = await fs.get(api, fin, "/receivables/ageing", VIEWER, as_of=str(TODAY))
    assert [r["invoice_id"] for r in ageing["items"]] == [invoice["id"]]

    await fs.sql(
        session,
        app_role,
        "UPDATE bookings SET status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' WHERE id = :b",
        b=booking,
    )

    after = await fs.get(api, fin, "/invoices/stats")
    assert (after["pending"], after["overdue"], after["overdue_count"]) == ("0.00", "0.00", 0)
    assert after["invoiced"] == "100000.00"  # the invoice stays in the history
    ageing = await fs.get(api, fin, "/receivables/ageing", VIEWER, as_of=str(TODAY))
    assert ageing["items"] == []
    listed = await fs.get(api, fin, "/collection-followups", VIEWER)
    assert listed["items"] == []
    assert made["id"]  # it was there before the cancellation


# --- receipts not yet applied --------------------------------------------------------------------


async def test_the_invoice_tiles_say_how_much_is_not_applied_to_an_invoice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, invoice = await with_invoice(api, session, app_role)
    assert (await fs.get(api, fin, "/invoices/stats"))["unapplied"] == "0.00"
    await fs.pay(api, fin, booking, "100000.00")  # recorded, but nobody has applied it yet
    assert (await fs.get(api, fin, "/invoices/stats"))["unapplied"] == "100000.00"
    await ok(await call(api, "POST", fin.path(f"/invoices/{invoice['id']}/apply-advance"), ADMIN))
    assert (await fs.get(api, fin, "/invoices/stats"))["unapplied"] == "0.00"
    await fs.pay(api, fin, booking, "30000.00")  # nothing left to pay: an advance
    assert (await fs.get(api, fin, "/invoices/stats"))["unapplied"] == "30000.00"


# --- loans ---------------------------------------------------------------------------------------


async def test_a_loan_opens_as_applied_and_a_sanction_needs_evidence_a_real_date_and_a_fair_amount(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, _ = await with_invoice(api, session, app_role)
    new = {"booking_id": booking, "bank": "SBI", "currency": "INR", "application_reference": "A-1"}
    sanctioned_at_birth = await call(
        api,
        "POST",
        fin.path("/customer-loans"),
        ADMIN,
        json={**new, "sanction_amount": "99.00", "sanction_on": str(TODAY)},
        headers=key(),
    )
    assert sanctioned_at_birth.status_code == 422
    loan = await ok(
        await call(api, "POST", fin.path("/customer-loans"), ADMIN, json=new, headers=key()), 201
    )
    assert loan["status"] == "applied"
    reviewed = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/actions"),
            ADMIN,
            json={"action": "review", "expected_version": loan["version"]},
            headers=key(),
        )
    )
    loan = reviewed

    letter = await proof(api, session, app_role, fin, "settlement_evidence")

    def sanction(**over: Any) -> Any:
        body = {
            "action": "sanction",
            "expected_version": loan["version"],
            "sanction_amount": "3000000.00",
            "sanction_on": str(TODAY),
            "evidence_id": letter,
            **over,
        }
        return call(
            api_client,
            "POST",
            fin.path(f"/customer-loans/{loan['id']}/actions"),
            ADMIN,
            json=body,
            headers=key(),
        )

    api_client = api
    no_letter = await sanction(evidence_id=None)
    assert no_letter.status_code == 422
    assert "evidence" in no_letter.text
    future = await sanction(sanction_on=str(TODAY + timedelta(days=400)))
    assert future.status_code == 422
    assert "future" in future.text
    too_big = await sanction(sanction_amount="990000000.00")  # the flat costs 5,000,000
    assert too_big.status_code == 422
    assert "agreement value" in too_big.text
    done = await ok(await sanction())
    assert (done["status"], done["sanction_amount"]) == ("sanctioned", "3000000.00")


# --- follow-ups ----------------------------------------------------------------------------------


async def test_a_follow_up_refuses_past_dates_saves_the_next_date_and_closes_when_paid(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, invoice = await with_invoice(api, session, app_role)
    me = await user_id(session, app_role, ADMIN)
    yesterday = str(TODAY - timedelta(days=1))
    for bad in ({"next_on": yesterday}, {"promise_on": yesterday}):
        refused = await call(
            api,
            "POST",
            fin.path("/collection-followups"),
            ADMIN,
            json=followup_body(invoice["id"], me, **bad),
            headers=key(),
        )
        assert refused.status_code == 422, bad
        assert "past" in refused.text
    made = await ok(
        await call(
            api,
            "POST",
            fin.path("/collection-followups"),
            ADMIN,
            json=followup_body(invoice["id"], me),
            headers=key(),
        ),
        201,
    )

    def act(f: dict[str, Any], action: str, **extra: Any) -> Any:
        return call(
            api,
            "POST",
            fin.path(f"/collection-followups/{f['id']}/actions"),
            ADMIN,
            json={"action": action, "expected_version": f["version"], **extra},
            headers=key(),
        )

    assert (await act(made, "promise", promise_on=yesterday)).status_code == 422
    assert (
        await act(made, "promise", promise_on=str(TODAY + timedelta(days=5)), next_on=yesterday)
    ).status_code == 422
    later = str(TODAY + timedelta(days=6))
    promised = await ok(
        await act(made, "promise", promise_on=str(TODAY + timedelta(days=5)), next_on=later)
    )
    assert (promised["promise_on"], promised["next_on"]) == (str(TODAY + timedelta(days=5)), later)

    # Nothing closes it while the invoice is unpaid.
    org = uuid.UUID(fin.org)
    auth = SimpleNamespace(organization_id=org, actor_id=uuid.UUID(me))
    async with inv.tamper(session, app_role):
        assert (
            await close_paid_followups(
                session, auth, None, uuid.UUID(fin.project), [uuid.UUID(invoice["id"])]
            )
            == 0
        )
    await fs.pay(api, fin, booking, "100000.00")
    await ok(await call(api, "POST", fin.path(f"/invoices/{invoice['id']}/apply-advance"), ADMIN))
    async with inv.tamper(session, app_role):
        assert (
            await close_paid_followups(
                session, auth, None, uuid.UUID(fin.project), [uuid.UUID(invoice["id"])]
            )
            == 1
        )
    closed = await fs.get(api, fin, f"/collection-followups/{made['id']}", VIEWER)
    assert closed["status"] == "resolved"
    assert [h["action"] for h in closed["history"]][-1] == "resolve"


# --- expenses ------------------------------------------------------------------------------------


async def test_the_same_expense_is_not_saved_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    head = await fs.head(api, fin)

    async def add(**over: Any) -> Any:
        body = {
            "head_id": head["id"],
            "amount": "1000.00",
            "expense_date": str(TODAY),
            "payee": "Acme Contractors",
            **over,
        }
        return await call(
            api,
            "POST",
            fin.path("/expenses"),
            ADMIN,
            json=body,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        )

    assert (await add(reference="INV-77")).status_code == 201
    twin = await add(reference=" inv-77 ".upper(), payee="ACME contractors")
    assert twin.status_code == 409
    assert "already recorded" in twin.text
    assert (await add(reference="INV-78")).status_code == 201  # another reference
    assert (await add(reference="INV-77", amount="1001.00")).status_code == 201  # another amount
    # Without a reference there is nothing to tell two payments apart.
    assert (await add()).status_code == 201
    assert (await add()).status_code == 201


# --- plan preview --------------------------------------------------------------------------------


async def test_a_discount_larger_than_the_flat_is_a_message_not_a_crash(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, plan, owner = await setup(api, session, app_role)
    body = draft(fin, plan, owner)
    body["lines"][0]["discount_per_unit"] = "99999999.00"
    out = await call(api, "POST", fin.path("/sales-plans/preview"), ADMIN, json=body, headers=key())
    assert out.status_code == 200, out.text
    found = [i for i in out.json()["conflicts"] if i["code"] == "discount_too_large"]
    assert found
    assert found[0]["field"] == "lines[0].discount_per_unit"
