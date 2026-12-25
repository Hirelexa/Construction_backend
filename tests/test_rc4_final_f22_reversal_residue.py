# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F22 (RC4 final): "after the transfer reversal the destination's inflow stays ₹1,26,000 higher".

The demo trace (reports/agent2.md) showed the extra ₹1,26,000 is three other transfers (₹41,000,
₹42,000 and ₹43,000, references OW1/OW2/OW3-31jnm) from a third project into the same destination,
dated the same day and recorded by another script between the F22 run's "matched" and "matches
reversed" readings. They were never reversed, so they are rightly still in the destination's register.

This replays the full F22 cycle (approve, record, bank rows, both matches approved, both matches
reversed, transfer reversed) with three such transfers recorded in the middle, and checks that the
reversal removes exactly its own legs: the destination ends at its opening figure plus exactly the
three unrelated legs, the organization's external totals never move, and nothing of the reversed
transfer is left in any register, bank match or the audit listing."""

import copy
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, approval_workflow, call, ok
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_f22_consolidated import numbers
from tests.test_fpna_transfers import act, made
from tests.test_fpna_treasury_api import TODAY

AMOUNT = D("175000.00")
OTHERS = ("41000.00", "42000.00", "43000.00")


def project_ids(ids: dict[str, Any], project: str, account: str) -> dict[str, Any]:
    fin = copy.copy(ids["fin"])
    fin.project = project
    return {**ids, "fin": fin, "account": account}


async def third_project(api: AsyncClient, ids: dict[str, Any]) -> tuple[str, str]:
    other = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": "third", "name": "Third"}), 201
    )
    account = await ok(
        await call(
            api, "POST", f"/projects/{other['id']}/bank-accounts", ADMIN,
            json={"name": "Third", "bank_name": "SBI", "account_last4": "7777", "account_type": "current",
                  "opening_balance": "1000000.00", "opening_date": str(TODAY)},
        ),
        201,
    )  # fmt: skip
    return other["id"], account["id"]


async def recorded(
    api: AsyncClient, ids: dict[str, Any], dest: str, dacct: str, amount: str
) -> dict[str, Any]:
    t = await made(api, ids, dest, dacct, amount=amount)
    t = await act(api, ids, t, "submit", ADMIN)
    t = await act(api, ids, t, "approve", PM)
    return dict(
        await fp.post(
            api, ids["fin"], f"/transfers/{t['id']}/record", ADMIN,
            {"expected_version": t["version"], "executed_on": str(TODAY), "external_reference": "UTR", "reason": "advice"},
        )
    )  # fmt: skip


async def bank_row(
    session: AsyncSession, app_role: AppRole, org: str, account: str, debit: D, credit: D
) -> None:
    async with inv.tamper(session, app_role):
        stmt = await session.scalar(
            text(
                "insert into bank_statements (organization_id, bank_account_id, period_start, period_end, file_name,"
                " sha256, line_count) values (:o, :a, :d, :d, 'x.csv', md5(random()::text), 1) returning id"
            ),
            {"o": org, "a": account, "d": TODAY},
        )
        await session.execute(
            text(
                "insert into bank_statement_lines (organization_id, bank_account_id, statement_id, txn_date, description,"
                " line_hash, debit, credit, reference) values (:o, :a, :s, :d, 'Transfer', md5(random()::text), :db, :cr,"
                " 'UTR' || substr(md5(random()::text), 1, 8))"
            ),
            {"o": org, "a": account, "s": stmt, "d": TODAY, "db": debit, "cr": credit},
        )


async def row_of(api: AsyncClient, project: str, account: str) -> dict[str, Any]:
    got = await ok(
        await call(
            api, "GET", f"/projects/{project}/fpna/bank-rows", VIEWER,
            params={"start": str(TODAY), "end": str(TODAY), "account_id": account},
        )
    )  # fmt: skip
    return dict(got["items"][0])


async def cash_version(session: AsyncSession, app_role: AppRole, cash_id: str) -> int:
    async with inv.tamper(session, app_role):
        return int(
            await session.scalar(
                text("select version from fpna_cash where id = :i"), {"i": cash_id}
            )
        )


async def test_a_reversed_transfer_leaves_nothing_behind_and_other_transfers_stay(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)  # "Workbook"
    third, tacct = await third_project(
        api, ids
    )  # "Cedar", where the other script's transfers start
    dids, tids = project_ids(ids, dest, dacct), project_ids(ids, third, tacct)
    await approval_workflow(api, session, app_role, dids["fin"], "fpna_match", PM)
    await approval_workflow(api, session, app_role, tids["fin"], "fpna_transfer", PM)

    s0 = await numbers(api, fin, dest)
    # S1/S2: approved and recorded
    t = await recorded(api, ids, dest, dacct, str(AMOUNT))
    s2 = await numbers(api, fin, dest)
    assert s2["source_out"][0] == s0["source_out"][0] + AMOUNT
    assert s2["dest_in"][0] == s0["dest_in"][0] + AMOUNT
    # S3: one bank row on each side, both legs matched and each match approved in its own project
    await bank_row(session, app_role, fin.org, ids["account"], AMOUNT, D(0))
    await bank_row(session, app_role, fin.org, dacct, D(0), AMOUNT)
    src_row, dst_row = (
        await row_of(api, fin.project, ids["account"]),
        await row_of(api, dest, dacct),
    )
    done = await fp.post(
        api, fin, f"/transfers/{t['id']}/reconcile", ADMIN,
        {"legs": [
            {"leg": "source", "bank_row_id": src_row["id"], "bank_version": src_row["version"]},
            {"leg": "destination", "bank_row_id": dst_row["id"], "bank_version": dst_row["version"]},
        ], "reason": "Both sides of the bank statement"},
        201,
    )  # fmt: skip
    approved: dict[str, dict[str, Any]] = {}
    for proposed in done["matches"]:
        who = ids if proposed["project_id"] == fin.project else dids
        m = await fp.get(api, who["fin"], f"/matches/{proposed['match_id']}", ADMIN)
        approved[proposed["leg"]] = await fp.decide(api, who, "/matches", m)
    assert {m["status"] for m in approved.values()} == {"approved"}
    s3 = await numbers(api, fin, dest)
    assert s3["dest_in"] == s2["dest_in"]
    assert s3["source_out"] == s2["source_out"]

    # in the middle of the run, another script records three transfers from a third project into the
    # same destination, on the same day (the demo's OW1/OW2/OW3-31jnm)
    others = [await recorded(api, tids, dest, dacct, amount) for amount in OTHERS]
    residue = sum((D(a) for a in OTHERS), D(0))
    assert residue == D("126000.00")

    # S4: both matches reversed (each with the current bank-row and cash versions)
    for leg, m in approved.items():
        who, account = (ids, ids["account"]) if leg == "source" else (dids, dacct)
        part = m["data"]["allocations"][0]
        row = await row_of(api, who["fin"].project, account)
        rev = await fp.post(
            api, who["fin"], "/matches", ADMIN,
            {"bank_row_id": row["id"], "bank_version": row["version"], "reason": "Reverse for the test",
             "reversal_of": m["id"],
             "allocations": [{"cash_id": part["cash_id"], "version": await cash_version(session, app_role, part["cash_id"]),
                              "amount": part["amount"]}]},
            201,
        )  # fmt: skip
        assert (await fp.decide(api, who, "/matches", rev))["status"] == "approved"
    s4 = await numbers(api, fin, dest)
    assert s4["source_out"] == s3["source_out"]
    assert s4["dest_in"][0] == s3["dest_in"][0] + residue  # only the other transfers moved it

    # S5: the transfer is reversed by someone who neither made nor recorded it
    t = await fp.get(api, fin, f"/transfers/{t['id']}", ADMIN)
    rev_t = await fp.post(
        api, fin, f"/transfers/{t['id']}/reverse", PM,
        {"expected_version": t["version"], "reason": "entered in error"},
    )  # fmt: skip
    assert rev_t["status"] == "reversed"
    s5 = await numbers(api, fin, dest)
    # the source is back exactly; the destination is back to S0 plus exactly the other transfers
    assert s5["source_out"] == s0["source_out"]
    assert s5["dest_in"][0] == s0["dest_in"][0] + residue
    assert s5["dest_in"][0] - residue == s0["dest_in"][0]  # the reversal offset its own ₹1,75,000
    # the organization's external figures never moved: every leg here is internal
    for state in (s2, s3, s4, s5):
        assert state["org_in"] == s0["org_in"]
        assert state["org_out"] == s0["org_out"]
    # the audit listing keeps the three live transfers' legs and none of the reversed one
    assert s5["audit_in"][0] == s0["audit_in"][0] + residue
    async with inv.tamper(session, app_role):
        left = (
            await session.execute(
                text(
                    "select c.project_id::text, c.stage, c.remaining, c.matched from fpna_cash c"
                    " where c.obligation_key = :k order by c.direction"
                ),
                {"k": f"transfer:{t['reference']}"},
            )
        ).all()
        live = await session.scalar(
            text(
                "select coalesce(sum(amount), 0) from fpna_cash where project_id = :p and direction = 'in'"
                " and stage <> 'reversed' and obligation_key = any(:k)"
            ),
            {"p": dest, "k": [f"transfer:{o['reference']}" for o in others]},
        )
    assert [(r.stage, r.remaining, r.matched) for r in left] == [("reversed", 0, 0)] * 2
    assert live == residue
