-- Leads and lead sources: target database schema.
--
-- Reference for review (see docs/LEADS_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Built so far (migration 0009, for marketing): lead_sources, intake_keys and a SUBSET of leads (first and
-- last name, phone_e164, source_id, campaign and its generated campaign_key, created_via, status,
-- qualification_status, rating, site_visit_count, merged_into_id, archived_at, anonymized_at, version;
-- lead_number is a plain bigint for now). Everything else below is still to build, by migrations that
-- ALTER those tables (email, sub-sources, imports, activity, assignment, the remaining lead columns).
-- Migration 0011 (owners) adds the UNIQUE (id, project_id, organization_id) that bookings link to (schema/sales.sql).
--
-- Depends on schema/auth.sql (organizations, users) and the `projects` table, which needs the tenant link
-- described in schema/inventory.sql (projects.organization_id and UNIQUE (id, organization_id)).
--
-- Scope: an organization has many projects. Sources and sub-sources belong to the organization.
-- A lead, an intake key, an import and an assignment rule belong to one project. A person who enquires
-- about two projects is two leads, each with its own owner, status and follow-ups.
--
-- Tenant integrity: every table carries organization_id and every parent link is a composite
-- foreign key (parent_id, organization_id), so a row can never point at another organization's
-- parent, even if application code passes the wrong id.
-- Personal data (phone, email, name) lives in `leads`, `lead_duplicates` and the intake payloads.
-- It never goes into logs or audit text; intake payloads are purged after a retention period.

CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- ---------------------------------------------------------------------------
-- Sources (managed lists, so reports are not split across spellings)
-- ---------------------------------------------------------------------------

CREATE TABLE lead_sources (
  id                  uuid PRIMARY KEY,
  organization_id     uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  name                citext       NOT NULL,               -- 'Google Ads', 'Instagram', 'Walk-in'
  kind                varchar(20)  NOT NULL CHECK (kind IN ('digital', 'offline', 'built_in')),
  is_active           boolean      NOT NULL DEFAULT true,  -- a deactivated source stops accepting leads
  sort_order          smallint     NOT NULL DEFAULT 0,
  created_at          timestamptz  NOT NULL DEFAULT now(),
  updated_at          timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (organization_id, name),
  UNIQUE (id, organization_id)
);

CREATE TABLE lead_sub_sources (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  source_id        uuid         NOT NULL,
  name             citext       NOT NULL,                  -- 'Lead form', 'Story', 'Bio link'
  is_active        boolean      NOT NULL DEFAULT true,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (source_id, name),
  UNIQUE (id, organization_id),
  FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id) ON DELETE CASCADE
);

-- Optional round robin for one source in one project: the sales executives who share its leads.
-- The cursor is advanced with one atomic UPDATE, so two simultaneous leads do not go to the same person.
CREATE TABLE lead_assignment_rules (
  id                  uuid PRIMARY KEY,
  organization_id     uuid     NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id          uuid     NOT NULL,
  source_id           uuid     NOT NULL,
  auto_assign         boolean  NOT NULL DEFAULT false,
  round_robin_cursor  integer  NOT NULL DEFAULT 0,
  UNIQUE (project_id, source_id),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (source_id, organization_id)  REFERENCES lead_sources (id, organization_id) ON DELETE CASCADE
);

CREATE TABLE lead_assignment_members (
  organization_id  uuid     NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  rule_id          uuid     NOT NULL,
  user_id          uuid     NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  position         smallint NOT NULL DEFAULT 0,
  PRIMARY KEY (rule_id, user_id),
  FOREIGN KEY (rule_id, organization_id) REFERENCES lead_assignment_rules (id, organization_id) ON DELETE CASCADE
);

