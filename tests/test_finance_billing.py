"""Finance: payment plans, booking schedules, invoices, payments and allocation.

Follows docs/FINANCE_REQUIREMENTS.md section 14. Each test runs as the superuser and as a plain role,
where row level security really applies.
"""
# ruff: noqa: PT018

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finance.common import financial_year
from tests import finance_support as fx
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import (
    ACCOUNTS,
    ADMIN,
    BETA,
    PM,
    SALES,
    TODAY,
    VIEWER,
    Fin,
    apply_plan,
    booking,
    build,
    call,
    get,
    make_plan,
    ok,
    pay,
    post,
    raise_invoice,
    run_due_milestones,
    sql,
)

world = fx.world
accounts = fx.accounts
api = fx.api
FY = financial_year(TODAY)


def D(value: Any) -> Decimal:
    return Decimal(str(value))


# --- payment plans ---------------------------------------------------------------------------------


async def test_a_plan_must_add_up_to_100_and_names_must_differ(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)

    def plan(*items: tuple[str, str]) -> dict[str, Any]:
        return {
            "name": "Bad",
            "milestones": [{"name": n, "percent": p, "trigger": "on_stage"} for n, p in items],
        }

    short = plan(("A", "60"), ("B", "39.99"))
    assert (await call(api, "POST", fin.path("/payment-plans"), json=short)).status_code == 422
    same_name = plan(("A", "60"), ("B", "39.99"), ("a", "0.01"))  # adds up, but two are called A
    assert (await call(api, "POST", fin.path("/payment-plans"), json=same_name)).status_code == 422


