import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.core.config import Settings
from app.core.security.passwords import PasswordPolicyError, PasswordService
from app.modules.auth.models import Organization, User
from app.modules.auth.permissions import ADMINISTRATOR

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
