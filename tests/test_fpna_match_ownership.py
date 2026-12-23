# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Bank match drafts have an owner. Another maker cannot edit or send them, only a supervisor can hand them
over (with a reason), the history is append-only, and nobody who held, prepared or sent a match decides it,
including after a reassignment."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key, ok, user_id
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key, user_id
from tests.test_fpna_bank_maker_checker import MAKER, act
from tests.test_fpna_financing_recon import bank_line
from tests.test_fpna_treasury_api import TODAY, cash


async def grant(session: AsyncSession, app_role: AppRole, fin: Any, who: str, *keys: str) -> None:
    for k in keys:
        await fp.sql(
            session, app_role,
            "insert into module_role_permissions (role_id, permission)"
            " select m.role_id, :k from module_memberships m join accounts a on a.id = m.account_id"
            " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
            k=k, e=who, o=fin.org,
        )  # fmt: skip


async def draft(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> tuple[Any, dict[str, Any], Any]:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    for who in (VIEWER, SALES):
        await grant(
            session, app_role, fin, who, *MAKER, "fpna_bank:submit", "fpna_access:all_departments"
        )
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
            "allocations": [{"cash_id": str(cid), "version": 1, "amount": "50000.00"}]}  # fmt: skip
    made = await call(api, "POST", fp.path(fin, "/matches"), VIEWER, json=body, headers=key())
    assert made.status_code == 201, made.text
    return fin, made.json(), body


def edit(m: dict[str, Any], body: dict[str, Any], version: int | None = None) -> dict[str, Any]:
    return {"expected_version": version or m["version"], "reason": "A correction",
            "allocations": body["allocations"]}  # fmt: skip


async def assign(
    api: AsyncClient, fin: Any, m: dict[str, Any], who: str, to: str, version: int | None = None
) -> Any:
    return await call(
        api, "POST", fp.path(fin, f"/matches/{m['id']}/reassign"), who, headers=key(),
        json={"expected_version": version or m["version"], "to_user_id": to, "reason": "Covering for leave"},
    )  # fmt: skip


async def test_ownership_reassignment_and_no_decision_by_anyone_who_held_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, m, body = await draft(api, session, app_role)
    viewer, sales = (
        await user_id(session, app_role, VIEWER),
        await user_id(session, app_role, SALES),
    )
    path = fp.path(fin, f"/matches/{m['id']}")
    # another maker cannot edit, send or withdraw it; nobody without the assign grant can hand it over
    other = await call(api, "PUT", path, SALES, json=edit(m, body), headers=key())
    assert other.status_code == 403, other.text
    assert (await act(api, fin, m, SALES, "submit")).status_code == 403
    assert (await assign(api, fin, m, VIEWER, sales)).status_code == 403
    # a supervisor hands it over: reason is mandatory, the version is checked, not to themselves
    bad = await call(
        api, "POST", path + "/reassign", ADMIN, headers=key(),
        json={"expected_version": m["version"], "to_user_id": sales},
    )  # fmt: skip
    assert bad.status_code == 422
    assert (await assign(api, fin, m, ADMIN, sales, version=99)).status_code == 409
    assert (
        await assign(api, fin, m, ADMIN, await user_id(session, app_role, ADMIN))
    ).status_code == 403
    assert (await assign(api, fin, m, ADMIN, viewer)).status_code == 409  # already theirs
    moved = await assign(api, fin, m, ADMIN, sales)
    assert moved.status_code == 200, moved.text
    h = moved.json()
    assert (h["owner_id"], h["version"], h["created_by"]) == (sales, m["version"] + 1, viewer)
    # the new owner is told, through the action centre and a notification, and only they
    notes = (await ok(await call(api, "GET", "/notifications", SALES)))["items"]
    assert [n["kind"] for n in notes].count("fpna_match_assigned") == 1
    others = (await ok(await call(api, "GET", "/notifications", VIEWER)))["items"]
    assert "fpna_match_assigned" not in [n["kind"] for n in others]
    # the creator no longer holds it; the new holder edits and sends it
    got = await call(api, "GET", path, SALES)
    assert got.status_code == 200, got.text
    m = got.json()
    assert (
        await call(api, "PUT", path, VIEWER, json=edit(m, body), headers=key())
    ).status_code == 403
    stale = await call(api, "PUT", path, SALES, json=edit(m, body, version=1), headers=key())
    assert stale.status_code == 409
    fixed = await call(api, "PUT", path, SALES, json=edit(m, body), headers=key())
    assert fixed.status_code == 200, fixed.text
    m = fixed.json()
    sent = await act(api, fin, m, SALES, "submit")
    assert sent.status_code == 200, sent.text
    m = sent.json()
    again = await act(api, fin, {**m, "version": m["version"] - 1}, SALES, "submit")
    assert again.status_code == 409  # a duplicate send of the old version
    # nobody who prepared, held, handed over or sent it can decide it, even with the decide grant
    await grant(session, app_role, fin, VIEWER, "fpna_bank:act")
    await grant(session, app_role, fin, SALES, "fpna_bank:act")
    for who in (VIEWER, SALES, ADMIN):
        for action in ("approve", "return", "reject"):
            r = await act(api, fin, m, who, action)
            assert r.status_code == 403, (who, action, r.text)
    done = await act(api, fin, m, PM, "approve")
    assert done.status_code == 200, done.text
    assert (
        await call(api, "PUT", path, SALES, json=edit(m, body), headers=key())
    ).status_code == 409
    hist = (await call(api, "GET", path + "/history", PM)).json()
    assert [e["action"] for e in hist["entries"]] == [
        "created", "assigned", "corrected", "submitted", "approved",
    ]  # fmt: skip
    assigned = hist["entries"][1]
    assert (assigned["actor_id"], assigned["to_owner_id"], assigned["reason"]) == (
        await user_id(session, app_role, ADMIN), sales, "Covering for leave",
    )  # fmt: skip
    # an approved match is not handed over, and the history is never changed or removed
    assert (await assign(api, fin, m, ADMIN, viewer, version=m["version"] + 1)).status_code in (
        409,
        422,
    )
    async with inv.tamper(session, app_role):
        for sql in (
            "update fpna_match_history set reason = 'x'",
            "delete from fpna_match_history",
        ):
            with pytest.raises(DBAPIError):
                await session.execute(text(sql))
            await session.rollback()


async def test_two_makers_edit_the_same_draft_at_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, m, body = await draft(api, session, app_role)
    path = fp.path(fin, f"/matches/{m['id']}")
    first = await call(api, "PUT", path, VIEWER, json=edit(m, body), headers=key())
    second = await call(api, "PUT", path, VIEWER, json=edit(m, body), headers=key())
    assert (first.status_code, second.status_code) == (200, 409)
