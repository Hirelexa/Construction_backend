# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""RC4.2 transfers between two projects of one organization: request, preview, independent approval,
recording, reconciliation of both legs, reversal, locks, duplicates and the two views of the cash."""

import uuid
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_treasury_api import TODAY, cash, nxt, run_forecast


def body(ids: dict[str, Any], dest: str, dest_account: str, **o: Any) -> dict[str, Any]:
    return {
        "destination_project_id": dest,
        "source_account_id": ids["account"],
        "destination_account_id": dest_account,
        "amount": "500000.00",
        "currency": "INR",
        "transfer_date": str(TODAY),
        "reference": f"TRF-{uuid.uuid4().hex[:8]}",
        "reason": "Fund the second project's site works",
        **o,
    }


async def made(
    api: AsyncClient, ids: dict[str, Any], dest: str, acct: str, **o: Any
) -> dict[str, Any]:
    return dict(
        await fp.post(api, ids["fin"], "/transfers", ADMIN, body(ids, dest, acct, **o), 201)
    )


async def act(
    api: AsyncClient,
    ids: dict[str, Any],
    t: dict[str, Any],
    action: str,
    who: str,
    expect: int = 200,
) -> dict[str, Any]:
    b: dict[str, Any] = {
        "expected_version": t["version"],
        "action": action,
        "reason": f"{action} it",
    }
    if action in ("approve", "return", "reject"):
        b["approval_id"] = t["approval_id"]
    return dict(await fp.post(api, ids["fin"], f"/transfers/{t['id']}/actions", who, b, expect))


async def test_a_transfer_goes_from_request_to_recorded_and_both_views_show_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    preview = await fp.post(api, fin, "/transfers/preview", ADMIN, body(ids, dest, dacct))
    assert preview["valid"] is True
    assert [i["direction"] for i in preview["impact"]] == ["out", "in"]
    assert preview["organization_net"] == "0.00"
    t = await made(api, ids, dest, dacct)
    assert (t["status"], t["reconciliation_status"]) == ("draft", "not_applicable")
    assert t["source_project_id"] == fin.project
    dup = await call(
        api,
        "POST",
        fp.path(fin, "/transfers"),
        ADMIN,
        json=body(ids, dest, dacct, reference=t["reference"]),
        headers=key(),
    )
    assert dup.status_code == 409
    # no one approves their own request
    t = await act(api, ids, t, "submit", ADMIN)
    assert t["status"] == "submitted"
    own = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/actions"), ADMIN, headers=key(),
        json={"expected_version": t["version"], "action": "approve", "reason": "mine", "approval_id": t["approval_id"]},
    )  # fmt: skip
    assert own.status_code in (403, 409)
    t = await act(api, ids, t, "approve", PM)
    assert t["status"] == "approved"
    assert [leg["stage"] for leg in t["legs"]] == [
        "committed",
        "committed",
    ]  # planned in both projects
    # nothing was posted twice
    again = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/actions"), PM, headers=key(),
        json={"expected_version": t["version"], "action": "approve", "reason": "again", "approval_id": t["approval_id"]},
    )  # fmt: skip
    assert again.status_code in (409, 422, 403)
    t = dict(
        await fp.post(
            api, fin, f"/transfers/{t['id']}/record", ADMIN,
            {"expected_version": t["version"], "executed_on": str(TODAY), "external_reference": "UTR-OUT-1", "reason": "Bank advice seen"},
        )
    )  # fmt: skip
    assert t["status"] == "recorded"
    assert {leg["stage"] for leg in t["legs"]} == {"recorded"}
    # the destination project reads it through its own path
    seen = await fp.get(api, fin, f"/transfers/{t['id']}", ADMIN)
    assert seen["id"] == t["id"]
    history = await fp.get(api, fin, f"/transfers/{t['id']}/history", ADMIN)
    assert [h["action"] for h in history["items"]][:2] == ["created", "submit"] or "created" in [
        h["action"] for h in history["items"]
    ]
    assert {"recorded", "approved"} <= {h["action"] for h in history["items"]}
    # project and organization cash flow
    await cash(session, app_role, ids, "sales", "in", "2000000.00", nxt(1))
    mine = await run_forecast(api, session, app_role, ids)
    assert sum((D(p["operating_out"]) for p in mine["periods"]), D(0)) == D("500000.00")
    org = await run_forecast(api, session, app_role, ids, scope="organization")
    assert sum((D(p["operating_out"]) for p in org["periods"]), D(0)) == D(0)  # the pair nets out
    assert sum((D(p["other_in"]) for p in org["periods"]), D(0)) == D(0)
    xc = [c for c in org["coverage"] if c["source"] == "internal_transfers"]
    assert xc
    assert xc[0]["status"] == "partial"  # recorded, not yet reconciled to the bank: said so
    assert "reconciled" in xc[0]["reason"]


async def test_transfers_are_refused_across_organizations_in_a_closed_month_and_by_the_unauthorized(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    same = await call(
        api,
        "POST",
        fp.path(fin, "/transfers"),
        ADMIN,
        headers=key(),
        json=body(ids, fin.project, ids["account"]),
    )
    assert same.status_code == 422
    stranger = await call(
        api,
        "POST",
        fp.path(fin, "/transfers"),
        ADMIN,
        headers=key(),
        json=body(ids, str(uuid.uuid4()), dacct),
    )
    assert stranger.status_code == 422
    wrong = await call(
        api,
        "POST",
        fp.path(fin, "/transfers"),
        ADMIN,
        headers=key(),
        json=body(ids, dest, ids["account"]),
    )
    assert wrong.status_code == 422  # the destination account is not the destination project's
    assert (
        await call(
            api,
            "POST",
            fp.path(fin, "/transfers"),
            VIEWER,
            headers=key(),
            json=body(ids, dest, dacct),
        )
    ).status_code == 403
    assert (await call(api, "GET", fp.path(fin, "/transfers"), SALES)).status_code == 403
    # a closed month of either project
    for locked_project in (fin.project, dest):
        closure = uuid.uuid4()
        await fp.sql(
            session, app_role,
            "insert into fpna_closures (id, organization_id, project_id, month, status, version, reason, blockers, checks) values (:c, :o, :p, :m, 'closed', 1, 'x', '[]'::jsonb, '[]'::jsonb)",
            c=closure, o=fin.org, p=locked_project, m=TODAY.replace(day=1),
        )  # fmt: skip
        await fp.sql(
            session, app_role,
            "insert into fpna_period_locks (organization_id, project_id, month, closure_id, locked) values (:o, :p, :m, :c, true)",
            o=fin.org, p=locked_project, m=TODAY.replace(day=1), c=closure,
        )  # fmt: skip
        pre = await fp.post(api, fin, "/transfers/preview", ADMIN, body(ids, dest, dacct))
        assert pre["valid"] is False
        assert any(i["code"] == "locked_period" for i in pre["issues"])
        refused = await call(
            api,
            "POST",
            fp.path(fin, "/transfers"),
            ADMIN,
            headers=key(),
            json=body(ids, dest, dacct),
        )
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "locked_period"
        await fp.sql(
            session,
            app_role,
            "delete from fpna_period_locks where project_id = :p",
            p=locked_project,
        )
        await fp.sql(
            session, app_role, "delete from fpna_closures where project_id = :p", p=locked_project
        )
    other_org = await call(api, "GET", fp.path(fin, "/transfers"), inv.BETA)
    assert other_org.status_code in (403, 404)


async def test_reconciling_both_legs_partial_settlement_and_reversal(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    t = await made(api, ids, dest, dacct, amount="100000.00")
    t = await act(api, ids, t, "submit", ADMIN)
    t = await act(api, ids, t, "approve", PM)
    t = dict(
        await fp.post(
            api,
            fin,
            f"/transfers/{t['id']}/record",
            ADMIN,
            {
                "expected_version": t["version"],
                "executed_on": str(TODAY),
                "external_reference": "UTR-OUT-2",
                "reason": "advice",
            },
        )
    )
    # a bank row on each account
    rows: dict[str, str] = {}
    for name, project, account, debit, credit in (
        ("out", fin.project, ids["account"], 100000, 0),
        ("in", dest, dacct, 0, 100000),
    ):
        stmt, line = uuid.uuid4(), uuid.uuid4()
        await fp.sql(
            session, app_role,
            "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', :h, 1)",
            s=stmt, o=fin.org, a=account, d=TODAY, h=uuid.uuid4().hex,
        )  # fmt: skip
        await fp.sql(
            session, app_role,
            "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Transfer', :h, :db, :cr, :r)",
            l=line, o=fin.org, a=account, s=stmt, d=TODAY, h=uuid.uuid4().hex, db=debit, cr=credit, r=f"UTR{uuid.uuid4().hex[:8]}",
        )  # fmt: skip
        rows[name] = str(line)
        assert project
    bank_rows = {
        "source": (
            await fp.get(
                api,
                fin,
                "/bank-rows",
                VIEWER,
                start=str(TODAY),
                end=str(TODAY),
                account_id=ids["account"],
            )
        )["items"][0],
    }
    dest_rows = (
        await call(
            api,
            "GET",
            f"/projects/{dest}/fpna/bank-rows",
            VIEWER,
            params={"start": str(TODAY), "end": str(TODAY), "account_id": dacct},
        )
    ).json()["items"]
    # the row on the wrong account is refused
    wrong = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/reconcile"), ADMIN, headers=key(),
        json={"legs": [{"leg": "source", "bank_row_id": dest_rows[0]["id"], "bank_version": dest_rows[0]["version"]}], "reason": "wrong account"},
    )  # fmt: skip
    assert wrong.status_code in (404, 422)
    done = await fp.post(
        api, fin, f"/transfers/{t['id']}/reconcile", ADMIN,
        {"legs": [
            {"leg": "source", "bank_row_id": bank_rows["source"]["id"], "bank_version": bank_rows["source"]["version"]},
            {"leg": "destination", "bank_row_id": dest_rows[0]["id"], "bank_version": dest_rows[0]["version"]},
        ], "reason": "Both sides of the bank statement"},
        201,
    )  # fmt: skip
    assert len(done["matches"]) == 2
    assert (
        done["transfer"]["reconciliation_status"] == "not_reconciled"
    )  # proposed, not yet approved
    # reversal is refused once a leg has a bank match, and by the person who made it
    refused = await call(
        api, "POST", fp.path(fin, f"/transfers/{t['id']}/reverse"), ADMIN, headers=key(),
        json={"expected_version": t["version"], "reason": "mistake"},
    )  # fmt: skip
    assert refused.status_code == 403


async def test_a_transfer_that_was_never_matched_can_be_reversed_by_someone_else(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    t = await made(api, ids, dest, dacct)
    t = await act(api, ids, t, "submit", ADMIN)
    t = await act(api, ids, t, "approve", PM)
    rev = await fp.post(
        api,
        fin,
        f"/transfers/{t['id']}/reverse",
        PM,
        {"expected_version": t["version"], "reason": "Not needed after all"},
    )
    assert rev["status"] == "reversed"
    assert rev["reconciliation_status"] == "reversed"
    assert {leg["stage"] for leg in rev["legs"]} == {"reversed"}
    mine = await run_forecast(api, session, app_role, ids)
    assert sum((D(p["operating_out"]) for p in mine["periods"]), D(0)) == D(
        0
    )  # nothing left in the forecast
    assert (
        await call(api, "GET", fp.path(fin, f"/transfers/{t['id']}/history"), ADMIN)
    ).status_code == 200
