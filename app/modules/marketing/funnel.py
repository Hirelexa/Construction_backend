"""The marketing funnel worked backwards from a month's net bookings. Pure: no database, no clock.

Every ratio is an exact fraction (numerator over denominator), never a rounded percentage, so a
close rate of one in three really is one third. People are whole: each stage rounds *up*. The
gross number of bookings to chase covers the expected cancellations once. Pipeline already in hand
is subtracted at the stage it has actually reached (and only there), and a stage whose ratio is
missing or impossible makes the funnel unavailable instead of guessing zero.

Cost per lead is spend over the unique leads attributed to a channel; with no leads the figure is
unavailable (None), not zero.
"""

import math
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

CENT = Decimal("0.01")
HUNDRED = Decimal(100)


@dataclass(frozen=True)
class Ratio:
    numerator: int
    denominator: int

    def fraction(self) -> Fraction | None:
        """None when the ratio is not a usable conversion (zero parts, or more than everyone)."""
        if self.numerator <= 0 or self.denominator <= 0 or self.numerator > self.denominator:
            return None
        return Fraction(self.numerator, self.denominator)


@dataclass(frozen=True)
class Rates:
    qualification: Ratio  # leads that become qualified
    visit: Ratio  # qualified leads that get a visit scheduled
    attendance: Ratio  # scheduled visits that are completed
    negotiation: Ratio  # completed visits that reach negotiation
    closing: Ratio  # negotiations that close as a booking
    cancellation: Decimal  # percent of bookings that cancel


@dataclass(frozen=True)
class Pipeline:
    qualified: int = 0
    completed_visits: int = 0
    negotiations: int = 0


@dataclass(frozen=True)
class Channel:
    channel_id: uuid.UUID
    share: Decimal  # percent of the month's sales credited to this channel
    cpl: Decimal
    paid: bool


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    severity: str  # info, warning, blocking
    field: str | None = None


@dataclass(frozen=True)
class ChannelBudget:
    channel_id: uuid.UUID
    leads: int
    budget: Decimal


@dataclass(frozen=True)
class Funnel:
    gross_bookings: int
    negotiations: int
    completed_visits: int
    scheduled_visits: int
    qualified: int
    leads: int
    paid_leads: int
    budget: Decimal
    activity_start: date
    breakdown: tuple[ChannelBudget, ...]
    issues: tuple[Issue, ...]

    @property
    def blocked(self) -> bool:
        return any(i.severity == "blocking" for i in self.issues)


def ceil_fraction(value: Fraction) -> int:
    return math.ceil(value)


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _apportion(total: int, shares: list[Decimal]) -> list[int]:
    """Split a whole number by shares so the parts add up exactly (largest remainder; ties go to
    the earlier channel, so the result is the same every time)."""
    weight = sum(shares, Decimal(0))
    if total <= 0 or weight <= 0:
        return [0] * len(shares)
    exact = [Fraction(total) * Fraction(s) / Fraction(weight) for s in shares]
    base = [math.floor(e) for e in exact]
    left = total - sum(base)
    order = sorted(range(len(shares)), key=lambda i: (-(exact[i] - base[i]), i))
    for i in order[:left]:
        base[i] += 1
    return base


def _blocked(
    target_month: date, cycle_days: int, issues: list[Issue], channels: list[Channel]
) -> Funnel:
    return Funnel(
        gross_bookings=0,
        negotiations=0,
        completed_visits=0,
        scheduled_visits=0,
        qualified=0,
        leads=0,
        paid_leads=0,
        budget=Decimal("0.00"),
        activity_start=target_month - timedelta(days=cycle_days),
        breakdown=tuple(ChannelBudget(c.channel_id, 0, Decimal("0.00")) for c in channels),
        issues=tuple(issues),
    )


