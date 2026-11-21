-- Unit inventory (flats and parking): target database schema.
--
-- Reference for review (see docs/INVENTORY_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Depends on schema/auth.sql (organizations, users) and the existing `projects` table.
-- Prerequisite on projects (tenant link, needed for the composite foreign keys below). Migration 0006 added
-- projects.organization_id; migration 0008 adds the unique constraint:
--   ALTER TABLE projects ADD CONSTRAINT uq_projects_id_organization_id UNIQUE (id, organization_id);
--
-- Built in migration 0008. In the migration every id also has DEFAULT gen_random_uuid().
--
-- Tenant integrity: every table carries organization_id and every parent link is a composite
-- foreign key (parent_id, organization_id), so a row can never point at another organization's
-- parent, even if application code passes the wrong id.
-- Money is numeric(14,2) and areas numeric(10,2); never floating point.

-- ---------------------------------------------------------------------------
-- Structure
-- ---------------------------------------------------------------------------

CREATE TABLE towers (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(40)  NOT NULL,                  -- 'A', 'B', 'Tower 1'
  floors           smallint     NOT NULL CHECK (floors > 0),
  sort_order       smallint     NOT NULL DEFAULT 0,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_towers_organization_id ON towers (organization_id);

-- Data, not code: adding 4 BHK or Duplex needs no deploy.
CREATE TABLE unit_types (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(60)  NOT NULL,                  -- '2 BHK'
  bedrooms         smallint,
  sort_order       smallint     NOT NULL DEFAULT 0,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_unit_types_organization_id ON unit_types (organization_id);

-- ---------------------------------------------------------------------------
-- Units
-- ---------------------------------------------------------------------------

-- price = saleable_area * base_rate + floor_rise_amount + view_charge_amount (computed by the server).
-- status is changed only through the transition endpoints, never by a plain edit.
CREATE TABLE units (
  id                  uuid PRIMARY KEY,
  organization_id     uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id          uuid         NOT NULL,
  tower_id            uuid         NOT NULL,
  unit_type_id        uuid         NOT NULL,
  number              varchar(30)  NOT NULL,               -- display label, e.g. 'A-0502'
  floor               smallint     NOT NULL,
  position            smallint     NOT NULL CHECK (position > 0),   -- column on the floor, for the elevation grid
  facing              varchar(20)  NOT NULL
                      CHECK (facing IN ('North', 'South', 'East', 'West',
                                        'North-East', 'North-West', 'South-East', 'South-West')),
  view_label          varchar(40),                         -- 'Garden', 'Road'
  carpet_area         numeric(10,2) NOT NULL CHECK (carpet_area > 0),
  saleable_area       numeric(10,2) NOT NULL,
  base_rate           numeric(14,2) NOT NULL CHECK (base_rate >= 0),     -- per saleable sq ft
  floor_rise_amount   numeric(14,2) NOT NULL DEFAULT 0 CHECK (floor_rise_amount >= 0),   -- flat amount
  view_charge_amount  numeric(14,2) NOT NULL DEFAULT 0 CHECK (view_charge_amount >= 0),  -- flat amount
  status              varchar(20)  NOT NULL DEFAULT 'not_released'
                      CHECK (status IN ('not_released', 'open', 'hold', 'booked', 'registered')),
  status_changed_at   timestamptz  NOT NULL DEFAULT now(),
  version             integer      NOT NULL DEFAULT 1,     -- optimistic concurrency for edits
  created_at          timestamptz  NOT NULL DEFAULT now(),
  updated_at          timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_units_saleable_covers_carpet CHECK (saleable_area >= carpet_area),
  UNIQUE (project_id, number),
  UNIQUE (tower_id, floor, position),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id)   REFERENCES projects (id, organization_id),
  FOREIGN KEY (tower_id, organization_id)     REFERENCES towers (id, organization_id),
  FOREIGN KEY (unit_type_id, organization_id) REFERENCES unit_types (id, organization_id)
);
CREATE INDEX ix_units_project_status ON units (project_id, status);
CREATE INDEX ix_units_project_type ON units (project_id, unit_type_id);
CREATE INDEX ix_units_organization_id ON units (organization_id);
-- A booking reference on a unit is added by the booking migration, when bookings exist.

-- Append-only record of every status change: who, when, why.
CREATE TABLE unit_status_history (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  unit_id          uuid         NOT NULL,
  from_status      varchar(20)  NOT NULL,
  to_status        varchar(20)  NOT NULL,
  changed_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  changed_by_label varchar(150) NOT NULL,                  -- survives user deletion; 'system' for the expiry sweep
  reason           varchar(200),
  created_at       timestamptz  NOT NULL DEFAULT clock_timestamp(),  -- real time, so rows of one transaction keep their order
  FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_unit_status_history_unit ON unit_status_history (unit_id, created_at DESC);
CREATE INDEX ix_unit_status_history_organization_id ON unit_status_history (organization_id);

CREATE FUNCTION unit_status_history_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'unit_status_history is append-only';
END;
$$;
CREATE TRIGGER unit_status_history_no_update_delete
  BEFORE UPDATE OR DELETE ON unit_status_history
  FOR EACH ROW EXECUTE FUNCTION unit_status_history_immutable();

-- ---------------------------------------------------------------------------
-- Holds
-- ---------------------------------------------------------------------------

-- A hold keeps other sales executives off a unit while one person works the deal (default 48 hours).
-- A hold counts as expired once expires_at has passed, even before the sweep job writes released_at.
CREATE TABLE unit_holds (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  unit_id          uuid         NOT NULL,
  held_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  held_by_label    varchar(150) NOT NULL,
  lead_id          uuid,                                   -- FK to leads is added by the leads migration, when leads exist
  note             varchar(300),
  expires_at       timestamptz  NOT NULL,
  extended_at      timestamptz,                            -- a hold can be extended once, by a manager
  released_at      timestamptz,
  release_reason   varchar(20)
                   CHECK (release_reason IN ('released', 'expired', 'converted', 'replaced')),
  created_at       timestamptz  NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT ck_unit_holds_release_pair CHECK ((released_at IS NULL) = (release_reason IS NULL)),
  FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id) ON DELETE CASCADE
);
-- One active hold per unit, enforced by the database. Two people pressing Hold at once: one gets a conflict.
CREATE UNIQUE INDEX uq_unit_holds_one_active ON unit_holds (unit_id) WHERE released_at IS NULL;
CREATE INDEX ix_unit_holds_active_expiry ON unit_holds (expires_at) WHERE released_at IS NULL;
CREATE INDEX ix_unit_holds_held_by_active ON unit_holds (held_by) WHERE released_at IS NULL;
CREATE INDEX ix_unit_holds_organization_id ON unit_holds (organization_id);

-- ---------------------------------------------------------------------------
-- Parking
-- ---------------------------------------------------------------------------

CREATE TABLE parking_areas (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(60)  NOT NULL,                  -- 'Basement 1'
  sort_order       smallint     NOT NULL DEFAULT 0,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_parking_areas_organization_id ON parking_areas (organization_id);

-- allotted means linked to exactly one unit; free and separate_sale have no unit.
-- A unit may have several slots. A slot belongs to at most one unit.
CREATE TABLE parking_slots (
  id               uuid PRIMARY KEY,
  organization_id  uuid          NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  area_id          uuid          NOT NULL,
  bay_number       integer       NOT NULL CHECK (bay_number > 0),
  status           varchar(20)   NOT NULL DEFAULT 'free'
                   CHECK (status IN ('free', 'allotted', 'separate_sale')),
  unit_id          uuid,
  sale_price       numeric(14,2) CHECK (sale_price >= 0),   -- only for separate_sale
  version          integer       NOT NULL DEFAULT 1,
  created_at       timestamptz   NOT NULL DEFAULT now(),
  updated_at       timestamptz   NOT NULL DEFAULT now(),
  CONSTRAINT ck_parking_slots_status_link CHECK (
    (status = 'allotted' AND unit_id IS NOT NULL)
    OR (status IN ('free', 'separate_sale') AND unit_id IS NULL)
  ),
  CONSTRAINT ck_parking_slots_price CHECK (status = 'separate_sale' OR sale_price IS NULL),
  UNIQUE (area_id, bay_number),
  UNIQUE (id, organization_id),
  FOREIGN KEY (area_id, organization_id) REFERENCES parking_areas (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_parking_slots_unit_id ON parking_slots (unit_id) WHERE unit_id IS NOT NULL;
CREATE INDEX ix_parking_slots_organization_id ON parking_slots (organization_id);

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for:
-- towers, unit_types, units, unit_status_history, unit_holds, parking_areas, parking_slots.
--
-- Also done in migration 0008: 'Inventory' added to audit_log.category's CHECK list (see schema/auth.sql),
-- and the inventory:manage permission added to the code catalogue (Administrator holds every permission).
