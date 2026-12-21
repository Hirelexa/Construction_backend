"""The marketing funnel calculator: the shared fixture and its guards. No database."""

import uuid
from datetime import date
from decimal import Decimal

from app.modules.marketing.funnel import (
    Channel,
    Pipeline,
    Rates,
    Ratio,
    build_funnel,
    cost_per_booking,
    cost_per_lead,
)

MONTH = date(2026, 11, 1)
PAID = uuid.UUID(int=1)
ORGANIC = uuid.UUID(int=2)


def rates(**over: object) -> Rates:
    base = {
        "qualification": Ratio(30, 100),
        "visit": Ratio(25, 100),
        "attendance": Ratio(1, 1),
        "negotiation": Ratio(20, 100),
        "closing": Ratio(1, 3),
        "cancellation": Decimal(0),
    }
    return Rates(**{**base, **over})  # type: ignore[arg-type]


def test_the_shared_fixture() -> None:
    f = build_funnel(
        month=MONTH,
        target=3,
        rates=rates(),
        pipeline=Pipeline(),
        cycle_days=0,
        channels=[Channel(PAID, Decimal(100), Decimal(500), True)],
    )
    assert (f.negotiations, f.completed_visits, f.qualified, f.leads) == (9, 45, 180, 600)
    assert f.budget == Decimal("300000.00")
    assert not f.issues


def test_a_close_rate_of_one_third_is_not_the_rounded_percentage() -> None:
    exact = build_funnel(
        month=MONTH, target=10, rates=rates(), pipeline=Pipeline(), cycle_days=0,
        channels=[Channel(PAID, Decimal(100), Decimal(1), True)],
    )  # fmt: skip
    rounded = build_funnel(
        month=MONTH, target=10, rates=rates(closing=Ratio(3333, 10000)), pipeline=Pipeline(),
        cycle_days=0, channels=[Channel(PAID, Decimal(100), Decimal(1), True)],
    )  # fmt: skip
    assert exact.negotiations == 30
    assert rounded.negotiations == 31  # the rounded rate asks for one more


def test_cancellations_raise_the_gross_target_once() -> None:
    f = build_funnel(
        month=MONTH, target=9, rates=rates(cancellation=Decimal(10)), pipeline=Pipeline(),
        cycle_days=0, channels=[Channel(PAID, Decimal(100), Decimal(1), True)],
    )  # fmt: skip
    assert f.gross_bookings == 10  # 9 / 0.9
    assert f.negotiations == 30


def test_pipeline_is_subtracted_at_its_own_stage_only() -> None:
    channels = [Channel(PAID, Decimal(100), Decimal(500), True)]
    base = build_funnel(
        month=MONTH, target=3, rates=rates(), pipeline=Pipeline(), cycle_days=0, channels=channels
    )
    with_negotiations = build_funnel(
        month=MONTH, target=3, rates=rates(), pipeline=Pipeline(negotiations=3), cycle_days=0,
        channels=channels,
    )  # fmt: skip
    assert with_negotiations.negotiations == base.negotiations - 3
    with_visits = build_funnel(
        month=MONTH, target=3, rates=rates(), pipeline=Pipeline(completed_visits=10), cycle_days=0,
        channels=channels,
    )  # fmt: skip
    assert with_visits.negotiations == base.negotiations  # visits sit before negotiation
    assert with_visits.completed_visits == base.completed_visits - 10
    with_qualified = build_funnel(
        month=MONTH, target=3, rates=rates(), pipeline=Pipeline(qualified=50), cycle_days=0,
        channels=channels,
    )  # fmt: skip
    assert with_qualified.qualified == base.qualified - 50
    assert with_qualified.completed_visits == base.completed_visits


def test_scheduled_visits_differ_from_completed_when_attendance_is_below_one() -> None:
    f = build_funnel(
        month=MONTH, target=3, rates=rates(attendance=Ratio(3, 4)), pipeline=Pipeline(),
        cycle_days=0, channels=[Channel(PAID, Decimal(100), Decimal(1), True)],
    )  # fmt: skip
    assert f.completed_visits == 45
    assert f.scheduled_visits == 60
    assert f.qualified == 240


def test_leads_are_split_exactly_and_only_paid_leads_cost() -> None:
    f = build_funnel(
        month=MONTH, target=3, rates=rates(), pipeline=Pipeline(), cycle_days=0,
        channels=[
            Channel(PAID, Decimal("33.33333333"), Decimal(500), True),
            Channel(ORGANIC, Decimal("66.66666667"), Decimal(0), False),
        ],
    )  # fmt: skip
    assert sum(b.leads for b in f.breakdown) == f.leads == 600
    assert f.breakdown[0].leads == 200
    assert f.paid_leads == 200
    assert f.budget == Decimal("100000.00")


def test_a_missing_rate_blocks_instead_of_guessing_zero() -> None:
    f = build_funnel(
        month=MONTH, target=3, rates=rates(closing=Ratio(0, 3)), pipeline=Pipeline(),
        cycle_days=0, channels=[Channel(PAID, Decimal(100), Decimal(1), True)],
    )  # fmt: skip
    assert f.blocked
    assert f.issues[0].code == "rate_undefined"
    assert f.leads == 0


def test_shares_must_add_up_to_one_hundred() -> None:
    f = build_funnel(
        month=MONTH, target=3, rates=rates(), pipeline=Pipeline(), cycle_days=0,
        channels=[Channel(PAID, Decimal(60), Decimal(1), True), Channel(ORGANIC, Decimal(30), Decimal(0), False)],
    )  # fmt: skip
    assert f.blocked
    assert f.issues[0].code == "attribution_not_100"


def test_activity_starts_one_sales_cycle_before_the_month() -> None:
    f = build_funnel(
        month=date(2027, 1, 1), target=3, rates=rates(), pipeline=Pipeline(), cycle_days=45,
        channels=[Channel(PAID, Decimal(100), Decimal(1), True)],
    )  # fmt: skip
    assert f.activity_start == date(2026, 11, 17)


def test_cpl_and_cost_per_booking_are_unavailable_without_a_denominator() -> None:
    assert cost_per_lead(Decimal("1000.00"), 0) is None
    assert cost_per_booking(Decimal("1000.00"), 0) is None
    assert cost_per_lead(Decimal("1000.00"), 8) == Decimal("125.00")
    assert cost_per_booking(Decimal("1000.00"), 3) == Decimal("333.33")