async def test_a_project_has_at_most_one_default_plan(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    first = await make_plan(api, fin, name="First")
    second = await make_plan(api, fin, name="Second")
    plans = {p["name"]: p for p in await get(api, fin, "/payment-plans")}
    assert plans["First"]["is_default"] is False and plans["Second"]["is_default"] is True
    assert first["id"] != second["id"]
    dup = await call(
        api,
        "POST",
        fin.path("/payment-plans"),
        json={
            "name": "First",
            "milestones": [{"name": "All", "percent": "100", "trigger": "on_booking"}],
        },
    )
    assert dup.status_code == 409


async def test_the_plan_list_has_an_etag(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    first = await call(api, "GET", fin.path("/payment-plans"))
    tag = first.headers["etag"]
    again = await call(api, "GET", fin.path("/payment-plans"), headers={"If-None-Match": tag})
    assert again.status_code == 304
    await make_plan(api, fin, name="Another", default=False)
    changed = await call(api, "GET", fin.path("/payment-plans"), headers={"If-None-Match": tag})
    assert changed.status_code == 200


async def test_a_plan_can_be_changed_and_a_booking_keeps_its_own_copy(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    plan = await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    before = await apply_plan(api, fin, b)
    changed = await ok(
        await call(
            api,
            "PATCH",
            fin.path(f"/payment-plans/{plan['id']}"),
            json={"milestones": [{"name": "All at once", "percent": "100", "trigger": "on_stage"}]},
        )
    )
    assert [m["name"] for m in changed["milestones"]] == ["All at once"]
    schedule = (await get(api, fin, f"/bookings/{b}/finance"))["milestones"]
    assert [m["name"] for m in schedule] == [m["name"] for m in before]


# --- applying a plan to a booking ----------------------------------------------------------------------


async def test_a_schedule_adds_up_to_the_agreement_value_exactly(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(
        api,
        fin,
        [
            ("One", "33.33", "on_stage"),
            ("Two", "33.33", "on_stage"),
            ("Three", "33.34", "on_stage"),
        ],
    )
    b = await booking(session, app_role, fin, price="1000000.01")
    schedule = await apply_plan(api, fin, b)
    amounts = [D(m["amount"]) for m in schedule]
    assert sum(amounts) == Decimal("1000000.01")  # the last one took the rounding remainder
    assert amounts[0] == Decimal("333300.00") and amounts[1] == Decimal("333300.00")
    assert amounts[2] == Decimal("333400.01")


async def test_milestones_that_complete_by_themselves_raise_invoices_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    schedule = await apply_plan(api, fin, b)
    booked, stage, possession = schedule
    assert booked["completed_at"] and booked["invoice_id"]  # on_booking: done at once
    assert stage["completed_at"] is None and possession["completed_at"] is None
    invoice = await get(api, fin, f"/invoices/{booked['invoice_id']}")
    assert invoice["invoice_number"] == f"INV/{FY}/0001"
    assert invoice["billed_to_name"] == "Walk In Buyer"
    assert D(invoice["taxable_amount"]) == Decimal("1500000.00")  # 30% of 5,000,000
    assert invoice["milestone_name"] == "On booking" and D(invoice["share_percent"]) == 30
    assert D(invoice["agreement_value"]) == Decimal("5000000.00")


async def test_a_person_completes_a_stage_milestone_and_it_raises_one_invoice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    _, stage, possession = await apply_plan(api, fin, b)
    body = {
        "action": "complete",
        "milestone_ids": [stage["id"], possession["id"]],
        "tax_percent": "18",
    }
    result = await post(api, fin, "/milestones/actions", body)
    assert result["changed"] == 1 and result["skipped"] == 1  # possession completes by itself
    assert "by itself" in result["skipped_items"][0]["reason"]
    again = await post(api, fin, "/milestones/actions", {**body, "milestone_ids": [stage["id"]]})
    assert again["changed"] == 0 and again["skipped_items"][0]["reason"] == "Already completed."
    invoices = (await get(api, fin, "/invoices"))["items"]
    foundation = next(i for i in invoices if i["milestone_name"] == "Foundation")
    detail = await get(api, fin, f"/invoices/{foundation['id']}")
    assert D(detail["tax_amount"]) == Decimal("270000.00")  # 18% of 1,500,000
    assert D(detail["total_amount"]) == Decimal("1770000.00")


async def test_the_milestones_of_a_booking_must_equal_its_agreement_value_at_commit(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    await apply_plan(api, fin, b)

    # Repricing without rewriting the schedule fails when the transaction commits. (The check is
    # deferred to commit and the test transaction never commits, so ask for it now.)
    async def reprice() -> None:
        async with inv.tamper(session, app_role):
            await session.execute(
                text("update bookings set base_price = base_price + 1 where id = :b"),
                {"b": uuid.UUID(b)},
            )
            await session.execute(text("set constraints all immediate"))

    with pytest.raises((DBAPIError, IntegrityError), match="add up to"):
        await reprice()
    await session.rollback()


async def test_a_schedule_is_locked_once_it_has_an_invoice_even_a_void_one(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    schedule = await apply_plan(api, fin, b)
    refused = await call(api, "POST", fin.path(f"/bookings/{b}/payment-plan"), json={})
    assert refused.status_code == 409  # the on-booking invoice exists
    invoice = schedule[0]["invoice_id"]
    voided = await post(
        api,
        fin,
        "/invoices/actions",
        {"action": "void", "invoice_ids": [invoice], "reason": "Repricing"},
    )
    assert voided["changed"] == 1
    still = await call(api, "POST", fin.path(f"/bookings/{b}/payment-plan"), json={})
    assert still.status_code == 409  # a void invoice is a record and still points at its milestone
    # before any invoice, a schedule can be rewritten as often as needed
    other = await booking(session, app_role, fin, "A-0102")
    await make_plan(api, fin, [("Everything", 100, "on_stage")], name="Single", default=False)
    plans = {p["name"]: p["id"] for p in await get(api, fin, "/payment-plans")}
    assert len(await apply_plan(api, fin, other, plan_id=plans["Single"])) == 1
    assert len(await apply_plan(api, fin, other)) == 3


async def test_a_plan_with_a_fixed_date_milestone_needs_its_date(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin, [("Now", 50, "on_booking"), ("Later", 50, "on_date")])
    b = await booking(session, app_role, fin)
    assert (
        await call(api, "POST", fin.path(f"/bookings/{b}/payment-plan"), json={})
    ).status_code == 422
    dated = await apply_plan(
        api, fin, b, dates=[{"seq": 2, "due_date": str(TODAY + timedelta(days=60))}]
    )
    assert (
        dated[1]["due_date"] == str(TODAY + timedelta(days=60)) and dated[1]["completed_at"] is None
    )


async def test_the_job_completes_what_has_reached_its_point_and_is_safe_to_run_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin, [("Now", 50, "on_booking"), ("Registered", 50, "on_registration")])
    b = await booking(session, app_role, fin)
    await apply_plan(api, fin, b)
    assert await run_due_milestones(session, app_role) == 0  # not registered yet
    await sql(
        session,
        app_role,
        "update bookings set status = 'registered', registered_on = current_date where id = :b",
        b=uuid.UUID(b),
    )
    assert await run_due_milestones(session, app_role) == 1
    assert await run_due_milestones(session, app_role) == 0  # a second run finds nothing
    invoices = (await get(api, fin, "/invoices"))["items"]
    assert sorted(i["milestone_name"] for i in invoices) == ["Now", "Registered"]


# --- invoices ---------------------------------------------------------------------------------------------


async def test_the_totals_of_an_invoice_come_from_the_database_as_strings(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b, "100000.00", tax="18")
    assert invoice["tax_amount"] == "18000.00" and invoice["total_amount"] == "118000.00"
    assert invoice["balance"] == "118000.00" and invoice["status"] == "open"
    odd = await raise_invoice(api, fin, b, "333.33", tax="12.5")
    assert odd["tax_amount"] == "41.67" and odd["total_amount"] == "375.00"  # rounded once, half up


async def test_the_client_cannot_send_a_total_or_a_number(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    for extra in (
        {"total_amount": "1.00"},
        {"invoice_number": "INV/X/1"},
        {"received_amount": "5"},
    ):
        body = {"booking_id": b, "amount": "100.00", "due_date": str(TODAY), **extra}
        response = await call(
            api,
            "POST",
            fin.path("/invoices"),
            json=body,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        )
        assert response.status_code == 422, extra


async def test_numbers_are_unique_per_year_and_never_reused(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    one = await raise_invoice(api, fin, b)
    two = await raise_invoice(api, fin, b)
    assert (one["invoice_number"], two["invoice_number"]) == (f"INV/{FY}/0001", f"INV/{FY}/0002")
    await post(
        api,
        fin,
        "/invoices/actions",
        {"action": "void", "invoice_ids": [two["id"]], "reason": "Wrong"},
    )
    three = await raise_invoice(api, fin, b)
    assert three["invoice_number"] == f"INV/{FY}/0003"  # the voided number is not reused
    listed = await get(api, fin, "/invoices", status="void")
    assert [i["invoice_number"] for i in listed["items"]] == [
        f"INV/{FY}/0002"
    ]  # and it stays on record


async def test_a_milestone_has_one_live_invoice_and_can_be_invoiced_again_once_voided(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    _, stage, _ = await apply_plan(api, fin, b)
    body = {"booking_id": b, "milestone_id": stage["id"], "tax_percent": "0"}
    key = {"Idempotency-Key": uuid.uuid4().hex}
    first = await ok(await call(api, "POST", fin.path("/invoices"), json=body, headers=key), 201)
    assert first["milestone_name"] == "Foundation"
    twice = await call(
        api, "POST", fin.path("/invoices"), json=body, headers={"Idempotency-Key": uuid.uuid4().hex}
    )
    assert twice.status_code == 409  # one live invoice per milestone
    await post(
        api,
        fin,
        "/invoices/actions",
        {"action": "void", "invoice_ids": [first["id"]], "reason": "Re-raise"},
    )
    again = await ok(
        await call(
            api,
            "POST",
            fin.path("/invoices"),
            json=body,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        201,
    )
    assert again["id"] != first["id"]


async def test_an_invoice_is_voided_only_while_nothing_is_received(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b, "50000.00")
    await pay(
        api, fin, b, "20000.00", allocations=[{"invoice_id": invoice["id"], "amount": "20000.00"}]
    )
    result = await post(
        api,
        fin,
        "/invoices/actions",
        {"action": "void", "invoice_ids": [invoice["id"]], "reason": "Mistake"},
    )
    assert result["changed"] == 0 and "received" in result["skipped_items"][0]["reason"].lower()
    with pytest.raises((DBAPIError, IntegrityError), match="void_only_unpaid"):
        await sql(
            session,
            app_role,
            "update invoices set voided_at = now(), void_reason = 'x' where id = :i",
            i=uuid.UUID(invoice["id"]),
        )
    await session.rollback()


@pytest.mark.parametrize(
    ("void", "change"), [(False, "invoice_number = 'X'"), (False, "issued_on = issued_on - 1"),
                         (True, "taxable_amount = 1")],
)  # fmt: skip
async def test_the_database_keeps_an_invoices_identity_and_a_void_one_whole(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, void: bool, change: str
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b)
    if void:
        body = {"action": "void", "invoice_ids": [invoice["id"]], "reason": "Mistake"}
        assert (await post(api, fin, "/invoices/actions", body))["changed"] == 1
    with pytest.raises((DBAPIError, IntegrityError), match="cannot be edited"):
        await sql(
            session,
            app_role,
            f"update invoices set {change} where id = :i",  # noqa: S608
            i=uuid.UUID(invoice["id"]),
        )
    await session.rollback()


async def test_an_administrator_corrects_an_invoice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b, "100000.00", tax="5")
    path = fin.path(f"/invoices/{invoice['id']}")
    for who in (ACCOUNTS, SALES):
        assert (await call(api, "PATCH", path, who, json={"amount": "1"})).status_code == 403
    assert (await call(api, "PATCH", path, BETA, json={"amount": "1"})).status_code == 404

    await pay(
        api, fin, b, "60000.00", allocations=[{"invoice_id": invoice["id"], "amount": "60000.00"}]
    )
    due = str(TODAY + timedelta(days=60))
    body = {
        "billed_to_name": " Asha R. Rao ", "billed_to_address": " 12 Lake Road ", "description": "Parking",
        "amount": "80000.50", "tax_percent": "18", "due_date": due,
    }  # fmt: skip
    edited = await ok(await call(api, "PATCH", path, ADMIN, json=body))
    assert edited["invoice_number"] == invoice["invoice_number"]
    assert (
        edited["billed_to_name"] == "Asha R. Rao" and edited["billed_to_address"] == "12 Lake Road"
    )
    assert edited["milestone_name"] == "Parking" and edited["due_date"] == due
    assert Decimal(edited["total_amount"]) == Decimal("94400.59")  # 80000.50 + 14400.09
    assert Decimal(edited["balance"]) == Decimal("34400.59")
    assert edited["status"] == "partly_paid"

    for wrong, status in (
        ({"amount": "50000"}, 409),  # 59,000 with the tax: less than the 60,000 received
        ({"due_date": str(TODAY - timedelta(days=1))}, 422),
        ({"amount": "0"}, 422),
        ({"amount": None}, 422),
        ({"billed_to_name": " "}, 422),
        ({"invoice_number": "X"}, 422),
        ({}, 422),
    ):
        refused = await call(api, "PATCH", path, ADMIN, json=wrong)
        assert refused.status_code == status, (wrong, refused.text)
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Finance&limit=100"))
    [entry] = [e for e in log["items"] if e["action"] == "Edited invoice"]
    assert "amount 100000.00 -> 80000.50" in entry["detail"]
    assert "address changed" in entry["detail"] and "Lake" not in entry["detail"]
    cleared = await ok(await call(api, "PATCH", path, ADMIN, json={"billed_to_address": None}))
    assert cleared["billed_to_address"] is None


async def test_a_milestone_invoice_keeps_its_name_and_its_share_follows_the_amount(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    await make_plan(api, fin)
    milestone = (await apply_plan(api, fin, b))[1]
    made = await call(
        api, "POST", fin.path("/invoices"), ADMIN,
        json={"booking_id": b, "milestone_id": milestone["id"]},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )  # fmt: skip
    invoice = await ok(made, 201)
    path = fin.path(f"/invoices/{invoice['id']}")
    assert invoice["milestone_id"] == milestone["id"] and invoice["share_percent"] is not None
    refused = await call(api, "PATCH", path, ADMIN, json={"description": "Other"})
    assert refused.status_code == 422
    edited = await ok(await call(api, "PATCH", path, ADMIN, json={"amount": "1234.00"}))
    assert edited["share_percent"] is None
    back = await ok(await call(api, "PATCH", path, ADMIN, json={"amount": milestone["amount"]}))
    assert back["share_percent"] == invoice["share_percent"]


async def test_an_administrator_deletes_an_invoice_that_never_had_a_payment(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    wrong, paid = [await raise_invoice(api, fin, b, "5000.00") for _ in range(2)]
    path = fin.path(f"/invoices/{wrong['id']}")
    for who in (ACCOUNTS, SALES):
        assert (await call(api, "DELETE", f"{path}?reason=Mistake", who)).status_code == 403
    assert (await call(api, "DELETE", path, ADMIN)).status_code == 422  # no reason
    assert (await call(api, "DELETE", f"{path}?reason=Mistake", BETA)).status_code == 404
    assert (await call(api, "DELETE", f"{path}?reason=Mistake", ADMIN)).status_code == 204
    assert (await call(api, "GET", path, ADMIN)).status_code == 404
    assert (await call(api, "DELETE", f"{path}?reason=Mistake", ADMIN)).status_code == 404

    # The number is not used again.
    after = await raise_invoice(api, fin, b, "5000.00")
    assert after["invoice_number"] > paid["invoice_number"] > wrong["invoice_number"]

    # With a payment, even one that was taken back, the invoice stays.
    path = fin.path(f"/invoices/{paid['id']}")
    money = await pay(
        api, fin, b, "5000.00", allocations=[{"invoice_id": paid["id"], "amount": "5000.00"}]
    )
    assert (await call(api, "DELETE", f"{path}?reason=Mistake", ADMIN)).status_code == 409
    body = {"action": "bounce", "payment_id": money["id"], "reason": "Cheque returned"}
    await ok(await call(api, "POST", fin.path("/payments/actions"), ADMIN, json=body))
    assert (await call(api, "DELETE", f"{path}?reason=Mistake", ADMIN)).status_code == 409

    log = await ok(await call(api, "GET", "/admin/audit-log?category=Finance&limit=100"))
    [entry] = [e for e in log["items"] if e["action"] == "Deleted invoice"]
    assert wrong["invoice_number"] in entry["detail"] and "Reason: Mistake" in entry["detail"]


async def test_a_void_needs_a_reason_and_a_void_invoice_cannot_be_voided_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b)
    body = {"action": "void", "invoice_ids": [invoice["id"]]}
    assert (await call(api, "POST", fin.path("/invoices/actions"), json=body)).status_code == 422
    assert (await post(api, fin, "/invoices/actions", {**body, "reason": "Entered twice"}))[
        "changed"
    ] == 1
    again = await post(api, fin, "/invoices/actions", {**body, "reason": "Entered twice"})
    assert again["changed"] == 0 and again["skipped_items"][0]["reason"] == "Already void."


async def test_reminders_are_recorded_for_unpaid_invoices_only(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    open_one = await raise_invoice(api, fin, b, "1000.00")
    paid = await raise_invoice(api, fin, b, "500.00")
    await pay(api, fin, b, "500.00", allocations=[{"invoice_id": paid["id"], "amount": "500.00"}])
    result = await post(
        api,
        fin,
        "/invoices/actions",
        {
            "action": "send_reminder",
            "invoice_ids": [open_one["id"], paid["id"]],
            "channel": "email",
        },
    )
    assert result["changed"] == 1 and result["skipped_items"][0]["reason"] == "Already paid."
    detail = await get(api, fin, f"/invoices/{open_one['id']}")
    assert [r["channel"] for r in detail["reminders"]] == ["email"]


async def test_status_paid_partly_paid_overdue_open_and_the_tiles_agree_with_the_list(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    paid = await raise_invoice(api, fin, b, "1000.00")
    partly = await raise_invoice(api, fin, b, "2000.00")
    late = await raise_invoice(api, fin, b, "4000.00")
    await raise_invoice(api, fin, b, "8000.00")  # open
    await pay(api, fin, b, "1000.00", allocations=[{"invoice_id": paid["id"], "amount": "1000.00"}])
    await pay(api, fin, b, "500.00", allocations=[{"invoice_id": partly["id"], "amount": "500.00"}])
    await fx.backdate_invoice(session, app_role, late["id"], 45)
    rows = {i["id"]: i for i in (await get(api, fin, "/invoices"))["items"]}
    assert rows[paid["id"]]["status"] == "paid" and rows[paid["id"]]["percent_paid"] == "100.00"
    assert (
        rows[partly["id"]]["status"] == "partly_paid"
        and rows[partly["id"]]["percent_paid"] == "25.00"
    )
    assert rows[late["id"]]["status"] == "overdue"
    stats = await get(api, fin, "/invoices/stats")
    assert stats["invoiced"] == "15000.00" and stats["received"] == "1500.00"
    assert stats["pending"] == "13500.00" and stats["overdue"] == "4000.00"
    assert stats["invoice_count"] == 4 and stats["overdue_count"] == 1
    # the same filters give the same numbers as the list
    for status in ("open", "overdue", "paid", "all"):
        listed = (await get(api, fin, "/invoices", status=status, limit=100))["items"]
        tiles = await get(api, fin, "/invoices/stats", status=status)
        assert D(tiles["invoiced"]) == sum(D(i["total_amount"]) for i in listed), status
        assert tiles["invoice_count"] == len(listed), status


async def test_the_invoice_list_filters_and_pages_by_keyset(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b1 = await booking(session, app_role, fin, "A-0101", buyer="Ravi Kumar")
    b2 = await booking(session, app_role, fin, "A-0102", buyer="Sita Rao")
    made = [await raise_invoice(api, fin, b1 if i % 2 else b2, f"{i + 1}00.00") for i in range(5)]
    seen: list[str] = []
    cursor = None
    for _ in range(5):
        page = await get(api, fin, "/invoices", limit=2, **({"cursor": cursor} if cursor else {}))
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(m["id"] for m in made) and len(seen) == 5
    assert len((await get(api, fin, "/invoices", booking_id=b1))["items"]) == 2
    assert len((await get(api, fin, "/invoices", q="sita"))["items"]) == 3  # the buyer's name
    assert len((await get(api, fin, "/invoices", q=made[0]["invoice_number"]))["items"]) == 1
    assert (await call(api, "GET", fin.path("/invoices"), params={"limit": 101})).status_code == 422
    assert (
        await call(api, "GET", fin.path("/invoices"), params={"cursor": "junk"})
    ).status_code == 422


async def test_a_repeated_idempotency_key_raises_one_invoice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    body = {"booking_id": b, "amount": "700.00", "due_date": str(TODAY)}
    headers = {"Idempotency-Key": "raise-once-0001"}
    first = await ok(
        await call(api, "POST", fin.path("/invoices"), json=body, headers=headers), 201
    )
    again = await ok(
        await call(api, "POST", fin.path("/invoices"), json=body, headers=headers), 200
    )
    assert again["id"] == first["id"]
    assert (await get(api, fin, "/invoices/stats"))["invoice_count"] == 1
    other = await call(
        api, "POST", fin.path("/invoices"), json={**body, "amount": "800.00"}, headers=headers
    )
    assert other.status_code == 409 and other.json()["error"]["code"] == "idempotency_key_reused"
    for key in (None, "short", "has spaces"):
        extra = {"Idempotency-Key": key} if key else {}
        assert (
            await call(api, "POST", fin.path("/invoices"), json=body, headers=extra)
        ).status_code == 422


# --- payments and allocation ----------------------------------------------------------------------------------


async def test_recording_a_payment_with_allocations_keeps_the_running_totals_exact(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    one = await raise_invoice(api, fin, b, "60000.00")
    two = await raise_invoice(api, fin, b, "40000.00")
    payment = await pay(
        api,
        fin,
        b,
        "90000.00",
        allocations=[
            {"invoice_id": one["id"], "amount": "60000.00"},
            {"invoice_id": two["id"], "amount": "25000.00"},
        ],
    )
    assert payment["receipt_number"] == f"RC/{FY}/0001"
    assert payment["allocated_amount"] == "85000.00" and payment["unallocated"] == "5000.00"
    assert (await get(api, fin, f"/invoices/{one['id']}"))["status"] == "paid"
    detail = await get(api, fin, f"/invoices/{two['id']}")
    assert detail["received_amount"] == "25000.00" and detail["balance"] == "15000.00"
    assert [t["receipt_number"] for t in detail["timeline"]] == [payment["receipt_number"]]
    assert detail["timeline"][0]["recon_state"] == "unmatched"


async def test_over_allocation_and_allocation_across_bookings_are_rejected(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b1 = await booking(session, app_role, fin, "A-0101")
    b2 = await booking(session, app_role, fin, "A-0102")
    inv1 = await raise_invoice(api, fin, b1, "10000.00")
    inv2 = await raise_invoice(api, fin, b2, "10000.00")

    async def attempt(booking_id: str, invoice: str, amount: str, paid: str = "10000.00") -> int:
        response = await pay(
            api,
            fin,
            booking_id,
            paid,
            expect=0,
            allocations=[{"invoice_id": invoice, "amount": amount}],
        )
        return int(response.status_code)

    assert (
        await attempt(b1, inv1["id"], "10000.01", "20000.00") == 422
    )  # more than the invoice has left
    assert await attempt(b1, inv1["id"], "9000.00", "5000.00") == 422  # more than the payment
    assert await attempt(b1, inv2["id"], "100.00") == 422  # an invoice of another booking
    # and the database says the same if the application ever slipped
    payment = await pay(api, fin, b1, "10000.00")
    with pytest.raises((DBAPIError, IntegrityError)):
        await sql(
            session,
            app_role,
            "insert into payment_allocations (organization_id, booking_id, payment_id, invoice_id, amount) "
            "values (:o, :b, :p, :i, 100)",
            o=uuid.UUID(fin.org),
            b=uuid.UUID(b1),
            p=uuid.UUID(payment["id"]),
            i=uuid.UUID(inv2["id"]),
        )
    await session.rollback()


async def test_auto_allocation_goes_to_the_oldest_due_invoice_first(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    later = await raise_invoice(api, fin, b, "5000.00", days=60)
    sooner = await raise_invoice(api, fin, b, "5000.00", days=10)
    payment = await pay(api, fin, b, "7000.00", auto_allocate=True)
    assert payment["allocated_amount"] == "7000.00"
    assert (await get(api, fin, f"/invoices/{sooner['id']}"))["status"] == "paid"
    assert (await get(api, fin, f"/invoices/{later['id']}"))["received_amount"] == "2000.00"


async def apply_advance(api: AsyncClient, fin: Fin, invoice_id: str, who: str = ADMIN) -> Any:
    return await call(api, "POST", fin.path(f"/invoices/{invoice_id}/apply-advance"), who)


async def test_a_raised_invoice_starts_due_and_the_advance_is_applied_by_a_person(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    payment = await pay(api, fin, b, "40000.00", auto_allocate=True)  # no invoice exists yet
    assert payment["unallocated"] == "40000.00"
    key = uuid.uuid4().hex
    raised = await raise_invoice(api, fin, b, "100000.00", key=key)
    assert raised["status"] == "open" and raised["received_amount"] == "0.00"
    assert raised["balance"] == "100000.00" and raised["timeline"] == []
    assert raised["advance_available"] == "40000.00"
    view = await get(api, fin, f"/bookings/{b}/finance")
    assert view["received"] == "40000.00" and view["advance"] == "40000.00"
    paid = await ok(await apply_advance(api, fin, raised["id"]))
    assert paid["received_amount"] == "40000.00" and paid["balance"] == "60000.00"
    assert paid["status"] == "partly_paid" and paid["percent_paid"] == "40.00"
    assert paid["advance_available"] == "0.00"
    assert [(t["receipt_number"], t["amount"]) for t in paid["timeline"]] == [
        (payment["receipt_number"], "40000.00")
    ]
    row = (await get(api, fin, "/invoices"))["items"][0]
    assert row["received_amount"] == "40000.00" and row["status"] == "partly_paid"
    stats = await get(api, fin, "/invoices/stats")
    assert stats["received"] == "40000.00" and stats["pending"] == "60000.00"
    view = await get(api, fin, f"/bookings/{b}/finance")
    assert view["received"] == "40000.00" and view["advance"] == "0.00"  # counted once
    assert (await apply_advance(api, fin, raised["id"])).status_code == 409  # nothing is left
    # the same request again raises nothing and applies nothing more
    body = {
        "booking_id": b, "amount": "100000.00", "tax_percent": "0",
        "due_date": str(TODAY + timedelta(days=30)),
    }  # fmt: skip
    again = await ok(
        await call(api, "POST", fin.path("/invoices"), json=body, headers={"Idempotency-Key": key})
    )
    assert again["id"] == raised["id"] and again["received_amount"] == "40000.00"


async def test_applying_an_advance_takes_the_oldest_payment_first_and_the_rest_waits(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    newer = await pay(api, fin, b, "90000.00")
    older = await pay(api, fin, b, "50000.00", day=TODAY - timedelta(days=5))

    async def left() -> dict[str, str]:
        rows = (await get(api, fin, "/payments", booking_id=b))["items"]
        return {p["id"]: p["unallocated"] for p in rows}

    async def raise_and_apply(amount: str) -> Any:
        invoice = await raise_invoice(api, fin, b, amount)
        assert invoice["status"] == "open" and invoice["received_amount"] == "0.00"
        return await ok(await apply_advance(api, fin, invoice["id"]))

    first = await raise_and_apply("60000.00")
    assert first["status"] == "paid" and first["received_amount"] == "60000.00"
    assert first["advance_available"] == "80000.00"
    assert [(t["receipt_number"], t["amount"]) for t in first["timeline"]] == [
        (older["receipt_number"], "50000.00"),
        (newer["receipt_number"], "10000.00"),
    ]
    assert await left() == {older["id"]: "0.00", newer["id"]: "80000.00"}
    again = await apply_advance(api, fin, first["id"])  # paid already: takes nothing more
    assert again.status_code == 409
    second = await raise_and_apply("100000.00")  # what was left over goes here
    assert second["received_amount"] == "80000.00" and second["balance"] == "20000.00"
    assert await left() == {older["id"]: "0.00", newer["id"]: "0.00"}
    third = await raise_invoice(api, fin, b, "1000.00")  # nothing is left
    assert (await apply_advance(api, fin, third["id"])).status_code == 409


async def test_an_advance_is_not_applied_to_a_void_or_unknown_invoice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    await pay(api, fin, b, "5000.00")
    invoice = await raise_invoice(api, fin, b, "5000.00")
    await post(
        api,
        fin,
        "/invoices/actions",
        {"action": "void", "invoice_ids": [invoice["id"]], "reason": "Raised in error"},
    )
    assert (await apply_advance(api, fin, invoice["id"])).status_code == 409
    assert (await apply_advance(api, fin, str(uuid.uuid4()))).status_code == 404
    beta = await build(api, session, app_role, BETA, "birch")
    theirs = await raise_invoice(api, fin, b, "5000.00")
    crossed = await call(api, "POST", beta.path(f"/invoices/{theirs['id']}/apply-advance"), BETA)
    assert crossed.status_code == 404
    assert (await get(api, fin, f"/bookings/{b}/finance"))["advance"] == "5000.00"


async def test_bounced_void_and_other_peoples_payments_are_not_an_advance(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin, "A-0101")
    for action in ("bounce", "void"):
        dead = await pay(api, fin, b, "5000.00")
        await post(
            api,
            fin,
            "/payments/actions",
            {"action": action, "payment_id": dead["id"], "reason": "Not good"},
        )
    neighbour = await booking(session, app_role, fin, "A-0102")
    theirs = await pay(api, fin, neighbour, "6000.00")
    beta = await build(api, session, app_role, BETA, "birch")
    beta_booking = await booking(session, app_role, beta)
    foreign = await pay(api, beta, beta_booking, "7000.00", who=BETA)
    invoice = await raise_invoice(api, fin, b, "9000.00")
    assert invoice["status"] == "open" and invoice["advance_available"] == "0.00"
    assert (await apply_advance(api, fin, invoice["id"])).status_code == 409
    rows = (await get(api, fin, "/payments", booking_id=neighbour))["items"]
    assert [(p["id"], p["unallocated"]) for p in rows] == [(theirs["id"], "6000.00")]
    rows = (await get(api, beta, "/payments", who=BETA))["items"]
    assert [(p["id"], p["unallocated"]) for p in rows] == [(foreign["id"], "7000.00")]


async def test_only_the_booking_invoice_uses_the_money_paid_at_booking(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """The booking form takes the booking amount before its invoice exists. The invoices that the
    job raises and that a person raises by completing a stage start due."""
    fin = await build(api, session, app_role)
    items = [("On booking", 30, "on_booking"), ("Foundation", 30, "on_stage")]
    await make_plan(api, fin, [*items, ("Possession", 40, "on_registration")])
    b = await booking(session, app_role, fin)  # 50,00,000
    await pay(api, fin, b, "4000000.00")
    schedule = await apply_plan(api, fin, b)
    first = await get(api, fin, f"/invoices/{schedule[0]['invoice_id']}")
    assert first["total_amount"] == "1500000.00" and first["status"] == "paid"
    await sql(
        session,
        app_role,
        "update bookings set status = 'registered', registered_on = :d where id = :b",
        d=TODAY,
        b=uuid.UUID(b),
    )
    assert await run_due_milestones(session, app_role) == 1
    await post(
        api,
        fin,
        "/milestones/actions",
        {"action": "complete", "milestone_ids": [schedule[1]["id"]]},
    )
    view = await get(api, fin, f"/bookings/{b}/finance")
    paid = {i["milestone_name"]: i["received_amount"] for i in view["invoices"]}
    assert paid == {
        "On booking": "1500000.00",
        "Possession": "0.00",
        "Foundation": "0.00",
    }
    assert view["received"] == "4000000.00" and view["advance"] == "2500000.00"
    assert view["pending"] == "3500000.00"


async def test_a_payment_can_be_allocated_later_and_deallocated(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    payment = await pay(api, fin, b, "3000.00")  # an advance
    invoice = await raise_invoice(api, fin, b, "3000.00")
    assert (await get(api, fin, "/payments", unallocated="true"))["items"][0]["id"] == payment["id"]
    done = await post(
        api,
        fin,
        "/payments/actions",
        {"action": "allocate", "payment_id": payment["id"], "auto_allocate": True},
    )
    assert done["allocated_amount"] == "3000.00"
    assert (await get(api, fin, "/payments", unallocated="true"))["items"] == []
    back = await post(
        api,
        fin,
        "/payments/actions",
        {"action": "deallocate", "payment_id": payment["id"], "reason": "Wrong invoice"},
    )
    assert back["allocated_amount"] == "0.00"
    assert (await get(api, fin, f"/invoices/{invoice['id']}"))["received_amount"] == "0.00"
    nothing = await call(
        api,
        "POST",
        fin.path("/payments/actions"),
        json={"action": "deallocate", "payment_id": payment["id"], "reason": "Again"},
    )
    assert nothing.status_code == 409


async def test_a_bounced_payment_stays_as_a_record_and_reopens_its_invoices(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b, "10000.00")
    payment = await pay(
        api,
        fin,
        b,
        "10000.00",
        mode="cheque",
        allocations=[{"invoice_id": invoice["id"], "amount": "10000.00"}],
    )
    assert (await get(api, fin, f"/invoices/{invoice['id']}"))["status"] == "paid"
    bounced = await post(
        api,
        fin,
        "/payments/actions",
        {"action": "bounce", "payment_id": payment["id"], "reason": "Insufficient funds"},
    )
    assert bounced["status"] == "bounced" and bounced["allocated_amount"] == "0.00"
    after = await get(api, fin, f"/invoices/{invoice['id']}")
    assert after["status"] == "open" and after["received_amount"] == "0.00"
    listed = await get(api, fin, "/payments", status="bounced")
    assert [p["id"] for p in listed["items"]] == [payment["id"]]  # still on record
    again = await call(
        api,
        "POST",
        fin.path("/payments/actions"),
        json={"action": "void", "payment_id": payment["id"], "reason": "Late"},
    )
    assert again.status_code == 409
    # the database refuses to bounce a payment that still has money allocated
    live = await pay(
        api, fin, b, "1000.00", allocations=[{"invoice_id": invoice["id"], "amount": "1000.00"}]
    )
    with pytest.raises((DBAPIError, IntegrityError), match="still has"):
        await sql(
            session,
            app_role,
            "update payments set status = 'bounced', status_reason = 'x' where id = :p",
            p=uuid.UUID(live["id"]),
        )
    await session.rollback()


async def test_a_payment_is_a_record_and_cannot_be_edited(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    payment = await pay(api, fin, b, "1000.00")
    with pytest.raises((DBAPIError, IntegrityError), match="cannot be edited"):
        await sql(
            session,
            app_role,
            "update payments set amount = 999 where id = :p",
            p=uuid.UUID(payment["id"]),
        )
    await session.rollback()


async def test_the_instrument_rules_and_duplicates(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    base = {"booking_id": b, "amount": "5000.00", "received_on": str(TODAY)}

    async def record(body: dict[str, Any]) -> int:
        response = await call(
            api,
            "POST",
            fin.path("/payments"),
            json=body,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        )
        return int(response.status_code)

    assert await record({**base, "mode": "upi"}) == 422  # a reference is required
    assert (
        await record({**base, "mode": "cheque", "reference": "000123"}) == 422
    )  # needs the date on it
    assert await record({**base, "mode": "cash"}) == 201  # cash needs no reference
    assert (
        await record(
            {**base, "mode": "cheque", "reference": "000123", "instrument_date": str(TODAY)}
        )
        == 201
    )
    again = {**base, "mode": "cheque", "reference": "000123", "instrument_date": str(TODAY)}
    assert await record(again) == 409  # the same cheque, mode and amount, recorded twice
    assert (
        await record({**again, "amount": "5000.01"}) == 201
    )  # a different amount is a different entry
    assert (
        await record({**base, "mode": "cash", "received_on": str(TODAY + timedelta(days=3))}) == 422
    )  # future


async def test_cash_is_limited_per_booking_per_day(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b1 = await booking(session, app_role, fin, "A-0101")
    b2 = await booking(session, app_role, fin, "A-0102")
    await pay(api, fin, b1, "150000.00", mode="cash")
    over = await pay(api, fin, b1, "50000.00", mode="cash", expect=0)
    assert over.status_code == 422 and "2,00,000" not in over.text  # the message states the limit
    assert "200,000" in over.text
    await pay(api, fin, b1, "49999.99", mode="cash")  # just under in total
    await pay(api, fin, b2, "150000.00", mode="cash")  # another booking has its own limit
    await pay(api, fin, b1, "199999.99", mode="cash", day=TODAY - timedelta(days=1))  # another day
    assert (await pay(api, fin, b1, "200000.00", mode="bank_transfer"))["amount"] == "200000.00"


async def test_a_repeated_idempotency_key_records_one_payment(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    first = await pay(api, fin, b, "4000.00", reference="UTR1", key="pay-once-0001")
    again = await pay(api, fin, b, "4000.00", reference="UTR1", key="pay-once-0001", expect=200)
    assert again["id"] == first["id"]
    assert len((await get(api, fin, "/payments"))["items"]) == 1
    other = await pay(api, fin, b, "4001.00", reference="UTR1", key="pay-once-0001", expect=0)
    assert other.status_code == 409 and other.json()["error"]["code"] == "idempotency_key_reused"
    assert (await pay(api, fin, b, "1.00", expect=0, key="short")).status_code == 422


async def test_receipts_are_numbered_per_financial_year(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    first = await pay(api, fin, b, "1000.00")
    old_day = TODAY.replace(year=TODAY.year - 1)
    earlier = await pay(api, fin, b, "1000.00", day=old_day)
    second = await pay(api, fin, b, "1000.00")
    assert (
        first["receipt_number"] == f"RC/{FY}/0001" and second["receipt_number"] == f"RC/{FY}/0002"
    )
    assert earlier["receipt_number"] == f"RC/{financial_year(old_day)}/0001"  # a series of its own


async def test_the_running_totals_always_equal_the_live_allocations(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """A property test: after a random sequence of allocate, deallocate, bounce and void, every
    invoice's received amount and every payment's allocated amount equal the live allocations."""
    import random

    rng = random.Random(20261122)  # noqa: S311  (a repeatable test sequence)
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoices = [await raise_invoice(api, fin, b, f"{rng.randint(5, 50)}000.00") for _ in range(4)]
    payments = [await pay(api, fin, b, f"{rng.randint(5, 40)}000.00") for _ in range(5)]
    for _ in range(40):
        p = rng.choice(payments)
        kind = rng.choice(["allocate", "allocate", "deallocate", "bounce", "void", "one"])
        if kind == "one":
            body = {
                "action": "allocate", "payment_id": p["id"],
                "allocations": [{"invoice_id": rng.choice(invoices)["id"], "amount": f"{rng.randint(1, 20)}00.00"}],
            }  # fmt: skip
        elif kind == "allocate":
            body = {"action": "allocate", "payment_id": p["id"], "auto_allocate": True}
        else:
            body = {"action": kind, "payment_id": p["id"], "reason": "Property test"}
        await call(api, "POST", fin.path("/payments/actions"), json=body)  # refusals are fine
    async with fx.as_superuser(session, app_role):
        wrong = (
            await session.execute(
                text(
                    "select 'invoice' from invoices i where i.received_amount <> coalesce((select sum(a.amount) "
                    "from payment_allocations a where a.invoice_id = i.id and a.voided_at is null), 0) "
                    "union all select 'payment' from payments p where p.allocated_amount <> coalesce((select "
                    "sum(a.amount) from payment_allocations a where a.payment_id = p.id and a.voided_at is null), 0) "
                    "union all select 'bounced' from payments p where p.status <> 'recorded' and p.allocated_amount > 0"
                )
            )
        ).all()
    assert wrong == []


async def test_a_bookings_payments_say_which_invoices_they_paid(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    other = await booking(session, app_role, fin, "A-0102")
    first = await raise_invoice(api, fin, b, "5000.00", days=10, description="Parking")
    second = await raise_invoice(api, fin, b, "4000.00", days=20, description="Club house")
    await pay(api, fin, b, "7000.00", auto_allocate=True, day=TODAY - timedelta(days=2))
    await pay(api, fin, b, "1000.00", day=TODAY - timedelta(days=1))  # an advance
    undone = await pay(api, fin, b, "2000.00", auto_allocate=True)
    body = {"action": "deallocate", "payment_id": undone["id"], "reason": "Wrong invoice"}
    await post(api, fin, "/payments/actions", body)
    await pay(api, fin, other, "9000.00")

    rows = (await get(api, fin, f"/bookings/{b}/finance"))["payments"]
    assert [
        [(i["invoice_id"], i["milestone_name"], i["amount"]) for i in r["paid"]] for r in rows
    ] == [
        [(first["id"], "Parking", "5000.00"), (second["id"], "Club house", "2000.00")],
        [],
        [],  # what was taken back is not shown
    ]
    assert rows[0]["paid"][0]["invoice_number"] == first["invoice_number"]


async def test_the_payment_list_filters(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b1 = await booking(session, app_role, fin, "A-0101")
    b2 = await booking(session, app_role, fin, "A-0102")
    await pay(api, fin, b1, "1000.00", mode="upi")
    await pay(api, fin, b1, "2000.00", mode="cash")
    await pay(api, fin, b2, "3000.00", mode="upi", day=TODAY - timedelta(days=5))
    assert len((await get(api, fin, "/payments", booking_id=b1))["items"]) == 2
    assert len((await get(api, fin, "/payments", mode="upi"))["items"]) == 2
    window = {"from": str(TODAY - timedelta(days=9)), "to": str(TODAY - timedelta(days=1))}
    assert len((await get(api, fin, "/payments", **window))["items"]) == 1
    page = await get(api, fin, "/payments", limit=2)
    assert len(page["items"]) == 2 and page["next_cursor"]


# --- one booking's money and cancellation ------------------------------------------------------------------------------


async def test_a_booking_shows_its_schedule_invoices_payments_and_balance_in_one_response(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    schedule = await apply_plan(api, fin, b)
    await pay(
        api,
        fin,
        b,
        "2000000.00",
        allocations=[{"invoice_id": schedule[0]["invoice_id"], "amount": "1500000.00"}],
    )
    view = await get(api, fin, f"/bookings/{b}/finance")
    assert view["agreement_value"] == "5000000.00" and view["invoiced"] == "1500000.00"
    assert view["received"] == "2000000.00" and view["advance"] == "500000.00"
    assert view["pending"] == "0.00" and view["overdue"] == "0.00"
    assert (
        len(view["milestones"]) == 3 and len(view["invoices"]) == 1 and len(view["payments"]) == 1
    )


async def test_a_settlement_records_what_is_kept_and_refunds_stay_within_what_is_due(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    unpaid = await raise_invoice(api, fin, b, "9000.00")
    await pay(api, fin, b, "100000.00")
    too_much = await call(
        api,
        "POST",
        fin.path(f"/bookings/{b}/settlement"),
        json={"forfeited_amount": "100000.01", "reason": "Cancelled"},
    )
    assert too_much.status_code == 422  # forfeit within what was received
    settlement = await post(
        api,
        fin,
        f"/bookings/{b}/settlement",
        {"forfeited_amount": "25000.00", "reason": "Buyer cancelled"},
        expect=201,
    )
    assert (
        settlement["received_amount"] == "100000.00" and settlement["refund_amount"] == "75000.00"
    )
    assert (await get(api, fin, f"/invoices/{unpaid['id']}"))[
        "status"
    ] == "void"  # nothing received on it
    twice = await call(
        api,
        "POST",
        fin.path(f"/bookings/{b}/settlement"),
        json={"forfeited_amount": "0", "reason": "Again"},
    )
    assert twice.status_code == 409
    refund = {"settlement_id": settlement["id"], "expense_date": str(TODAY), "payee": "Buyer"}

    async def refund_of(amount: str) -> Any:
        return await call(
            api,
            "POST",
            fin.path("/expenses"),
            json={**refund, "amount": amount},
            headers={"Idempotency-Key": uuid.uuid4().hex},
        )

    assert (await refund_of("75000.01")).status_code == 422
    first = await ok(await refund_of("50000.00"), 201)
    assert first["origin"] == "refund" and first["head_name"] == "Customer refunds"
    assert (await refund_of("25000.01")).status_code == 422  # only 25,000.00 is left
    assert (await ok(await refund_of("25000.00"), 201))["origin"] == "refund"
    shown = await get(api, fin, f"/bookings/{b}/settlement")
    assert shown["refunded_amount"] == "75000.00"


# --- tenancy, permissions, audit ---------------------------------------------------------------------------------------------


async def test_another_organization_sees_nothing_and_gets_404(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b)
    payment = await pay(api, fin, b, "1000.00")
    await build(api, session, app_role, who=fx.BETA, code="beta")
    for tail in (
        "/invoices",
        "/payments",
        "/invoices/stats",
        "/payment-plans",
        "/cash-flow",
        "/profit-loss",
        "/expenses",
        "/investments",
        "/bank-accounts",
        f"/invoices/{invoice['id']}",
        f"/bookings/{b}/finance",
    ):
        assert (await call(api, "GET", fin.path(tail), fx.BETA)).status_code == 404, tail
    body = {"action": "void", "invoice_ids": [invoice["id"]], "reason": "not yours"}
    assert (
        await call(api, "POST", fin.path("/invoices/actions"), fx.BETA, json=body)
    ).status_code == 404
    body = {"action": "bounce", "payment_id": payment["id"], "reason": "not yours"}
    assert (
        await call(api, "POST", fin.path("/payments/actions"), fx.BETA, json=body)
    ).status_code == 404


async def test_each_endpoint_needs_its_permission(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    invoice = await raise_invoice(api, fin, b)
    keyed = {"Idempotency-Key": uuid.uuid4().hex}
    invoice_body = {"booking_id": b, "amount": "10.00", "due_date": str(TODAY)}
    pay_body = {"booking_id": b, "amount": "10.00", "mode": "cash", "received_on": str(TODAY)}
    for who in (VIEWER, PM, ADMIN, ACCOUNTS):  # finance:view
        assert (await call(api, "GET", fin.path("/invoices"), who)).status_code == 200
        assert (await call(api, "GET", fin.path("/cash-flow"), who)).status_code == 200
    assert (await call(api, "GET", fin.path("/invoices"), SALES)).status_code == 403
    assert (await call(api, "GET", fin.path("/invoices"), None)).status_code == 401
    # the Viewer can read but not write anything
    assert (
        await call(api, "POST", fin.path("/invoices"), VIEWER, json=invoice_body, headers=keyed)
    ).status_code == 403
    assert (
        await call(api, "POST", fin.path("/payments"), VIEWER, json=pay_body, headers=keyed)
    ).status_code == 403
    assert (await call(api, "POST", fin.path("/payment-plans"), VIEWER, json={})).status_code == 403
    assert (
        await call(api, "POST", fin.path("/expenses"), VIEWER, json={}, headers=keyed)
    ).status_code == 403
    assert (
        await call(
            api,
            "POST",
            fin.path("/bank-statements"),
            VIEWER,
            params={"bank_account_id": str(uuid.uuid4())},
        )
    ).status_code == 403
    # the Project manager works the books but does not reconcile or close a month
    assert (
        await call(api, "POST", fin.path("/invoices"), PM, json=invoice_body, headers=keyed)
    ).status_code == 201
    assert (
        await call(
            api, "POST", fin.path("/reconciliation/actions"), PM, json={"action": "auto_match"}
        )
    ).status_code == 403
    assert (
        await call(api, "POST", fin.path("/reconciliation/periods/actions"), PM, json={})
    ).status_code == 403
    assert invoice["id"]


async def test_every_money_write_is_audited_without_free_text(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    b = await booking(session, app_role, fin)
    await apply_plan(api, fin, b)
    invoice = await raise_invoice(api, fin, b, "500.00")
    payment = await pay(api, fin, b, "500.00", note="a private note")
    await post(
        api,
        fin,
        "/payments/actions",
        {"action": "allocate", "payment_id": payment["id"], "auto_allocate": True},
    )
    await post(
        api,
        fin,
        "/invoices/actions",
        {"action": "send_reminder", "invoice_ids": [invoice["id"]], "note": "secret"},
    )
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Finance&limit=100"))
    actions = {e["action"] for e in log["items"]}
    assert {
        "Created payment plan",
        "Applied payment plan",
        "Completed milestone",
        "Raised invoice",
        "Recorded payment",
        "Allocated payment",
    } <= actions
    assert "a private note" not in " ".join(e["detail"] for e in log["items"])
    assert "secret" not in " ".join(e["detail"] for e in log["items"])


async def test_listing_invoices_runs_a_fixed_number_of_queries(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    from sqlalchemy import event

    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    for _ in range(3):
        await raise_invoice(api, fin, b, "100.00")
    counted: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        counted.append(statement)

    sync_engine = session.bind.engine.sync_engine  # type: ignore[union-attr]

    async def queries() -> int:
        counted.clear()
        event.listen(sync_engine, "before_cursor_execute", record)
        try:
            await ok(await call(api, "GET", fin.path("/invoices"), params={"limit": 100}))
        finally:
            event.remove(sync_engine, "before_cursor_execute", record)
        return len(counted)

    few = await queries()
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into invoices (organization_id, project_id, booking_id, series, seq, invoice_number, "
                "billed_to_name, agreement_value, taxable_amount, issued_on, due_date) "
                "select :o, :p, :b, 'X', 1000 + g, 'X/' || g, 'Buyer', 5000000, 100, current_date, current_date "
                "from generate_series(1, 97) g"
            ),
            {"o": uuid.UUID(fin.org), "p": uuid.UUID(fin.project), "b": uuid.UUID(b)},
        )
    many = await queries()
    assert few == many
    assert len((await get(api, fin, "/invoices", limit=100))["items"]) == 100


async def test_the_booking_picker_finds_a_buyer_by_name_flat_or_phone(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b1 = await booking(session, app_role, fin, "A-0101", buyer="Ravi Kumar")
    b2 = await booking(session, app_role, fin, "A-0102", buyer="Sita Rao", price="3000000.00")
    gone = await booking(
        session, app_role, fin, "A-0201", buyer="Ravi Cancelled", status="cancelled"
    )

    async def find(**params: Any) -> list[str]:
        return [x["id"] for x in await get(api, fin, "/finance/bookings", **params)]

    assert set(await find()) == {b1, b2}  # a cancelled booking is not offered
    assert await find(q="ravi") == [b1]
    assert await find(q="A-0102") == [b2]  # the flat
    await sql(
        session,
        app_role,
        "update bookings set buyer_phone_e164 = '+919876500001' where id = :b",
        b=uuid.UUID(b1),
    )
    assert await find(q="98765") == [b1]  # the phone
    assert set(await find(q="ravi", include_cancelled="true")) == {b1, gone}
    picked = (await get(api, fin, "/finance/bookings", q="sita"))[0]
    assert picked["unit_number"] == "A-0102" and picked["agreement_value"] == "3000000.00"
    assert len(await find(limit=1)) == 1
    assert (
        await call(api, "GET", fin.path("/finance/bookings"), params={"limit": 21})
    ).status_code == 422
    assert (await call(api, "GET", fin.path("/finance/bookings"), SALES)).status_code == 403
    await build(api, session, app_role, who=fx.BETA, code="beta")
    assert (await call(api, "GET", fin.path("/finance/bookings"), fx.BETA)).status_code == 404


async def test_an_invoice_row_names_its_flat_and_milestone_and_can_be_found_by_the_flat(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await make_plan(api, fin)
    first = await booking(session, app_role, fin, "A-0101", buyer="Ravi Kumar")
    second = await booking(session, app_role, fin, "A-0102", buyer="Sita Rao")
    _, stage, _ = await apply_plan(api, fin, first)
    await post(
        api, fin, "/milestones/actions", {"action": "complete", "milestone_ids": [stage["id"]]}
    )
    ad_hoc = await raise_invoice(api, fin, second, "2000.00")

    items = (await get(api, fin, "/invoices"))["items"]
    # The plan also raises its "On booking" invoice for the first flat; every row names its flat.
    mine = [i for i in items if i["booking_id"] == first]
    assert {i["unit_number"] for i in mine} == {"A-0101"}
    assert "Foundation" in {i["milestone_name"] for i in mine}
    rows = {i["booking_id"]: i for i in items if i["booking_id"] == second}
    assert rows[second]["unit_number"] == "A-0102" and rows[second]["milestone_name"] is None
    detail = await get(api, fin, f"/invoices/{ad_hoc['id']}")
    assert detail["unit_number"] == "A-0102"
    # Found by the flat, in the list and in the tiles above it, which agree.
    found = (await get(api, fin, "/invoices", q="a-0102"))["items"]
    assert [i["id"] for i in found] == [ad_hoc["id"]]
    assert (await get(api, fin, "/invoices/stats", q="A-0102"))["invoice_count"] == 1
    assert (await get(api, fin, "/invoices", q="no-such-flat"))["items"] == []
