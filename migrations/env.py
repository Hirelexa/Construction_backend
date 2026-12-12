"""Alembic environment: async engine, URL from app settings, metadata from the model registry."""

import asyncio

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import get_settings
from app.db.registry import Base

config = context.config
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))
target_metadata = Base.metadata

# Indexes that exist only in migrations because Alembic cannot compare their expressions.
MIGRATION_ONLY_INDEXES = frozenset({"ix_leads_name_trgm"})


def include_object(object_: object, name: str | None, type_: str, *_: object) -> bool:
    return not (type_ == "index" and name in MIGRATION_ONLY_INDEXES)


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


FORCED_TABLES = text(
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') AND c.relforcerowsecurity"
)


def _unforce(connection: Connection, forced: set[str]) -> None:
    """Lift FORCE ROW LEVEL SECURITY from every table that has it, remembering which.

    Migrations run as the database owner, which is not a superuser and cannot bypass row level
    security (deploy/postgres-init). With FORCE on, PostgreSQL refuses the checks it runs while
    adding a foreign key or validating a constraint ("query would be affected by row-level
    security policy"). The owner may switch FORCE off and on; it is restored before commit.
    """
    for (name,) in connection.execute(FORCED_TABLES).all():
        forced.add(name)
        connection.execute(text(f'ALTER TABLE "{name}" NO FORCE ROW LEVEL SECURITY'))


def _restore_force(connection: Connection, forced: set[str]) -> None:
    for name in sorted(forced):
        exists = connection.execute(text("SELECT to_regclass(:name)"), {"name": name}).scalar()
        if exists is not None:  # a downgrade may have dropped it
            connection.execute(text(f'ALTER TABLE "{name}" FORCE ROW LEVEL SECURITY'))


def _do_run_migrations(connection: Connection) -> None:
    forced: set[str] = set()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
        # A migration that creates tables forces RLS on them; lift it again before the next one.
        on_version_apply=lambda **_: _unforce(connection, forced),
    )
    with context.begin_transaction():
        # One transaction: FORCE is off only inside it, and comes back on before it commits.
        _unforce(connection, forced)
        context.run_migrations()
        _restore_force(connection, forced)


async def run_migrations_online() -> None:
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with engine.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