-- A secret that lets one outside system send leads for one source into one project. Only the hash is stored.
CREATE TABLE intake_keys (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  source_id        uuid         NOT NULL,
  name             varchar(80)  NOT NULL,                  -- 'Instagram production'
  key_prefix       varchar(12)  NOT NULL,                  -- visible part, to identify a key
  key_hash         varchar(64)  NOT NULL UNIQUE,           -- sha256 of the 32 random byte key
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  last_used_at     timestamptz,
  revoked_at       timestamptz,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_intake_keys_project_source ON intake_keys (project_id, source_id);

-- Allocates readable per-organization lead numbers (LD-000123). Never reused, never derived from a count.
CREATE TABLE lead_counters (
  organization_id  uuid   PRIMARY KEY REFERENCES organizations (id) ON DELETE CASCADE,
  last_number      bigint NOT NULL DEFAULT 0
);

-- ---------------------------------------------------------------------------
-- Imports
-- ---------------------------------------------------------------------------

CREATE TABLE lead_imports (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  uploaded_by      uuid REFERENCES users (id) ON DELETE SET NULL,
  file_name        varchar(255) NOT NULL,
  source_id        uuid,                                   -- default source for rows that name none
  status           varchar(20)  NOT NULL
                   CHECK (status IN ('validated', 'completed', 'failed')),
  total_rows       integer      NOT NULL DEFAULT 0 CHECK (total_rows <= 5000),
  created_count    integer      NOT NULL DEFAULT 0,
  duplicate_count  integer      NOT NULL DEFAULT 0,
  error_count      integer      NOT NULL DEFAULT 0,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  completed_at     timestamptz,
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
  FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
);
CREATE INDEX ix_lead_imports_project ON lead_imports (project_id, created_at DESC);

CREATE TABLE lead_import_errors (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  import_id   uuid          NOT NULL REFERENCES lead_imports (id) ON DELETE CASCADE,
  row_number  integer       NOT NULL,
  field       varchar(60),
  message     varchar(300)  NOT NULL                       -- never contains the cell value (it may be personal data)
);
CREATE INDEX ix_lead_import_errors_import ON lead_import_errors (import_id, row_number);

-- ---------------------------------------------------------------------------
-- Leads
-- ---------------------------------------------------------------------------

-- One row per person per project. Never hard deleted: other records point at a lead. "Delete" is archived_at,
-- erasure is anonymised_at (personal fields blanked, row and counts kept).
CREATE TABLE leads (
  id                        uuid PRIMARY KEY,
  organization_id           uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id                uuid         NOT NULL,
  lead_number               bigint       NOT NULL,
  first_name                varchar(100) NOT NULL DEFAULT '',
  last_name                 varchar(100) NOT NULL DEFAULT '',
  email                     citext,                                   -- trimmed, lower-case
  country_code              varchar(6),
  phone_e164                varchar(20),                              -- normalised; used for duplicate detection
  secondary_phones          text[]       NOT NULL DEFAULT '{}',
  source_id                 uuid,                                     -- first touch; later arrivals go to lead_duplicates
  sub_source_id             uuid,
  campaign                  varchar(200),
  source_updated_at         timestamptz  NOT NULL DEFAULT now(),
  owner_id                  uuid REFERENCES users (id) ON DELETE SET NULL,
  assigned_at               timestamptz,
  created_by                uuid REFERENCES users (id) ON DELETE SET NULL,   -- NULL for import and intake
  created_via               varchar(10)  NOT NULL CHECK (created_via IN ('manual', 'import', 'intake')),
  import_id                 uuid,
  status                    varchar(30)  NOT NULL DEFAULT 'Not Contacted'
                            CHECK (status IN ('Not Contacted', 'Active', 'Interested', 'Requested Callback',
                                              'Junk/Invalid', 'Lost', 'Converted to Opportunity')),
  lost_reason               varchar(200),
  qualification_status      varchar(30)  NOT NULL DEFAULT 'Qualification Pending'
                            CHECK (qualification_status IN ('Qualification Pending', 'Qualified', 'Unqualified')),
  rating                    varchar(10)  CHECK (rating IN ('Cold', 'Warm', 'Hot', 'Hold', 'Booked')),
  labels                    text[]       NOT NULL DEFAULT '{}',
  description               text         NOT NULL DEFAULT '',
  referral_name             varchar(150),
  cp_accompanied_customer   varchar(150),
  ad_info                   jsonb        NOT NULL DEFAULT '{}'
                            CHECK (octet_length(ad_info::text) <= 8192),
  profile                   jsonb        NOT NULL DEFAULT '{}'
                            CHECK (octet_length(profile::text) <= 8192),
  age                       smallint     CHECK (age BETWEEN 0 AND 130),
  annual_income             varchar(40),
  company                   varchar(150),
  designation               varchar(150),
  activity_at               timestamptz  NOT NULL DEFAULT now(),
  next_follow_up_at         timestamptz,
  site_visit_count          integer      NOT NULL DEFAULT 0 CHECK (site_visit_count >= 0),
  re_engaged_count          integer      NOT NULL DEFAULT 0 CHECK (re_engaged_count >= 0),
  ivr_missed                boolean      NOT NULL DEFAULT false,
  email_replied             boolean      NOT NULL DEFAULT false,
  merged_into_id            uuid,                                     -- set on the lead that lost a manual merge
  archived_at               timestamptz,
  anonymized_at             timestamptz,
  version                   integer      NOT NULL DEFAULT 1,          -- optimistic concurrency for edits
  created_at                timestamptz  NOT NULL DEFAULT now(),
  updated_at                timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_leads_has_contact CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL),
  CONSTRAINT ck_leads_lost_reason CHECK (status <> 'Lost' OR lost_reason IS NOT NULL),
  UNIQUE (organization_id, lead_number),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id)     REFERENCES projects (id, organization_id),
  FOREIGN KEY (source_id, organization_id)      REFERENCES lead_sources (id, organization_id),
  FOREIGN KEY (sub_source_id, organization_id)  REFERENCES lead_sub_sources (id, organization_id),
  FOREIGN KEY (import_id, organization_id)      REFERENCES lead_imports (id, organization_id),
  FOREIGN KEY (merged_into_id, organization_id) REFERENCES leads (id, organization_id)
);

