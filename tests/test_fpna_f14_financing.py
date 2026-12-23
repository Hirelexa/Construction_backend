# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F14 with existing borrowing: the run without new borrowing differs from the run with it by exactly the
new borrowing. Historical financing stays in both; existing repayments stay in both."""

from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN
from tests.test_collections_api import proof
from tests.test_fpna_financing_recon import event
from tests.test_fpna_treasury_api import TODAY, cash, nxt, run_forecast, terms

KEYS = (
    "collected",
    "other_in",
    "financing_in",
    "operating_out",
    "investing_out",
    "principal",
    "interest",
    "fees",
)


def totals(fc: dict[str, Any]) -> dict[str, D]:
    return {k: sum((D(p[k]) for p in fc["periods"]), D(0)) for k in KEYS}


async def test_the_difference_is_the_new_borrowing_and_nothing_else(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    # An existing company loan: sanctioned, active, drawn today (history), repaying on its schedule.
    fac = await fp.post(
        api,
        fin,
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="30000000.00", rate="0.100000", term=24),
        201,
    )
    fac = await fp.decide(api, ids, "/facilities", fac, ("submit", "approve", "activate"))
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")
    await event(api, ids, fac, evidence, principal="20000000.00")  # historical: already drawn
    # The scenario: 100 lakh of collections, 5 lakh of other receipts, a new 50 lakh loan, 120 lakh out.
    await cash(session, app_role, ids, "collect", "in", "10000000.00", nxt(1))
    await cash(session, app_role, ids, "other", "in", "500000.00", nxt(1), hint="other_receipts")
    await cash(
        session, app_role, ids, "loan-in", "in", "5000000.00", nxt(1),
        hint="financing_in", klass="financing",
    )  # fmt: skip
    await cash(session, app_role, ids, "spend", "out", "12000000.00", nxt(1), hint="contractor")

    with_new = await run_forecast(api, session, app_role, ids, months=6)
    without = await run_forecast(api, session, app_role, ids, months=6, include_financing=False)
    a, b = totals(with_new), totals(without)
    # every source except the new loan is identical, line by line
    for k in KEYS:
        if k != "financing_in":
            assert a[k] == b[k], k
    assert a["principal"] > 0  # the existing repayments are in the run without new borrowing
    assert a["financing_in"] - b["financing_in"] == D("5000000.00")  # exactly the new loan
    assert b["financing_in"] == D("20000000.00")  # the historical draw stays in both
    closing_a = D(with_new["periods"][-1]["closing"])
    closing_b = D(without["periods"][-1]["closing"])
    assert closing_a - closing_b == D("5000000.00")
    assert TODAY
