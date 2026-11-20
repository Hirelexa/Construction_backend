"""Guards against migrations that cannot be reversed or that drift from the models."""

from alembic import command
from alembic.config import Config


def _config() -> Config:
    return Config("alembic.ini")


def test_models_match_migrations() -> None:
    """Fails if a model changed without a migration (``alembic check``)."""
    command.check(_config())


def test_migrations_round_trip() -> None:
    config = _config()
    command.downgrade(config, "base")
    command.upgrade(config, "head")
