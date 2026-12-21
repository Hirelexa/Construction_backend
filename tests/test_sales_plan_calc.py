"""The shared acceptance fixture (Marketing Projections for 6 Months.xlsx, rows 6-23 and 30-33) for
the sales plan calculator, plus the rules around it: a changed rate, a shifted stage and booking
replacement. No database."""

import uuid
from datetime import date
from decimal import Decimal

from app.modules.sales.plan_calc import (
    Booking,
    PlanLine,
    Stage,
    add_months,
    line_value,
    match_bookings,
    performance,
    receipts,
    totals,
    weighted_rate,
)

A, B, C = (uuid.UUID(int=i) for i in (0x20, 0x21, 0x22))
PLAN_AB, PLAN_C = uuid.UUID(int=0x30), uuid.UUID(int=0x31)
NOV = date(2026, 11, 1)
JUN = date(2027, 6, 1)

# month index -> (A, B, C) as (area, rate)
GRID: dict[int, tuple[tuple[int, int], tuple[int, int], tuple[int, int]]] = {
    0: ((2450, 7900), (2285, 7950), (1875, 8000)),
    1: ((2070, 8000), (2070, 8000), (1785, 8100)),
    2: ((2285, 7950), (2070, 8000), (1785, 8100)),
    3: ((2285, 8000), (2070, 8000), (2055, 8100)),
    4: ((2450, 7900), (2070, 8000), (1785, 8100)),
    5: ((2070, 8000), (2285, 8000), (2055, 8100)),
}

# Booking, agreement, then the construction stages earned so far (cumulative 45% for A and B;
# 45% for C until February, then 55, 65 and 75). The rest of the plan has no date yet.
STAGES_AB = [
    Stage(1, Decimal(10), "on_booking"),
    Stage(2, Decimal(10), "on_agreement", offset_days=30),
    Stage(3, Decimal(25), "on_stage", eligible_on=date(2026, 11, 1)),
    Stage(4, Decimal(55), "on_stage"),
]
STAGES_C = [
    Stage(1, Decimal(10), "on_booking"),
    Stage(2, Decimal(10), "on_agreement", offset_days=30),
    Stage(3, Decimal(25), "on_stage", eligible_on=date(2026, 11, 1)),
    Stage(4, Decimal(10), "on_stage", eligible_on=date(2027, 2, 1)),
    Stage(5, Decimal(10), "on_stage", eligible_on=date(2027, 3, 1)),
    Stage(6, Decimal(10), "on_stage", eligible_on=date(2027, 4, 1)),
    Stage(7, Decimal(25), "on_stage"),
]
PLANS = {PLAN_AB: STAGES_AB, PLAN_C: STAGES_C}


def lines(rate_bump: Decimal = Decimal(0)) -> list[PlanLine]:
    out: list[PlanLine] = []
    for i, cells in GRID.items():
        for tower, (area, rate) in zip((A, B, C), cells, strict=True):
            out.append(
                PlanLine(
                    month=add_months(NOV, i),
                    tower_id=tower,
                    quantity=1,
                    area_per_unit_sqft=Decimal(area),
                    rate_per_sqft=Decimal(rate) + rate_bump,
                    premium_per_unit=Decimal(0),
                    discount_per_unit=Decimal(0),
                    payment_plan_id=PLAN_C if tower == C else PLAN_AB,
                )
            )
    return out


def cents(value: str) -> Decimal:
    return Decimal(value)


EXPECTED = {
    # month: booking, aos, clp, total
    date(2026, 11, 1): ("5252075", "0", "0", "5252075"),
    date(2026, 12, 1): ("4757850", "5252075", "0", "10009925"),
    date(2027, 1, 1): ("4918425", "4757850", "13130187.50", "22806462.50"),
    date(2027, 2, 1): ("5148550", "4918425", "14840475", "24907450"),
    date(2027, 3, 1): ("5037350", "5148550", "18133612.50", "28319512.50"),
    date(2027, 4, 1): ("5148550", "5037350", "22256725", "32442625"),
    date(2027, 5, 1): ("0", "5148550", "16930925", "22079475"),
    date(2027, 6, 1): ("0", "0", "17865025", "17865025"),
}