-- One lead per phone per project, enforced by the database. Two simultaneous arrivals of the same
-- number: one insert wins, the other takes the duplicate path (INSERT ... ON CONFLICT DO NOTHING).
CREATE UNIQUE INDEX uq_leads_phone
  ON leads (project_id, phone_e164)
  WHERE phone_e164 IS NOT NULL AND merged_into_id IS NULL AND anonymized_at IS NULL;
-- Email is only a soft match (a family can share one), so it is indexed but not unique.
CREATE INDEX ix_leads_email ON leads (project_id, email) WHERE email IS NOT NULL;
-- Lets a lead show "also enquired about another project" without a table scan.
CREATE INDEX ix_leads_phone_org ON leads (organization_id, phone_e164) WHERE phone_e164 IS NOT NULL;
CREATE INDEX ix_leads_secondary_phones ON leads USING gin (secondary_phones);
-- Keyset pagination order for the main list.
CREATE INDEX ix_leads_keyset ON leads (project_id, created_at DESC, id DESC);
CREATE INDEX ix_leads_owner_status ON leads (project_id, owner_id, status);
CREATE INDEX ix_leads_source_created ON leads (project_id, source_id, created_at);
CREATE INDEX ix_leads_follow_up ON leads (owner_id, next_follow_up_at)
  WHERE next_follow_up_at IS NOT NULL AND archived_at IS NULL;
CREATE INDEX ix_leads_import ON leads (import_id) WHERE import_id IS NOT NULL;
-- Name search.
CREATE INDEX ix_leads_name_trgm ON leads USING gin ((first_name || ' ' || last_name) gin_trgm_ops);

-- Favourites are per user, not a flag on the lead.
CREATE TABLE lead_favourites (
  organization_id  uuid        NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  user_id          uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  lead_id          uuid        NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, lead_id),
  FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id) ON DELETE CASCADE
);

