"""The cash flow arithmetic and its shared fixtures. No database."""

import uuid
from datetime import date
from decimal import Decimal

from app.modules.forecast.engine import (
    Assumptions,
    Obligation,
    apply_scenario,
    boundaries,
    compute_periods,
    entries_of,
    funding_of,
    outflow_chain,
)

F = uuid.UUID(int=1)
START, END = date(2027, 1, 1), date(2027, 4, 1)


def ob(n: int, direction: str = "in", amount: str = "100", **kw: object) -> Obligation:
    base: dict[str, object] = {
        "id": uuid.UUID(int=100 + n),
        "direction": direction,
        "stage": "clp" if direction == "in" else "other_out",
        "source_type": "invoice",
        "source_id": uuid.UUID(int=200 + n),
        "amount": Decimal(amount),
    }
    base.update(kw)
    return Obligation(**base)  # type: ignore[arg-type]


def test_a_part_paid_obligation_is_forty_actual_and_sixty_expected_once() -> None:
    line = ob(
        1,
        settled=Decimal(40),
        actual_on=date(2027, 1, 10),
        expected_on=date(2027, 2, 10),
        contract_due_on=date(2027, 2, 1),
    )
    entries = entries_of([line], forecast_id=F, date_from=START, date_to=END)
    assert [(e.basis, e.amount, e.remaining) for e in entries] == [
        ("actual", Decimal("40.00"), Decimal("60.00")),
        ("expected", Decimal("60.00"), Decimal("60.00")),
    ]
    again = entries_of([line], forecast_id=F, date_from=START, date_to=END)
    assert [e.id for e in again] == [e.id for e in entries]  # the same answer every time
    result = compute_periods(
        entries, date_from=START, date_to=END, grain="month", opening=Decimal(0), reserve=Decimal(0)
    )
    assert [p.total_in for p in result.periods] == [
        Decimal("40.00"),
        Decimal("60.00"),
        Decimal("0.00"),
    ]
    assert sum((p.total_in for p in result.periods), Decimal(0)) == Decimal("100.00")


def test_estimate_po_invoice_and_payment_count_each_rupee_once() -> None:
    chain = outflow_chain(
        uuid.UUID(int=7),
        stage="contractor",
        estimate=Decimal(100),
        committed=Decimal(80),
        invoiced=Decimal(50),
        paid=Decimal(30),
        paid_on=date(2027, 1, 5),
        payable_on=date(2027, 2, 5),
        commitment_on=date(2027, 3, 5),
        estimate_on=date(2027, 3, 20),
    )
    entries = entries_of(chain, forecast_id=F, date_from=START, date_to=END)
    actual = sum((e.amount for e in entries if e.basis == "actual"), Decimal(0))
    future = sum((e.amount for e in entries if e.basis != "actual"), Decimal(0))
    assert (actual, future) == (Decimal("30.00"), Decimal("70.00"))
    residual = next(e for e in entries if e.explanation == "estimate not yet committed")
    assert residual.amount == Decimal("20.00")
    assert sum(e.amount for e in entries) == Decimal("100.00")  # nothing counted twice


def test_closing_available_and_gap() -> None:
    entries = entries_of(
        [
            ob(1, amount="40", is_cash=True, actual_on=date(2027, 1, 15)),
            ob(2, "out", amount="90", is_cash=True, actual_on=date(2027, 1, 20)),
        ],
        forecast_id=F,
        date_from=START,
        date_to=date(2027, 2, 1),
    )
    result = compute_periods(
        entries,
        date_from=START,
        date_to=date(2027, 2, 1),
        grain="month",
        opening=Decimal(100),
        reserve=Decimal(60),
        restricted_percent=Decimal(20),
    )
    p = result.periods[0]
    assert (p.closing, p.restricted, p.available, p.gap) == (
        Decimal("50.00"),
        Decimal("10.00"),
        Decimal("40.00"),
        Decimal("20.00"),
    )
    assert funding_of(result.periods).peak_gap == Decimal("20.00")


def test_closing_carries_forward_and_is_never_summed() -> None:
    entries = entries_of(
        [
            ob(1, amount="100", expected_on=date(2027, 1, 5)),
            ob(2, "out", amount="30", expected_on=date(2027, 2, 5)),
            ob(3, amount="10", expected_on=date(2027, 3, 5)),
        ],
        forecast_id=F,
        date_from=START,
        date_to=END,
    )
    result = compute_periods(
        entries,
        date_from=START,
        date_to=END,
        grain="month",
        opening=Decimal(50),
        reserve=Decimal(0),
    )
    assert [p.opening for p in result.periods] == [
        Decimal(50),
        Decimal("150.00"),
        Decimal("120.00"),
    ]
    assert [p.closing for p in result.periods] == [
        Decimal("150.00"),
        Decimal("120.00"),
        Decimal("130.00"),
    ]
    assert result.totals.closing == Decimal("130.00")
    assert result.totals.net == Decimal("80.00")


