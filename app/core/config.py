"""Application settings, loaded once from the environment (and an optional `.env`)."""

import re
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.security.encryption import parse_key_entry

Environment = Literal["local", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
CookieSameSite = Literal["lax", "strict", "none"]
StorageBackend = Literal["local", "s3"]
OutreachProvider = Literal["log"]

# Only for local development and tests. Staging and production refuse to start with it.
DEV_JWT_SECRET = "dev-only-jwt-secret-change-me-before-deploying"  # noqa: S105
DEV_PAN_KEY = "1:" + "0123456789abcdef" * 4
DEV_PAN_HASH_KEY = "dev-only-pan-hash-key-change-me-before-deploying"
MIN_JWT_SECRET_LENGTH = 32
# Field encryption (PAN, bank account numbers). Development values only; hardened refuses them.
DEV_FIELD_KEY = "1:ZGV2LW9ubHktZmllbGQta2V5LWNoYW5nZS1tZSEhISE="
DEV_FINGERPRINT_KEY = "dev-only-fingerprint-key-change-me-before-deploying"

_SUPPORT_KEY_ENTRY = re.compile(r"^[A-Za-z0-9_-]{1,32}:[0-9a-f]{64}$")
_PREVIOUS_KEY_ENTRY = re.compile(r"^[A-Za-z0-9_-]{1,32}:.{32,}$")
# "key id (a number 1-32767) : 32 random bytes as 64 hex characters". The first entry encrypts.
_PAN_KEY_ENTRY = re.compile(r"^[0-9]{1,5}:[0-9a-fA-F]{64}$")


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

    # --- Email (docs/AUTH_REQUIREMENTS.md section 9). SMTP is used when SMTP_HOST is set; otherwise
    # messages go to the console log, which production refuses. SMTP_SECURE=true means implicit TLS
    # (normally port 465); otherwise STARTTLS is used (normally port 587).
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_secure: bool = False
    smtp_user: str | None = None
    smtp_pass: SecretStr | None = None
    smtp_from: str = "no-reply@localhost"

    # --- Inventory holds: they keep other sales staff off a unit while one person works the deal.
    inventory_hold_hours: int = Field(default=48, ge=1, le=720)

    # --- Finance (docs/FINANCE_REQUIREMENTS.md). Indian tax law does not allow receiving 2,00,000
    # or more in cash from one person in a day; the company's accountant confirms the rule that
    # applies. It is checked per booking per day, on by default; 0 turns the check off.
    finance_cash_receipt_limit: Decimal = Field(default=Decimal(200000), ge=0)
    # The tax percentage on invoices raised by a milestone that completes by itself (the company's
    # accountant sets it); an invoice raised by a person carries the percentage they enter.
    finance_default_tax_percent: Decimal = Field(default=Decimal(0), ge=0, le=100)
    # The person who closes a month must differ from the person who recorded its payments.
    finance_close_two_person: bool = True
    inventory_max_active_holds_per_user: int = Field(default=5, ge=1, le=100)

    # --- Leads: the country a phone number without a country code is read in (ISO 3166 alpha-2),
    # how long intake payloads (personal data) are kept, and the per-key intake rate limit.
    default_phone_region: str = Field(default="IN", min_length=2, max_length=2)
    intake_payload_retention_days: int = Field(default=90, ge=1, le=3650)
    intake_rate_per_minute: int = Field(default=120, ge=1, le=100000)
    # --- Field encryption for personal and bank data (app/core/security/encryption.py). Entries
    # are "<key id>:<base64 of 32 random bytes>"; the first encrypts, the others only decrypt.
    field_encryption_keys: Annotated[list[SecretStr], NoDecode] = [SecretStr(DEV_FIELD_KEY)]
    # Keyed hash used to find duplicate PANs without storing them in the clear. Never rotate it
    # casually: existing fingerprints would stop matching.
    field_fingerprint_key: SecretStr = SecretStr(DEV_FINGERPRINT_KEY)

    # --- Partners (docs/PARTNERS_REQUIREMENTS.md). Organization settings do not exist yet, so these
    # apply to every organization until they do.
    partner_code_prefix: str = Field(default="BON", pattern=r"^[A-Z]{1,8}$")
    partner_require_rera: bool = True
    # --- Marketing spend: the small-sample flag, how far back a spend date may be, and where
    # invoice and receipt files go (local disk in development; production swaps the FileStorage
    # for a bucket).
    marketing_low_volume_leads: int = Field(default=5, ge=1, le=1000)
    marketing_max_spend_age_days: int = Field(default=730, ge=30, le=3650)
    marketing_storage_dir: str = "var/marketing-files"

    # --- Sarvam voice calling. Credentials stay on the backend; the frontend never sees them.
    # Calls remain unavailable until the complete Sarvam deployment is configured.
    sarvam_api_key: SecretStr | None = None
    sarvam_base_url: str = "https://apps.sarvam.ai/api"
    sarvam_org_id: str | None = None
    sarvam_workspace_id: str | None = None
    sarvam_app_id: str | None = None
    sarvam_app_version: int | None = Field(default=None, ge=1)
    sarvam_connection_id: str | None = None
    sarvam_agent_phone_number: str | None = None
    sarvam_webhook_url: str | None = None
    sarvam_webhook_secret: SecretStr | None = None
    sarvam_call_window_start_hour: int = Field(default=10, ge=0, le=23)
    sarvam_call_window_end_hour: int = Field(default=19, ge=1, le=24)

    # --- Outreach (docs/OUTREACH.md). The WhatsApp and SMS providers. The only one built so far is
    # "log": it writes each message to the server log and marks it delivered, and nothing leaves the
    # server, so staging and production refuse it. Left unset, local and test use "log" and staging
    # and production do not send on that channel. AI calls from campaigns are paced: at most this
    # many are started per dispatcher run (python -m app.cli send-messages).
    outreach_whatsapp_provider: OutreachProvider | None = None
    outreach_sms_provider: OutreachProvider | None = None
    outreach_max_calls_per_run: int = Field(default=5, ge=0, le=100)

    # --- Owners (docs/OWNERS_REQUIREMENTS.md). PAN numbers are encrypted by the application with
    # AES-256-GCM. "id:64-hex-chars" entries, the first one encrypts and the others only decrypt, so
    # keys can be rotated. The hash key (separate from the encryption keys) makes the duplicate
    # check possible without keeping the PAN readable. Outside local/test both must be set.
    owners_pan_keys: Annotated[list[SecretStr], NoDecode] = []
    owners_pan_hash_key: SecretStr = SecretStr(DEV_PAN_HASH_KEY)
    owners_pan_reveals_per_hour: int = Field(default=20, ge=1, le=1000)
    # Uploaded files (owner documents, Inventory media, logos, marketing files). "local" keeps them
    # under STORAGE_DIR and MARKETING_STORAGE_DIR (create the directory on first upload; use a
    # mounted volume). "s3" keeps them in the bucket below, under <S3_PREFIX>/documents/ and
    # <S3_PREFIX>/marketing/. Without S3_ACCESS_KEY_ID the AWS default credentials are used (an IAM
    # role on the server), which is the safer way. See docs/DEPLOYMENT.md.
    storage_dir: str = "var/storage"
    storage_backend: StorageBackend = "local"
    s3_bucket: str = ""
    s3_region: str = ""
    s3_prefix: str = ""
    s3_access_key_id: SecretStr = SecretStr("")
    s3_secret_access_key: SecretStr = SecretStr("")
    s3_endpoint_url: str = ""  # only for MinIO, LocalStack or tests; empty for AWS
    # "AES256" asks S3 to encrypt each object; empty relies on the bucket's default encryption.
    s3_server_side_encryption: Literal["AES256", ""] = "AES256"
    # How long a direct link to a (non-sensitive) file in the bucket works, in seconds. Sensitive
    # files are never linked: they stream through the API. See app/core/file_links.py.
    file_link_ttl_seconds: int = Field(default=120, ge=30, le=900)
    kyc_two_person: bool = True  # the verifier of KYC cannot be the uploader
    # Erasure requests: days after a customer is archived before it can be anonymised. Set by the
    # company's legal adviser; the default is 8 years, the usual Indian record-keeping period.
    owners_erasure_retention_days: int = Field(default=2920, ge=0, le=36500)
    # Signed document download links stop working after this many seconds.
    document_link_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    # ClamAV daemon for the document virus scan (python -m app.cli scan-documents).
    clamav_host: str = ""
    clamav_port: int = Field(default=3310, ge=1, le=65535)

    # --- Where "new access request" notices go (the platform team's inbox). Empty means no notice.
    support_notify_email: str = ""

    # --- Links in emails (invitations, password reset). The token goes in the URL fragment, so it
    # never reaches server logs or Referer headers: {app_base_url}/accept-invite#token=...
    app_base_url: str = "http://localhost:5173"

    # --- Refresh-token cookie (section 4). Hosting is configuration, not code: the defaults work
    # on localhost; a shared parent domain uses strict + secure; a separate frontend domain uses
    # none + secure.
    auth_cookie_secure: bool = False
    auth_cookie_samesite: CookieSameSite = "lax"
    auth_cookie_domain: str | None = None

    @field_validator("database_url")
    @classmethod
    def _require_asyncpg(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with 'postgresql+asyncpg://'")
        return value

    @field_validator(
        "cors_origins",
        "jwt_previous_keys",
        "support_key_hashes",
        "field_encryption_keys",
        "owners_pan_keys",
        mode="before",
    )
    @classmethod
    def _split_lists(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("outreach_whatsapp_provider", "outreach_sms_provider", mode="before")
    @classmethod
    def _blank_provider(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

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

    @field_validator("field_encryption_keys")
    @classmethod
    def _check_field_keys(cls, value: list[SecretStr]) -> list[SecretStr]:
        if not value:
            raise ValueError("FIELD_ENCRYPTION_KEYS needs at least one '<id>:<base64>' entry")
        ids = [parse_key_entry(entry.get_secret_value())[0] for entry in value]
        if len(set(ids)) != len(ids):
            raise ValueError("FIELD_ENCRYPTION_KEYS ids must be unique")
        return value

    @field_validator("owners_pan_keys")
    @classmethod
    def _check_pan_keys(cls, value: list[SecretStr]) -> list[SecretStr]:
        ids = [entry.get_secret_value().split(":", 1)[0] for entry in value]
        for entry in value:
            if not _PAN_KEY_ENTRY.match(entry.get_secret_value()):
                raise ValueError("OWNERS_PAN_KEYS entries must look like '1:<64 hex characters>'")
        if len({int(i) for i in ids}) != len(ids):
            raise ValueError("OWNERS_PAN_KEYS ids must be unique")
        return value

    @model_validator(mode="after")
    def _check_cookie(self) -> Self:
        if self.auth_cookie_samesite == "none" and not self.auth_cookie_secure:
            raise ValueError("AUTH_COOKIE_SAMESITE=none requires AUTH_COOKIE_SECURE=true")
        return self

    @model_validator(mode="after")
    def _check_storage(self) -> Self:
        if self.storage_backend != "s3":
            return self
        missing = [
            name
            for name, value in (("S3_BUCKET", self.s3_bucket), ("S3_REGION", self.s3_region))
            if not value.strip()
        ]
        if missing:
            raise ValueError(f"STORAGE_BACKEND=s3 requires {' and '.join(missing)}")
        if not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*|", self.s3_prefix):
            raise ValueError(
                "S3_PREFIX must be folder names separated by '/', with no leading or trailing '/'"
            )
        if bool(self.s3_access_key_id.get_secret_value()) != bool(
            self.s3_secret_access_key.get_secret_value()
        ):
            raise ValueError("S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY must be set together")
        return self

    @model_validator(mode="after")
    def _check_sarvam_window(self) -> Self:
        if self.sarvam_call_window_start_hour >= self.sarvam_call_window_end_hour:
            raise ValueError(
                "SARVAM_CALL_WINDOW_START_HOUR must be before SARVAM_CALL_WINDOW_END_HOUR"
            )
        return self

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
        if not self.smtp_host:
            problems.append("SMTP_HOST is required (the console email backend is for development)")
        if not self.auth_cookie_secure:
            problems.append("AUTH_COOKIE_SECURE must be true")
        if not self.owners_pan_keys:
            problems.append("OWNERS_PAN_KEYS must contain at least one '1:<64 hex>' entry")
        if self.owners_pan_hash_key.get_secret_value() == DEV_PAN_HASH_KEY:
            problems.append("OWNERS_PAN_HASH_KEY must be set (it is the duplicate-PAN hash key)")
        if not self.app_base_url.startswith("https://"):
            problems.append("APP_BASE_URL must be an https:// URL (it is put in emailed links)")
        if any(k.get_secret_value() == DEV_FIELD_KEY for k in self.field_encryption_keys):
            problems.append("FIELD_ENCRYPTION_KEYS must not contain the development key")
        fingerprint = self.field_fingerprint_key.get_secret_value()
        if fingerprint == DEV_FINGERPRINT_KEY or len(fingerprint) < MIN_JWT_SECRET_LENGTH:
            problems.append(
                f"FIELD_FINGERPRINT_KEY must be set to {MIN_JWT_SECRET_LENGTH}+ random characters"
            )
        if self.argon2_time_cost < 2 or self.argon2_memory_kib < 19456:
            problems.append("ARGON2_TIME_COST >= 2 and ARGON2_MEMORY_KIB >= 19456 are required")
        for name, provider in (
            ("OUTREACH_WHATSAPP_PROVIDER", self.outreach_whatsapp_provider),
            ("OUTREACH_SMS_PROVIDER", self.outreach_sms_provider),
        ):
            if provider == "log":
                problems.append(
                    f"{name}=log only writes messages to the log (for development); leave it unset"
                )
        if problems:
            raise ValueError(
                f"Unsafe configuration for '{self.environment}': " + "; ".join(problems)
            )
        return self

    @property
    def pan_keys(self) -> list[tuple[int, bytes]]:
        """(key id, key bytes), current key first. Local and test fall back to a development key."""
        entries = [e.get_secret_value() for e in self.owners_pan_keys] or [DEV_PAN_KEY]
        return [(int(e.split(":", 1)[0]), bytes.fromhex(e.split(":", 1)[1])) for e in entries]

    @property
    def email_backend(self) -> Literal["console", "smtp"]:
        return "smtp" if self.smtp_host else "console"

    def outreach_provider(self, channel: str) -> OutreachProvider | None:
        """The WhatsApp or SMS provider in use; None when the channel is not set up."""
        chosen = (
            self.outreach_whatsapp_provider if channel == "whatsapp" else self.outreach_sms_provider
        )
        if chosen is None and not self.is_hardened:
            return "log"
        return chosen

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