def build_funnel(
    *,
    month: date,
    target: int,
    rates: Rates,
    pipeline: Pipeline,
    cycle_days: int,
    channels: list[Channel],
) -> Funnel:
    issues: list[Issue] = []
    fractions: dict[str, Fraction | None] = {
        "qualification": rates.qualification.fraction(),
        "visit": rates.visit.fraction(),
        "attendance": rates.attendance.fraction(),
        "negotiation": rates.negotiation.fraction(),
        "closing": rates.closing.fraction(),
    }
    for name, value in fractions.items():
        if value is None:
            issues.append(
                Issue(
                    "rate_undefined",
                    f"The {name} rate needs a numerator and denominator, with the numerator no "
                    "larger than the denominator.",
                    "blocking",
                    f"rates.{name}",
                )
            )
    if not Decimal(0) <= rates.cancellation < HUNDRED:
        issues.append(
            Issue(
                "cancellation_invalid",
                "The cancellation rate must be at least 0 and below 100 percent.",
                "blocking",
                "rates.cancellation",
            )
        )
    total_share = sum((c.share for c in channels), Decimal(0))
    if channels and total_share != HUNDRED:
        issues.append(
            Issue(
                "attribution_not_100",
                f"Channel shares add up to {total_share}, not 100: a sale is credited once.",
                "blocking",
                "channels",
            )
        )
    if not channels and target > 0:
        issues.append(
            Issue(
                "no_channels", "Add at least one channel to plan the leads.", "blocking", "channels"
            )
        )
    if len({c.channel_id for c in channels}) != len(channels):
        issues.append(
            Issue("channel_repeated", "A channel appears more than once.", "blocking", "channels")
        )
    if any(i.severity == "blocking" for i in issues):
        return _blocked(month, cycle_days, issues, channels)

    qualification = fractions["qualification"]
    visit = fractions["visit"]
    attendance = fractions["attendance"]
    negotiation = fractions["negotiation"]
    closing = fractions["closing"]
    if (
        qualification is None
        or visit is None
        or attendance is None
        or negotiation is None
        or closing is None
    ):
        return _blocked(month, cycle_days, issues, channels)  # the missing rate is reported above

    # Bookings to chase, so that after cancellations the net target is still met (counted once).
    keep = Fraction(1) - Fraction(rates.cancellation) / 100
    gross = ceil_fraction(Fraction(target) / keep)
    needed_negotiations = ceil_fraction(Fraction(gross) / closing)
    # What is already at a stage is not worked for again: it lowers the need at that stage, and so
    # everything upstream of it.
    new_negotiations = max(0, needed_negotiations - pipeline.negotiations)
    completed = max(
        0, ceil_fraction(Fraction(new_negotiations) / negotiation) - pipeline.completed_visits
    )
    scheduled = ceil_fraction(Fraction(completed) / attendance)
    qualified = max(0, ceil_fraction(Fraction(scheduled) / visit) - pipeline.qualified)
    leads = ceil_fraction(Fraction(qualified) / qualification)

    split = _apportion(leads, [c.share for c in channels])
    breakdown = tuple(
        ChannelBudget(
            channel_id=c.channel_id,
            leads=n,
            budget=money(Decimal(n) * c.cpl) if c.paid else Decimal("0.00"),
        )
        for c, n in zip(channels, split, strict=True)
    )
    paid = sum(n for c, n in zip(channels, split, strict=True) if c.paid)
    if pipeline.negotiations > needed_negotiations:
        issues.append(
            Issue(
                "pipeline_exceeds_need",
                "The pipeline already holds more negotiations than the target needs.",
                "info",
                "pipeline.negotiations",
            )
        )
    return Funnel(
        gross_bookings=gross,
        negotiations=new_negotiations,
        completed_visits=completed,
        scheduled_visits=scheduled,
        qualified=qualified,
        leads=leads,
        paid_leads=paid,
        budget=sum((b.budget for b in breakdown), Decimal("0.00")),
        activity_start=month - timedelta(days=cycle_days),
        breakdown=breakdown,
        issues=tuple(issues),
    )


def cost_per_lead(spend: Decimal, unique_leads: int) -> Decimal | None:
    """Spend over unique attributable leads; unavailable (None) when there are none."""
    if unique_leads <= 0:
        return None
    return money(spend / unique_leads)


def cost_per_booking(spend: Decimal, net_bookings: int) -> Decimal | None:
    """Spend over net attributable bookings (cancelled ones removed); None when there are none."""
    if net_bookings <= 0:
        return None
    return money(spend / net_bookings)
