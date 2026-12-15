# ruff: noqa: PT018  (compound asserts, as in the finance tests)
"""Sales targets and receivables (the handwritten notes, page 2): monthly targets per tower, units
not sold carried to the next month, sales and their value, and money expected against received.

The API test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.sales.targets import NONE_SOLD, Sold, add_months, label, rollup
from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import ADMIN, SALES, TODAY, apply_plan, build, call, make_plan, ok, pay
from tests.test_inventory_api import tamper

world = fx.world
accounts = fx.accounts
api = fx.api

THIS = TODAY.replace(day=1)
NEXT = add_months(THIS, 1)


def test_units_not_sold_are_added_to_the_next_months_target() -> None:
    tower = uuid.uuid4()
    jan, feb, mar = date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)
    one = Sold(1, Decimal("100"), Decimal("80"), Decimal("10"))
    cells = rollup(
        towers=[(tower, 10)],
        first=jan,
        last=mar,
        targets={(tower, jan): (5, Decimal("8000")), (tower, mar): (2, None)},
        sold={(tower, jan): one, (tower, feb): Sold(3, Decimal("300"), Decimal("240"),
                                                    Decimal("30"))},
        sold_before={tower: Sold(2, Decimal("200"), Decimal("160"), Decimal("20"))},
    )  # fmt: skip
    j, f, m = cells
    assert (j.target, j.carried_in, j.effective, j.sold.units, j.shortfall) == (5, 0, 5, 1, 4)
    assert j.available == 8  # 10 flats, 2 sold before
    # The 4 not sold in January are February's target, with nothing set for February.
    assert (f.target, f.carried_in, f.effective, f.sold.units, f.shortfall) == (0, 4, 4, 3, 1)
    assert (m.target, m.carried_in, m.effective, m.shortfall) == (2, 1, 3, 3)
    assert m.available == 4 and not m.not_achievable
    assert (m.cumulative_units, m.cumulative_value) == (6, Decimal("600"))
    full = rollup(towers=[(tower, 3)], first=jan, last=jan, targets={(tower, jan): (4, None)},
                  sold={}, sold_before={})  # fmt: skip
    assert full[0].not_achievable  # 4 to sell, 3 flats
    assert NONE_SOLD.units == 0 and label(add_months(date(2026, 11, 1), 2)) == "2027-01"


async def test_targets_sales_and_receivables_month_by_month(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    tower_a, tower_b = fin.site.towers["A"], fin.site.towers["B"]
    put = fin.path("/sales-targets")
    body = {"items": [
        {"tower_id": tower_a, "month": label(THIS), "target_units": 3, "avg_price": "5000"},
        {"tower_id": tower_a, "month": label(NEXT), "target_units": 5},
        {"tower_id": tower_b, "month": label(THIS), "target_units": 1},
    ]}  # fmt: skip
    refused = await call(api, "PUT", put, SALES, json=body)
    assert refused.status_code == 403  # setting targets is a manager's
    saved = await ok(await call(api, "PUT", put, ADMIN, json=body))
    assert len(saved["cells"]) == 3 and {t["name"] for t in saved["towers"]} == {"A", "B"}

    await make_plan(api, fin)  # 30% on booking, 30% on a stage, 40% at registration
    booked = await fx.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await apply_plan(api, fin, booked)
    await pay(api, fin, booked, "500000.00")
    # A cancelled booking's payment is in neither side: it must not hide what the others still owe.
    gone = await fx.booking(session, app_role, fin, "A-0102", price="4000000.00")
    await pay(api, fin, gone, "200000.00")
    async with tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(), "
                "cancel_reason = 'Changed their mind' where id = :id"
            ),
            {"id": gone},
        )

    report = await ok(await call(api, "GET", put + f"/report?start={label(THIS)}&months=2", ADMIN))
    assert report["months"] == [label(THIS), label(NEXT)]
    rows = {(r["tower_id"], r["month"]): r for r in report["rows"]}
    now_a, next_a = rows[(tower_a, label(THIS))], rows[(tower_a, label(NEXT))]
    assert (now_a["target"], now_a["sold"], now_a["shortfall"]) == (3, 1, 2)
    assert Decimal(now_a["sale_value"]) == Decimal("5000000.00")
    assert Decimal(now_a["target_avg_price"]) == 5000
    assert Decimal(now_a["avg_price"]) == 5000  # 50,00,000 over A-0101's 1,000 sq ft
    # Two not sold this month join next month's five: seven, with three flats left.
    assert (next_a["carried_in"], next_a["effective_target"]) == (2, 7)
    assert next_a["available"] == 3 and next_a["not_achievable"] is True
    assert next_a["cumulative_sold"] == 1
    total_now = next(t for t in report["totals"] if t["month"] == label(THIS))
    assert (total_now["target"], total_now["sold"]) == (4, 1)

    expected = sum(Decimal(r["expected_booking"]) for r in report["receivables"])
    assert expected == Decimal("1500000.00")  # 30% on booking (no GST on this booking)
    assert Decimal(report["unscheduled_work"]) == Decimal("1500000.00")  # stage, no date yet
    received = sum(Decimal(r["received"]) for r in report["receivables"])
    assert received == Decimal("500000.00")
    last = report["receivables"][-1]
    assert Decimal(last["outstanding"]) == Decimal(last["cumulative_expected"]) - received

    only_b: Any = await ok(
        await call(api, "GET", put + f"/report?start={label(THIS)}&tower_id={tower_b}", ADMIN)
    )
    assert {r["tower_id"] for r in only_b["rows"]} == {tower_b}
    assert sum(Decimal(r["received"]) for r in only_b["receivables"]) == 0

    # Zero units and no price clears a target.
    clear = {"items": [{"tower_id": tower_b, "month": label(THIS), "target_units": 0}]}
    after = await ok(await call(api, "PUT", put, ADMIN, json=clear))
    assert all(c["tower_id"] != tower_b for c in after["cells"])
    bad = await call(api, "GET", put + "/report?start=2026-13", ADMIN)
    assert bad.status_code == 422
