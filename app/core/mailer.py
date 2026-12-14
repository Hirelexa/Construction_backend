"""Outgoing email behind a small interface.

Features depend on ``EmailSender`` only, so the provider can change without touching them.
Send after the database commit and log failures without the body (docs/AUTH_REQUIREMENTS.md
section 9). The console backend prints the message for local development and is refused in
production.
"""

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from app.core.config import Settings

logger = logging.getLogger(__name__)
console_logger = logging.getLogger("app.mailer.console")


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    text: str
    html: str | None = None

    def __post_init__(self) -> None:
        # Stops header injection ("a@b.c\nBcc: attacker@evil.test") before it reaches a provider.
        for value in (self.to, self.subject):
            if "\r" in value or "\n" in value:
                raise ValueError("email headers must not contain line breaks")
        if "@" not in self.to:
            raise ValueError("recipient is not an email address")


class EmailSender(Protocol):
    async def send(self, email: Email) -> None: ...


class ConsoleEmailSender:
    """Development only: writes the whole message (including any link) to the log."""

    async def send(self, email: Email) -> None:
        console_logger.info("EMAIL to=%s subject=%s\n%s", email.to, email.subject, email.text)


class SmtpEmailSender:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        sender: str,
        username: str | None,
        password: str | None,
        secure: bool,
    ) -> None:
        self._host = host
        self._port = port
        self._sender = sender
        self._username = username
        self._password = password
        self._secure = secure

    async def send(self, email: Email) -> None:
        message = EmailMessage()
        message["From"] = self._sender
        message["To"] = email.to
        message["Subject"] = email.subject
        message.set_content(email.text)
        if email.html:
            message.add_alternative(email.html, subtype="html")
        await asyncio.to_thread(self._deliver, message)

    def _deliver(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        if self._secure:  # implicit TLS, normally port 465
            with smtplib.SMTP_SSL(self._host, self._port, timeout=10, context=context) as smtp:
                self._login_and_send(smtp, message)
        else:  # STARTTLS, normally port 587
            with smtplib.SMTP(self._host, self._port, timeout=10) as smtp:
                smtp.starttls(context=context)
                self._login_and_send(smtp, message)

    def _login_and_send(self, smtp: smtplib.SMTP, message: EmailMessage) -> None:
        if self._username and self._password:
            smtp.login(self._username, self._password)
        smtp.send_message(message)


def build_email_sender(settings: Settings) -> EmailSender:
    if settings.smtp_host:
        return SmtpEmailSender(
            host=settings.smtp_host,
            port=settings.smtp_port,
            sender=settings.smtp_from,
            username=settings.smtp_user,
            password=settings.smtp_pass.get_secret_value() if settings.smtp_pass else None,
            secure=settings.smtp_secure,
        )
    if settings.is_production:
        raise RuntimeError("The console email backend is refused in production")
    return ConsoleEmailSender()
