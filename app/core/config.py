"""Application settings, loaded once from the environment (and an optional `.env`)."""

import re
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
EmailBackend = Literal["console", "smtp"]

# Only for local development and tests. Staging and production refuse to start with it.
DEV_JWT_SECRET = "dev-only-jwt-secret-change-me-before-deploying"  # noqa: S105
MIN_JWT_SECRET_LENGTH = 32

_SUPPORT_KEY_ENTRY = re.compile(r"^[A-Za-z0-9_-]{1,32}:[0-9a-f]{64}$")
_PREVIOUS_KEY_ENTRY = re.compile(r"^[A-Za-z0-9_-]{1,32}:.{32,}$")


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Construction Backend"
    environment: Environment = "local"
    log_level: LogLevel = "INFO"

    database_url: str = Field(
        description="SQLAlchemy URL using the asyncpg driver, e.g. postgresql+asyncpg://user:pw@host/db"
    )
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_echo: bool = False

    # Comma separated in the environment, e.g. "http://localhost:5173,https://app.example.com".
    cors_origins: Annotated[list[str], NoDecode] = []

    # --- Access tokens (JWT, HS256). The secret must be 32+ random characters outside local/test.
    jwt_secret: SecretStr = SecretStr(DEV_JWT_SECRET)
    jwt_kid: str = Field(default="k1", pattern=r"^[A-Za-z0-9_-]{1,32}$")
    # Retired signing keys that still verify tokens during a rotation, as "kid:secret" entries.
    jwt_previous_keys: Annotated[list[SecretStr], NoDecode] = []
    jwt_issuer: str = "construction-backend"
    jwt_audience: str = "construction-api"
    access_token_ttl_minutes: int = Field(default=15, ge=1, le=60)

    # --- Password hashing (argon2id). Defaults follow RFC 9106 "low memory"; outside local/test
    # they may not go below the OWASP minimum (see _check_hardened).
    argon2_time_cost: int = Field(default=3, ge=1, le=10)
    argon2_memory_kib: int = Field(default=65536, ge=8, le=1_048_576)
    argon2_parallelism: int = Field(default=4, ge=1, le=16)

    # --- Support operators. "key-id:sha256-hex-of-the-key" entries; two at a time allow rotation.
    support_key_hashes: Annotated[list[SecretStr], NoDecode] = []

    # --- Email
    email_backend: EmailBackend = "console"
    email_from: str = "no-reply@localhost"
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = True

    @field_validator("database_url")
    @classmethod
    def _require_asyncpg(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with 'postgresql+asyncpg://'")
        return value

    @field_validator("cors_origins", "jwt_previous_keys", "support_key_hashes", mode="before")
    @classmethod
    def _split_lists(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("jwt_previous_keys")
    @classmethod
    def _check_previous_keys(cls, value: list[SecretStr]) -> list[SecretStr]:
        for entry in value:
            if not _PREVIOUS_KEY_ENTRY.match(entry.get_secret_value()):
                raise ValueError(
                    "JWT_PREVIOUS_KEYS entries must look like 'kid:secret' (32+ chars)"
                )
        return value

    @field_validator("support_key_hashes")
    @classmethod
    def _check_support_key_hashes(cls, value: list[SecretStr]) -> list[SecretStr]:
        for entry in value:
            if not _SUPPORT_KEY_ENTRY.match(entry.get_secret_value()):
                raise ValueError("SUPPORT_KEY_HASHES entries must look like 'key-id:<sha256 hex>'")
        return value

    @model_validator(mode="after")
    def _check_hardened(self) -> Self:
        """Refuse to start staging or production with a development-grade configuration."""
        if not self.is_hardened:
            return self
        problems: list[str] = []
        secret = self.jwt_secret.get_secret_value()
        if secret == DEV_JWT_SECRET or len(secret) < MIN_JWT_SECRET_LENGTH:
            problems.append(f"JWT_SECRET must be set to {MIN_JWT_SECRET_LENGTH}+ random characters")
        if not self.support_key_hashes:
            problems.append("SUPPORT_KEY_HASHES must contain at least one 'key-id:sha256' entry")
        if "*" in self.cors_origins:
            problems.append("CORS_ORIGINS must list explicit origins, not '*'")
        if self.email_backend == "console":
            problems.append("EMAIL_BACKEND=console is for development; configure smtp")
        elif not self.smtp_host:
            problems.append("SMTP_HOST is required when EMAIL_BACKEND=smtp")
        if self.argon2_time_cost < 2 or self.argon2_memory_kib < 19456:
            problems.append("ARGON2_TIME_COST >= 2 and ARGON2_MEMORY_KIB >= 19456 are required")
        if problems:
            raise ValueError(
                f"Unsafe configuration for '{self.environment}': " + "; ".join(problems)
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_hardened(self) -> bool:
        """Staging mirrors production, so it gets the same startup checks."""
        return self.environment in ("staging", "production")

    @property
    def docs_enabled(self) -> bool:
        return not self.is_production


@lru_cache
def get_settings() -> Settings:
    return Settings()  # required fields come from the environment