-- Migration 0025: what the buyer can spend, in rupees. Segments filter on it ("budget above 1 Cr").
-- Not personal data, so anonymising a lead keeps it.
ALTER TABLE leads ADD COLUMN budget numeric(14, 2)
  CHECK (budget IS NULL OR (budget > 0 AND budget <= 10000000000));
CREATE INDEX ix_leads_budget ON leads (project_id, budget) WHERE budget IS NOT NULL;

-- Migration 0028: what the buyer is looking for. Lead filters and segments use all four.
-- Anonymising erases the city (where the person lives) and keeps the other three, like the budget.
ALTER TABLE leads
  ADD COLUMN property_types varchar(20)[] NOT NULL DEFAULT '{}'
    CHECK (property_types <@ ARRAY['1 BHK', '2 BHK', '3 BHK', '4 BHK', '5+ BHK', 'Villa', 'Plot',
                                   'Commercial']::varchar(20)[]),
  ADD COLUMN purchase_timeline varchar(12)
    CHECK (purchase_timeline IN ('immediate', '30_days', '90_days', '6_months', 'later')),
  ADD COLUMN city varchar(80),          -- where the buyer lives; trimmed, NULL when not known
  ADD COLUMN nri boolean NOT NULL DEFAULT false;

-- ---------------------------------------------------------------------------
-- Lists and segments (migration 0024): ways of grouping the same leads, never copies
-- ---------------------------------------------------------------------------

