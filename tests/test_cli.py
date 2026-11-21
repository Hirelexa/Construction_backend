import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.core.config import Settings, get_settings
from app.core.errors import ConflictError
from app.core.mailer import Email
from app.core.security.passwords import PasswordPolicyError, PasswordService
from app.modules.auth.maintenance import purge_expired_auth_data
from app.modules.auth.models import (
    IdempotencyKey,
    Invitation,
    Organization,
    PasswordResetToken,
    RefreshToken,
    User,
)
from app.modules.auth.permissions import ADMINISTRATOR
from app.modules.auth.service import IdentityService
from tests.support import SYSTEM

URL = "postgresql+asyncpg://u:p@localhost/db"


async def seed(
    session: AsyncSession, passwords: PasswordService, **overrides: str
) -> tuple[str, bool]:
    values = {
        "organization_name": "Seed Test Builders",
        "email": "seed@seed.test",
        "name": "Seed Admin",
        "password": cli.DEV_PASSWORD,
    }
    return await cli.seed_dev_account(session, passwords, **{**values, **overrides})


async def test_seed_creates_an_organization_and_an_administrator(
    session: AsyncSession, passwords: PasswordService
) -> None:
    message, created = await seed(session, passwords)
    assert created
    assert "Created organization and Administrator" in message
    user = (await session.scalars(select(User).where(User.email == "seed@seed.test"))).one()
    assert user.role.name == ADMINISTRATOR
    assert passwords.verify(cli.DEV_PASSWORD, user.password_hash)
    assert await session.scalar(
        select(Organization).where(Organization.name == "Seed Test Builders")
    )


async def test_seed_is_safe_to_run_twice(session: AsyncSession, passwords: PasswordService) -> None:
    await seed(session, passwords)
    message, created = await seed(session, passwords)
    assert not created
    assert "already exists" in message
    assert (
        len((await session.scalars(select(User).where(User.email == "seed@seed.test"))).all()) == 1
    )


async def test_seed_can_add_a_second_administrator_to_an_existing_organization(
    session: AsyncSession, passwords: PasswordService
) -> None:
    await seed(session, passwords)
    message, created = await seed(session, passwords, email="second@seed.test", name="Second Admin")
    assert created
    assert message.startswith("Added Administrator")


async def test_seed_still_enforces_the_password_policy(
    session: AsyncSession, passwords: PasswordService
) -> None:
    with pytest.raises(PasswordPolicyError):
        await seed(session, passwords, password="password1234")


def test_the_default_dev_password_passes_the_policy() -> None:
    from app.core.security.passwords import check_password_policy

    check_password_policy(cli.DEV_PASSWORD, email=cli.DEV_EMAIL, name=cli.DEV_NAME)


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_seed_refuses_to_run_outside_local_and_test(environment: str) -> None:
    settings = Settings(
        _env_file=None,
        database_url=URL,
        environment=environment,
        jwt_secret="x" * 48,
        support_key_hashes="ops:" + "a" * 64,
        smtp_host="smtp.example.test",
        auth_cookie_secure=True,
        app_base_url="https://app.example.test",
        argon2_time_cost=3,
        argon2_memory_kib=65536,
    )
    with pytest.raises(cli.NotAllowedError, match="local and test"):
        cli.ensure_local(settings)


def test_the_command_reports_a_refusal_with_a_non_zero_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def refuse(*_args: object, **_kwargs: object) -> str:
        raise cli.NotAllowedError("not here")

    monkeypatch.setattr(cli, "seed_dev", refuse)
    assert cli.main(["seed-dev"]) == 2
    assert "not here" in capsys.readouterr().err


def test_the_command_prints_where_to_sign_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def done(*_args: object, **_kwargs: object) -> str:
        return "Created."

    monkeypatch.setattr(cli, "seed_dev", done)
    assert cli.main(["seed-dev", "--email", "me@x.test", "--password", "Another-Long-Pass-9"]) == 0
    out = capsys.readouterr().out
    assert "Created." in out
    assert "me@x.test / Another-Long-Pass-9" in out


# --- register-organization -----------------------------------------------------------------------


async def test_registering_an_organization_invites_its_first_administrator(
    session: AsyncSession,
) -> None:
    message, email = await cli.register_with_session(
        session,
        get_settings(),
        name="Registered Builders",
        admin_name="First Admin",
        admin_email="first@registered.test",
        operator="tester",
    )
    assert "Invitation sent to first@registered.test" in message
    assert email is not None
    assert email.to == "first@registered.test"
    assert "/accept-invite#token=" in email.text
    org = (
        await session.scalars(
            select(Organization).where(Organization.name == "Registered Builders")
        )
    ).one()
    assert org.status == "active"
    # No account yet: the person creates it (and chooses the password) by accepting the invitation.
    assert not (await session.scalars(select(User).where(User.organization_id == org.id))).all()


async def test_registering_twice_with_the_same_email_is_refused(session: AsyncSession) -> None:
    kwargs = {"admin_name": "Admin", "admin_email": "dup@registered.test", "operator": "tester"}
    await cli.register_with_session(session, get_settings(), name="One Builders", **kwargs)
    with pytest.raises(ConflictError):
        await cli.register_with_session(session, get_settings(), name="Two Builders", **kwargs)


def test_the_register_command_prints_the_outcome(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, str] = {}

    async def done(_settings: Settings, **kwargs: str) -> str:
        seen.update(kwargs)
        return "Created organization X."

    monkeypatch.setattr(cli, "register_organization", done)
    code = cli.main(
        [
            "register-organization",
            "--name",
            "Acme",
            "--admin-name",
            "A B",
            "--admin-email",
            "a@b.test",
        ]
    )
    assert code == 0
    assert "Created organization X." in capsys.readouterr().out
    assert seen == {
        "name": "Acme",
        "admin_name": "A B",
        "admin_email": "a@b.test",
        "operator": "support",
    }


