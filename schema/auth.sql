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
  -- The company logo (migration 0017): a PNG or JPEG in the file storage. logo_version only goes up.
  logo_key           varchar(80),
  logo_content_type  varchar(20) CHECK (logo_content_type IN ('image/png', 'image/jpeg')),
  logo_version       integer      NOT NULL DEFAULT 0 CHECK (logo_version >= 0),
  logo_updated_at    timestamptz,
  CHECK ((logo_key IS NULL) = (logo_content_type IS NULL)),
  -- The authorised signatory's signature (migration 0090), printed on demand letters and invoices.
  signature_key           varchar(80),
  signature_content_type  varchar(20) CHECK (signature_content_type IN ('image/png', 'image/jpeg')),
  signatory_name          varchar(120),
  signatory_title         varchar(120),
  CHECK ((signature_key IS NULL) = (signature_content_type IS NULL)
         AND (signature_key IS NULL) = (signatory_name IS NULL)),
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
  -- Lets the anonymous reset endpoint bind the organization before it touches the user (RLS).
  organization_id uuid    NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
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
  -- Lets the anonymous refresh endpoint bind the organization before it reads the user (RLS).
  organization_id uuid      NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  family_id     uuid        NOT NULL,
  token_hash    char(64)    NOT NULL UNIQUE,
  replaced_by   uuid REFERENCES refresh_tokens (id) ON DELETE SET NULL,
  persistent    boolean     NOT NULL DEFAULT false,       -- "keep me signed in", carried on rotation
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
  category         varchar(20)  NOT NULL
                   CHECK (category IN ('Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', 'Owners', 'Leads', 'Sales',
                                     'Finance', 'Organization')),  -- Inventory: 0008, Marketing: 0009, Partners: 0010, Owners: 0011, Leads: 0013, Sales: 0014, Finance: 0015, Organization: 0017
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
CREATE TRIGGER audit_log_no_truncate
  BEFORE TRUNCATE ON audit_log
  FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();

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

-- A company asking for Construction OS through the public form. It belongs to no organization until
-- the platform team approves it, so there is no tenant column and no row level security.
CREATE TABLE access_requests (
  id              uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
  company_name    varchar(200) NOT NULL,
  contact_name    varchar(150) NOT NULL,
  email           citext       NOT NULL,
  phone           varchar(40),
  message         varchar(1000),
  status          varchar(20)  NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
  organization_id uuid         REFERENCES organizations (id) ON DELETE SET NULL,  -- set when approved
  reviewed_by     varchar(100),                                                   -- support key id or cli:<operator>
  reviewed_at     timestamptz,
  reject_reason   varchar(500),
  ip              varchar(45),
  created_at      timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX ix_access_requests_status_created ON access_requests (status, created_at);
CREATE UNIQUE INDEX uq_access_requests_pending_email ON access_requests (email) WHERE status = 'pending';

-- ---------------------------------------------------------------------------
-- Row level security (defense in depth for tenant isolation)
-- ---------------------------------------------------------------------------
-- The app sets `app.org_id` for each request transaction (app/db/tenancy.py, re-applied after every
-- commit). If a query forgets its organization filter, the database still refuses another tenant's
-- rows. FORCE applies it to the table owner too; superusers and BYPASSRLS roles still bypass it, so
-- the application must connect as a plain role (see docs/AUTH_REQUIREMENTS.md section 7).
-- NULLIF guards the empty string a custom setting reports once its transaction has ended.

CREATE FUNCTION app_org_id() RETURNS uuid LANGUAGE sql STABLE AS
  $$ SELECT NULLIF(current_setting('app.org_id', true), '')::uuid $$;
CREATE FUNCTION app_login_email() RETURNS citext LANGUAGE sql STABLE AS
  $$ SELECT NULLIF(current_setting('app.login_email', true), '')::citext $$;

ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;      -- and FORCE, for every table below
ALTER TABLE roles ENABLE ROW LEVEL SECURITY;
ALTER TABLE role_permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE organizations FORCE ROW LEVEL SECURITY;
ALTER TABLE roles FORCE ROW LEVEL SECURITY;
ALTER TABLE role_permissions FORCE ROW LEVEL SECURITY;
ALTER TABLE users FORCE ROW LEVEL SECURITY;
ALTER TABLE audit_log FORCE ROW LEVEL SECURITY;

CREATE POLICY organizations_tenant ON organizations USING (id = app_org_id());
CREATE POLICY roles_tenant ON roles USING (organization_id = app_org_id());
CREATE POLICY users_tenant ON users USING (organization_id = app_org_id());

-- Login is anonymous, so the organization is not known yet. It may read exactly the one row whose
-- email it is signing in (`app.login_email`), read-only, and nothing else.
CREATE POLICY users_login_lookup ON users FOR SELECT USING (email = app_login_email());

-- A role's permissions are visible exactly when the role is (roles has its own policy).
CREATE POLICY role_permissions_tenant ON role_permissions
  USING (EXISTS (SELECT 1 FROM roles r WHERE r.id = role_id));

-- Audit: read only your own organization's rows. Write your own, or an organization-less security
-- event (a login attempt for an unknown email). Insert without RETURNING: Postgres applies the
-- SELECT policy to returned rows, which would reject an organization-less row.
CREATE POLICY audit_log_select ON audit_log FOR SELECT USING (organization_id = app_org_id());
CREATE POLICY audit_log_insert ON audit_log FOR INSERT
  WITH CHECK (organization_id IS NULL OR organization_id = app_org_id());

-- Invitations (migration 0005). Accepting one is anonymous: the request may read and consume exactly
-- the invitation whose token hash it holds (`app.invite_hash`), and may look up one email for an
-- existing open invitation (the login email). Everything else is by organization.
ALTER TABLE invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE invitations FORCE ROW LEVEL SECURITY;
CREATE FUNCTION app_invite_hash() RETURNS text LANGUAGE sql STABLE AS
  $$ SELECT NULLIF(current_setting('app.invite_hash', true), '') $$;
CREATE POLICY invitations_tenant ON invitations USING (organization_id = app_org_id());
CREATE POLICY invitations_token ON invitations FOR ALL
  USING (token_hash = app_invite_hash()) WITH CHECK (token_hash = app_invite_hash());
CREATE POLICY invitations_email_lookup ON invitations FOR SELECT USING (email = app_login_email());
