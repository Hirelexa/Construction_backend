# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""A bank line backs one receipt or one refund, a settled refund is cash out, and an investment can
name the account it came into."""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import ADMIN, PM, approval_workflow, call, key, ok
from tests.test_collections_api import api, proof, with_invoice  # noqa: F401  (fixtures)

TODAY = fs.TODAY


async def bank_line(
    session: AsyncSession,
    app_role: AppRole,
    fin: fs.Fin,
    account_id: str,
    *,
    credit: str = "0",
    debit: str = "0",
) -> str:
    line, stmt = uuid.uuid4(), uuid.uuid4()
    await fs.sql(
        session,
        app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end,"
        " file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', :h, 1)",
        s=stmt,
        o=uuid.UUID(fin.org),
        a=uuid.UUID(account_id),
        d=TODAY,
        h=uuid.uuid4().hex,
    )
    await fs.sql(
        session,
        app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id,"
        " txn_date, description, line_hash, debit, credit) values"
        " (:l, :o, :a, :s, :d, 'Line', :h, :debit, :credit)",
        l=line,
        o=uuid.UUID(fin.org),
        a=uuid.UUID(account_id),
        s=stmt,
        d=TODAY,
        h=uuid.uuid4().hex,
        debit=Decimal(debit),
        credit=Decimal(credit),
    )
    return str(line)


async def linked_receipt(
    api: AsyncClient, fin: fs.Fin, booking: str, account_id: str, amount: str
) -> dict[str, Any]:
    paid = await fs.pay(api, fin, booking, amount, bank_account_id=account_id)
    sub = await ok(
        await call(
            api,
            "POST",
            fin.path("/payment-submissions"),
            ADMIN,
            json={"payment_id": paid["id"]},
            headers=key(),
        ),
        201,
    )
    verified = await ok(
        await call(
            api, "POST", fin.path(f"/payment-submissions/{sub['id']}/actions"), PM,
            json={"action": "verify", "expected_version": sub["version"]}, headers=key(),
        )
    )  # fmt: skip
    return dict(verified)


async def clear(
    api: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    fin: fs.Fin,
    sub: dict[str, Any],
    line: str,
) -> Any:
    # The contract asks for the scanned statement with every clearance; the line rides along.
    statement = await proof(api, session, app_role, fin, "settlement_evidence")
    return await call(
        api, "POST", fin.path(f"/payment-submissions/{sub['id']}/actions"), PM,
        json={"action": "confirm_clearance", "expected_version": sub["version"],
              "evidence_id": statement, "bank_transaction_id": line}, headers=key(),
    )  # fmt: skip


async def test_a_receipt_is_cleared_only_by_an_unused_credit_of_the_same_amount(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, _ = await with_invoice(api, session, app_role)
    acct = await fs.account(api, fin)
    first = await linked_receipt(api, fin, booking, acct["id"], "25000.00")
    second = await linked_receipt(api, fin, booking, acct["id"], "25000.00")
    out = await bank_line(session, app_role, fin, acct["id"], debit="25000.00")
    wrong = await bank_line(session, app_role, fin, acct["id"], credit="24000.00")
    right = await bank_line(session, app_role, fin, acct["id"], credit="25000.00")

    assert (await clear(api, session, app_role, fin, first, out)).status_code == 422  # money out
    assert (
        await clear(api, session, app_role, fin, first, wrong)
    ).status_code == 422  # another amount
    cleared = await ok(await clear(api, session, app_role, fin, first, right))
    assert cleared["settlement"] == "cleared"
    # The reconciliation screen sees the line as matched to this receipt.
    async with inv.tamper(session, app_role):
        matched = await session.scalar(
            text(
                "select count(*) from reconciliation_matches where bank_line_id = :l"
                " and payment_id = :p and status = 'confirmed'"
            ),
            {"l": right, "p": first["payment_id"]},
        )
    assert matched == 1
    # One line clears one receipt.
    assert (await clear(api, session, app_role, fin, second, right)).status_code == 409


async def test_a_line_in_another_account_than_the_receipt_is_refused(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, booking, _ = await with_invoice(api, session, app_role)
    mine = await fs.account(api, fin)
    other = await fs.account(api, fin, "Escrow")
    sub = await linked_receipt(api, fin, booking, mine["id"], "25000.00")
    line = await bank_line(session, app_role, fin, other["id"], credit="25000.00")
    r = await clear(api, session, app_role, fin, sub, line)
    assert r.status_code == 422, r.text


async def cancelled_refund(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> tuple[fs.Fin, dict[str, Any], dict[str, Any]]:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "100000.00")
    paid = await fs.pay(api, fin, booking, "100000.00", auto_allocate=True)
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(),"
                " cancel_reason = 'x' where id = :b"
            ),
            {"b": booking},
        )
    settlement = await ok(
        await call(api, "POST", fin.path(f"/bookings/{booking}/settlement"), ADMIN,
                   json={"forfeited_amount": "20000.00", "reason": "Cancellation charge"}),
        201,
    )  # fmt: skip
    await approval_workflow(api, session, app_role, fin, "refund_request", PM)
    made = await ok(
        await call(
            api,
            "POST",
            fin.path("/refund-requests"),
            ADMIN,
            json={
                "settlement_id": settlement["id"],
                "payment_id": paid["id"],
                "currency": "INR",
                "amount": "80000.00",
                "reason": "Refund",
            },
            headers=key(),
        ),
        201,
    )
    approved = await ok(
        await call(
            api, "POST", fin.path(f"/refund-requests/{made['id']}/actions"), PM,
            json={"action": "approve", "expected_version": made["version"],
                  "approval_request_id": made["approval_request_id"]}, headers=key(),
        )
    )  # fmt: skip
    return fin, approved, paid


def refund_act(
    api: AsyncClient, fin: fs.Fin, refund: dict[str, Any], action: str, **extra: Any
) -> Any:
    return call(
        api, "POST", fin.path(f"/refund-requests/{refund['id']}/actions"), PM,
        json={"action": action, "expected_version": refund["version"], **extra}, headers=key(),
    )  # fmt: skip


async def test_a_refund_is_reconciled_only_with_an_unused_debit_of_its_amount_and_counts_as_cash_out(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, approved, _ = await cancelled_refund(api, session, app_role)
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")
    settled = await ok(
        await refund_act(api, fin, approved, "record_settlement", evidence_id=evidence)
    )
    assert settled["status"] == "settled"
    async with inv.tamper(session, app_role):
        day = await session.scalar(
            text("select settled_on from refund_requests where id = :i"), {"i": settled["id"]}
        )
    assert day == TODAY

    # A settled refund is money out of the project.
    flow = await fs.get(api, fin, "/cash-flow", date_from=str(TODAY.replace(day=1)))
    assert Decimal(flow["outflow"]) == Decimal("80000.00")
    assert flow["outflow_by_head"][0]["head"] == "Customer refunds"

    acct = await fs.account(api, fin)
    credit = await bank_line(session, app_role, fin, acct["id"], credit="80000.00")
    short = await bank_line(session, app_role, fin, acct["id"], debit="70000.00")
    right = await bank_line(session, app_role, fin, acct["id"], debit="80000.00")
    assert (
        await refund_act(api, fin, settled, "reconcile", bank_transaction_id=credit)
    ).status_code == 422
    assert (
        await refund_act(api, fin, settled, "reconcile", bank_transaction_id=short)
    ).status_code == 422
    done = await ok(await refund_act(api, fin, settled, "reconcile", bank_transaction_id=right))
    assert done["status"] == "reconciled"
    async with inv.tamper(session, app_role):
        # Reconciling did not move the day it was paid, and the line is held by this refund.
        assert (
            await session.scalar(
                text("select settled_on from refund_requests where id = :i"), {"i": settled["id"]}
            )
            == TODAY
        )
        with pytest.raises(Exception, match="uq_refund_requests_bank_line"):
            await session.execute(
                text(
                    "insert into refund_requests (organization_id, project_id, settlement_id,"
                    " payment_id, currency, amount, reason, status, bank_transaction_id)"
                    " select organization_id, project_id, settlement_id, payment_id, currency, 1,"
                    " 'x', 'reconciled', bank_transaction_id from refund_requests where id = :i"
                ),
                {"i": settled["id"]},
            )
        await session.rollback()


async def test_a_refund_already_entered_as_an_expense_is_not_counted_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, approved, _ = await cancelled_refund(api, session, app_role)
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")
    settled = await ok(
        await refund_act(api, fin, approved, "record_settlement", evidence_id=evidence)
    )
    head = await fs.head(api, fin, "Refunds")
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into expenses (organization_id, project_id, head_id, amount, expense_date,"
                " payee, origin, settlement_id) select organization_id, project_id, :h, amount,"
                " :d, 'Buyer', 'refund', settlement_id from refund_requests where id = :i"
            ),
            {"h": uuid.UUID(head["id"]), "d": TODAY, "i": settled["id"]},
        )
    flow = await fs.get(api, fin, "/cash-flow", date_from=str(TODAY.replace(day=1)))
    assert Decimal(flow["outflow"]) == Decimal(
        "80000.00"
    )  # the expense, not the expense and the refund


async def test_an_investment_can_name_the_bank_account_it_came_into(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    acct = await fs.account(api, fin)

    async def invest(**extra: Any) -> Any:
        return await call(
            api, "POST", fin.path("/investments"), ADMIN,
            json={"kind": "equity", "source_name": "Founders", "amount": "500000.00",
                  "invested_on": str(TODAY), **extra}, headers=key(),
        )  # fmt: skip

    made = await ok(await invest(bank_account_id=acct["id"]), 201)
    assert made["bank_account_id"] == acct["id"]
    assert (await ok(await invest(), 201))["bank_account_id"] is None
    assert (await invest(bank_account_id=str(uuid.uuid4()))).status_code == 404
