# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-12 (own export), D-02 (planned dates, overdue, behind plan, revisions) and D-07/D-15 (classified cash)."""

import uuid
from datetime import timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, SALES, VIEWER, call, key
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_transfers import act, made
from tests.test_fpna_treasury_api import TODAY
from tests.test_workbook_f24_http import journey


async def grant(session: AsyncSession, app_role: AppRole, fin: Any, who: str, *keys: str) -> None:
    for k in keys:
        await fp.sql(
            session, app_role,
            "insert into module_role_permissions (role_id, permission)"
            " select m.role_id, :k from module_memberships m join accounts a on a.id = m.account_id"
            " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
            k=k, e=who, o=fin.org,
        )  # fmt: skip


async def revoke(session: AsyncSession, app_role: AppRole, fin: Any, who: str, k: str) -> None:
    await fp.sql(
        session, app_role,
        "delete from module_role_permissions where permission = :k and role_id in (select m.role_id"
        " from module_memberships m join accounts a on a.id = m.account_id where a.email = :e"
        " and m.module_id = 'crm' and m.organization_id = :o)",
        k=k, e=who, o=fin.org,
    )  # fmt: skip


async def test_the_creator_downloads_their_own_export_while_still_authorized(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await grant(session, app_role, fin, VIEWER, "fpna_report:export", "fpna_cash:view")
    await grant(session, app_role, fin, SALES, "fpna_report:export", "fpna_cash:view")
    body = {
        "report": "cash",
        "start": str(TODAY),
        "end": str(TODAY),
        "scope": "project",
        "format": "csv",
    }
    made_file = await call(api, "POST", fp.path(fin, "/exports"), VIEWER, json=body, headers=key())
    assert made_file.status_code in (201, 202), made_file.text
    doc = made_file.json()["document_id"]
    path = fin.path(f"/planning-files/{doc}/download")
    mine = await call(api, "GET", path, VIEWER)  # the creator holds no separate download grant
    assert mine.status_code == 200, mine.text
    assert (
        await call(api, "GET", path, SALES)
    ).status_code == 403  # someone else's file stays closed
    assert (
        await call(api, "GET", path, ADMIN)
    ).status_code == 200  # the explicit download grant still works
    listed = (await call(api, "GET", fp.path(fin, "/exports"), VIEWER)).json()["items"]
    assert [(e["file_id"], e["status"], e["can_download"]) for e in listed] == [
        (doc, "ready", True)
    ]
    assert (await call(api, "GET", fp.path(fin, "/exports"), SALES)).json()[
        "items"
    ] == []  # only your own
    # an export made earlier does not outlive the grant that made it
    await revoke(session, app_role, fin, VIEWER, "fpna_report:export")
    assert (await call(api, "GET", path, VIEWER)).status_code == 403
    await grant(session, app_role, fin, VIEWER, "fpna_report:export")
    await revoke(session, app_role, fin, VIEWER, "fpna_cash:view")
    assert (
        await call(api, "GET", path, VIEWER)
    ).status_code == 403  # the report's own grant went too
    status = (await call(api, "GET", fp.path(fin, "/exports"), VIEWER)).json()["items"][0]
    assert (status["status"], status["can_download"]) == ("revoked", False)


async def test_planned_dates_overdue_days_and_projections_that_are_not_debt(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    # a demand that was raised and not paid, and fell due 15 days ago
    booking = await fs.booking(session, app_role, fin, "A-0101", price="10000000.00")
    inv = await fs.raise_invoice(api, fin, booking, "2000000.00", days=30)
    await fs.backdate_invoice(session, app_role, inv["id"], 45)
    window: dict[str, Any] = {
        "start": str(TODAY - timedelta(days=120)),
        "end": str(TODAY + timedelta(days=400)),
        "scope": "project",
        "direction": "in",
    }
    await fp.get(api, fin, "/cash", ADMIN, **window)  # brings the register up to date
    page = (
        await call(
            api,
            "GET",
            fp.path(fin, "/collections"),
            ADMIN,
            params={"as_of": str(TODAY), "limit": 100},
        )
    ).json()["items"]
    demands = [c for c in page if c["kind"] == "demand"]
    plans = [c for c in page if c["kind"] == "plan_projection"]
    assert len(demands) == 1
    assert (demands[0]["status"], demands[0]["overdue_days"]) == ("overdue", 15)
    assert demands[0]["contractual_due_on"] == str(TODAY - timedelta(days=15))
    assert plans
    assert all(
        p["overdue_days"] == 0 for p in plans
    )  # an undemanded projection is never customer debt
    nov = next(p for p in plans if p["planned_on"] == "2026-12-01")
    assert nov["status"] == "behind_plan"
    assert nov["behind_plan_days"] == (TODAY - nov_date()).days
    assert nov["expected_on"] == str(
        TODAY
    )  # the rolling view moved the expected date; the plan date did not
    future = [p for p in plans if p["planned_on"] and p["planned_on"] > str(TODAY)]
    assert future
    assert all(p["status"] == "open" and p["behind_plan_days"] == 0 for p in future)
    only_overdue = (
        await call(
            api,
            "GET",
            fp.path(fin, "/collections"),
            ADMIN,
            params={"as_of": str(TODAY), "status": "overdue"},
        )
    ).json()["items"]
    assert [c["kind"] for c in only_overdue] == ["demand"]
    # a historical day sees the same plan dates and nothing behind plan yet
    early = (
        await call(
            api,
            "GET",
            fp.path(fin, "/collections"),
            ADMIN,
            params={"as_of": "2026-10-01", "limit": 100},
        )
    ).json()["items"]
    assert all(c["behind_plan_days"] == 0 for c in early if c["kind"] == "plan_projection")
    # a later move of the expected date is kept as a revision, and the planned date stays
    target = nov["id"]
    await fp.sql(
        session,
        app_role,
        "update fpna_cash set forecast_on = date '2026-12-01', digest = 'x' where id = :i",
        i=uuid.UUID(target),
    )
    await fp.get(api, fin, "/cash", ADMIN, **window)
    after = next(
        c
        for c in (
            await call(
                api,
                "GET",
                fp.path(fin, "/collections"),
                ADMIN,
                params={"as_of": str(TODAY), "limit": 100},
            )
        ).json()["items"]
        if c["id"] == target
    )
    assert after["planned_on"] == "2026-12-01"
    assert len(after["revisions"]) == 1
    assert after["revisions"][0]["expected_on"] == str(TODAY)
    # D-02: the original dates are kept apart from the revised one, the receipt and the bank clearance
    assert (after["planned_on_basis"], after["actual_received_on"], after["bank_cleared_on"]) == (
        "plan",
        None,
        None,
    )
    assert after["expected_on"] != after["planned_on"]  # revised and original are separate facts
    demand = next(c for c in page if c["kind"] == "demand")
    assert (demand["planned_on_basis"], demand["planned_on"]) == (
        "contract",
        demand["contractual_due_on"],
    )
    # a legacy row whose original date cannot be established is reported unavailable, never invented
    await fp.sql(
        session, app_role,
        "update fpna_cash set planned_on_basis = 'legacy' where id = :i", i=uuid.UUID(target),
    )  # fmt: skip
    legacy = next(
        c
        for c in (await call(api, "GET", fp.path(fin, "/collections"), ADMIN, params={"as_of": str(TODAY), "limit": 100})).json()["items"]
        if c["id"] == target
    )  # fmt: skip
    assert (legacy["planned_on"], legacy["planned_on_basis"], legacy["behind_plan_days"]) == (
        None,
        "unavailable",
        0,
    )
    assert len(legacy["revisions"]) == 1  # the history is untouched


def nov_date() -> Any:
    from datetime import date

    return date(2026, 12, 1)


async def test_cash_is_classified_and_internal_transfer_pairs_leave_consolidated_views(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    dest, dacct = await second_project(api, session, app_role, ids)
    t = await made(api, ids, dest, dacct, amount="500000.00")
    t = await act(api, ids, t, "submit", ADMIN)
    t = await act(api, ids, t, "approve", fs.PM)
    q = {"start": str(TODAY), "end": str(TODAY), "limit": 100}
    own = (
        await call(
            api,
            "GET",
            fp.path(fin, "/cash-classified"),
            ADMIN,
            params={**q, "scope": "project", "direction": "out"},
        )
    ).json()["items"]
    leg = next(c for c in own if c["classification"] == "internal_transfer")
    assert (leg["amount"], leg["excluded_from_consolidated"], leg["counterpart_project_id"]) == (
        "500000.00",
        False,
        dest,
    )
    assert leg["transfer_reference"]
    # consolidated: the pair is out of every list unless asked for
    org = (
        await call(
            api,
            "GET",
            fp.path(fin, "/cash-classified"),
            ADMIN,
            params={**q, "scope": "organization"},
        )
    ).json()["items"]
    assert all(c["classification"] != "internal_transfer" for c in org)
    shown = (
        await call(
            api,
            "GET",
            fp.path(fin, "/cash-classified"),
            ADMIN,
            params={**q, "scope": "organization", "include_internal": "true"},
        )
    ).json()["items"]
    legs = [c for c in shown if c["classification"] == "internal_transfer"]
    assert sorted((c["direction"], c["excluded_from_consolidated"]) for c in legs) == [
        ("in", True),
        ("out", True),
    ]
    only = (
        await call(
            api,
            "GET",
            fp.path(fin, "/cash-classified"),
            ADMIN,
            params={**q, "scope": "organization", "classification": "internal_transfer"},
        )
    ).json()["items"]
    assert len(only) == 2
