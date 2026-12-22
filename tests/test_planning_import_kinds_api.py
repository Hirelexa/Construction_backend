# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Marketing and collection workbooks: preview, then confirm into drafts / follow-ups."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.tenancy import clear_bindings
from tests import finance_support as fs
from tests.conftest import AppRole
from tests.finance_support import accounts, world  # noqa: F401  (fixtures)
from tests.sp_support import (
    ADMIN,
    PM,
    VIEWER,
    approval_workflow,
    call,
    first_of_month,
    key,
    minimal_xlsx,
    ok,
    payment_plan,
    user_id,
)
from tests.test_marketing_plans_api import source
from tests.test_planning_transfer_api import upload_book
from tests.test_sales_plans_api import create, draft

TODAY = fs.TODAY
MARKETING_COLUMNS = [
    {"column": "Assumption", "field": "assumption"},
    {"column": "Value", "field": "value"},
    {"column": "Channel", "field": "channel"},
    {"column": "Share %", "field": "share"},
    {"column": "Cost per lead", "field": "cpl"},
    {"column": "Paid (yes/no)", "field": "paid"},
]
RECEIVABLE_COLUMNS = [
    {"column": "Invoice", "field": "invoice_number"},
    {"column": "Next contact", "field": "next_on"},
    {"column": "Promised on", "field": "promise_on"},
    {"column": "Amount due", "field": "amount_due"},
    {"column": "Note", "field": "reason"},
]


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
    accounts: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    from tests import test_inventory_api as inv

    inv._TOKENS.clear()
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


def marketing_book(*, channel: str = "Google Ads", cancellation: str = "0") -> bytes:
    return minimal_xlsx(
        [
            ["Assumption", "Description", "Value"],
            ["target", "Target", "3"],
            ["cycle_days", "Cycle", "30"],
            ["qualification", "x", "30/100"],
            ["visit", "x", "25/100"],
            ["attendance", "x", "1/1"],
            ["negotiation", "x", "20/100"],
            ["closing", "x", "1/3"],
            ["cancellation", "x", cancellation],
            [],
            ["Channel", "Share %", "Cost per lead", "Paid (yes/no)"],
            [channel, "100", "500", "yes"],
        ]
    )


async def preview(
    api: AsyncClient, fin: fs.Fin, doc: str, kind: str, columns: list[dict[str, str]]
) -> dict[str, Any]:
    body = {
        "document_id": doc,
        "kind": kind,
        "first_month": str(first_of_month(TODAY)),
        "columns": columns,
    }
    out: dict[str, Any] = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/preview"), ADMIN, json=body, headers=key()
        )
    )
    return out


async def confirm(api: AsyncClient, fin: fs.Fin, pv: dict[str, Any]) -> dict[str, Any]:
    body = {"preview_id": pv["preview_id"], "source_digest": pv["source_digest"]}
    out: dict[str, Any] = await ok(
        await call(
            api, "POST", fin.path("/planning-imports/confirm"), ADMIN, json=body, headers=key()
        ),
        201,
    )
    return out


async def test_a_marketing_workbook_becomes_one_draft_plan_and_spends_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    sales = await create(api, fin, draft(fin, plan, await user_id(session, app_role, ADMIN)))
    await source(session, app_role, fin, "Google Ads")
    await approval_workflow(api, session, app_role, fin, "marketing_plan", PM)
    doc = await upload_book(api, session, app_role, fin, marketing_book())
    pv = await preview(api, fin, doc, "marketing", MARKETING_COLUMNS)
    assert (pv["accepted_rows"], pv["rejected_rows"], pv["errors"]) == (1, 0, [])
    assert (await ok(await call(api, "GET", fin.path("/marketing-plans"), ADMIN)))["items"] == []
    done = await confirm(api, fin, pv)
    assert await confirm(api, fin, pv) == done  # a replay makes one draft
    plans = (await ok(await call(api, "GET", fin.path("/marketing-plans"), ADMIN)))["items"]
    assert len(plans) == 1
    got = plans[0]
    assert (got["status"], got["sales_plan_id"], got["target"]) == ("draft", sales["id"], 3)
    assert got["funnel"]["budget"] != "0.00"  # computed from the cost per lead, nothing is spent
    assert got["rates"]["closing"] == {"numerator": 1, "denominator": 3}


