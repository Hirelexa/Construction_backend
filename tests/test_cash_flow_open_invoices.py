# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""Cash flow's "still to come in" is the Dashboard's "Receivable, open invoices"."""

from datetime import timedelta
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import AppRole
from tests.finance_support import (  # noqa: F401  (fixtures)
    TODAY,
    accounts,
    api,
    backdate_invoice,
    booking,
    build,
    get,
    pay,
    post,
    raise_invoice,
    world,
)


async def test_still_to_come_in_is_everything_unpaid_whatever_the_dates(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    part_paid = await raise_invoice(api, fin, b, "100000.00")  # due in 30 days
    last_year = await raise_invoice(api, fin, b, "50000.00", days=0)
    await backdate_invoice(session, app_role, last_year["id"], 400)
    voided = await raise_invoice(api, fin, b, "70000.00")
    void = {"action": "void", "invoice_ids": [voided["id"]], "reason": "Raised in error"}
    await post(api, fin, "/invoices/actions", void)
    paid = [{"invoice_id": part_paid["id"], "amount": "40000.00"}]
    await pay(api, fin, b, "40000.00", allocations=paid)

    flow = await get(api, fin, "/cash-flow")
    receivable = (await get(api, fin, "/invoices/stats", status="all"))["pending"]
    assert flow["open_invoices_total"] == receivable == "110000.00"

    # Other dates change the series of expected money, never what is still unpaid.
    window = {"from": str(TODAY), "to": str(TODAY + timedelta(days=60))}
    wide = await get(api, fin, "/cash-flow", **window)
    assert wide["open_invoices_total"] == receivable
    assert [Decimal(e["amount"]) for e in wide["expected_inflow"]] == [Decimal("60000.00")]