async def test_register_command_sends_the_email_after_the_commit(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    """Wiring only: the real engine is replaced by the test's rolled-back session."""
    sent: list[Email] = []

    class Sender:
        async def send(self, email: Email) -> None:
            sent.append(email)

    @asynccontextmanager
    async def fake_session() -> AsyncIterator[AsyncSession]:
        yield session

    class Engine:
        async def dispose(self) -> None:
            pass

    monkeypatch.setattr(cli, "create_engine", lambda _settings: Engine())
    monkeypatch.setattr(cli, "create_session_factory", lambda _engine: fake_session)
    monkeypatch.setattr(cli, "build_email_sender", lambda _settings: Sender())
    message = await cli.register_organization(
        get_settings(),
        name="Wired Builders",
        admin_name="Wired",
        admin_email="wired@wired.test",
        operator="tester",
    )
    assert "Invitation sent" in message
    assert [e.to for e in sent] == ["wired@wired.test"]


# --- purge-expired -------------------------------------------------------------------------------


async def test_purge_removes_only_spent_rows(
    session: AsyncSession, identity: IdentityService
) -> None:
    org = await identity.create_organization("Purge Builders", SYSTEM)
    user = await identity.create_user(
        org.id, role_name=ADMINISTRATOR, email="p@purge.test", name="Purger",
        password=cli.DEV_PASSWORD, context=SYSTEM,
    )  # fmt: skip
    now = datetime.now(UTC)
    old, recent, future = now - timedelta(days=60), now - timedelta(days=1), now + timedelta(days=1)

    def token(n: str, *, expires: datetime, revoked: datetime | None = None) -> RefreshToken:
        return RefreshToken(
            user_id=user.id, organization_id=org.id, family_id=uuid.uuid4(), token_hash=n * 64,
            expires_at=expires, last_used_at=now, revoked_at=revoked, created_at=now,
        )  # fmt: skip

    session.add_all(
        [
            token("a", expires=old),  # long expired: goes
            token("b", expires=future, revoked=old),  # revoked long ago: goes
            token("c", expires=future),  # live: stays
            token("d", expires=recent),  # expired yesterday, inside the grace period: stays
        ]
    )

    def invitation(
        n: str,
        *,
        expires_at: datetime = future,
        accepted_at: datetime | None = None,
        revoked_at: datetime | None = None,
    ) -> Invitation:
        return Invitation(
            organization_id=org.id, role_id=user.role_id, email=f"{n}@purge.test",
            token_hash=n * 64, created_at=now, expires_at=expires_at,
            accepted_at=accepted_at, revoked_at=revoked_at,
        )  # fmt: skip

    session.add_all(
        [
            invitation("e", expires_at=old),  # never used, long expired: goes
            invitation("f", expires_at=old, accepted_at=old),  # accepted: kept as a record
            invitation("g", revoked_at=old),  # revoked long ago: goes
            invitation("h"),  # open: stays
        ]
    )
    for n, expires, used in (("i", old, None), ("j", future, None), ("k", future, old)):
        session.add(
            PasswordResetToken(
                user_id=user.id,
                organization_id=org.id,
                token_hash=n * 64,
                expires_at=expires,
                used_at=used,
                created_at=now,
            )
        )
    for key, created in (("old-key-0001", old), ("new-key-0001", now)):
        session.add(
            IdempotencyKey(
                key=key, request_hash="x", response_code=201, response_body={}, created_at=created
            )
        )
    await session.flush()

    removed = await purge_expired_auth_data(session)

    assert removed["refresh_tokens"] == 2
    assert removed["invitations"] == 2
    assert removed["password_reset_tokens"] == 2  # i (expired) and k (used long ago)
    assert removed["idempotency_keys"] == 1
    assert "rate_limits" in removed

    def first_letters(rows: Sequence[RefreshToken | Invitation | PasswordResetToken]) -> set[str]:
        return {row.token_hash[0] for row in rows}

    assert first_letters((await session.scalars(select(RefreshToken))).all()) == {"c", "d"}
    assert first_letters((await session.scalars(select(Invitation))).all()) == {"f", "h"}
    assert first_letters((await session.scalars(select(PasswordResetToken))).all()) == {"j"}
    keys = {k.key for k in (await session.scalars(select(IdempotencyKey))).all()}
    assert keys == {"new-key-0001"}


def test_the_purge_command_prints_what_it_removed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def done(_settings: Settings) -> str:
        return "Removed 1 refresh_tokens."

    monkeypatch.setattr(cli, "purge_expired", done)
    assert cli.main(["purge-expired"]) == 0
    assert "Removed 1 refresh_tokens." in capsys.readouterr().out


async def test_purge_command_opens_and_disposes_its_own_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wiring only: the counts come from ``purge_expired_auth_data``."""
    disposed: list[bool] = []

    class Engine:
        async def dispose(self) -> None:
            disposed.append(True)

    @asynccontextmanager
    async def fake_session() -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, object())

    async def fake_purge(_session: AsyncSession) -> dict[str, int]:
        return {"refresh_tokens": 3, "rate_limits": 0}

    monkeypatch.setattr(cli, "create_engine", lambda _settings: Engine())
    monkeypatch.setattr(cli, "create_session_factory", lambda _engine: fake_session)
    monkeypatch.setattr(cli, "purge_expired_auth_data", fake_purge)
    assert await cli.purge_expired(get_settings()) == "Removed 3 refresh_tokens, 0 rate_limits."
    assert disposed == [True]