def test_the_fixture_totals() -> None:
    t = totals(lines())
    assert t.units == 18
    assert t.area_sqft == Decimal(37800)
    assert t.sales_value == Decimal("302628000.00")


def test_every_month_and_stage_matches_to_the_paisa() -> None:
    plan = receipts(lines(), PLANS, NOV, JUN)
    for month, (booking, aos, clp, total) in EXPECTED.items():
        got = plan.months[month]
        assert (got.booking, got.aos, got.clp, got.total) == (
            Decimal(booking),
            Decimal(aos),
            Decimal(clp),
            Decimal(total),
        ), month


def test_totals_through_april_and_june() -> None:
    plan = receipts(lines(), PLANS, NOV, JUN)

    def through(last: date) -> Decimal:
        return sum((v.total for m, v in plan.months.items() if m <= last), Decimal(0))

    assert through(date(2027, 4, 1)) == Decimal("123738050.00")
    assert through(date(2027, 6, 1)) == Decimal("163682550.00")
    # What is not collected by June is future contract value, reported as unscheduled, not overdue.
    assert (
        plan.unscheduled == Decimal("302628000.00") - Decimal("163682550.00") - plan.outside_range
    )


def test_booking_and_aos_are_each_ten_percent_of_sales() -> None:
    plan = receipts(lines(), PLANS, NOV, JUN)
    assert sum((v.booking for v in plan.months.values()), Decimal(0)) == Decimal("30262800.00")
    assert sum((v.aos for v in plan.months.values()), Decimal(0)) == Decimal("30262800.00")
    assert sum((v.clp for v in plan.months.values()), Decimal(0)) == Decimal("103156950.00")


def test_tower_c_november_collects_eleven_point_two_five_million_through_april() -> None:
    only = [line for line in lines() if line.tower_id == C and line.month == NOV]
    plan = receipts(only, PLANS, NOV, date(2027, 4, 1))
    assert sum((v.total for v in plan.months.values()), Decimal(0)) == Decimal("11250000.00")
    # February's catch-up for tower C's February cohort is the 55% stage.
    feb = [line for line in lines() if line.tower_id == C and line.month == date(2027, 2, 1)]
    plan = receipts(feb, PLANS, NOV, date(2027, 4, 1))
    assert plan.months[date(2027, 4, 1)].clp == money_of(feb[0]) * Decimal("0.55")


def money_of(line: PlanLine) -> Decimal:
    return line_value(line)


def test_a_changed_rate_is_not_hardcoded() -> None:
    plan = receipts(lines(Decimal(100)), PLANS, NOV, JUN)
    base = receipts(lines(), PLANS, NOV, JUN)
    assert plan.months[NOV].booking > base.months[NOV].booking
    expected = sum(
        (line_value(line) for line in lines(Decimal(100)) if line.month == NOV), Decimal(0)
    )
    assert plan.months[NOV].booking == expected / 10


def test_a_shifted_stage_moves_the_receipt_not_the_total() -> None:
    shifted = {
        PLAN_AB: STAGES_AB,
        PLAN_C: [
            *STAGES_C[:3],
            Stage(4, Decimal(10), "on_stage", eligible_on=date(2027, 3, 1)),
            *STAGES_C[4:],
        ],
    }
    base = receipts(lines(), PLANS, NOV, JUN)
    moved = receipts(lines(), shifted, NOV, JUN)
    assert moved.months[date(2027, 2, 1)].clp < base.months[date(2027, 2, 1)].clp
    assert sum((v.total for v in moved.months.values()), Decimal(0)) <= sum(
        (v.total for v in base.months.values()), Decimal(0)
    )


def test_a_stage_without_a_month_is_never_invented() -> None:
    plan = receipts(lines()[:3], PLANS, NOV, JUN)
    assert plan.unscheduled > 0


