"""Normalising contact details and free text. Pure functions: no database.

Phone numbers are parsed with ``phonenumbers`` against a default country and stored as E.164, so
``98765 43210``, ``+91 98765 43210`` and ``09876543210`` are the same lead. That normalised value
is what duplicate detection uses.
"""

import re
import unicodedata
from decimal import Decimal

import phonenumbers

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,63}$")
MAX_PHONES = 5


def has_control_characters(value: str) -> bool:
    return any(unicodedata.category(ch) in {"Cc", "Cf"} and ch not in "\t" for ch in value)


def clean_text(value: str | None, max_length: int) -> str | None:
    """Trim, reject control characters, and limit the length. Empty becomes None."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if has_control_characters(value):
        raise ValueError("contains control characters")
    if len(value) > max_length:
        raise ValueError(f"is longer than {max_length} characters")
    return value


def normalise_phone(raw: str | None, region: str) -> tuple[str | None, str | None]:
    """(E.164 number, country calling code such as '+91'), or (None, None) when unusable."""
    if not raw or not raw.strip() or len(raw) > 40:
        return None, None
    try:
        parsed = phonenumbers.parse(raw.strip(), region.upper())
    except phonenumbers.NumberParseException:
        return None, None
    if not phonenumbers.is_valid_number(parsed):
        return None, None
    return (
        phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164),
        f"+{parsed.country_code}",
    )


def normalise_phones(values: list[str], region: str) -> list[str]:
    """The usable, distinct E.164 numbers among ``values``, in order."""
    seen: list[str] = []
    for raw in values[:MAX_PHONES]:
        number, _ = normalise_phone(raw, region)
        if number and number not in seen:
            seen.append(number)
    return seen


def normalise_email(raw: str | None) -> str | None:
    if not raw:
        return None
    email = raw.strip().lower()
    return email if _EMAIL.match(email) else None


def spreadsheet_safe(value: str) -> str:
    """Stop a cell that starts with = + - or @ from being read as a formula."""
    return f"'{value}" if value[:1] in {"=", "+", "-", "@", "\t", "\r"} else value


# Indian amounts as people write them: "1.4 Cr", "95 L", "95 lakh", "1,40,00,000", "Rs 80,00,000".
_AMOUNT = re.compile(
    r"^(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
    r"(cr|crs|crore|crores|l|lac|lacs|lakh|lakhs|k|thousand)?\.?$",
    re.IGNORECASE,
)
_UNIT = {"cr": 10**7, "crs": 10**7, "crore": 10**7, "crores": 10**7, "k": 10**3, "thousand": 10**3}


def parse_budget(raw: str | None) -> Decimal | None:
    """Rupees from a budget cell, or None when it is empty. Raises ValueError when it cannot be
    read, so the import reports the row instead of guessing."""
    if raw is None or not raw.strip():
        return None
    match = _AMOUNT.match(raw.replace(chr(0xA0), " ").strip())  # spreadsheets paste no-break spaces
    if match is None:
        raise ValueError("is not an amount (write it like 9500000, 95 L or 1.4 Cr)")
    number, unit = match.group(1).replace(",", ""), (match.group(2) or "").lower()
    factor = _UNIT.get(unit, 10**5 if unit else 1)  # every other unit is a form of lakh
    value = (Decimal(number) * factor).quantize(Decimal("0.01"))
    if value <= 0 or value > Decimal("10000000000"):
        raise ValueError("is outside 1 rupee to 1,000 crore")
    return value


# Property types as people write them: "3BHK", "3 bhk", "2/3 BHK", "2 & 3 BHK", "Villa", "6 BHK".
_TYPE_SPLIT = re.compile(r"\s*(?:[,;/&|]|\band\b|\bor\b)\s*", re.IGNORECASE)
_BHK = re.compile(
    r"^(\d{1,2})\s*\+?\s*(?:bhk|bed|beds|bedroom|bedrooms|br)?"
    r"(?:\s*(?:flat|flats|apartment|apartments|apt))?$",
    re.IGNORECASE,
)
_WORD_TYPES = {
    "villa": "Villa",
    "villas": "Villa",
    "plot": "Plot",
    "plots": "Plot",
    "commercial": "Commercial",
}
PROPERTY_TYPE_ORDER = ("1 BHK", "2 BHK", "3 BHK", "4 BHK", "5+ BHK", "Villa", "Plot", "Commercial")


def parse_property_types(raw: str | None) -> list[str]:
    """The property types in a cell, each once and in the usual order; [] when it is empty.
    Raises ValueError when a part cannot be read."""
    if raw is None or not raw.strip():
        return []
    found: set[str] = set()
    for part in _TYPE_SPLIT.split(raw.replace(chr(0xA0), " ").strip()):
        part = re.sub(r"\s+", " ", part).strip()
        if not part:
            continue
        match = _BHK.match(part)
        if match is not None and int(match.group(1)) > 0:
            rooms = int(match.group(1))
            found.add("5+ BHK" if rooms >= 5 else f"{rooms} BHK")  # "4+ BHK" reads as 4 BHK
        elif part.lower() in _WORD_TYPES:
            found.add(_WORD_TYPES[part.lower()])
        else:
            raise ValueError("is not a property type (write it like 3 BHK, 2/3 BHK, Villa or Plot)")
    return sorted(found, key=PROPERTY_TYPE_ORDER.index)


_NOW_WORDS = {"immediate", "immediately", "now", "asap", "urgent", "right away", "ready to buy"}
_LATER_WORDS = {
    "later",
    "later / just looking",
    "just looking",
    "looking",
    "not sure",
    "undecided",
    "no hurry",
    "exploring",
    "someday",
    "next year",
}
_NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "six": 6, "twelve": 12}
_PERIOD = re.compile(
    r"^(?:within|in|next|in the next|within the next)?\s*(\d{1,3}|[a-z]+)\s*"
    r"(day|days|week|weeks|wk|wks|month|months|mo|mos|mon|year|years|yr|yrs)$"
)
_DAYS_PER = {"d": 1, "w": 7, "m": 30, "y": 365}
TIMELINE_CODES = ("immediate", "30_days", "90_days", "6_months", "later")


def parse_timeline(raw: str | None) -> str | None:
    """When the buyer means to buy, as one of ``TIMELINE_CODES``; None when the cell is empty.
    "1 month" is within 30 days, "3 months" within 90, "6 months" within 6 months and anything
    longer is later. Raises ValueError when it cannot be read."""
    if raw is None or not raw.strip():
        return None
    text = re.sub(r"[\s_]+", " ", raw.replace(chr(0xA0), " ")).strip().lower()
    if text.replace(" ", "_") in TIMELINE_CODES:
        return text.replace(" ", "_")
    if text in _NOW_WORDS:
        return "immediate"
    if text in _LATER_WORDS:
        return "later"
    match = _PERIOD.match(text)
    if match is not None:
        amount, unit = match.group(1), match.group(2)
        number = int(amount) if amount.isdigit() else _NUMBER_WORDS.get(amount)
        if number is not None:
            days = number * _DAYS_PER[unit[0]]
            if days <= 0:
                return "immediate"
            if days <= 30:
                return "30_days"
            if days <= 90:
                return "90_days"
            if days <= 180:
                return "6_months"
            return "later"
    raise ValueError("is not a timeline (write it like immediately, 3 months or later)")


_YES = {"yes", "y", "true", "1"}
_NO = {"no", "n", "false", "0"}


def parse_yes_no(raw: str | None) -> bool | None:
    """True or False from a yes/no cell; None when it is empty. Raises ValueError otherwise."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip().lower()
    if text in _YES:
        return True
    if text in _NO:
        return False
    raise ValueError("is not yes or no")
