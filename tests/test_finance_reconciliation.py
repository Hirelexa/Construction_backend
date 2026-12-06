"""Finance: bank statements, matching, and closing a month.

Follows docs/FINANCE_REQUIREMENTS.md section 14. Each test runs as the superuser and as a plain role,
where row level security really applies.
"""
# ruff: noqa: PT018

import uuid
from datetime import date, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import (
    ACCOUNTS,
    ACCOUNTS2,
    ADMIN,
    PM,
    TODAY,
    VIEWER,
    account,
    booking,
    build,
    call,
    expense,
    get,
    head,
    ok,
    pay,
    post,
    raise_invoice,
)
from tests.test_inventory_api import give_crm_role

world = fx.world
accounts = fx.accounts
api = fx.api

PREV = (TODAY.replace(day=1) - timedelta(days=1)).replace(day=1)  # the first day of last month
HEADER = "Date,Description,Reference,Debit,Credit,Balance"


def d(n: int) -> date:
    return PREV + timedelta(days=n)


def csv_of(*rows: tuple[date, str, str, str, str]) -> bytes:
    lines = [HEADER] + [
        f"{day},{desc},{ref},{debit},{credit}," for day, desc, ref, debit, credit in rows
    ]
    return "\n".join(lines).encode()


LINES = (
    (d(4), "NEFT UTR1001 Buyer", "UTR1001", "", "100000.00"),
    (d(5), "UPI credit", "", "", "50000.00"),
    (d(7), "CHQ 77 cleared", "CHQ77", "30000.00", ""),
    (d(9), "Interest credited", "", "", "2500.00"),
    (d(10), "Service charges", "", "590.00", ""),
    (d(11), "Cash deposit unknown", "", "", "7777.00"),
)


class Bank:
    """The books and the account of a project, set up for reconciliation."""

    def __init__(self, fin: fx.Fin, bank: dict[str, Any], b: str) -> None:
        self.fin, self.account, self.b = fin, bank, b
        self.p1: dict[str, Any] = {}
        self.p2: dict[str, Any] = {}
        self.expense: dict[str, Any] = {}

    @property
    def id(self) -> str:
        return str(self.account["id"])


