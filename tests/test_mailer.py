import logging
import smtplib
from email.message import EmailMessage
from types import TracebackType
from typing import Any, Self

import pytest

from app.core.config import Settings
from app.core.mailer import (
    ConsoleEmailSender,
    Email,
    SmtpEmailSender,
    build_email_sender,
)

URL = "postgresql+asyncpg://u:p@localhost/db"


def make(**values: object) -> Settings:
    return Settings(_env_file=None, database_url=URL, **values)  # type: ignore[arg-type]


def smtp_settings(**values: object) -> Settings:
    return make(smtp_host="smtp.example.test", **values)


# --- the message ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("to", "subject"),
    [
        ("a@b.test\nBcc: attacker@evil.test", "Hello"),
        ("a@b.test\r\nBcc: attacker@evil.test", "Hello"),
        ("a@b.test", "Hello\nBcc: attacker@evil.test"),
    ],
)
def test_header_injection_is_refused(to: str, subject: str) -> None:
    with pytest.raises(ValueError, match="line breaks"):
        Email(to=to, subject=subject, text="body")


def test_recipient_must_look_like_an_address() -> None:
    with pytest.raises(ValueError, match="not an email address"):
        Email(to="nobody", subject="Hi", text="body")


def test_the_body_may_contain_line_breaks() -> None:
    Email(to="a@b.test", subject="Hi", text="line one\nline two")


# --- console ----------------------------------------------------------------------------------


async def test_console_sender_prints_the_message_for_local_development(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="app.mailer.console"):
        await ConsoleEmailSender().send(
            Email(to="admin@example.test", subject="Your invite", text="Open http://x/accept")
        )
    assert "admin@example.test" in caplog.text
    assert "http://x/accept" in caplog.text


# --- smtp -------------------------------------------------------------------------------------


class FakeSMTP:
    instances: list["FakeSMTP"] = []  # noqa: RUF012

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.calls: list[str] = []
        self.sent: EmailMessage | None = None
        FakeSMTP.instances.append(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def starttls(self, *, context: Any) -> None:
        assert context is not None
        self.calls.append("starttls")

    def login(self, username: str, password: str) -> None:
        self.calls.append(f"login:{username}")

    def send_message(self, message: EmailMessage) -> None:
        self.calls.append("send")
        self.sent = message


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    return FakeSMTP


async def test_smtp_sender_uses_tls_and_credentials_then_delivers(
    fake_smtp: type[FakeSMTP],
) -> None:
    sender = build_email_sender(
        smtp_settings(smtp_user="mailer", smtp_pass="s3cret-pass", smtp_from="no-reply@app.test")
    )
    await sender.send(Email(to="user@example.test", subject="Reset", text="Link: http://x"))
    (smtp,) = fake_smtp.instances
    assert (smtp.host, smtp.port, smtp.timeout) == ("smtp.example.test", 587, 10)
    assert smtp.calls == ["starttls", "login:mailer", "send"]
    assert smtp.sent is not None
    assert smtp.sent["To"] == "user@example.test"
    assert smtp.sent["From"] == "no-reply@app.test"
    assert smtp.sent["Subject"] == "Reset"
    assert "Link: http://x" in smtp.sent.get_content()


async def test_smtp_without_credentials_skips_login(fake_smtp: type[FakeSMTP]) -> None:
    sender = SmtpEmailSender(
        host="relay.test", port=25, sender="a@b.test", username=None, password=None, secure=False
    )
    await sender.send(Email(to="user@example.test", subject="Hi", text="body"))
    assert fake_smtp.instances[0].calls == ["starttls", "send"]  # always encrypted, never plain


async def test_smtp_failures_propagate_so_the_caller_can_log_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Down(FakeSMTP):
        def send_message(self, message: EmailMessage) -> None:
            raise smtplib.SMTPException("relay down")

    monkeypatch.setattr(smtplib, "SMTP", Down)
    sender = build_email_sender(smtp_settings())
    with pytest.raises(smtplib.SMTPException):
        await sender.send(Email(to="user@example.test", subject="Hi", text="body"))


# --- factory ----------------------------------------------------------------------------------


def test_factory_picks_the_backend_from_settings() -> None:
    assert isinstance(build_email_sender(make()), ConsoleEmailSender)
    assert isinstance(build_email_sender(smtp_settings()), SmtpEmailSender)


def test_the_console_backend_is_refused_in_production() -> None:
    safe = make(
        environment="production",
        jwt_secret="x" * 48,
        support_key_hashes="ops:" + "a" * 64,
        smtp_host="smtp.example.test",
        auth_cookie_secure=True,
        app_base_url="https://app.example.test",
        argon2_time_cost=3,  # explicit: the test environment sets cheap values for speed
        argon2_memory_kib=65536,
        owners_pan_keys="1:" + "ab" * 32,
        owners_pan_hash_key="y" * 40,
        field_encryption_keys="2:" + "A" * 43 + "=",
        field_fingerprint_key="f" * 48,
    )
    # Settings validation already blocks this; the factory is the second lock.
    unsafe = safe.model_copy(update={"smtp_host": None})
    with pytest.raises(RuntimeError, match="refused in production"):
        build_email_sender(unsafe)


def test_without_a_host_the_console_backend_is_used_locally() -> None:
    assert isinstance(build_email_sender(make(smtp_host=None)), ConsoleEmailSender)


async def test_secure_smtp_uses_implicit_tls_on_its_own_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, int, Any]] = []

    class FakeSMTPSSL(FakeSMTP):
        def __init__(self, host: str, port: int, timeout: float, context: Any) -> None:
            super().__init__(host, port, timeout)
            seen.append((host, port, context))

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    sender = build_email_sender(
        smtp_settings(smtp_port=465, smtp_secure=True, smtp_user="mailer", smtp_pass="pw")
    )
    await sender.send(Email(to="user@example.test", subject="Hi", text="body"))
    assert [(h, p) for h, p, _ in seen] == [("smtp.example.test", 465)]
    assert seen[0][2] is not None  # certificate checking context
    smtp = FakeSMTP.instances[-1]
    assert smtp.calls == ["login:mailer", "send"]  # no STARTTLS on an already-encrypted socket
