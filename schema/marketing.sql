-- Marketing (manual version): target database schema.
--
-- Reference for review (see docs/MARKETING_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Depends on schema/auth.sql (organizations, users), schema/leads.sql (lead_sources, lead_sub_sources, leads)
-- and the `projects` table with the tenant link described in schema/inventory.sql
-- (projects.organization_id and UNIQUE (id, organization_id)).
--
-- Marketing stores only spend. Channels are the organization's lead_sources, and every lead count and cost
-- number is computed from leads and spend at read time. No totals are stored.
-- Money is numeric(14,2), never floating point.
--
-- Built in migration 0009 (see app/modules/marketing/models.py). It also creates the foundation of the
-- lead tables this feature reads (lead_sources, intake_keys and a subset of leads: see schema/leads.sql).
-- Where the migration differs from the first design, the differences are marked "built:" below.

-- ---------------------------------------------------------------------------
-- Changes to existing tables
-- ---------------------------------------------------------------------------

-- Reporting uses the project's calendar days, so every day boundary is the same for leads and spend.
ALTER TABLE projects ADD COLUMN timezone varchar(50) NOT NULL DEFAULT 'Asia/Kolkata';

-- Spend and leads are matched by campaign through one normalised key: trimmed, spaces collapsed, lower case.
ALTER TABLE leads ADD COLUMN campaign_key varchar(200)
  GENERATED ALWAYS AS (lower(regexp_replace(btrim(campaign), '\s+', ' ', 'g'))) STORED;
CREATE INDEX ix_leads_project_campaign_key ON leads (project_id, campaign_key) WHERE campaign_key IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Spend
-- ---------------------------------------------------------------------------

-- Spend is a record. Channel, date and amount never change after creation. A wrong entry is voided (with a
-- reason) and a new one is added. Voided rows stay, marked, and are excluded from every total.
CREATE TABLE spend_entries (
  id               uuid PRIMARY KEY,
  organization_id  uuid          NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid          NOT NULL,
  source_id        uuid          NOT NULL,                 -- the channel
  spend_date       date          NOT NULL,                 -- a calendar day in the project's timezone
  campaign         varchar(200),
  campaign_key     varchar(200)
                   GENERATED ALWAYS AS (lower(regexp_replace(btrim(campaign), '\s+', ' ', 'g'))) STORED,
  amount           numeric(14,2) NOT NULL CHECK (amount > 0 AND amount <= 1000000000),
  -- built: an API entry starts as 'manual' and becomes 'invoice' when its first file is attached, so
  -- the rule "an invoice entry has a file" holds from the first moment. Only a connector writes 'synced'.
  origin           varchar(10)   NOT NULL CHECK (origin IN ('manual', 'invoice', 'synced')),
  external_ref     varchar(200),                           -- a connector's own id, makes a re-sync a no-op
  -- built: idempotency lives here, not in the shared idempotency_keys table (which is not tenant scoped).
  -- A repeated Idempotency-Key returns this entry; the same key with a different body is a 409.
  idempotency_key  varchar(100),
  request_hash     varchar(64),
  note             varchar(500),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,   -- NULL for a connector
  created_by_label varchar(150)  NOT NULL,                 -- user name or 'connector:<name>'; survives deletion
  voided_at        timestamptz,
  voided_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  void_reason      varchar(300),
  version          integer       NOT NULL DEFAULT 1,       -- optimistic concurrency for note and campaign edits
  created_at       timestamptz   NOT NULL DEFAULT now(),
  updated_at       timestamptz   NOT NULL DEFAULT now(),
  CONSTRAINT ck_spend_synced_needs_ref CHECK (origin <> 'synced' OR external_ref IS NOT NULL),
  CONSTRAINT ck_spend_void_complete CHECK (
    (voided_at IS NULL AND void_reason IS NULL)
    OR (voided_at IS NOT NULL AND void_reason IS NOT NULL)
  ),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (source_id, organization_id)  REFERENCES lead_sources (id, organization_id)
);
-- A connector re-sending the same entry changes nothing.
CREATE UNIQUE INDEX uq_spend_external_ref
  ON spend_entries (project_id, source_id, external_ref)
  WHERE external_ref IS NOT NULL;
-- Totals per channel and period. Voided entries are not in the index.
CREATE INDEX ix_spend_project_source_date
  ON spend_entries (project_id, source_id, spend_date)
  WHERE voided_at IS NULL;
CREATE INDEX ix_spend_project_campaign
  ON spend_entries (project_id, campaign_key, spend_date)
  WHERE voided_at IS NULL AND campaign_key IS NOT NULL;
-- built: one idempotency key per organization.
CREATE UNIQUE INDEX uq_spend_idempotency
  ON spend_entries (organization_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;
-- Keyset order for the spend log (voided entries included). Ascending: Postgres reads it backwards for
-- ORDER BY spend_date DESC, id DESC.
CREATE INDEX ix_spend_keyset ON spend_entries (project_id, spend_date, id);

-- Invoice and receipt files. Only metadata is stored; the file itself is in object storage.
CREATE TABLE spend_attachments (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  spend_entry_id   uuid         NOT NULL,
  file_name        varchar(255) NOT NULL,                  -- for display only, never used as a path
  content_type     varchar(100) NOT NULL
                   CHECK (content_type IN ('application/pdf', 'image/png', 'image/jpeg')),
  size_bytes       integer      NOT NULL CHECK (size_bytes > 0 AND size_bytes <= 5242880),
  sha256           char(64)     NOT NULL,
  storage_key      varchar(300) NOT NULL UNIQUE,           -- generated by the server, never from the upload
  uploaded_by      uuid REFERENCES users (id) ON DELETE SET NULL,
  deleted_at       timestamptz,                            -- the file is purged later by a bounded job
  created_at       timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (spend_entry_id, organization_id) REFERENCES spend_entries (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_spend_attachments_entry ON spend_attachments (spend_entry_id) WHERE deleted_at IS NULL;
CREATE INDEX ix_spend_attachments_purge ON spend_attachments (deleted_at) WHERE deleted_at IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for
-- spend_entries and spend_attachments.
--
-- Also done in migration 0009: 'Marketing' added to audit_log.category's CHECK list, and RLS on
-- lead_sources, intake_keys, leads, spend_entries and spend_attachments.
-- Idempotency for creating spend is the idempotency_key column above (not the auth idempotency_keys table).
