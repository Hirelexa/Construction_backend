"""The emails the identity module sends, and a safe way to send them.

Sending happens after the database commit (docs/AUTH_REQUIREMENTS.md section 9) and a failure is
logged without the recipient or the body, because both contain private data (the body holds a
one-time link). Use "resend" to recover from a failed delivery.
"""

import logging

from app.core.mailer import Email, EmailSender

logger = logging.getLogger(__name__)


def invitation_email(
    *, to: str, organization: str, role: str, inviter: str | None, link: str
) -> Email:
    by = f"{inviter} has invited you" if inviter else "You have been invited"
    return Email(
        to=to,
        subject=f"You are invited to {organization} on Construction OS",
        text=(
            f"{by} to join {organization} on Construction OS as {role}.\n\n"
            f"Set your password and sign in:\n{link}\n\n"
            "This link works once and expires in 7 days. If you were not expecting it, ignore this "
            "email."
        ),
    )


def password_reset_email(*, to: str, link: str) -> Email:
    return Email(
        to=to,
        subject="Reset your Construction OS password",
        text=(
            "Someone asked to reset the password for this account.\n\n"
            f"Choose a new password:\n{link}\n\n"
            "This link works once and expires in 30 minutes. If it was not you, ignore this email: "
            "your password has not changed."
        ),
    )


async def send_quietly(sender: EmailSender, email: Email | None) -> None:
    """Deliver an email, never raising. Runs as a background task after the response."""
    if email is None:
        return
    try:
        await sender.send(email)
    except Exception:
        logger.exception("Email delivery failed (recipient and body are not logged)")