async def setup(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> Bank:
    """A booking with two payments and an expense in the bank account, all last month."""
    fin = await build(api, session, app_role)
    bank = Bank(
        fin,
        await account(api, fin, opening_date=PREV - timedelta(days=30)),
        await booking(session, app_role, fin),
    )
    bank.p1 = await pay(
        api, fin, bank.b, "100000.00", day=d(4), reference="UTR1001", bank_account_id=bank.id
    )
    bank.p2 = await pay(
        api, fin, bank.b, "50000.00", day=d(5), reference="UTR1002", bank_account_id=bank.id
    )
    construction = await head(api, fin, "Construction")
    bank.expense = await expense(
        api, fin, construction["id"], "30000.00", day=d(7), account_id=bank.id, reference="CHQ77"
    )
    return bank


async def upload(
    api: AsyncClient,
    bank: Bank,
    content: bytes,
    *,
    dry_run: bool = False,
    who: str = ADMIN,
    name: str = "stmt.csv",
) -> Any:
    return await call(
        api,
        "POST",
        bank.fin.path("/bank-statements"),
        who,
        content=content,
        params={"bank_account_id": bank.id, "dry_run": str(dry_run).lower()},
        headers={"Content-Type": "text/csv", "X-File-Name": name},
    )


async def recon(
    api: AsyncClient, bank: Bank, *, tab: str = "all", who: str = ADMIN
) -> dict[str, Any]:
    return dict(
        await get(
            api, bank.fin, f"/bank-accounts/{bank.id}/reconciliation", who, month=str(PREV), tab=tab
        )
    )


async def act(
    api: AsyncClient, bank: Bank, action: str, who: str = ADMIN, expect: int = 200, **body: Any
) -> Any:
    response = await call(
        api, "POST", bank.fin.path("/reconciliation/actions"), who, json={"action": action, **body}
    )
    return await ok(response, expect) if expect == 200 else response


async def line_of(api: AsyncClient, bank: Bank, description: str) -> dict[str, Any]:
    return next(
        line for line in (await recon(api, bank))["lines"] if line["description"] == description
    )


async def loaded(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> Bank:
    bank = await setup(api, session, app_role)
    report = await ok(await upload(api, bank, csv_of(*LINES)))
    assert report["ok"] and report["new_lines"] == 6
    return bank


# --- statements --------------------------------------------------------------------------------------------


async def test_a_dry_run_writes_nothing_and_a_real_run_with_errors_writes_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await setup(api, session, app_role)
    good = await ok(await upload(api, bank, csv_of(*LINES), dry_run=True))
    assert good["ok"] and good["dry_run"] and good["new_lines"] == 6
    assert (await recon(api, bank))["summary"]["total_lines"] == 0  # nothing was written
    broken = (
        f"{HEADER}\n"
        f"{d(2)},Fine,R1,,100.00,\n"
        "not-a-date,Bad date,,,50.00,\n"
        f"{d(3)},Both sides,,10.00,20.00,\n"
        f"{d(3)},Neither,,,,\n"
        f"{d(3)},Negative,,-5.00,,\n"
        f"{d(3)},,,,9.00,\n"
    ).encode()
    for dry in (True, False):
        report = await ok(await upload(api, bank, broken, dry_run=dry))
        assert report["ok"] is False and report["new_lines"] == 0
        assert sorted({e["row"] for e in report["errors"]}) == [
            3,
            4,
            5,
            6,
            7,
        ]  # every bad row, by number
    assert (await recon(api, bank))["summary"]["total_lines"] == 0  # all or nothing


async def test_missing_columns_and_wrong_files_are_refused(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await setup(api, session, app_role)
    no_amounts = await ok(await upload(api, bank, b"Date,Description\n2026-01-01,x\n"))
    assert no_amounts["ok"] is False and "Missing column" in no_amounts["errors"][0]["message"]
    assert (await ok(await upload(api, bank, b"")))["ok"] is False
    assert (await ok(await upload(api, bank, b"\xff\xfe\x00bad")))["ok"] is False  # not UTF-8 text
    wrong = await call(
        api,
        "POST",
        bank.fin.path("/bank-statements"),
        content=b"x",
        params={"bank_account_id": bank.id},
        headers={"Content-Type": "application/pdf"},
    )
    assert wrong.status_code == 422
    big = b"x" * (5 * 1024 * 1024 + 1)
    assert (await upload(api, bank, big)).status_code == 422


async def test_an_overlapping_statement_adds_only_new_lines_and_a_file_cannot_be_uploaded_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await setup(api, session, app_role)
    first = await ok(await upload(api, bank, csv_of(*LINES[:3])))
    assert first["new_lines"] == 3 and first["statement_id"]
    again = await upload(api, bank, csv_of(*LINES[:3]))
    assert again.status_code == 409  # the same file
    overlapping = await ok(await upload(api, bank, csv_of(*LINES[:3], *LINES[3:5])))
    assert (overlapping["new_lines"], overlapping["duplicate_lines"]) == (2, 3)
    summary = (await recon(api, bank))["summary"]
    assert summary["total_lines"] == 5  # nothing was duplicated
    twins = csv_of(*LINES[:1], *LINES[:1])  # two identical lines on one day stay two lines
    other = await setup_second_account(api, bank)
    report = await ok(
        await call(
            api,
            "POST",
            bank.fin.path("/bank-statements"),
            content=twins,
            params={"bank_account_id": other, "dry_run": "false"},
            headers={"Content-Type": "text/csv"},
        )
    )
    assert report["new_lines"] == 2


async def setup_second_account(api: AsyncClient, bank: Bank) -> str:
    return str((await account(api, bank.fin, "Escrow"))["id"])


# --- matching ----------------------------------------------------------------------------------------------------


async def test_auto_match_confirms_only_a_unique_full_match_and_suggests_the_rest(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    result = await act(api, bank, "auto_match", bank_account_id=bank.id, month=str(PREV))
    assert (result["confirmed"], result["suggested"]) == (
        2,
        1,
    )  # the cheque and UTR1001; UPI has no reference
    upi = await line_of(api, bank, "UPI credit")
    assert upi["state"] == "to_review" and upi["suggestion"]["confidence"] == 60
    assert upi["suggestion"]["label"].endswith("Walk In Buyer")
    neft = await line_of(api, bank, "NEFT UTR1001 Buyer")
    assert neft["state"] == "matched" and neft["matched_label"].startswith("RC/")
    again = await act(api, bank, "auto_match", bank_account_id=bank.id, month=str(PREV))
    assert (again["confirmed"], again["suggested"]) == (0, 0)  # safe to run twice
    payments = {p["id"]: p for p in (await get(api, bank.fin, "/payments"))["items"]}
    assert payments[bank.p1["id"]]["recon_state"] == "reconciled"
    assert payments[bank.p2["id"]]["recon_state"] == "match_suggested"


async def test_an_entry_that_fits_two_lines_fully_is_only_suggested(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await setup(api, session, app_role)
    twin = csv_of(
        (d(4), "NEFT UTR1001 first", "UTR1001", "", "100000.00"),
        (d(4), "NEFT UTR1001 second", "UTR1001", "", "100000.00"),
    )
    await ok(await upload(api, bank, twin))
    result = await act(api, bank, "auto_match", bank_account_id=bank.id, month=str(PREV))
    assert result["confirmed"] == 0 and result["suggested"] == 2  # ambiguous: a person decides


async def test_not_a_match_is_remembered_and_not_suggested_again(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    await act(api, bank, "auto_match", bank_account_id=bank.id, month=str(PREV))
    upi = await line_of(api, bank, "UPI credit")
    rejected = await act(api, bank, "reject", match_id=upi["suggestion"]["match_id"])
    assert rejected["rejected"] == 1
    assert (await line_of(api, bank, "UPI credit"))["suggestion"] is None
    again = await act(api, bank, "auto_match", bank_account_id=bank.id, month=str(PREV))
    assert again["suggested"] == 0  # the rejected pair is not suggested again
    # a person can still decide otherwise
    done = await act(api, bank, "confirm", line_id=upi["id"], payment_id=bank.p2["id"])
    assert done["confirmed"] == 1 and (await line_of(api, bank, "UPI credit"))["state"] == "matched"


async def test_the_database_refuses_a_match_that_disagrees_with_its_bank_line(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    neft = await line_of(api, bank, "NEFT UTR1001 Buyer")
    wrong_amount = await act(
        api, bank, "confirm", expect=422, line_id=neft["id"], payment_id=bank.p2["id"]
    )
    assert wrong_amount.status_code == 422 and "amount" in wrong_amount.text
    other = await setup_second_account(api, bank)
    elsewhere = await pay(
        api, bank.fin, bank.b, "100000.00", day=d(4), reference="UTR2002", bank_account_id=other
    )
    different_account = await act(
        api, bank, "confirm", expect=422, line_id=neft["id"], payment_id=elsewhere["id"]
    )
    assert different_account.status_code == 422 and "different accounts" in different_account.text
    cheque = await line_of(api, bank, "CHQ 77 cleared")  # a debit cannot be matched to a receipt
    assert (
        await act(api, bank, "confirm", expect=422, line_id=cheque["id"], payment_id=bank.p1["id"])
    ).status_code == 422
    # one line cannot be confirmed twice, and one entry cannot be confirmed twice
    await act(api, bank, "confirm", line_id=neft["id"], payment_id=bank.p1["id"])
    twin = await pay(
        api, bank.fin, bank.b, "100000.00", day=d(4), reference="UTR3003", bank_account_id=bank.id
    )
    assert (
        await act(api, bank, "confirm", expect=409, line_id=neft["id"], payment_id=twin["id"])
    ).status_code == 409
    second_line = await upload(api, bank, csv_of((d(6), "Another 100000", "", "", "100000.00")))
    assert (await ok(second_line))["new_lines"] == 1
    again = await line_of(api, bank, "Another 100000")
    assert (
        await act(api, bank, "confirm", expect=409, line_id=again["id"], payment_id=bank.p1["id"])
    ).status_code == 409


async def test_create_receipt_makes_a_payment_in_the_lines_account_and_matches_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    unknown = await line_of(api, bank, "Cash deposit unknown")
    before = len((await get(api, bank.fin, "/payments"))["items"])
    done = await act(
        api,
        bank,
        "create_receipt",
        who=ACCOUNTS,
        line_id=unknown["id"],
        booking_id=bank.b,
        payer_name="Mr Rao",
    )
    assert done["confirmed"] == 1 and "RC/" in done["detail"]
    payments = (await get(api, bank.fin, "/payments"))["items"]
    assert len(payments) == before + 1
    created = next(p for p in payments if p["amount"] == "7777.00")
    assert (
        created["received_on"] == str(unknown["txn_date"]) and created["bank_account_id"] == bank.id
    )
    assert created["payer_name"] == "Mr Rao" and created["recon_state"] == "reconciled"
    # a debit line, or a line that is already matched, cannot become a receipt, and nothing is left behind
    cheque = await line_of(api, bank, "CHQ 77 cleared")
    assert (
        await act(api, bank, "create_receipt", expect=422, line_id=cheque["id"], booking_id=bank.b)
    ).status_code == 422
    assert (
        await act(api, bank, "create_receipt", expect=409, line_id=unknown["id"], booking_id=bank.b)
    ).status_code == 409
    assert len((await get(api, bank.fin, "/payments"))["items"]) == before + 1


async def test_apply_to_invoice_receives_and_allocates_in_one_step(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    invoice = await raise_invoice(api, bank.fin, bank.b, "7777.00")
    unknown = await line_of(api, bank, "Cash deposit unknown")
    too_big = await raise_invoice(api, bank.fin, bank.b, "100.00")
    assert (
        await act(
            api,
            bank,
            "apply_to_invoice",
            expect=422,
            line_id=unknown["id"],
            invoice_id=too_big["id"],
        )
    ).status_code == 422
    done = await act(api, bank, "apply_to_invoice", line_id=unknown["id"], invoice_id=invoice["id"])
    assert done["confirmed"] == 1
    paid = await get(api, bank.fin, f"/invoices/{invoice['id']}")
    assert paid["status"] == "paid" and paid["timeline"][0]["recon_state"] == "reconciled"


async def test_interest_and_charges_are_created_from_the_line_and_feed_the_reports(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    interest = await line_of(api, bank, "Interest credited")
    charges = await line_of(api, bank, "Service charges")
    assert (
        await act(api, bank, "record_charges", expect=422, line_id=interest["id"])
    ).status_code == 422  # wrong side
    assert (
        await act(api, bank, "record_interest", expect=422, line_id=charges["id"])
    ).status_code == 422
    await act(api, bank, "record_interest", line_id=interest["id"])
    await act(api, bank, "record_charges", line_id=charges["id"])
    window = {"from": str(PREV), "to": str(TODAY + timedelta(days=1))}
    flow = await get(api, bank.fin, "/cash-flow", **window)
    assert flow["inflow"] == "152500.00"  # two payments and the interest
    assert {h["head"]: h["amount"] for h in flow["outflow_by_head"]}["Bank charges"] == "590.00"
    pl = await get(api, bank.fin, "/profit-loss", **window)
    assert pl["interest"] == "2500.00"
    # unmatching the interest takes the adjustment with it
    matched = await line_of(api, bank, "Interest credited")
    await act(api, bank, "unmatch", match_id=matched["match_id"])
    assert (await line_of(api, bank, "Interest credited"))["state"] == "to_review"
    assert (await get(api, bank.fin, "/profit-loss", **window))["interest"] == "0.00"
    assert (
        await act(api, bank, "unmatch", expect=409, match_id=matched["match_id"])
    ).status_code == 409


# --- the review screen and the balances ----------------------------------------------------------------------------


async def test_the_summary_works_out_the_balances_and_the_uncleared_items(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    s = (await recon(api, bank))["summary"]
    # bank: 100,000 + 50,000 + 2,500 + 7,777 - 30,000 - 590     book: the two payments and the expense
    assert s["bank_balance"] == "129687.00" and s["book_balance"] == "120000.00"
    assert (s["total_lines"], s["matched_lines"], s["to_review_lines"]) == (6, 0, 6)
    assert s["explained"] is False and s["can_close"] is False
    view = await recon(api, bank)
    assert sorted(i["amount"] for i in view["uncleared_deposits"]) == ["100000.00", "50000.00"]
    assert [i["amount"] for i in view["unpresented_payments"]] == ["30000.00"]
    assert len((await recon(api, bank, tab="to_review"))["lines"]) == 6
    assert (await recon(api, bank, tab="matched"))["lines"] == []


async def match_everything(api: AsyncClient, bank: Bank) -> None:
    await act(api, bank, "auto_match", who=ACCOUNTS, bank_account_id=bank.id, month=str(PREV))
    upi = await line_of(api, bank, "UPI credit")
    await act(api, bank, "confirm", who=ACCOUNTS, match_id=upi["suggestion"]["match_id"])
    await act(
        api,
        bank,
        "record_interest",
        who=ACCOUNTS,
        line_id=(await line_of(api, bank, "Interest credited"))["id"],
    )
    await act(
        api,
        bank,
        "record_charges",
        who=ACCOUNTS,
        line_id=(await line_of(api, bank, "Service charges"))["id"],
    )
    await act(
        api,
        bank,
        "create_receipt",
        who=ACCOUNTS,
        line_id=(await line_of(api, bank, "Cash deposit unknown"))["id"],
        booking_id=bank.b,
    )


async def test_a_difference_explained_by_uncleared_items_lets_the_month_close(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    await match_everything(api, bank)
    s = (await recon(api, bank))["summary"]
    assert s["to_review_lines"] == 0 and s["bank_balance"] == s["book_balance"] == "129687.00"
    assert s["explained"] is True and s["can_close"] is True
    # a deposit recorded but not in the bank yet is in transit: the difference is still explained
    await pay(
        api, bank.fin, bank.b, "40000.00", day=d(12), reference="UTR9999", bank_account_id=bank.id
    )
    s = (await recon(api, bank))["summary"]
    assert s["book_balance"] == "169687.00" and s["uncleared_deposits"] == "40000.00"
    assert s["difference"] == "-40000.00" and s["explained"] is True


async def test_closing_a_month_needs_every_line_matched_a_second_person_and_a_finished_month(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    await give_crm_role(api, PM, "accounts_executive")  # works the books, may not close a month
    body = {"action": "close", "bank_account_id": bank.id, "month": str(PREV)}

    async def close(who: str) -> Any:
        return await call(
            api, "POST", bank.fin.path("/reconciliation/periods/actions"), who, json=body
        )

    unmatched = await close(ACCOUNTS2)
    assert unmatched.status_code == 409 and "not matched" in unmatched.text
    await match_everything(api, bank)
    # the people who recorded the payments, or made a receipt from a line, cannot close the month
    assert (await close(ADMIN)).status_code == 409
    assert (await close(ACCOUNTS)).status_code == 409
    assert (await close(PM)).status_code == 403 and (await close(VIEWER)).status_code == 403
    current = await call(
        api,
        "POST",
        bank.fin.path("/reconciliation/periods/actions"),
        ACCOUNTS2,
        json={**body, "month": str(TODAY.replace(day=1))},
    )
    assert current.status_code == 409  # a month closes after it has ended
    closed = await ok(await close(ACCOUNTS2))
    assert closed["status"] == "closed" and closed["closing_book_balance"] == "129687.00"
    assert (await close(ACCOUNTS2)).status_code == 409  # already closed
    assert (await recon(api, bank))["summary"]["status"] == "closed"


async def test_a_closed_month_is_locked_by_the_database_and_reopening_restores_editing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    await match_everything(api, bank)
    body = {"bank_account_id": bank.id, "month": str(PREV)}
    await ok(
        await call(
            api,
            "POST",
            bank.fin.path("/reconciliation/periods/actions"),
            ACCOUNTS2,
            json={"action": "close", **body},
        )
    )
    # no payment, expense or match can be added, changed, voided or removed in that month and account
    late = await pay(api, bank.fin, bank.b, "10.00", day=d(3), bank_account_id=bank.id, expect=0)
    assert late.status_code == 409 and "closed" in late.text
    void = {"action": "void", "ids": [bank.expense["id"]], "reason": "Late correction"}
    assert (
        await call(api, "POST", bank.fin.path("/expenses/actions"), json=void)
    ).status_code == 409
    bounce = {"action": "bounce", "payment_id": bank.p1["id"], "reason": "Late"}
    assert (
        await call(api, "POST", bank.fin.path("/payments/actions"), json=bounce)
    ).status_code == 409
    interest = await line_of(api, bank, "Interest credited")
    assert (
        await act(api, bank, "unmatch", expect=409, match_id=interest["match_id"])
    ).status_code == 409
    # the running total on a payment may still change: allocating to an invoice is allowed
    invoice = await raise_invoice(api, bank.fin, bank.b, "1000.00")
    allocated = await post(
        api,
        bank.fin,
        "/payments/actions",
        {
            "action": "allocate",
            "payment_id": bank.p1["id"],
            "allocations": [{"invoice_id": invoice["id"], "amount": "1000.00"}],
        },
    )
    assert allocated["allocated_amount"] == "1000.00"
    # reopening needs a reason, and is audited
    reopen = {"action": "reopen", **body}
    assert (
        await call(
            api, "POST", bank.fin.path("/reconciliation/periods/actions"), ACCOUNTS2, json=reopen
        )
    ).status_code == 422
    reopened = await ok(
        await call(
            api,
            "POST",
            bank.fin.path("/reconciliation/periods/actions"),
            ACCOUNTS2,
            json={**reopen, "reason": "Late cheque found"},
        )
    )
    assert reopened["status"] == "open" and reopened["reopen_reason"] == "Late cheque found"
    assert (
        await call(api, "POST", bank.fin.path("/expenses/actions"), json=void)
    ).status_code == 200
    log = await ok(await call(api, "GET", "/admin/audit-log?category=Finance&limit=100"))
    actions = [e["action"] for e in log["items"]]
    assert "Closed month" in actions and "Reopened month" in actions
    assert "Late cheque found" in " ".join(e["detail"] for e in log["items"])


async def test_the_database_itself_refuses_a_change_in_a_closed_month(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    import pytest
    from sqlalchemy.exc import DBAPIError, IntegrityError

    bank = await loaded(api, session, app_role)
    await match_everything(api, bank)
    await ok(
        await call(
            api,
            "POST",
            bank.fin.path("/reconciliation/periods/actions"),
            ACCOUNTS2,
            json={"action": "close", "bank_account_id": bank.id, "month": str(PREV)},
        )
    )
    for statement, params in (
        (
            "update expenses set voided_at = now(), void_reason = 'x' where id = :i",
            {"i": uuid.UUID(bank.expense["id"])},
        ),
        ("delete from reconciliation_matches", {}),
        (
            "insert into bank_adjustments (organization_id, bank_account_id, kind, amount, adj_date) values (:o, :a, 'charges', 1, :d)",
            {"o": uuid.UUID(bank.fin.org), "a": uuid.UUID(bank.id), "d": d(8)},
        ),
    ):
        with pytest.raises((DBAPIError, IntegrityError), match="is closed"):
            await fx.sql(session, app_role, statement, **params)
        await session.rollback()


# --- permissions and tenancy ---------------------------------------------------------------------------------------------


async def test_reconciliation_needs_its_permission_and_is_scoped_to_the_organization(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    await give_crm_role(api, PM, "accounts_executive")  # works the books, may not reconcile
    for who in (PM, VIEWER, fx.SALES):
        assert (await upload(api, bank, csv_of(*LINES), who=who)).status_code == 403
        response = await call(
            api,
            "POST",
            bank.fin.path("/reconciliation/actions"),
            who,
            json={"action": "auto_match", "bank_account_id": bank.id, "month": str(PREV)},
        )
        assert response.status_code == 403
    assert (
        await call(
            api,
            "GET",
            bank.fin.path(f"/bank-accounts/{bank.id}/reconciliation"),
            VIEWER,
            params={"month": str(PREV)},
        )
    ).status_code == 200
    assert (
        await call(
            api,
            "GET",
            bank.fin.path(f"/bank-accounts/{bank.id}/reconciliation"),
            fx.SALES,
            params={"month": str(PREV)},
        )
    ).status_code == 403
    await build(api, session, app_role, who=fx.BETA, code="beta")
    assert (
        await call(
            api,
            "GET",
            bank.fin.path(f"/bank-accounts/{bank.id}/reconciliation"),
            fx.BETA,
            params={"month": str(PREV)},
        )
    ).status_code == 404
    assert (await upload(api, bank, csv_of(*LINES), who=fx.BETA)).status_code == 404
    other = await call(
        api,
        "POST",
        bank.fin.path("/reconciliation/actions"),
        fx.BETA,
        json={"action": "reject", "match_id": str(uuid.uuid4())},
    )
    assert other.status_code == 404
    unknown = await act(api, bank, "confirm", expect=404, match_id=str(uuid.uuid4()))
    assert unknown.status_code == 404


async def test_the_database_rejects_a_cross_organization_bank_link(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    import pytest
    from sqlalchemy.exc import DBAPIError, IntegrityError

    bank = await loaded(api, session, app_role)
    other = await build(api, session, app_role, who=fx.BETA, code="beta")
    theirs = await account(api, other, "Theirs", who=fx.BETA)
    with pytest.raises(
        (DBAPIError, IntegrityError), match="fk_bank_statements_bank_account_id_bank_accounts"
    ):
        await fx.sql(
            session,
            app_role,
            "insert into bank_statements (organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) "
            "values (:o, :a, current_date, current_date, 'x', 'h', 0)",
            o=uuid.UUID(bank.fin.org),
            a=uuid.UUID(theirs["id"]),
        )
    await session.rollback()


async def test_a_matched_payment_names_the_invoice_it_paid(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    bank = await loaded(api, session, app_role)
    invoice = await fx.raise_invoice(api, bank.fin, bank.b, "100000.00")
    await fx.post(
        api,
        bank.fin,
        "/payments/actions",
        {
            "action": "allocate",
            "payment_id": bank.p1["id"],
            "auto_allocate": True,
        },
    )
    await act(api, bank, "auto_match", bank_account_id=bank.id, month=str(PREV))
    neft = await line_of(api, bank, "NEFT UTR1001 Buyer")
    assert neft["state"] == "matched"
    label = neft["matched_label"]
    assert label.startswith(bank.p1["receipt_number"]) and invoice["invoice_number"] in label
    # A payment that paid nothing yet keeps the plain label.
    cheque = await line_of(api, bank, "UPI credit")
    assert " · for " not in (cheque["suggestion"] or {}).get("label", "")
