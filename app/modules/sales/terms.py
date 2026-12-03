"""The booking form's terms and conditions.

A project can keep its own terms (``projects.booking_terms``), for example one naming its HMDA
permit and RERA number. A project that has not set them shows these default terms, worded from the
printed booking form, with the organization's name and the project's AOS rules filled in.
"""

from decimal import Decimal

AOS_DUE_DAYS = 15  # the AOS is signed, and its balance paid, this many days after booking
AOS_SHARE_PERCENT = 20  # the share of the grand total paid by the Agreement of Sale
DEFAULT_CANCELLATION_CHARGE = Decimal("200000.00")  # levied when the AOS deadline is missed

_DEFAULT_TERMS = (
    "We seek to purchase an Apartment/Flat/Unit of the description aforementioned, in accordance "
    "with such terms and conditions as may be applicable in the Agreements/Deed to be executed "
    "between the customers and {company} in the event the Sale of the Apartment/Unit/Flat is "
    "confirmed by {company}.",
    "I/We certify that the above information is true and correct and agree to abide by the "
    "condition stated herein.",
    "I/We have gone through all the material which has been given to us by {company} with regard "
    "to the Apartment/Unit/Flat which we propose to purchase.",
    "I/We have understood the contents of all the material which have been made available as well "
    "as inspected the location and thereafter made the booking of the Apartment/Unit/Flat.",
    "I/We understand that the confirmation of the Apartment/Unit/Flat by {company} is subject to "
    "realization of the cheque issued by me/us towards booking advance. I/We understand that "
    "{company} will also provide us the Agreement of Sale, to be executed in the format provided "
    "to me/us post receipt of {share}% of the total Unit/Flat Cost.",
    "{share}% of the apartment cost as indicated in the cost sheet (less the booking amount) "
    "should be paid and the Agreement of Sale should be signed within {days} days from the date of "
    "booking. In case, I/we do not pay {share}% of the unit cost and do not enter into Agreement "
    "of Sale within {days} days from the date of booking of the unit/flat, the unit shall be "
    "cancelled with no prior intimation and as such, cancellation charges of {charge} shall be "
    "levied on me/us. Also the balance of the amount paid post deduction of cancellation charges "
    "would be refunded after the booked apartment is resold to a new customer.",
    "I/We shall have the right to terminate the Agreement of Sale until and no later than the "
    "execution of the Sale Deed, as per the terms and conditions set forth in this regard in the "
    "Agreement of Sale to be executed between me/us and {company}.",
    "I/We agree that {company} will be entitled to vary the price at their discretion and that the "
    "same shall not be applicable to the pricing of the booking of the Apartment/Unit/Flat made "
    "by me/us.",
)


def rupees(amount: Decimal) -> str:
    """An amount the way the printed form writes it: ``Rs. 2,00,000/-`` (Indian grouping)."""
    whole = str(int(amount.quantize(Decimal(1))))
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return "Rs. " + ",".join([*groups, tail]) + "/-"


def default_terms(company: str, charge: Decimal) -> list[str]:
    values = {
        "company": company,
        "share": AOS_SHARE_PERCENT,
        "days": AOS_DUE_DAYS,
        "charge": rupees(charge),
    }
    return [t.format(**values) for t in _DEFAULT_TERMS]
