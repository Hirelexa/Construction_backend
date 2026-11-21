"""Normalising contact details and free text. Pure functions: no database.

Phone numbers are parsed with ``phonenumbers`` against a default country and stored as E.164, so
``98765 43210``, ``+91 98765 43210`` and ``09876543210`` are the same lead. That normalised value
is what duplicate detection uses.
"""

import re
import unicodedata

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
