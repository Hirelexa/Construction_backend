import pytest
from pydantic import ValidationError

from app.core.config import DEV_FIELD_KEY, DEV_FINGERPRINT_KEY, DEV_JWT_SECRET, Settings

URL = "postgresql+asyncpg://u:p@localhost/db"

# A complete, safe production configuration. Each test below breaks exactly one thing.
SAFE_PRODUCTION: dict[str, object] = {
    "database_url": URL,
    "environment": "production",
    "jwt_secret": "x" * 48,
    "support_key_hashes": "ops-1:" + "a" * 64,
    "smtp_host": "smtp.example.test",
    "auth_cookie_secure": True,
    "app_base_url": "https://app.example.test",
    "cors_origins": "https://app.example.test",
    # Explicit, because the test environment sets cheap argon2 values for speed.
    "argon2_time_cost": 3,
    "argon2_memory_kib": 65536,
    "owners_pan_keys": "1:" + "ab" * 32,
    "owners_pan_hash_key": "y" * 40,
    "field_encryption_keys": "2:" + "A" * 43 + "=",  # 32 bytes of base64
    "field_fingerprint_key": "f" * 48,
}


def make(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def production(**overrides: object) -> Settings:
    return make(**{**SAFE_PRODUCTION, **overrides})


def test_rejects_non_asyncpg_url() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+asyncpg"):
        make(database_url="postgresql://u:p@localhost/db")


def test_cors_origins_split_from_comma_separated_string() -> None:
    settings = make(database_url=URL, cors_origins="http://a.test, http://b.test,")
    assert settings.cors_origins == ["http://a.test", "http://b.test"]


def test_docs_disabled_in_production() -> None:
    assert make(database_url=URL, environment="local").docs_enabled
    assert not production().docs_enabled


def test_local_and_test_run_with_development_defaults() -> None:
    for environment in ("local", "test"):
        settings = make(database_url=URL, environment=environment)
        assert settings.jwt_secret.get_secret_value() == DEV_JWT_SECRET
        assert settings.email_backend == "console"


def test_a_complete_production_configuration_is_accepted() -> None:
    settings = production()
    assert settings.is_production
    assert settings.is_hardened


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"jwt_secret": DEV_JWT_SECRET}, "JWT_SECRET"),
        ({"jwt_secret": "too-short"}, "JWT_SECRET"),
        ({"support_key_hashes": ""}, "SUPPORT_KEY_HASHES"),
        ({"cors_origins": "https://app.example.test,*"}, "CORS_ORIGINS"),
        ({"smtp_host": None}, "SMTP_HOST"),
        ({"auth_cookie_secure": False}, "AUTH_COOKIE_SECURE"),
        ({"app_base_url": "http://app.example.test"}, "APP_BASE_URL"),
        ({"argon2_time_cost": 1}, "ARGON2"),
        ({"argon2_memory_kib": 1024}, "ARGON2"),
        ({"field_encryption_keys": DEV_FIELD_KEY}, "FIELD_ENCRYPTION_KEYS"),
        ({"field_fingerprint_key": DEV_FINGERPRINT_KEY}, "FIELD_FINGERPRINT_KEY"),
        ({"field_fingerprint_key": "too-short"}, "FIELD_FINGERPRINT_KEY"),
    ],
)
def test_staging_and_production_refuse_unsafe_configuration(
    environment: str, overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        production(environment=environment, **overrides)


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ValidationError) as excinfo:
        make(database_url=URL, environment="production")
    text = str(excinfo.value)
    for expected in ("JWT_SECRET", "SUPPORT_KEY_HASHES", "SMTP_HOST", "AUTH_COOKIE_SECURE"):
        assert expected in text


@pytest.mark.parametrize("entry", ["no-colon", "id:not-hex", "id:" + "a" * 63, ":" + "a" * 64])
def test_support_key_hash_format_is_validated(entry: str) -> None:
    with pytest.raises(ValidationError, match="SUPPORT_KEY_HASHES"):
        make(database_url=URL, support_key_hashes=entry)


def test_two_support_keys_can_be_listed_for_rotation() -> None:
    settings = make(database_url=URL, support_key_hashes=f"old:{'a' * 64}, new:{'b' * 64}")
    assert len(settings.support_key_hashes) == 2


def test_previous_jwt_key_format_is_validated() -> None:
    with pytest.raises(ValidationError, match="JWT_PREVIOUS_KEYS"):
        make(database_url=URL, jwt_previous_keys="k0:short")


def test_secrets_are_not_shown_when_settings_are_printed() -> None:
    settings = production()
    shown = repr(settings) + str(settings.model_dump())
    assert "x" * 48 not in shown
    assert "a" * 64 not in shown


def test_email_goes_to_smtp_only_when_a_host_is_configured() -> None:
    assert make(database_url=URL).email_backend == "console"
    assert make(database_url=URL, smtp_host="smtp.example.test").email_backend == "smtp"


def test_smtp_settings_use_the_agreed_names() -> None:
    settings = make(
        database_url=URL,
        smtp_host="smtp.example.test",
        smtp_port=465,
        smtp_secure=True,
        smtp_user="mailer",
        smtp_pass="secret-pass",
        smtp_from="no-reply@app.test",
    )
    assert (settings.smtp_port, settings.smtp_secure, settings.smtp_user) == (465, True, "mailer")
    assert settings.smtp_from == "no-reply@app.test"
    assert "secret-pass" not in repr(settings)


def test_cookie_defaults_work_on_localhost() -> None:
    settings = make(database_url=URL)
    assert (settings.auth_cookie_secure, settings.auth_cookie_samesite) == (False, "lax")
    assert settings.auth_cookie_domain is None


def test_samesite_none_is_refused_without_secure() -> None:
    with pytest.raises(ValidationError, match="AUTH_COOKIE_SAMESITE=none requires"):
        make(database_url=URL, auth_cookie_samesite="none")


@pytest.mark.parametrize(
    "hosting",
    [
        {"auth_cookie_samesite": "strict", "auth_cookie_domain": ".example.test"},
        {"auth_cookie_samesite": "none"},  # frontend on a different domain
    ],
)
def test_both_production_hosting_layouts_are_accepted(hosting: dict[str, object]) -> None:
    assert production(**hosting).auth_cookie_secure


def test_an_unknown_samesite_value_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make(database_url=URL, auth_cookie_samesite="sometimes")


def test_field_encryption_keys_rotate_and_must_be_well_formed() -> None:
    old, new = "1:" + "A" * 43 + "=", "2:" + "B" * 43 + "="
    assert (
        len(make(database_url=URL, field_encryption_keys=f"{new},{old}").field_encryption_keys) == 2
    )
    with pytest.raises(ValidationError, match="unique"):
        make(database_url=URL, field_encryption_keys=f"{old},{old}")
    with pytest.raises(ValidationError, match="key"):
        make(database_url=URL, field_encryption_keys="1:short")
    with pytest.raises(ValidationError, match="at least one"):
        make(database_url=URL, field_encryption_keys="")
