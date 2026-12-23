# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Company borrowing on the one reconciliation: a drawdown, a repayment (principal, interest and fees)
and a fee clear a bank line through the same matches the reconciliation screen uses, once, and reverse."""

import uuid
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call, key
from tests.test_collections_api import proof
from tests.test_fpna_treasury_api import TODAY, terms


async def bank_line(
    session: AsyncSession, app_role: AppRole, ids: dict[str, Any], debit: str, credit: str
) -> uuid.UUID:
    fin = ids["fin"]
    stmt, line = uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session, app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', :h, 1)",
        s=stmt, o=fin.org, a=ids["account"], d=TODAY, h=uuid.uuid4().hex,
    )  # fmt: skip
    await fp.sql(
        session, app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Loan', :h, :db, :cr, :r)",
        l=line, o=fin.org, a=ids["account"], s=stmt, d=TODAY, h=uuid.uuid4().hex,
        db=D(debit), cr=D(credit), r=f"UTR{uuid.uuid4().hex[:8]}",
    )  # fmt: skip
    return line


async def event(
    api: AsyncClient, ids: dict[str, Any], fac: dict[str, Any], evidence: str, **o: Any
) -> dict[str, Any]:
    body = {
        "expected_version": fac["version"],
        "kind": "draw",
        "on": str(TODAY),
        "principal": "1000000.00",
        "interest": "0.00",
        "fees": "0.00",
        "reference": f"REF-{uuid.uuid4().hex[:6]}",
        "evidence_id": evidence,
        "reason": "Bank movement",
        **o,
    }
    made = await fp.post(api, ids["fin"], f"/facilities/{fac['id']}/events", ADMIN, body, 201)
    return dict(await fp.decide(api, ids, "/debt-events", made))


async def match_of(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, ids: dict[str, Any],
    ev: dict[str, Any], line: uuid.UUID, amount: str | None = None, reversal: str | None = None,
) -> dict[str, Any]:  # fmt: skip
    fin = ids["fin"]
    async with inv.tamper(session, app_role):
        cash = (
            await session.execute(
                text("select id, version, amount from fpna_cash where id = :c"),
                {"c": ev["cash_id"]},
            )
        ).one()
    row = next(
        r
        for r in (
            await fp.get(
                api,
                fin,
                "/bank-rows",
                VIEWER,
                start=str(TODAY),
                end=str(TODAY),
                account_id=ids["account"],
            )
        )["items"]
        if r["id"] == str(line)
    )
    body: dict[str, Any] = {
        "bank_row_id": row["id"],
        "bank_version": row["version"],
        "reason": "Bank movement",
        "allocations": [
            {"cash_id": str(cash.id), "version": cash.version, "amount": amount or str(cash.amount)}
        ],
    }
    if reversal:
        body["reversal_of"] = reversal
    made = await fp.post(api, fin, "/matches", ADMIN, body, 201)
    return dict(await fp.decide(api, ids, "/matches", made))


async def legacy(
    session: AsyncSession, app_role: AppRole, line: uuid.UUID
) -> list[tuple[Any, ...]]:
    async with inv.tamper(session, app_role):
        rows = (
            await session.execute(
                text(
                    "select m.kind, m.status, e.kind, e.amount, e.voided_at is not null"
                    " from reconciliation_matches m left join bank_financing_entries e on e.id = m.financing_id"
                    " where m.bank_line_id = :l order by m.created_at"
                ),
                {"l": line},
            )
        ).all()
    return [tuple(r) for r in rows]


async def test_borrowing_clears_through_the_reconciliation_once_and_reverses(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    fac = await fp.post(
        api,
        fin,
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="50000000.00", rate="0.100000", term=60),
        201,
    )
    fac = await fp.decide(api, ids, "/facilities", fac, ("submit", "approve", "activate"))
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")

    draw = await event(api, ids, fac, evidence)
    line = await bank_line(session, app_role, ids, "0", "1000000.00")
    await match_of(api, session, app_role, ids, draw, line)
    assert await legacy(session, app_role, line) == [
        ("financing", "confirmed", "drawdown", D("1000000.00"), False)
    ]

    shown = await call(
        api, "GET", fin.path(f"/bank-accounts/{ids['account']}/reconciliation"), ADMIN,
        params={"month": str(TODAY.replace(day=1)), "tab": "all"},
    )  # fmt: skip
    assert shown.status_code == 200, shown.text
    summary = shown.json()["summary"]
    assert summary["matched_lines"] == 1
    assert shown.json()["lines"][0]["matched_label"].startswith("Loan drawdown")
    assert D(summary["difference"]) == D(0)  # the bank and the books agree once it is booked

    # a second approved event cannot take the same bank line: one line, one book entry
    fac = await fp.get(api, fin, f"/facilities/{fac['id']}", ADMIN)
    other = await event(
        api, ids, fac, await proof(api, session, app_role, fin, "settlement_evidence"),
        principal="500000.00",
    )  # fmt: skip
    clash = await call(
        api, "POST", fp.path(fin, "/matches"), ADMIN, headers=key(),
        json={
            "bank_row_id": str(line), "bank_version": 1, "reason": "again",
            "allocations": [{"cash_id": other["cash_id"], "version": 1, "amount": "500000.00"}],
        },
    )  # fmt: skip
    assert clash.status_code in (404, 409, 422)

    # a repayment of principal, interest and fees is one bank debit
    fac = await fp.get(api, fin, f"/facilities/{fac['id']}", ADMIN)
    rep = await event(
        api, ids, fac, await proof(api, session, app_role, fin, "settlement_evidence"),
        kind="repayment", principal="100000.00", interest="10000.00", fees="500.00",
    )  # fmt: skip
    pay_line = await bank_line(session, app_role, ids, "110500.00", "0")
    paid = await match_of(api, session, app_role, ids, rep, pay_line)
    assert await legacy(session, app_role, pay_line) == [
        ("financing", "confirmed", "repayment", D("110500.00"), False)
    ]

    # a part of a line has no form on the reconciliation screen: it stays a planning record only
    part_line = await bank_line(session, app_role, ids, "0", "500000.00")
    await match_of(api, session, app_role, ids, other, part_line, amount="200000.00")
    assert await legacy(session, app_role, part_line) == []

    # reversing the repayment match rejects the legacy match and voids its entry
    await match_of(api, session, app_role, ids, rep, pay_line, reversal=paid["id"])
    assert await legacy(session, app_role, pay_line) == [
        ("financing", "rejected", "repayment", D("110500.00"), True)
    ]

    # the bank and book of the account agree on the cleared drawdown
    async with inv.tamper(session, app_role):
        book = await session.scalar(
            text(
                "select coalesce(sum(amount), 0) from bank_financing_entries"
                " where bank_account_id = :a and kind = 'drawdown' and voided_at is null"
            ),
            {"a": ids["account"]},
        )
    assert D(book) == D("1000000.00")


async def test_a_borrowing_movement_dated_in_a_closed_month_is_refused(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    month, closure = TODAY.replace(day=1), uuid.uuid4()
    await fp.sql(
        session, app_role,
        "insert into fpna_closures (id, organization_id, project_id, month, status, version, reason, blockers, checks) values (:c, :o, :p, :m, 'closed', 1, 'x', '[]'::jsonb, '[]'::jsonb)",
        c=closure, o=fin.org, p=fin.project, m=month,
    )  # fmt: skip
    await fp.sql(
        session, app_role,
        "insert into fpna_period_locks (organization_id, project_id, month, closure_id, locked) values (:o, :p, :m, :c, true)",
        o=fin.org, p=fin.project, m=month, c=closure,
    )  # fmt: skip
    refused = ""
    try:
        await fp.sql(
            session, app_role,
            "insert into bank_financing_entries (organization_id, project_id, bank_account_id, kind, amount, principal, interest, fees, entry_date, source_type, source_id) values (:o, :p, :a, 'drawdown', 10, 10, 0, 0, :d, 't', :s)",
            o=fin.org, p=fin.project, a=ids["account"], d=TODAY, s=uuid.uuid4(),
        )  # fmt: skip
    except Exception as exc:
        refused = str(exc)
    assert "locked_period" in refused


async def test_unmatching_a_borrowing_line_on_the_reconciliation_screen_voids_its_entry(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    fac = await fp.post(
        api,
        fin,
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="50000000.00", rate="0.100000", term=60),
        201,
    )
    fac = await fp.decide(api, ids, "/facilities", fac, ("submit", "approve", "activate"))
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")
    draw = await event(api, ids, fac, evidence)
    line = await bank_line(session, app_role, ids, "0", "1000000.00")
    await match_of(api, session, app_role, ids, draw, line)
    path = fin.path(f"/bank-accounts/{ids['account']}/reconciliation")
    params = {"month": str(TODAY.replace(day=1)), "tab": "all"}
    shown = (await call(api, "GET", path, ADMIN, params=params)).json()
    assert D(shown["summary"]["difference"]) == D(0)
    undone = await call(
        api, "POST", fin.path("/reconciliation/actions"), ADMIN,
        json={"action": "unmatch", "match_id": shown["lines"][0]["match_id"]},
    )  # fmt: skip
    assert undone.status_code == 200, undone.text
    assert await legacy(session, app_role, line) == [
        ("financing", "rejected", "drawdown", D("1000000.00"), True)
    ]
    after = (await call(api, "GET", path, ADMIN, params=params)).json()
    assert D(after["summary"]["difference"]) == D("1000000.00")  # the bank has it, the books do not