async def test_a_marketing_workbook_with_an_unknown_channel_is_refused_in_the_preview(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    await create(api, fin, draft(fin, plan, await user_id(session, app_role, ADMIN)))
    doc = await upload_book(api, session, app_role, fin, marketing_book(channel="Nowhere"))
    pv = await preview(api, fin, doc, "marketing", MARKETING_COLUMNS)
    assert pv["accepted_rows"] == 0
    assert [e["issue"]["code"] for e in pv["errors"]] == ["channel_unknown"]
    refused = await call(
        api,
        "POST",
        fin.path("/planning-imports/confirm"),
        ADMIN,
        json={"preview_id": pv["preview_id"], "source_digest": pv["source_digest"]},
        headers=key(),
    )
    assert refused.status_code == 422


async def test_a_collection_workbook_opens_followups_and_posts_no_money(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    one = await fs.raise_invoice(api, fin, booking, "100000.00", days=30)
    two = await fs.raise_invoice(api, fin, booking, "50000.00", days=40)
    nxt = str(TODAY + timedelta(days=3))
    rows = [
        ["Invoice", "Next contact", "Promised on", "Amount due", "Note"],
        [one["invoice_number"], nxt, str(TODAY + timedelta(days=10)), "100000.00", "Call owner"],
        [two["invoice_number"], nxt, "", "49999.00", "Wrong amount"],
        ["INV-NOPE", nxt, "", "", "Unknown"],
        ["Total", "", "", "150000.00", ""],
    ]
    doc = await upload_book(api, session, app_role, fin, minimal_xlsx(rows))
    pv = await preview(api, fin, doc, "receivables", RECEIVABLE_COLUMNS)
    assert (pv["accepted_rows"], pv["rejected_rows"]) == (1, 2)
    assert {e["issue"]["code"] for e in pv["errors"]} == {"amount_differs", "invoice_unknown"}
    refused = await call(
        api,
        "POST",
        fin.path("/planning-imports/confirm"),
        ADMIN,
        json={"preview_id": pv["preview_id"], "source_digest": pv["source_digest"]},
        headers=key(),
    )
    assert refused.status_code == 422  # fix the file and preview again
    clean = minimal_xlsx([rows[0], rows[1]])
    doc = await upload_book(api, session, app_role, fin, clean)
    pv = await preview(api, fin, doc, "receivables", RECEIVABLE_COLUMNS)
    assert (pv["accepted_rows"], pv["rejected_rows"]) == (1, 0)
    done = await confirm(api, fin, pv)
    assert len(done["draft_ids"]) == 1
    assert await confirm(api, fin, pv) == done
    follow = await ok(await call(api, "GET", fin.path("/collection-followups"), VIEWER))
    assert [f["invoice_id"] for f in follow["items"]] == [one["id"]]
    assert follow["items"][0]["promise_on"] == str(TODAY + timedelta(days=10))
    # Money is untouched: the invoice is still owed in full.
    inv_row = await ok(await call(api, "GET", fin.path(f"/invoices/{one['id']}"), ADMIN))
    assert inv_row["received_amount"] == "0.00"
    # A second workbook for the same invoice is refused: one live follow-up per invoice.
    doc = await upload_book(api, session, app_role, fin, minimal_xlsx([rows[0], rows[1]]))
    again = await preview(api, fin, doc, "receivables", RECEIVABLE_COLUMNS)
    assert [e["issue"]["code"] for e in again["errors"]] == ["followup_exists"]
