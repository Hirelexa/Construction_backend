"""The financial planning calculators, without a database: allocation, schedules, utilization, closing."""

from datetime import date
from decimal import Decimal as D

import pytest

from app.modules.fpna import calc

FY = date(2027, 4, 1)
MONTHS = calc.fiscal_months(FY)


def amounts(slots: list[calc.Slot]) -> list[D]:
    return [s.amount for s in slots]


def test_the_fiscal_year_is_twelve_consecutive_months_across_the_year_boundary() -> None:
    assert [calc.month_key(m) for m in MONTHS] == [
        "2027-04", "2027-05", "2027-06", "2027-07", "2027-08", "2027-09",
        "2027-10", "2027-11", "2027-12", "2028-01", "2028-02", "2028-03",
    ]  # fmt: skip


def test_f01_an_equal_annual_split_is_twelve_equal_buckets() -> None:
    out = calc.allocate(D("12000000.00"), "equal", MONTHS, [(None, None)] * 12, has_basis=False)
    assert amounts(out) == [D("1000000.00")] * 12


def test_f02_equal_split_of_100_is_eleven_833s_and_a_final_837() -> None:
    out = calc.allocate(D("100.00"), "equal", MONTHS, [(None, None)] * 12, has_basis=False)
    assert amounts(out) == [D("8.33")] * 11 + [D("8.37")]
    assert sum(amounts(out)) == D("100.00")


def test_f02_weights_of_101_percent_and_a_missing_basis_are_refused() -> None:
    weights = [(None, D("0.0841666667"))] * 12  # adds up to 1.01
    with pytest.raises(calc.AllocationError, match="exactly 1"):
        calc.allocate(D("100.00"), "percentage", MONTHS, weights, has_basis=False)
    with pytest.raises(calc.AllocationError, match="source snapshot"):
        calc.allocate(D("100.00"), "seasonal", MONTHS, [(None, None)] * 12, has_basis=False)
    with pytest.raises(calc.AllocationError, match="no weights"):
        calc.allocate(D("100.00"), "seasonal", MONTHS, [(None, None)] * 12, has_basis=True)


def test_percentage_weights_that_add_to_one_share_the_annual_amount_exactly() -> None:
    weights = [D("0.50")] + [D("0.0")] * 10 + [D("0.50")]
    out = calc.allocate(
        D("100.01"), "percentage", MONTHS, [(None, w) for w in weights], has_basis=False
    )
    assert sum(amounts(out)) == D("100.01")
    assert out[0].amount == D("50.01")
    assert out[11].amount == D("50.00")


def test_a_basis_normalizes_only_nonnegative_known_weights() -> None:
    given = [(None, D("1"))] * 6 + [(None, D("3"))] * 6
    out = calc.allocate(D("1200.00"), "sales", MONTHS, given, has_basis=True)
    assert out[0].amount == D("50.00")
    assert out[11].amount == D("150.00")
    with pytest.raises(calc.AllocationError, match="negative"):
        calc.allocate(D("10.00"), "history", MONTHS, [(None, D("-1"))] * 12, has_basis=True)


def test_manual_months_must_add_up_exactly_and_never_be_negative() -> None:
    ok = [(D("10.00"), None)] * 12
    assert sum(amounts(calc.allocate(D("120.00"), "manual", MONTHS, ok, has_basis=False))) == D(
        "120.00"
    )
    with pytest.raises(calc.AllocationError, match="exactly"):
        calc.allocate(D("121.00"), "manual", MONTHS, ok, has_basis=False)


def test_f05_spreading_200000_over_11_months_conserves_the_amount() -> None:
    shares = calc.spread(D("200000.00"), 11)
    assert shares == [D("18181.82")] * 10 + [D("18181.80")]
    assert sum(shares) == D("200000.00")


def test_utilization_f03() -> None:
    use = calc.Use(
        baseline=D("1000000"),
        consumed=D("700000"),
        open_commitments=D("100000"),
        unpaid_in_consumed=D("100000"),
        cleared_cash=D("600000"),
    )
    assert (use.revised, use.available, use.transferable) == (
        D("1000000"),
        D("200000"),
        D("200000"),
    )
    over = calc.Use(baseline=D("100"), consumed=D("150"))
    assert over.available == D("-50")
    assert over.transferable == D("0.00")
    held = calc.Use(baseline=D("1000"), consumed=D("100"), holds=D("950"))
    assert held.transferable == D("0.00")


def test_f12_zero_interest_twelve_instalments_are_10000_and_end_at_zero() -> None:
    rows = calc.schedule(D("120000.00"), D("0"), 12, date(2027, 5, 31), "emi", 0, "pay", D("0.00"))
    assert [r.principal for r in rows] == [D("10000.00")] * 12
    assert rows[-1].closing == 0
    assert [r.due_on for r in rows][:3] == [date(2027, 5, 31), date(2027, 6, 30), date(2027, 7, 31)]
    assert rows[9].due_on == date(2028, 2, 29)


def test_emi_conserves_principal_and_the_last_row_clears_rounding() -> None:
    rows = calc.schedule(
        D("1000000.00"), D("0.12"), 12, date(2027, 5, 1), "emi", 0, "pay", D("0.00")
    )
    assert sum(r.principal for r in rows) == D("1000000.00")
    assert rows[0].interest == D("10000.00")
    level = calc.emi(D("1000000.00"), D("0.01"), 12)
    assert level == D("88848.79")
    assert rows[0].principal + rows[0].interest == level


