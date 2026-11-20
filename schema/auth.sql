-- Auth, organizations, roles, invitations and audit: target database schema.
--
-- Reference for review (see docs/AUTH_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Conventions: uuid primary keys, timestamptz everywhere, secrets stored only as hashes.

CREATE EXTENSION IF NOT EXISTS citext;

-- ---------------------------------------------------------------------------
-- Tenancy
-- ---------------------------------------------------------------------------

-- A customer account. Created only by support. Everything else belongs to one organization.
CREATE TABLE organizations (
  id          uuid PRIMARY KEY,
  name        varchar(200) NOT NULL,
  slug        varchar(80)  NOT NULL UNIQUE,
  status      varchar(20)  NOT NULL DEFAULT 'active'
              CHECK (status IN ('active', 'suspended')),
  created_at  timestamptz  NOT NULL DEFAULT now(),
  updated_at  timestamptz  NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Roles and permissions
-- ---------------------------------------------------------------------------

-- Per-organization roles. The Administrator role is is_system: locked, and always resolves to every
-- permission in code, so it has no rows in role_permissions.
CREATE TABLE roles (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  name             varchar(80)  NOT NULL,
  description      varchar(300) NOT NULL DEFAULT '',
  is_system        boolean      NOT NULL DEFAULT false,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (organization_id, name)
);

-- Granted permissions, e.g. 'finance:record_payments'. The valid keys are a catalogue in code.
CREATE TABLE role_permissions (
  role_id     uuid        NOT NULL REFERENCES roles (id) ON DELETE CASCADE,
  permission  varchar(80) NOT NULL,
  PRIMARY KEY (role_id, permission)
);

-- ---------------------------------------------------------------------------
-- Users
-- ---------------------------------------------------------------------------

-- A user row exists only after an invitation is accepted, so password_hash is always set.
-- Pending invites live in `invitations`; the Users list merges them in as "Invited".
CREATE TABLE users (
  id                   uuid PRIMARY KEY,
  organization_id      uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  role_id              uuid         NOT NULL REFERENCES roles (id) ON DELETE RESTRICT,
  email                citext       NOT NULL UNIQUE,      -- one email belongs to one organization, for now
  name                 varchar(150) NOT NULL,
  password_hash        varchar(255) NOT NULL,             -- argon2id
  password_changed_at  timestamptz  NOT NULL DEFAULT now(),
  status               varchar(20)  NOT NULL DEFAULT 'active'
                       CHECK (status IN ('active', 'suspended')),
  last_login_at        timestamptz,
  created_at           timestamptz  NOT NULL DEFAULT now(),
  updated_at           timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX ix_users_organization_id ON users (organization_id);
CREATE INDEX ix_users_role_id ON users (role_id);

-- ---------------------------------------------------------------------------
-- Invitations and password reset
-- ---------------------------------------------------------------------------

-- Token = 32 random bytes sent by email; only its SHA-256 is stored. Single use, 7 days.
CREATE TABLE invitations (
  id               uuid PRIMARY KEY,
  organization_id  uuid        NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  role_id          uuid        NOT NULL REFERENCES roles (id) ON DELETE RESTRICT,
  email            citext      NOT NULL,
  name             varchar(150),                          -- optional, prefilled for the first admin
  token_hash       char(64)    NOT NULL UNIQUE,
  invited_by       uuid REFERENCES users (id) ON DELETE SET NULL,   -- NULL when created by support
  expires_at       timestamptz NOT NULL,
  accepted_at      timestamptz,
  revoked_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_invitations_organization_id ON invitations (organization_id);
-- At most one open invite per email and organization. Inviting again revokes the old one first.
CREATE UNIQUE INDEX uq_invitations_open_email
  ON invitations (organization_id, email)
  WHERE accepted_at IS NULL AND revoked_at IS NULL;

-- Same pattern as invitations: hashed token, single use, 30 minutes.
CREATE TABLE password_reset_tokens (
  id          uuid PRIMARY KEY,
  user_id     uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  token_hash  char(64)    NOT NULL UNIQUE,
  expires_at  timestamptz NOT NULL,
  used_at     timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_password_reset_tokens_user_id ON password_reset_tokens (user_id);

-- ---------------------------------------------------------------------------
-- Sessions
-- ---------------------------------------------------------------------------

-- Opaque rotating refresh tokens. A family_id is one login session. Presenting a token that was
-- already rotated (outside the 10 second grace window) revokes the whole family.
CREATE TABLE refresh_tokens (
  id            uuid PRIMARY KEY,
  user_id       uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  family_id     uuid        NOT NULL,
  token_hash    char(64)    NOT NULL UNIQUE,
  replaced_by   uuid REFERENCES refresh_tokens (id) ON DELETE SET NULL,
  user_agent    varchar(300),
  ip            varchar(45),
  expires_at    timestamptz NOT NULL,                     -- absolute limit, 30 days
  last_used_at  timestamptz NOT NULL DEFAULT now(),       -- idle limit, 7 days
  revoked_at    timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_refresh_tokens_user_id ON refresh_tokens (user_id);
CREATE INDEX ix_refresh_tokens_family_id ON refresh_tokens (family_id);

-- ---------------------------------------------------------------------------
-- Audit log
-- ---------------------------------------------------------------------------

-- Append-only. Written in the same transaction as the change it records.
-- Never store tokens, passwords, reset links or full request bodies here.
CREATE TABLE audit_log (
  id               uuid PRIMARY KEY,
  organization_id  uuid REFERENCES organizations (id) ON DELETE CASCADE,
  actor_id         uuid REFERENCES users (id) ON DELETE SET NULL,
  actor_label      varchar(150) NOT NULL,                 -- user name, or 'support:<key id>'; survives deletion
  category         varchar(20)  NOT NULL CHECK (category IN ('Roles', 'Users', 'Security')),
  action           varchar(80)  NOT NULL,
  target_type      varchar(40),
  target_id        uuid,
  detail           varchar(500) NOT NULL DEFAULT '',
  ip               varchar(45),
  request_id       varchar(64),
  created_at       timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX ix_audit_log_org_created ON audit_log (organization_id, created_at DESC);

-- Enforce append-only in the database, not by convention.
CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END;
$$;
CREATE TRIGGER audit_log_no_update_delete
  BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();

-- ---------------------------------------------------------------------------
-- Abuse protection and idempotency
-- ---------------------------------------------------------------------------

-- Window counters for login, forgot-password, accept-invite, invite create and the support endpoint.
-- Postgres-backed so the limit holds with more than one worker. `key` is e.g. 'login:ip:1.2.3.4'.
CREATE TABLE rate_limits (
  key           varchar(200) NOT NULL,
  window_start  timestamptz  NOT NULL,
  hits          integer      NOT NULL DEFAULT 1,
  PRIMARY KEY (key, window_start)
);

-- Support registration must not create two organizations when a request is retried.
CREATE TABLE idempotency_keys (
  key            varchar(100) PRIMARY KEY,
  request_hash   char(64)     NOT NULL,                   -- same key with a different body is rejected
  response_code  integer      NOT NULL,
  response_body  jsonb        NOT NULL,                   -- never contains a token or link
  created_at     timestamptz  NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Row level security (defense in depth for tenant isolation)
-- ---------------------------------------------------------------------------
-- The app sets `SET LOCAL app.org_id = '<uuid>'` at the start of each request transaction.
-- If a query forgets its organization filter, the database still refuses the other tenant's rows.
-- The support/maintenance role bypasses RLS. Shown for `users`; the same policy applies to
-- roles, invitations and audit_log (role_permissions follows its role).

ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE users FORCE ROW LEVEL SECURITY;
CREATE POLICY users_tenant ON users
  USING (organization_id = current_setting('app.org_id', true)::uuid);
