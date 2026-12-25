"""Test harness: real Postgres, schema built by the Alembic migrations, per-test rollback."""

import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from typing import Any

from dotenv import dotenv_values

# Settings must point at the test database before anything imports the app.
TEST_DATABASE_URL = (
    os.environ.get("TEST_DATABASE_URL")
    or dotenv_values(".env").get("TEST_DATABASE_URL")
    or "postgresql+asyncpg://construction:construction@localhost:5432/construction_test"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["ENVIRONMENT"] = "test"
# A developer's .env may hold real SMTP settings; tests must never send real email.
os.environ["SMTP_HOST"] = ""
# Cheap argon2 parameters keep the suite fast; production-grade ones are checked in test_config.
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_MEMORY_KIB", "1024")
os.environ.setdefault("ARGON2_PARALLELISM", "1")

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.security.passwords import PasswordService  # noqa: E402
from app.db.session import get_session  # noqa: E402
from app.main import create_app  # noqa: E402
from app.modules.auth import service as auth_service  # noqa: E402
from app.modules.auth.permissions import DEFAULT_ROLES, MODULE_PERMISSIONS  # noqa: E402
from app.modules.auth.service import IdentityService  # noqa: E402


def _alembic_config() -> Config:
    return Config("alembic.ini")


def _ensure_database() -> None:
    """Create the test database if missing. Refuses to touch anything not named *_test."""
    import asyncio

    url = make_url(TEST_DATABASE_URL)
    assert url.database is not None
    assert url.database.endswith("_test"), (
        f"Refusing to run tests against '{url.database}': the database name must end with '_test'."
    )

    async def create() -> None:
        engine = create_async_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                exists = await conn.scalar(
                    text("select 1 from pg_database where datname = :name"), {"name": url.database}
                )
                if not exists:
                    await conn.execute(text(f'create database "{url.database}"'))
        finally:
            await engine.dispose()

    asyncio.run(create())


RLS_TESTER = "construction_rls_tester"


def _ensure_rls_tester_role() -> None:
    """A role that is NOT a superuser, so row level security really applies to it.

    The test database user is a superuser, and superusers bypass RLS. Tests switch to this role
    (``app_role`` fixture) to prove the policies work.
    """
    import asyncio

    async def create() -> None:
        engine = create_async_engine(get_settings().database_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                exists = await conn.scalar(
                    text("select 1 from pg_roles where rolname = :n"), {"n": RLS_TESTER}
                )
                if not exists:
                    await conn.execute(text(f"create role {RLS_TESTER} nologin"))
        finally:
            await engine.dispose()

    asyncio.run(create())


@pytest.fixture(autouse=True)
def viewer_reads_everything(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Most API tests use "Viewer" as the person who may read everything and change nothing.

    The Viewer that ships is narrower (the dashboard and reports only, see test_permissions), so
    organizations those tests create get a Viewer that reads every module instead. Tests of the
    shipped role itself opt out with ``@pytest.mark.shipped_viewer``.
    """
    if request.node.get_closest_marker("shipped_viewer"):
        return
    reads = frozenset(key for key in MODULE_PERMISSIONS if key.endswith(":view")) | {
        "fpna_access:all_departments"  # a reader of everything, as a test of other modules expects
    }
    roles = tuple(
        replace(role, permissions=reads) if role.name == "Viewer" else role
        for role in DEFAULT_ROLES
    )
    monkeypatch.setattr(auth_service, "DEFAULT_ROLES", roles)


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    """Apply every migration once per run, so migrations are exercised by the whole suite."""
    get_settings.cache_clear()
    _ensure_database()
    command.upgrade(_alembic_config(), "head")
    _ensure_rls_tester_role()


@pytest_asyncio.fixture(scope="session")
async def engine(migrated_database: None) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(get_settings().database_url)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose work (including service commits) is rolled back after each test."""
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as session:
            yield session
        await transaction.rollback()


@pytest_asyncio.fixture
async def client(session: AsyncSession) -> AsyncIterator[AsyncClient]:
    app = create_app(get_settings())

    async def override_session() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_session] = override_session
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


class AppRole:
    """Switch the current transaction to a non-superuser role so row level security applies."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def on(self) -> None:
        # Grants are re-issued each time: the round-trip migration test recreates the tables.
        for statement in (
            f"grant usage on schema public to {RLS_TESTER}",
            f"grant select, insert, update, delete on all tables in schema public to {RLS_TESTER}",
            f"grant execute on all functions in schema public to {RLS_TESTER}",
            f"set local role {RLS_TESTER}",
        ):
            await self.session.execute(text(statement))

    async def off(self) -> None:
        await self.session.execute(text("reset role"))


@pytest_asyncio.fixture
async def app_role(session: AsyncSession) -> AppRole:
    return AppRole(session)


@pytest.fixture(scope="session")
def passwords() -> PasswordService:
    return PasswordService(time_cost=1, memory_kib=1024, parallelism=1)


@pytest_asyncio.fixture
async def identity(session: AsyncSession, passwords: PasswordService) -> IdentityService:
    return IdentityService(session, passwords)


FAKE_BUCKET = "hirelexa-test-files"


@pytest.fixture
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The API's files in an in-memory S3 bucket. List it BEFORE ``client``/``api`` in a test, so the
    application is built with these settings."""
    import boto3
    from moto import mock_aws

    from app.core import s3 as s3_module

    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "STORAGE_BACKEND": "s3",
        "S3_BUCKET": FAKE_BUCKET,
        "S3_REGION": "ap-south-1",
        "S3_PREFIX": "t",
        "S3_ACCESS_KEY_ID": "test-key-id",
        "S3_SECRET_ACCESS_KEY": "test-secret",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    s3_module._clients.clear()
    with mock_aws():
        boto3.client("s3", region_name="ap-south-1").create_bucket(
            Bucket=FAKE_BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"}
        )
        yield FAKE_BUCKET
    s3_module._clients.clear()
    monkeypatch.undo()
    get_settings.cache_clear()


# --- a long run that crosses midnight --------------------------------------------------------------
# Many tests take "today" once, when they are imported. If the run goes past midnight, the server's
# today and the test's today differ and such a test fails for a reason that is not a regression.
# Nothing is skipped or weakened: the failure stands, and the report says plainly that it came after the
# date changed, so it is rerun (a rerun on the new date passes or fails on its own merits).
_RUN_DATE = __import__("app.core.clock", fromlist=["today_in"]).today_in("Asia/Kolkata")
_AFTER_ROLLOVER: list[str] = []


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[Any]:
    outcome: Any = yield
    report = outcome.get_result()
    today = __import__("app.core.clock", fromlist=["today_in"]).today_in("Asia/Kolkata")
    if report.failed and today != _RUN_DATE:
        _AFTER_ROLLOVER.append(item.nodeid)
        report.sections.append(
            ("date rollover", f"This failed on {today}; the run started on {_RUN_DATE}. Rerun it.")
        )


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if _AFTER_ROLLOVER:
        terminalreporter.section("failures after the date changed")
        terminalreporter.write_line(
            f"{len(_AFTER_ROLLOVER)} failure(s) happened after midnight (the run started on {_RUN_DATE})."
            " Rerun these ids on the new date before treating them as regressions:"
        )
        for node in _AFTER_ROLLOVER:
            terminalreporter.write_line(f"  {node}")
