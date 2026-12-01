"""Rupee amounts the way Indian documents print them: grouped digits and words.

``inr(Decimal("1249500"))`` is ``Rs. 12,49,500.00`` and ``in_words(Decimal("1249500"))`` is
``Rupees Twelve Lakhs Forty Nine Thousand Five Hundred Only``.
"""

from decimal import ROUND_HALF_UP, Decimal

_ONES = (
    "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
    "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen",
    "Nineteen",
)  # fmt: skip
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")
# Indian grouping: crore (10^7), lakh (10^5), thousand (10^3), hundred (10^2).
_SCALES = ((10_000_000, "Crore"), (100_000, "Lakh"), (1_000, "Thousand"), (100, "Hundred"))


def group(amount: Decimal, *, decimals: bool = True) -> str:
    """Indian digit grouping, for example ``1,23,45,678.00`` (or ``1,23,45,678``)."""
    whole, _, frac = f"{amount:.2f}".partition(".")
    sign = "-" if whole.startswith("-") else ""
    digits = whole.lstrip("-")
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups: list[str] = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join([*groups, tail])
    return f"{sign}{digits}.{frac}" if decimals else f"{sign}{digits}"


def inr(amount: Decimal) -> str:
    """``Rs. 1,23,45,678.00``."""
    return f"Rs. {group(amount)}"


def _below_hundred(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return f"{_TENS[n // 10]} {_ONES[n % 10]}".strip()


def _number(n: int) -> str:
    """A whole number in Indian words; a crore count above 99 is itself spoken in words."""
    if n == 0:
        return "Zero"
    parts: list[str] = []
    for size, name in _SCALES:
        count, n = divmod(n, size)
        if count:
            spoken = _number(count) if count >= 100 else _below_hundred(count)
            plural = "s" if count > 1 and name in ("Crore", "Lakh") else ""
            parts.append(f"{spoken} {name}{plural}")
    if n:
        parts.append(_below_hundred(n))
    return " ".join(parts)


def in_words(amount: Decimal) -> str:
    """``Rupees Twelve Lakhs Forty Nine Thousand Five Hundred Only`` (paise when there are any)."""
    value = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rupees = int(abs(value))
    paise = int((abs(value) - rupees) * 100)
    text = f"Rupees {_number(rupees)}"
    if paise:
        text += f" and {_below_hundred(paise)} Paise"
    return f"{'Minus ' if value < 0 else ''}{text} Only"