def test_unknown_is_not_zero() -> None:
    entries = entries_of(
        [ob(1, expected_on=date(2027, 1, 5))], forecast_id=F, date_from=START, date_to=END
    )
    nothing = compute_periods(
        entries, date_from=START, date_to=END, grain="month", opening=None, reserve=Decimal(10)
    )
    assert nothing.periods[0].closing is None
    assert nothing.periods[0].gap is None
    assert nothing.periods[0].total_in == Decimal("100.00")
    assert funding_of(nothing.periods).peak_gap is None
    blind = compute_periods(
        entries,
        date_from=START,
        date_to=END,
        grain="month",
        opening=Decimal(5),
        reserve=Decimal(0),
        outflows_known=False,
    )
    assert blind.periods[0].total_out is None
    assert blind.periods[0].net is None
    assert blind.totals.total_out is None


def test_distant_and_undated_amounts_are_kept_apart_not_forced_into_the_last_period() -> None:
    entries = entries_of(
        [
            ob(1, amount="100", expected_on=date(2027, 9, 1)),
            ob(2, amount="40"),
            ob(3, "out", amount="25", expected_on=date(2028, 1, 1)),
        ],
        forecast_id=F,
        date_from=START,
        date_to=END,
    )
    result = compute_periods(
        entries, date_from=START, date_to=END, grain="month", opening=Decimal(0), reserve=Decimal(0)
    )
    assert all(p.total_in == Decimal("0.00") for p in result.periods)
    t = result.totals
    assert (t.outside_range_in, t.unscheduled_in, t.outside_range_out) == (
        Decimal("100.00"),
        Decimal("40.00"),
        Decimal("25.00"),
    )


def test_a_delayed_milestone_moves_expected_cash_not_the_contract_or_what_was_paid() -> None:
    line = ob(
        1,
        amount="100",
        settled=Decimal(30),
        actual_on=date(2027, 1, 2),
        expected_on=date(2027, 2, 10),
        contract_due_on=date(2027, 2, 1),
    )
    moved = apply_scenario([line], Assumptions(milestone_delay_days=30), as_of=date(2027, 1, 5))[0]
    assert moved.expected_on == date(2027, 3, 12)
    assert moved.contract_due_on == date(2027, 2, 1)
    assert moved.actual_on == date(2027, 1, 2)
    assert moved.settled == Decimal(30)
    assert line.expected_on == date(2027, 2, 10)  # the baseline facts are untouched


def test_scenario_levers_change_only_what_is_still_to_come() -> None:
    plan = ob(1, amount="1000", source_type="sales_plan", expected_on=date(2027, 2, 1))
    cost = ob(2, "out", amount="500", settled=Decimal(100), expected_on=date(2027, 2, 1))
    cash = ob(3, amount="70", is_cash=True, actual_on=date(2027, 1, 3))
    a = Assumptions(
        price_multiplier=Decimal("1.1"), cost_multiplier=Decimal("1.2"), cancellation=Decimal(10),
        payable_shift_days=14, collection_lag_days=7, financing=Decimal(300),
    )  # fmt: skip
    out = apply_scenario([plan, cost, cash], a, as_of=date(2027, 1, 10))
    by = {o.id: o for o in out}
    assert by[plan.id].amount == Decimal("990.00")  # 1000 x 1.1 x 0.9
    assert by[plan.id].expected_on == date(2027, 2, 8)
    assert by[cost.id].amount == Decimal("580.00")  # 100 paid + 400 x 1.2
    assert by[cost.id].expected_on == date(2027, 2, 15)
    assert by[cash.id] == cash
    assert any(o.stage == "financing_in" and o.amount == Decimal(300) for o in out)


def test_period_boundaries_follow_the_calendar_across_a_year_end() -> None:
    months = boundaries(date(2026, 11, 15), date(2027, 2, 10), "month")
    assert months == [
        (date(2026, 11, 15), date(2026, 12, 1)),
        (date(2026, 12, 1), date(2027, 1, 1)),
        (date(2027, 1, 1), date(2027, 2, 1)),
        (date(2027, 2, 1), date(2027, 2, 10)),
    ]
    quarters = boundaries(date(2026, 11, 1), date(2027, 5, 1), "quarter")
    assert [s for s, _ in quarters] == [date(2026, 11, 1), date(2027, 1, 1), date(2027, 4, 1)]
    weeks = boundaries(date(2027, 1, 1), date(2027, 1, 20), "week")  # 1 Jan 2027 is a Friday
    assert weeks[0] == (date(2027, 1, 1), date(2027, 1, 4))
    assert boundaries(date(2026, 12, 30), date(2027, 1, 2), "year")[0] == (
        date(2026, 12, 30),
        date(2027, 1, 1),
    )
    assert len(boundaries(date(2027, 1, 1), date(2027, 1, 4), "day")) == 3
