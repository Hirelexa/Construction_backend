import pytest
from pydantic import ValidationError

from app.core.config import Settings


def make(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_rejects_non_asyncpg_url() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+asyncpg"):
        make(database_url="postgresql://u:p@localhost/db")


def test_cors_origins_split_from_comma_separated_string() -> None:
    settings = make(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        cors_origins="http://a.test, http://b.test,",
    )
    assert settings.cors_origins == ["http://a.test", "http://b.test"]


def test_docs_disabled_in_production() -> None:
    url = "postgresql+asyncpg://u:p@localhost/db"
    assert make(database_url=url, environment="local").docs_enabled
    assert not make(database_url=url, environment="production").docs_enabled
