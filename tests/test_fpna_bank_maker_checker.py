# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Bank matches: the maker prepares, corrects, sends and tracks; someone else decides. Sending is not
deciding, and the actions offered are the ones the server accepts."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, call, key
from tests.test_fpna_financing_recon import bank_line
from tests.test_fpna_treasury_api import TODAY, cash

MAKER = (
    "fpna_access:view",
    "fpna_bank:view",
    "fpna_bank:match",
    "fpna_cash:view",
    "fpna_approval:view",
)


async def grant(session: AsyncSession, app_role: AppRole, fin: Any, *keys: str) -> None:
    for k in keys:
        await fp.sql(
            session, app_role,
            "insert into module_role_permissions (role_id, permission)"
            " select m.role_id, :k from module_memberships m join accounts a on a.id = m.account_id"
            " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
            k=k, e=VIEWER, o=fin.org,
        )  # fmt: skip


async def act(api: AsyncClient, fin: Any, m: dict[str, Any], who: str, action: str) -> Any:
    body: dict[str, Any] = {
        "expected_version": m["version"],
        "action": action,
        "reason": f"{action} it",
    }
    if action in ("approve", "return", "reject"):
        body["approval_id"] = m["approval_id"]
    return await call(
        api, "POST", fp.path(fin, f"/matches/{m['id']}/actions"), who, json=body, headers=key()
    )


async def test_the_maker_prepares_corrects_and_sends_and_someone_else_decides(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await grant(session, app_role, fin, *MAKER)  # the maker may match, may not send, may not decide
    cid = await cash(session, app_role, ids, "pay", "out", "50000.00", TODAY, hint="contractor")
    await bank_line(session, app_role, ids, "50000.00", "0")
    row = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            ADMIN,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    body = {"bank_row_id": row["id"], "bank_version": row["version"], "reason": "Vendor payment",
            "allocations": [{"cash_id": str(cid), "version": 1, "amount": "40000.00"}]}  # fmt: skip
    made = await call(api, "POST", fp.path(fin, "/matches"), VIEWER, json=body, headers=key())
    assert made.status_code == 201, made.text
    m = made.json()
    assert m["status"] == "draft"
    assert m["actions"] == []  # may prepare, may not send yet
    # correcting a draft
    fixed = await call(
        api, "PUT", fp.path(fin, f"/matches/{m['id']}"), VIEWER, headers=key(),
        json={"expected_version": m["version"], "reason": "Part payment corrected to the full amount",
              "allocations": [{"cash_id": str(cid), "version": 1, "amount": "50000.00"}]},
    )  # fmt: skip
    assert fixed.status_code == 200, fixed.text
    m = fixed.json()
    assert m["version"] == 2
    assert m["data"]["allocations"][0]["amount"] == "50000.00"
    stale = await call(
        api, "PUT", fp.path(fin, f"/matches/{m['id']}"), VIEWER, headers=key(),
        json={"expected_version": 1, "reason": "stale", "allocations": body["allocations"]},
    )  # fmt: skip
    assert stale.status_code == 409
    assert (await act(api, fin, m, VIEWER, "submit")).status_code == 403  # no send grant yet
    await grant(session, app_role, fin, "fpna_bank:submit")  # the send grant, and still not act
    m = (await call(api, "GET", fp.path(fin, f"/matches/{m['id']}"), VIEWER)).json()
    assert m["actions"] == ["submit", "cancel"]
    sent = await act(api, fin, m, VIEWER, "submit")
    assert sent.status_code == 200, sent.text
    m = sent.json()
    assert (m["status"], m["actions"]) == (
        "submitted",
        ["cancel"],
    )  # tracks status, may withdraw only
    for action in ("approve", "return", "reject"):
        assert (await act(api, fin, m, VIEWER, action)).status_code == 403, action
    edit_sent = await call(
        api, "PUT", fp.path(fin, f"/matches/{m['id']}"), VIEWER, headers=key(),
        json={"expected_version": m["version"], "reason": "too late", "allocations": body["allocations"]},
    )  # fmt: skip
    assert edit_sent.status_code == 409  # not while it waits for a decision
    seen = await call(api, "GET", fp.path(fin, f"/matches/{m['id']}"), PM)
    assert seen.json()["actions"] == [
        "approve",
        "return",
        "reject",
        "cancel",
    ]  # a decider is offered the decisions
    # returned to the maker, corrected, sent again, then approved by the checker
    returned = await act(api, fin, m, PM, "return")
    assert returned.status_code == 200, returned.text
    m = returned.json()
    assert m["status"] == "returned"
    assert m["actions"] == [
        "submit",
        "cancel",
    ]  # a decider may also send it on (act includes submit)
    m = (await call(api, "GET", fp.path(fin, f"/matches/{m['id']}"), VIEWER)).json()
    assert m["actions"] == ["submit", "cancel"]
    again = await call(
        api, "PUT", fp.path(fin, f"/matches/{m['id']}"), VIEWER, headers=key(),
        json={"expected_version": m["version"], "reason": "Corrected after the return",
              "allocations": [{"cash_id": str(cid), "version": 1, "amount": "50000.00"}]},
    )  # fmt: skip
    assert again.status_code == 200, again.text
    m = again.json()
    resent = await act(api, fin, m, VIEWER, "submit")
    assert resent.status_code == 200, resent.text
    m = resent.json()
    approved = await act(api, fin, m, PM, "approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    async with inv.tamper(session, app_role):
        matched = await session.scalar(
            text("select matched from fpna_cash where id = :i"), {"i": cid}
        )
    assert str(matched) == "50000.00"


async def test_nobody_decides_what_they_sent(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    cid = await cash(session, app_role, ids, "pay", "out", "20000.00", TODAY, hint="contractor")
    await bank_line(session, app_role, ids, "20000.00", "0")
    row = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            ADMIN,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    m = (await call(
        api, "POST", fp.path(fin, "/matches"), ADMIN, headers=key(),
        json={"bank_row_id": row["id"], "bank_version": row["version"], "reason": "Own match",
              "allocations": [{"cash_id": str(cid), "version": 1, "amount": "20000.00"}]},
    )).json()  # fmt: skip
    sent = (await act(api, fin, m, ADMIN, "submit")).json()  # the Administrator holds every grant
    assert sent["actions"] == ["cancel"]  # and is still not offered the decision on their own match
    assert (await act(api, fin, sent, ADMIN, "approve")).status_code == 403
    assert (await act(api, fin, sent, PM, "approve")).status_code == 200
