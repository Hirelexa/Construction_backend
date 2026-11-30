"""Where a lead is on the way to a flat booking.

The stage is worked out from what the lead already records, so it can never disagree with it and
changes by itself as the lead moves: a call changes the status, a completed visit raises the site
visit count, converting to an opportunity sets that status and a booking sets the rating to Booked.
"""

LEAD_STAGES = (
    "New",
    "Contacted",
    "Interested",
    "Site Visit",
    "Negotiation",
    "Booked",
    "Lost",
    "Junk",
)

# The stages a lead moves through on the way to a booking, in order. Lost and Junk end it early.
PIPELINE = LEAD_STAGES[:6]


def lead_stage(status: str, site_visit_count: int, rating: str | None) -> str:
    """The furthest stage the lead has reached. A booking wins over everything else."""
    if rating == "Booked":
        return "Booked"
    if status == "Lost":
        return "Lost"
    if status == "Junk/Invalid":
        return "Junk"
    if status == "Converted to Opportunity":
        return "Negotiation"
    if site_visit_count > 0:
        return "Site Visit"
    if status in {"Interested", "Requested Callback"}:
        return "Interested"
    if status == "Active":
        return "Contacted"
    return "New"
