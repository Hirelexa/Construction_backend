"""The emails the identity module sends, and a safe way to send them.

Sending happens after the database commit (docs/AUTH_REQUIREMENTS.md section 9) and a failure is
logged without the recipient or the body, because both contain private data (the body holds a
one-time link). Use "resend" to recover from a failed delivery.
"""

import logging

from app.core.mailer import Email, EmailSender

logger = logging.getLogger(__name__)


def partner_invitation_email(
    *, to: str, organization: str, inviter: str | None, link: str, sign_in_url: str
) -> Email:
    """A channel partner's invitation: it says what they are being given and where to sign in
    afterwards, so they do not need to keep this email."""
    by = f"{inviter} has invited you" if inviter else "You have been invited"
    return Email(
        to=to,
        subject=f"You are invited to the {organization} partner portal",
        text=(
            f"{by} to the {organization} channel partner portal on Construction OS, where you "
            "can register leads, see your projects and track your commission.\n\n"
            f"Set your password and open your portal:\n{link}\n\n"
            "This link works once and expires in 7 days. After that, sign in any time at "
            f"{sign_in_url} with this email address and your password.\n\n"
            "If you were not expecting this, ignore this email."
        ),
    )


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


def access_request_received_email(*, to: str, company: str) -> Email:
    return Email(
        to=to,
        subject="We received your Construction OS request",
        text=(
            f"Thank you for asking about Construction OS for {company}.\n\n"
            "Our team will review your request and email you at this address when your workspace "
            "is ready. You do not need to do anything else.\n\n"
            "If you did not make this request, you can ignore this email."
        ),
    )


def access_request_notice_email(
    *, to: str, company: str, contact: str, email: str, request_id: str
) -> Email:
    return Email(
        to=to,
        subject=f"New Construction OS access request: {company}",
        text=(
            f"{contact} <{email}> asked for access for {company}.\n\n"
            f"Review it with:  python -m app.cli access-requests\n"
            f"Approve it with: python -m app.cli approve-request {request_id}\n"
            f"Or reject it:    python -m app.cli reject-request {request_id}"
        ),
    )


async def send_all(sender: EmailSender, emails: list[Email]) -> None:
    """Deliver several emails, each independently and without ever raising."""
    for email in emails:
        await send_quietly(sender, email)


async def send_quietly(sender: EmailSender, email: Email | None) -> None:
    """Deliver an email, never raising. Runs as a background task after the response."""
    if email is None:
        return
    try:
        await sender.send(email)
    except Exception:
        logger.exception("Email delivery failed (recipient and body are not logged)")
