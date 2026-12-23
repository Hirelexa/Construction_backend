import pytest

from app.core.wording import past


@pytest.mark.parametrize(
    ("action", "done"),
    [
        ("issue", "issued"),
        ("approve", "approved"),
        ("reject", "rejected"),
        ("return", "returned"),
        ("submit", "submitted"),
        ("cancel", "cancelled"),
        ("verify", "verified"),
        ("send", "sent"),
        ("clear", "cleared"),
        ("reconcile", "reconciled"),
        ("bounce", "bounced"),
        ("void", "voided"),
        ("sanction", "sanctioned"),
    ],
)
def test_the_past_tense_of_an_action_is_spelt_right(action: str, done: str) -> None:
    assert past(action) == done