-- A static audience. Membership changes only when someone adds, imports or removes leads.
CREATE TABLE lead_lists (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             citext       NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
  category         varchar(20)  NOT NULL CHECK (category IN ('event', 'database', 'project',
                     'partner', 'sales', 'vip', 'import', 'referral', 'other')),
  description      varchar(500) NOT NULL DEFAULT '',
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  version          integer      NOT NULL DEFAULT 1,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),                     -- one "November Expo" per project, any case
  UNIQUE (id, project_id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- The primary key is the duplicate rule: a lead is in a list at most once. A merge moves the merged
-- lead's rows to the survivor (ON CONFLICT DO NOTHING) and deletes the rest.
CREATE TABLE lead_list_members (
  organization_id  uuid        NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid        NOT NULL,
  list_id          uuid        NOT NULL,
  lead_id          uuid        NOT NULL,
  added_by         uuid REFERENCES users (id) ON DELETE SET NULL,
  added_at         timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (list_id, lead_id),
  FOREIGN KEY (list_id, project_id, organization_id)
    REFERENCES lead_lists (id, project_id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (lead_id, project_id, organization_id)
    REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_lead_list_members_lead_id ON lead_list_members (lead_id);

-- A dynamic audience: rules (see SegmentRules in app/modules/leads/schemas.py), evaluated when read.
-- The rules are conditions combined by "match" (all/any), up to 5 one-level "groups" and an optional
-- "exclude" block (docs/LISTS_AND_SEGMENTS.md). Who matched is never stored here.
CREATE TABLE lead_segments (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             citext       NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
  description      varchar(500) NOT NULL DEFAULT '',
  rules            jsonb        NOT NULL
                     CHECK (jsonb_typeof(rules) = 'object' AND octet_length(rules::text) <= 8192),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  version          integer      NOT NULL DEFAULT 1,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, project_id, organization_id),       -- added by migration 0026, for campaign audiences
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Campaigns (migration 0026): planned and tracked; sending is outreach (docs/OUTREACH.md). See docs/CAMPAIGNS.md.
-- ---------------------------------------------------------------------------

CREATE TABLE lead_campaigns (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             citext       NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
  kind             varchar(12)  NOT NULL CHECK (kind IN ('engagement', 'acquisition')),
  status           varchar(12)  NOT NULL DEFAULT 'draft'
                     CHECK (status IN ('draft', 'scheduled', 'running', 'completed', 'cancelled')),
  objective        varchar(300) NOT NULL DEFAULT '',
  channels         varchar(20)[] NOT NULL,       -- 1 to 6 of whatsapp, email, sms, ai_calling, ...
  owner_id         uuid REFERENCES users (id) ON DELETE SET NULL,
  budget           numeric(14, 2),               -- planned, rupees
  start_date       date,
  end_date         date,                         -- not before start_date
  message          text         NOT NULL DEFAULT '',
  tracking_name    varchar(200),                 -- acquisition: the campaign name its leads arrive with
  tracking_key     varchar(200) GENERATED ALWAYS AS
                     (lower(regexp_replace(btrim(tracking_name), '\s+', ' ', 'g'))) STORED,
  skip_converted   boolean      NOT NULL DEFAULT true,
  skip_lost        boolean      NOT NULL DEFAULT true,
  sent             integer,                      -- recorded by hand
  delivered        integer,
  responded        integer,
  actual_spend     numeric(14, 2),
  started_at       timestamptz,
  completed_at     timestamptz,
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  version          integer      NOT NULL DEFAULT 1,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, project_id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- An engagement campaign's lists and segments, included or left out. One row per source and campaign.
CREATE TABLE lead_campaign_audiences (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organization_id  uuid    NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid    NOT NULL,
  campaign_id      uuid    NOT NULL,
  list_id          uuid,
  segment_id       uuid,
  include          boolean NOT NULL,
  CHECK (num_nonnulls(list_id, segment_id) = 1),
  FOREIGN KEY (campaign_id, project_id, organization_id)
    REFERENCES lead_campaigns (id, project_id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (list_id, project_id, organization_id)
    REFERENCES lead_lists (id, project_id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (segment_id, project_id, organization_id)
    REFERENCES lead_segments (id, project_id, organization_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX uq_lead_campaign_audiences_list
  ON lead_campaign_audiences (campaign_id, list_id) WHERE list_id IS NOT NULL;
CREATE UNIQUE INDEX uq_lead_campaign_audiences_segment
  ON lead_campaign_audiences (campaign_id, segment_id) WHERE segment_id IS NOT NULL;

-- The people a started engagement campaign reached, each once, with where the lead stood at the start.
CREATE TABLE lead_campaign_members (
  organization_id       uuid        NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id            uuid        NOT NULL,
  campaign_id           uuid        NOT NULL,
  lead_id               uuid        NOT NULL,
  status_at_start       varchar(30) NOT NULL,
  qualified_at_start    boolean     NOT NULL,
  site_visits_at_start  integer     NOT NULL,
  added_at              timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (campaign_id, lead_id),
  FOREIGN KEY (campaign_id, project_id, organization_id)
    REFERENCES lead_campaigns (id, project_id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (lead_id, project_id, organization_id)
    REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_lead_campaign_members_lead_id ON lead_campaign_members (lead_id);

-- ---------------------------------------------------------------------------
-- Lead scoring (migration 0029). See docs/LEAD_SCORING.md.
-- ---------------------------------------------------------------------------

-- How a project scores its leads: points per factor and where the High and Medium bands start. At most
-- one per project; without one the built-in defaults apply. The score itself is never stored: it is a
-- CASE expression built from these weights and worked out whenever leads are read.
CREATE TABLE lead_scoring_models (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL UNIQUE,
  weights          jsonb        NOT NULL               -- {"rating_hot": 30, ...}, each -50 to 50
                     CHECK (jsonb_typeof(weights) = 'object' AND octet_length(weights::text) <= 8192),
  high_from        smallint     NOT NULL DEFAULT 70,
  medium_from      smallint     NOT NULL DEFAULT 40,
  updated_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  version          integer      NOT NULL DEFAULT 1,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CHECK (medium_from > 0 AND medium_from < high_from AND high_from <= 100),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Duplicates, intake log, activity
-- ---------------------------------------------------------------------------

-- Every repeat arrival of a person already in `leads`: when, from which source and campaign, and how.
-- `possible` marks an email-only match that needs a human decision.
CREATE TABLE lead_duplicates (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  lead_id          uuid         NOT NULL,                  -- the lead that was kept
  source_id        uuid,
  sub_source_id    uuid,
  campaign         varchar(200),
  via              varchar(10)  NOT NULL CHECK (via IN ('manual', 'import', 'intake')),
  possible         boolean      NOT NULL DEFAULT false,
  other_lead_id    uuid,                                   -- for a possible duplicate: the other lead
  arrived_at       timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (lead_id, organization_id)       REFERENCES leads (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (other_lead_id, organization_id) REFERENCES leads (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (source_id, organization_id)     REFERENCES lead_sources (id, organization_id),
  FOREIGN KEY (sub_source_id, organization_id) REFERENCES lead_sub_sources (id, organization_id)
);
CREATE INDEX ix_lead_duplicates_lead ON lead_duplicates (lead_id, arrived_at DESC);

-- One row per call to the public intake endpoint, including rejected ones, so nothing is lost silently.
-- external_id makes a retried webhook a no-op. The payload is personal data: purged after the retention
-- period (default 90 days) by setting it to NULL; the row (outcome, time, lead reference) stays.
CREATE TABLE lead_intake_events (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  source_id        uuid         NOT NULL,
  intake_key_id    uuid,
  external_id      varchar(200),                           -- the platform's own id for the lead
  outcome          varchar(10)  NOT NULL CHECK (outcome IN ('created', 'duplicate', 'rejected')),
  lead_id          uuid,
  error            varchar(300),
  payload          jsonb        CHECK (octet_length(payload::text) <= 32768),
  received_at      timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
  FOREIGN KEY (source_id, organization_id)  REFERENCES lead_sources (id, organization_id),
  FOREIGN KEY (intake_key_id, organization_id) REFERENCES intake_keys (id, organization_id),
  FOREIGN KEY (lead_id, organization_id)    REFERENCES leads (id, organization_id)
);
-- The same external id from the same source into the same project is accepted once.
CREATE UNIQUE INDEX uq_lead_intake_external
  ON lead_intake_events (project_id, source_id, external_id)
  WHERE external_id IS NOT NULL AND outcome <> 'rejected';
CREATE INDEX ix_lead_intake_events_received ON lead_intake_events (received_at);
CREATE INDEX ix_lead_intake_events_source ON lead_intake_events (project_id, source_id, received_at DESC);

-- Notes, calls, status and owner changes, merges. Append-only.
CREATE TABLE lead_activities (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  lead_id          uuid         NOT NULL,
  type             varchar(20)  NOT NULL
                   CHECK (type IN ('note', 'call', 'follow_up', 'status_change', 'assignment',
                                   'source_change', 'duplicate', 'merge', 'import', 'archive', 'restore')),
  actor_id         uuid REFERENCES users (id) ON DELETE SET NULL,
  actor_label      varchar(150) NOT NULL,                  -- user name, 'intake:<source>' or 'import'; survives deletion
  detail           varchar(1000) NOT NULL DEFAULT '',      -- no phone numbers or emails here
  created_at       timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_lead_activities_lead ON lead_activities (lead_id, created_at DESC);

CREATE FUNCTION lead_activities_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'lead_activities is append-only';
END;
$$;
CREATE TRIGGER lead_activities_no_update_delete
  BEFORE UPDATE OR DELETE ON lead_activities
  FOR EACH ROW EXECUTE FUNCTION lead_activities_immutable();

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for every table
-- above that has an organization_id column. lead_import_errors follows its import.
--
-- Also needed in the auth schema: add 'Leads' to audit_log.category's CHECK list.
--
-- Also in migration 0009, beyond the tables above:
--   * the intake endpoint knows only the key it was sent, so intake_keys has a second policy,
--     intake_keys_hash_lookup, that exposes exactly the key whose hash is in `app.intake_hash`;
--   * lead_import_errors has no organization_id, so its policy follows its import;
--   * lead_intake_events.payload is stored with SQL NULL (not JSON null) once purged;
--   * existing "Project manager" roles get sales:view_all, assign, import, export and sources.
