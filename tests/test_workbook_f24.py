"""F24: the original workbook ("Marketing Projections for 6 Months.xlsx", kept in tests/data) against the
sales plan calculator, row by row and stage by stage, to the paisa. No database."""

from datetime import date
from decimal import Decimal
from pathlib import Path

from app.core.xlsx import read_rows
from app.modules.sales.plan_calc import add_months, line_value, receipts, totals
from tests.test_sales_plan_calc import JUN, NOV, PLANS, lines

BOOK = Path(__file__).parent / "data" / "marketing_projections_6_months.xlsx"
SHEET = {n: cells for n, cells in read_rows(BOOK.read_bytes(), max_rows=80)}
MONTHS = [add_months(NOV, i) for i in range(8)]  # Nov to June: columns F to M


def cell(row: int, column: int) -> Decimal:
    cells = SHEET[row]
    raw = cells[column] if column < len(cells) else ""
    return Decimal(raw) if raw not in ("", None) else Decimal(0)


def test_every_row_of_the_workbook_matches_the_calculator_month_by_month() -> None:
    rows = lines()
    assert len(rows) == 18
    for offset, line in enumerate(rows):
        number = 6 + offset
        assert cell(number, 2) == line.area_per_unit_sqft, number
        assert cell(number, 3) == line.rate_per_sqft, number
        assert cell(number, 4) == line_value(line), number  # flat cost = size x rate
        mine = receipts([line], PLANS, NOV, JUN).months
        for i, month in enumerate(MONTHS):
            got = mine[month].total if month in mine else Decimal(0)
            assert got.quantize(Decimal("0.01")) == cell(number, 5 + i).quantize(Decimal("0.01")), (
                number,
                month,
            )


def test_the_monthly_totals_and_the_three_stage_rows_match_to_a_paisa() -> None:
    plan = receipts(lines(), PLANS, NOV, JUN)
    for i, month in enumerate(MONTHS):
        got = plan.months[month]
        assert got.total == cell(24, 5 + i), month  # the totals row
        assert got.total == cell(30, 5 + i), month  # the cash row
        assert got.booking == cell(31, 5 + i), month  # "Sales" (booking amounts)
        assert got.aos == cell(32, 5 + i), month
        assert got.clp == cell(33, 5 + i), month
        assert got.booking + got.aos + got.clp == got.total, month  # components add up exactly


def test_the_fixture_totals_the_cumulative_collections_and_what_is_left() -> None:
    plan = receipts(lines(), PLANS, NOV, JUN)
    t = totals(lines())
    assert (t.units, t.area_sqft, t.sales_value) == (18, Decimal(37800), Decimal("302628000.00"))
    assert cell(24, 2) == t.area_sqft
    assert cell(24, 4) == t.sales_value

    def through(last: date) -> Decimal:
        return sum((v.total for m, v in plan.months.items() if m <= last), Decimal(0))

    assert through(date(2027, 4, 1)) == Decimal("123738050.00")
    assert through(date(2027, 6, 1)) == Decimal("163682550.00")
    remaining = t.sales_value - through(date(2027, 6, 1))
    assert remaining == Decimal("138945450.00")
    assert (
        plan.unscheduled + plan.outside_range == remaining
    )  # all of it reported, none invented or lost