def test_rounding_leaves_no_paisa_behind() -> None:
    odd = [
        PlanLine(
            month=NOV,
            tower_id=A,
            quantity=1,
            area_per_unit_sqft=Decimal("1000.33"),
            rate_per_sqft=Decimal("7.77"),
            premium_per_unit=Decimal(0),
            discount_per_unit=Decimal(0),
            payment_plan_id=PLAN_AB,
        )
    ]
    thirds = {
        PLAN_AB: [
            Stage(1, Decimal("33.33"), "on_booking"),
            Stage(2, Decimal("33.33"), "on_agreement", offset_days=30),
            Stage(3, Decimal("33.34"), "on_stage", eligible_on=date(2026, 12, 1)),
        ]
    }
    plan = receipts(odd, thirds, NOV, date(2027, 3, 1))
    assert sum((v.total for v in plan.months.values()), Decimal(0)) == line_value(odd[0])


def test_a_booking_replaces_only_its_own_assumption_and_variance_stays() -> None:
    ls = [x for x in lines() if x.month == NOV]
    flat = uuid.uuid4()
    bookings = [
        Booking(uuid.UUID(int=1), A, NOV, flat, None, False, Decimal("20000000.00")),
        Booking(uuid.UUID(int=2), A, NOV, uuid.uuid4(), None, False, Decimal("19000000.00")),
        Booking(uuid.UUID(int=3), B, NOV, uuid.uuid4(), None, True, Decimal("18000000.00")),
    ]
    links = match_bookings(ls, bookings)
    by = {link.booking_id.int: link for link in links}
    assert by[1].match_kind == "tower"
    assert by[1].state == "matched"
    assert by[2].match_kind == "unmatched"  # tower A had a single unit planned in November
    assert by[3].state == "cancelled"
    two = [x for x in lines() if x.month in (NOV, add_months(NOV, 1))]
    rows = performance(
        baseline=two, current=two, bookings=bookings, first=NOV, last=add_months(NOV, 1)
    )
    a_nov = next(r for r in rows if r.tower_id == A and r.month == NOV)
    assert (a_nov.baseline, a_nov.revised, a_nov.actual, a_nov.variance) == (1, 1, 2, 1)
    b_nov = next(r for r in rows if r.tower_id == B and r.month == NOV)
    assert (b_nov.actual, b_nov.variance) == (0, -1)  # the cancelled sale does not count
    # The shortfall carries once: December's operational target is its own plus November's miss.
    b_dec = next(r for r in rows if r.tower_id == B and r.month == add_months(NOV, 1))
    assert (b_dec.carry, b_dec.revised) == (1, 1)
    assert b_dec.variance == -2


def test_exact_unit_beats_configuration_beats_tower() -> None:
    unit, kind = uuid.uuid4(), uuid.uuid4()
    base = lines()[0]
    ls = [
        PlanLine(**{**base.__dict__, "unit_id": None, "unit_type_id": None}),
        PlanLine(**{**base.__dict__, "unit_id": None, "unit_type_id": kind}),
        PlanLine(**{**base.__dict__, "unit_id": unit, "unit_type_id": kind}),
    ]
    got = match_bookings(
        ls,
        [
            Booking(uuid.UUID(int=1), A, NOV, unit, kind, False, Decimal(1)),
            Booking(uuid.UUID(int=2), A, NOV, uuid.uuid4(), kind, False, Decimal(1)),
            Booking(uuid.UUID(int=3), A, NOV, uuid.uuid4(), None, False, Decimal(1)),
        ],
    )
    assert [(x.line_index, x.match_kind) for x in got] == [
        (2, "exact_unit"),
        (1, "tower_configuration"),
        (0, "tower"),
    ]


def test_the_published_rate_is_value_over_area_and_zero_area_has_no_rate() -> None:
    assert weighted_rate(Decimal("19355000.00"), Decimal(2450)) == Decimal("7900.00")
    assert weighted_rate(Decimal("100.00"), Decimal(0)) is None