def test_moratorium_pays_or_capitalizes_interest_never_both() -> None:
    paid = calc.schedule(D("100000.00"), D("0.12"), 6, date(2027, 5, 1), "emi", 2, "pay", D("0.00"))
    assert [r.interest for r in paid[:2]] == [D("1000.00")] * 2
    assert all(r.capitalized == 0 and r.principal == 0 for r in paid[:2])
    cap = calc.schedule(
        D("100000.00"), D("0.12"), 6, date(2027, 5, 1), "emi", 2, "capitalize", D("0.00")
    )
    assert [r.capitalized for r in cap[:2]] == [D("1000.00"), D("1010.00")]
    assert all(r.interest == 0 for r in cap[:2])
    assert cap[2].opening == D("102010.00")
    assert sum(r.principal for r in cap) == D("102010.00")
    assert cap[-1].closing == 0


def test_equal_principal_and_bullet_and_a_fee_on_the_first_row() -> None:
    eq = calc.schedule(
        D("1000.00"), D("0.12"), 3, date(2027, 5, 1), "equal_principal", 0, "pay", D("10.00")
    )
    assert [r.principal for r in eq] == [D("333.33"), D("333.33"), D("333.34")]
    assert eq[0].fees == D("10.00")
    assert eq[1].fees == 0
    bullet = calc.schedule(
        D("1000.00"), D("0.12"), 3, date(2027, 5, 1), "bullet", 0, "pay", D("0.00")
    )
    assert [r.principal for r in bullet] == [0, 0, D("1000.00")]


def test_a_term_that_is_not_longer_than_the_moratorium_and_custom_terms_are_refused() -> None:
    with pytest.raises(calc.ScheduleError, match="longer"):
        calc.schedule(D("1.00"), D("0.1"), 3, date(2027, 5, 1), "emi", 3, "pay", D("0.00"))
    with pytest.raises(calc.ScheduleError, match="lender"):
        calc.schedule(D("1.00"), D("0.1"), 3, date(2027, 5, 1), "custom", 0, "pay", D("0.00"))


def test_custom_rows_are_chained_dated_and_end_at_zero() -> None:
    good = [
        {"sequence": 1, "due_on": "2027-05-01", "opening": "100.00", "principal": "40.00", "interest": "1.00", "fees": "0.00", "capitalized": "0.00", "closing": "60.00"},
        {"sequence": 2, "due_on": "2027-06-01", "opening": "60.00", "principal": "60.00", "interest": "0.60", "fees": "0.00", "capitalized": "0.00", "closing": "0.00"},
    ]  # fmt: skip
    assert len(calc.validate_custom(good, D("100.00"))) == 2
    broken = [dict(good[0]), {**good[1], "opening": "59.00"}]
    with pytest.raises(calc.ScheduleError, match="opening"):
        calc.validate_custom(broken, D("100.00"))
    with pytest.raises(calc.ScheduleError, match="nothing outstanding"):
        calc.validate_custom([good[0]], D("100.00"))


def test_prepayment_reamortizes_the_remaining_balance_and_conserves_principal() -> None:
    rows = calc.schedule(
        D("120000.00"), D("0.12"), 12, date(2027, 5, 1), "emi", 0, "pay", D("0.00")
    )
    after = calc.reamortize(rows, 4, rows[3].closing - D("20000.00"), D("0.12"), "emi")
    assert len(after) == 12
    assert after[-1].closing == 0
    assert sum(r.principal for r in after[4:]) == rows[3].closing - D("20000.00")


def test_f14_closing_balance_and_the_same_run_without_new_borrowing() -> None:
    flows = calc.Flows(
        collected=D("10000000"), other_in=D("500000"), financing_in=D("5000000"),
        operating_out=D("11000000"), principal=D("500000"), interest=D("400000"), fees=D("100000"),
    )  # fmt: skip
    out = calc.roll(D("5000000"), flows, D("1000000"), D("0"))
    assert out["closing"] == D("8500000")
    assert out["gap"] == 0
    flows.financing_in = D("0")
    assert calc.roll(D("5000000"), flows, D("1000000"), D("0"))["closing"] == D("3500000")


def test_f15_an_unknown_opening_keeps_every_balance_unknown_not_zero() -> None:
    out = calc.roll(None, calc.Flows(collected=D("1")), D("0"), D("0"))
    assert out == {"closing": None, "available": None, "gap": None}


def test_a_shortage_is_the_reserve_less_what_is_available() -> None:
    out = calc.roll(D("1000"), calc.Flows(operating_out=D("900")), D("300"), D("50"))
    assert (out["closing"], out["available"], out["gap"]) == (D("100"), D("50"), D("250"))


def test_weeks_are_inclusive_and_the_last_is_cut_at_the_end() -> None:
    weeks = calc.weekly_boundaries(date(2027, 4, 1), date(2027, 4, 17))
    assert weeks == [
        (date(2027, 4, 1), date(2027, 4, 7)),
        (date(2027, 4, 8), date(2027, 4, 14)),
        (date(2027, 4, 15), date(2027, 4, 17)),
    ]
