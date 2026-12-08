# HRMS: schema changes and delivery stories (Spec B flow)

Audience: engineers, and the coding agents they hand stories to. Written against the code on `development`
(backend `1f4bbf8`, frontend `58f54af`, migration head **0056**). Planning document only: no code, schema or
config has been changed.

Sources: Spec A (`ConstructOS_HRMS_Spec_A.txt`) for HR, payroll, organisation and recruitment; Spec B
(`HRMS_COS.docx`) for daily labour attendance, muster rolls, contractors, roles and the Site Manager,
Contractor and Employee portals. **Where they conflict, Spec B wins** (decision by the product owner). The
gap analysis (`docs/gap-analysis-spec-A.md`) holds the evidence for what exists today.

Platform context: the product has many modules (the frontend catalog lists CRM, HRMS, Project management,
Procurement, Store and inventory, Finance, Dashboards and reports, WhatsApp and AI, Quality and safety,
Documents and drawings, Equipment and machinery). **Only CRM and HRMS are built.** Everything below that is
about modules must work for any module id, not just those two.

---

## 0. How to use this document

1. Read sections 1–3 once (decisions, current state, target model).
2. Work stories in the order of section 7. Each story names what it depends on.
3. Give an agent one story at a time, plus section 0.2 (rules) and the "Agent notes" in the story.

### 0.1 Definition of done (every story)

- Backend: `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest` all pass.
- Frontend (if touched): `npm run check` passes (format, lint, vitest coverage, build).
- Coverage stays at or above the CI gate (90% backend). New code ships with its own tests.
- API tests run in both modes the existing HRMS tests use: superuser and the restricted RLS role.
- No change to an applied migration. Schema changes only through a new Alembic migration.
- Commit messages carry the human author only: **no `Co-authored-by`, no "Generated with…"** (a commit-msg
  hook and CI reject them).
- Do not commit with `--no-verify`.

### 0.2 Rules the agent must follow (from `AGENTS.md` and the code)

- Module layout in `app/modules/hrms/`: `*_models.py`, `*_schemas.py`, `*_repository.py` (queries only),
  `*_service.py` (the only place that commits), `*_router.py` (HTTP only). Follow `ops_*` and `labour_safety_*`.
  Modules never import each other's internals; cross-module calls go through `interface.py`.
- Every table has `organization_id uuid NOT NULL`, a foreign key to `organizations(id) ON DELETE CASCADE`,
  `ENABLE` and `FORCE ROW LEVEL SECURITY`, and the policy
  `CREATE POLICY {table}_tenant USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())`.
  Link tables to parents with composite foreign keys `(parent_id, organization_id)` (see migration 0055).
- Primary keys are `uuid` (`UUIDPrimaryKeyMixin`), with `TimestampMixin` where the table is mutable.
  Timestamps are `timestamptz` (UTC). Money is `NUMERIC(14,2)` (never float). Counts of days are `NUMERIC(4,1)`.
- Inputs: Pydantic with `extra="forbid"` and explicit constraints. Lists are paginated with `PageQuery`
  (max 100). Errors are `AppError` subclasses (one envelope).
- Authorisation is server side: permission dependency on every route (`require_module_permission`), plus the
  scope rules in story SITE-3. The frontend only decides what to show.
- Migration file name: `YYYYMMDD_HHMM_NNNN_slug.py`, revision `NNNN`, `down_revision` the previous head. There
  must be exactly one head (`tests/test_migration_chain.py`) and models must match migrations
  (`tests/test_migrations.py`). Use `SET LOCAL row_security = off` for data copies inside a migration.
- Sensitive values use the AES-GCM helper pattern in `app/modules/owners/crypto.py` (encrypted value, key id,
  keyed hash for duplicates, last four), never logs, never returned unless the caller holds the reveal permission.
- Audit every state change with `record_audit` (`app/modules/auth/dependencies.py`), in the same transaction.

---

## 1. Decisions

Each decision has a default the stories assume. Items marked **DECISION NEEDED** must be confirmed by the
team before the stories that depend on them start.

| ID | Decision | Default assumed | Blocks |
|---|---|---|---|
| D1 | Contract worker model | **DECISION NEEDED.** Default: a dedicated `contractor_workers` table (not rows in `employees`) | WRK-*, ATT-*, MR-* |
| D2 | Contractor login | Optional. A contractor can have users (`contractor_users`); the Site Manager works without it | CTR-* |
| D3 | Moving existing HRMS memberships to new roles | **DECISION NEEDED.** Default: migration adds new roles only; a reviewed CLI dry run then maps people | ROLE-3 |
| D4 | Overtime limit a Site Manager may approve alone | **DECISION NEEDED.** Default: 4 hours per worker per day per work order; above that HR must verify | ATT-6 |
| D5 | Who sees wage rates | Only holders of `hrms:wage_rate_view`; Site Manager does not by default | ATT-1, WO-2 |
| D6 | Finance hand-off | **DECISION NEEDED.** Default: a `labour_cost_entries` table plus a read API now; posting into the Finance module later | INV-6 |
| D7 | Prevent overlapping hours across sites | PostgreSQL exclusion constraint with `btree_gist` (the repo already creates `citext`, so extensions are allowed). If not allowed in production, enforce in the service with an advisory lock | ATT-3 |
| D8 | Offline capture | Server side now: a client-generated `client_ref` makes create idempotent. The offline queue in the browser is story OFF-1 (later) | ATT-2, OFF-1 |
| D9 | Existing contractor deployments and headcount muster rolls | Deployments become work orders plus rates; legacy muster rolls are kept, read only, flagged `legacy_manual` | WO-5, MR-6 |
| D10 | Existing `employees` with `employment_type = contract` | Left as they are (corporate contract staff). No automatic move to workers | WRK-6 |
| D11 | Legal entity | Out of this release. Tenant stays the organization | — |
| D12 | Module switched off for a company | Block access, keep data; turning it on again restores everything | ENT-3 |
| D13 | Which permissions belong to which module | Today `crm` holds every non-`hrms:` permission (marketing, sales, inventory, finance, owners, partners). The registry carries a prefix list per module so future modules can carve theirs out without a schema change | ENT-1 |

---

## 2. Current state (baseline)

HRMS tables (27) from migrations 0049–0055; identity and scoped-access tables from 0056.

| Area | Table (columns that matter) | Notes |
|---|---|---|
| Employees | `employees` (employee_code, user_id, department_id, manager_id, full_name, email, phone, designation, employment_type, worker_kind, status, joined_on, exited_on, address, emergency_*, notes), `employee_projects`, `departments` | No bank, ID, medical, grade, cost centre |
| Attendance | `attendance_records` (employee_id, work_site_id, device_id, work_date, check_in_at, check_out_at, source, geo, corrected_by, corrected_at, corrected_reason) | A punch stretch per employee. Unique index `uq_attendance_one_open` allows one open record per employee. Keeps only the last correction |
| Biometric | `biometric_devices`, `biometric_enrolments`, `hrms_biometric_sync_batches` | Push API `POST /hrms/device/punches` |
| Sites | `work_sites` (project_id, geo, radius, qr_token) | No tower, floor, zone |
| Contract labour | `labour_contractors` (name, trade, contact_person, phone, registration_no, status), `contractor_deployments` (project, contractor, trade, daily_wage_rate, overtime_hourly_rate, dates), `muster_rolls` (deployment_id, work_date, headcount, overtime_hours, total_wage, notes, recorded_by) | Muster roll is a typed headcount: no worker lines, no status, no verification, no lock, no edit route |
| Shifts, rosters | `hrms_shifts`, `hrms_rosters` | Roster rows hold employee_code and name |
| Leave, timesheets | `hrms_leave_policies`, `hrms_leave_requests`, `hrms_timesheets` | |
| Payroll | `hrms_salary_structures`, `hrms_pay_runs`, `hrms_payslips` | Flat structure, LOP ÷ 30 hardcoded |
| Access | `organizations` (no module field), `roles`, `module_roles` (`module_id` is free text), `module_role_permissions`, `module_memberships`, `project_roles`, `project_memberships`, `organization_memberships` | Every new organization gets copies of all organization roles in **both** `crm` and `hrms` |
| Hard-coded module ids | `admin_router.py` (5× `Literal["crm","hrms"]`), `auth/repository.py:173`, `auth/router.py:95`, `auth/schemas.py:63`, role seeding loops in `auth/service.py` | Must become registry driven (ENT-1) |

---

## 3. Target flow and domain model

```
Site Manager records daily attendance (single or bulk)             [worker_attendance]
   └─ muster roll is generated from it, nothing re-typed            [muster_rolls + muster_roll_lines]
        └─ Site Manager submits → HR verifies → HR locks            [status machine]
             └─ wages from approved attendance + effective-dated rates   [wage_registers]
                  └─ contractor invoice reconciled to locked muster rolls [contractor_invoices]
                       └─ payment tracked → labour cost to Finance        [contractor_payments, labour_cost_entries]
```

Actors (Spec B section 1 and 10): **Site Manager** (and delegated **Site Supervisor**), **Contractor** (own workers
only, optional login), **HR**, **Employee**, **Admin**. Daily-wage workers have no login and no self check-in.

Rules the schema must make hard to break (Spec B section 9):

1. Only an authorised Site Manager or delegated supervisor records attendance, only for assigned projects and sites.
2. A worker needs an active project allocation before attendance can be recorded.
3. No duplicate attendance for a worker, shift and day, and no overlapping hours across sites.
4. Bulk marking and offline capture are supported (idempotent create).
5. Submitted attendance changes only through a correction workflow.
6. HR-approved attendance is locked against direct modification.
7. Wages use approved attendance and the rate effective on the date.
8. Invoices reconcile to approved (locked) muster rolls; a muster roll can be billed once.
9. Every attendance change keeps previous value, new value, reason, user and time.

### 3.1 Portal map (five portals; who builds what)

Today there is one shared HRMS workspace; every role sees the same pages filtered by permission. The target is five
portals. A portal here means a role-specific landing page and menu (ROLE-5) over the same backend module, not five
separate applications. The role decides which portal a person lands in.

| Portal | Roles | Stories that build it | First release? |
|---|---|---|---|
| 1. Admin | Company admin | ENT-1..5 (modules per company), ROLE-1..4 (roles and permissions), ROLE-5 (landing) | Yes |
| 2. HR | HR Manager, Payroll Officer | WRK-1..6 (workers and verification queue), WO-1..5 (work orders and rates), MR-3, MR-4, MR-6 (verify and lock muster rolls), WAGE-1, INV-1..6 (wages, invoices, payments), ROLE-5 (landing) | Yes (no dedicated epic; assembled from these stories) |
| 3. Site Manager | Site Manager, Site Supervisor | SITE-1..3 (sites and scope), ATT-1..8 (daily attendance), MR-1, MR-2 (generate and submit muster roll), WRK-4 (worker registration), INV-2 (invoice verification), ROLE-5 (landing) | Yes |
| 4. Employee | Staff | ESS-001..024 (later epic, table in section 8). First step: payslips and own-data endpoints | No (later) |
| 5. Labour Contractor | Contractor users | WRK-3 (contractor login), CTR-1..6, MR-5, INV-1 and INV-3 (invoice and payment status) | Yes |

Notes for the team lead:
- The Employee portal is not in the 50-story first release or the 178-day estimate. It is the ESS epic in section 8.
- The HR portal has no epic of its own. It is the sum of the stories above, so the lead should decide who owns its
  landing page and dashboard (ROLE-5 only covers navigation and landing).
- The Site Manager portal depends on SITE-3 (scope enforcement) before any Site Manager screen is safe to ship.
- The Contractor portal is last in the chain (needs MR-5, WRK-4/5, ATT-5, WO-1/3, WAGE-1).
- Suggested split for two developers: A takes Admin, HR and Contractor (E1, E2, E3, E4, then E8, E9). B takes Site
  Manager (E5, E6, E7).

---

## 4. Schema changes

All new tables follow section 0.2. Migration numbers assume head 0056; renumber if another migration lands first.
Order matters: each migration only depends on earlier ones. Each has a `downgrade()` that drops what it created.

### 4.0 Overview

| Migration | Purpose | New tables | Changed tables |
|---|---|---|---|
| 0057 | Module registry and company entitlement | `organization_modules` | `module_roles` (+key, is_default) |
| 0058 | Permission catalogue support and default HRMS roles | — | data only (new `module_roles` rows) |
| 0059 | Trades, contractors, workers | `trades`, `contractor_users`, `contractor_workers`, `contractor_worker_documents` | `labour_contractors` |
| 0060 | Work orders, rates, allocations | `contractor_work_orders`, `work_order_rates`, `worker_allocations` | `contractor_deployments` (legacy link) |
| 0061 | Site structure and activities | `site_locations`, `construction_activities`, `site_assignments` | — |
| 0062 | Daily worker attendance | `worker_attendance`, `worker_attendance_changes`, `attendance_correction_requests` | — |
| 0063 | Muster rolls | `muster_roll_lines` | `muster_rolls` |
| 0064 | Wages, invoices, payments, labour cost | `wage_registers`, `wage_register_lines`, `contractor_invoices`, `contractor_invoice_muster_rolls`, `contractor_payments`, `labour_cost_entries` | — |

### 4.1 Migration 0057: module registry and entitlement

The registry itself is **code** (like the permission catalogue), not data, so a new module needs no schema
change: `app/modules/auth/modules.py` defines `MODULES: dict[str, ModuleDef]` with `label`, `built`,
`permission_prefixes`, and default module roles. Only the per-company switch is data.

`organization_modules`

| Column | Type | Notes |
|---|---|---|
| organization_id | uuid | PK part, FK organizations, CASCADE |
| module_id | varchar(40) | PK part. **No CHECK list**: validated against the registry in code |
| status | varchar(20) | `active` or `suspended` (CHECK) |
| enabled_at | timestamptz | default now() |
| enabled_by | uuid null | support actor, informational |
| suspended_at | timestamptz null | |

RLS: tenant policy. Writes happen only through support routes (existing support context).
Backfill: every existing organization gets `crm` and `hrms` as `active` (they have both today). Unbuilt modules
get no rows.

`module_roles` gains `key varchar(60) NULL` (stable code such as `hr_manager`, survives renaming),
`is_default boolean NOT NULL DEFAULT false`, and a partial unique index on `(organization_id, module_id, key)
WHERE key IS NOT NULL`.

### 4.2 Migration 0058: default HRMS roles (data only)

Adds the new HRMS module roles for every organization where `hrms` is active. **Does not change any
`module_memberships`** (decision D3). Role keys and the permissions each holds are in section 6.
Old copied roles (`Project manager`, `Sales executive`, …) stay in place until ROLE-3 retires them.

### 4.3 Migration 0059: trades, contractors, workers

`trades`: id, organization_id, code, name, skill_category, standard_unit, status; unique `(organization_id, code)`.

`labour_contractors` (existing) gains: `contractor_code varchar(30)`, `company_name`, `contractor_type`,
`email`, `address`, `pan_enc/pan_key_id/pan_hash/pan_last4` (sensitive, per crypto helper), `gstin`,
`registration_valid_to date`, `bank_beneficiary`, `bank_name`, `bank_ifsc`, `bank_account_enc/key_id/last4`
(sensitive), `authorised_representative`, `escalation_contact`. Existing `trade` text stays (legacy); status gains
`blocked`. Unique `(organization_id, contractor_code)` where not null.

`contractor_users`: contractor_id, organization_id, account_id (FK accounts), `role` (`representative` or
`staff`), status, created_at; PK `(contractor_id, account_id)`. Lets a contractor have optional logins (D2).

`contractor_workers`

| Column | Type | Notes |
|---|---|---|
| id, organization_id, created_at, updated_at | | standard |
| worker_code | varchar(30) | auto-generated per organization (counter, like `employee_counters`), unique |
| contractor_id | uuid | composite FK to `labour_contractors` |
| full_name | varchar(150) | |
| photo_key | varchar(120) null | file storage key |
| date_of_birth, gender, mobile, language | | mobile unique per organization when present |
| id_type, id_number_enc, id_key_id, id_hash, id_last4 | | sensitive; `id_hash` unique per organization (same ID = same worker) |
| trade_id | uuid | FK `trades` |
| skill_level | varchar(30) | |
| experience_years | numeric(4,1) null | |
| statutory_uan, pf_no, esic_no | varchar null | optional |
| status | varchar(20) | `pending_verification`, `active`, `inactive`, `blocked`, `demobilised` (CHECK) |
| initiated_by | uuid null | Site Manager user who initiated |
| submitted_by_account | uuid null | contractor submitting details |
| verified_by, verified_at | | HR verification |
| biometric_user_code, qr_ref | varchar null | attendance source links |
| employee_id | uuid null | optional link if later converted |

`contractor_worker_documents`: worker_id, organization_id, document_type, document_number, issue_date,
expiry_date, file_key, verification_status (`pending`, `verified`, `rejected`), verified_by, verified_at.

### 4.4 Migration 0060: work orders, rates, allocations

`contractor_work_orders`: id, organization_id, contractor_id, project_id, `work_order_no` (unique per
organization), package, scope, authorised_manpower int, start_date, end_date, `max_overtime_hours_per_day
numeric(4,1) NOT NULL DEFAULT 4` (D4), status (`draft`, `active`, `closed`).

`work_order_rates` (effective dated): id, organization_id, work_order_id, trade_id, skill_level, `daily_rate`
numeric(14,2), `overtime_rate` numeric(14,2), effective_from date, effective_to date null. CHECK
`effective_to IS NULL OR effective_to >= effective_from`. Exclusion constraint (needs `btree_gist`) so two
rates for the same `(work_order_id, trade_id, skill_level)` cannot overlap in time.

`worker_allocations`: id, organization_id, worker_id, project_id, work_site_id null, work_order_id, shift_id null,
supervisor_user_id null, start_date, end_date null, status (`active`, `ended`). Exclusion constraint:
no two **active** allocations for the same worker with overlapping date ranges.

`contractor_deployments` (existing) gains `work_order_id uuid NULL` and is kept read only.
Backfill (D9): per deployment create a work order `LEGACY-<8 chars of id>` and one rate row from
`daily_wage_rate` and `overtime_hourly_rate`, effective from `start_date`.

### 4.5 Migration 0061: site structure, activities, site assignments

`site_locations`: id, organization_id, work_site_id, `tower`, `floor`, `zone` (all nullable text, at least one
set), unique `(work_site_id, tower, floor, zone)`. Feeds the tower/floor/zone dropdowns.

`construction_activities`: id, organization_id, project_id, code, name, `wbs_ref` varchar null, uom, parent_id
null, status; unique `(project_id, code)`.

`site_assignments` (who may record where):

| Column | Notes |
|---|---|
| id, organization_id, created_at | |
| account_id | FK accounts (the Site Manager or supervisor) |
| project_id | FK projects |
| work_site_id | null means all sites in the project |
| role | `site_manager` or `site_supervisor` (CHECK) |
| delegated_by_account | null for a direct assignment; set when a manager delegates |
| valid_from, valid_to | date; `valid_to` null = open |
| status | `active` or `revoked` |

Partial unique index on `(account_id, project_id, coalesce(work_site_id, nil uuid), role) WHERE status = 'active'`.

### 4.6 Migration 0062: daily worker attendance

`worker_attendance`: one row per worker, shift and day.

| Column | Type | Notes |
|---|---|---|
| id, organization_id, created_at, updated_at | | |
| attendance_code | varchar(30) | auto-generated, unique per organization |
| work_date | date | |
| project_id, work_site_id | uuid | composite FKs |
| location_id | uuid null | `site_locations` |
| contractor_id, work_order_id | uuid | work order conditional |
| worker_id | uuid | `contractor_workers` |
| trade_id | uuid | copied from worker at record time |
| activity_id | uuid null | `construction_activities` |
| shift_id | uuid | `hrms_shifts` |
| status | varchar(12) | `present`, `absent`, `half_day` (CHECK) |
| check_in_at, check_out_at | timestamptz null | required when present or half day and source is not manual-only |
| break_minutes | int null | |
| regular_hours, overtime_hours | numeric(5,2) | calculated; overtime ≥ 0 |
| payable_days | numeric(3,1) | 1, 0.5 or 0 |
| daily_rate, overtime_rate, total_wage | numeric(14,2) null | **snapshot** of the rate effective on `work_date`; visible only with `hrms:wage_rate_view` |
| source | varchar(12) | `manual`, `biometric`, `qr` (CHECK) |
| remarks | text null | |
| evidence_key | varchar(120) null | attachment |
| recorded_by | uuid | user; automatic |
| recorded_at | timestamptz | automatic |
| client_ref | uuid null | idempotency key for offline create (D8); unique per organization when present |
| state | varchar(16) | `recorded`, `submitted`, `hr_verified`, `locked` (CHECK) |
| muster_roll_id | uuid null | set when included in a muster roll |
| verified_by, verified_at, locked_at | | |

Constraints and indexes:
- Unique `(organization_id, worker_id, work_date, shift_id)` (no duplicates).
- Exclusion constraint over `tstzrange(check_in_at, check_out_at)` per `worker_id` where both are not null
  (D7): no overlapping hours across sites.
- Locked rows cannot be changed: a trigger `worker_attendance_locked_guard` raises when `state = 'locked'` and
  any column other than `updated_at` changes (second line of defence behind the service).
- Index `(organization_id, work_date)`, `(project_id, work_date)`, `(contractor_id, work_date)`, `(worker_id, work_date)`.

`worker_attendance_changes` (append only): id, organization_id, attendance_id, `field`, `previous_value` text,
`new_value` text, `reason` text NOT NULL, changed_by, changed_at, correction_request_id null. No UPDATE or DELETE
grant for the app role; a trigger rejects both.

`attendance_correction_requests`: id, organization_id, `target_attendance_id uuid null`, `target_record_id uuid null`
(existing `attendance_records`, for the employee regularisation reuse; CHECK exactly one is set), `raised_by`
user, `raised_as` (`site_manager`, `contractor_dispute`, `employee`), `proposed_changes jsonb`, reason NOT NULL,
evidence_key, status (`pending`, `approved`, `rejected`), decided_by, decided_at, decision_note.

### 4.7 Migration 0063: muster rolls

`muster_rolls` (existing) is extended, not replaced, so legacy rows survive:
new nullable columns `contractor_id`, `work_order_id`, `project_id` (exists), `shift_id`, `status`
(`draft`, `submitted`, `hr_verified`, `locked`, `returned`), `generated_at`, `submitted_by`, `submitted_at`,
`verified_by`, `verified_at`, `locked_by`, `locked_at`, `return_reason`, `worker_count`, `present_count`,
`absent_count`, `half_day_count`, `regular_hours`, `total_overtime_hours`, `regular_wages`, `overtime_wages`,
`total_wages`, `source` (`generated` or `legacy_manual`), `version int default 1`.
Legacy rows (D9) are set to `source = 'legacy_manual'`, `status = 'locked'`. The old unique index on
`(deployment_id, work_date)` becomes partial `WHERE source = 'legacy_manual'`; new unique
`(contractor_id, work_order_id, work_date, shift_id) WHERE source = 'generated'`. `headcount` and `deployment_id`
become nullable.

`muster_roll_lines`: id, organization_id, muster_roll_id, attendance_id (unique), worker_id, worker_code, worker_name,
trade_name, activity_name, status, payable_days, check_in_at, check_out_at, regular_hours, overtime_hours,
daily_rate, overtime_rate, regular_amount, overtime_amount, total_amount. A **snapshot at generation**: later
master-data edits do not change a generated roll.

### 4.8 Migration 0064: wages, invoices, payments, labour cost

- `wage_registers`: id, organization_id, contractor_id, project_id, period_start, period_end, status (`draft`,
  `approved`, `paid`), approved_by/at. `wage_register_lines`: register_id, worker_id, approved_days, approved_hours,
  overtime_hours, daily_rate, gross_wages, overtime_amount, `lawful_deductions`, net_wages. Built only from
  **locked** muster rolls.
- `contractor_invoices`: id, organization_id, `invoice_no` (unique per contractor), contractor_id, work_order_id,
  period_start, period_end, amount, tax, retention, deductions, net_amount, status (`submitted`, `manpower_verified`,
  `records_verified`, `approved`, `rejected`, `paid`), submitted_by_account, verified_manpower_by, verified_records_by,
  documents (file keys).
- `contractor_invoice_muster_rolls`: invoice_id, muster_roll_id; **unique on `muster_roll_id`** (billed once).
- `contractor_payments`: id, organization_id, invoice_id, amount, paid_on, mode, reference, status.
- `labour_cost_entries`: id, organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages,
  overtime_wages, total, `finance_ref` null, `posted_at` null (D6).

---

## 5. Rollout and migration safety

1. **Backup first** (`deploy/backup.sh`); the deploy workflow runs migrations before the API restarts and
   migrations only move forward (rollback restores code, not schema).
2. Ship in expand-then-contract order: migrations 0057–0064 are additive (new tables, nullable columns). The
   only data rewrites are the entitlement backfill, the legacy muster roll flagging and the deployment-to-work-order copy.
3. Run each migration on a copy of production data first; compare row counts before and after.
4. Release backend first, then frontend. Frontend changes must tolerate a backend without the new endpoints
   (the module-access hotfix already shows why).
5. Gate new HRMS features by entitlement and by the new permissions so nothing appears for companies or roles
   that should not have it.
6. Retire old copied HRMS roles only after ROLE-3 has mapped every membership.

---

## 6. Permission catalogue and role matrix (from Spec B section 1)

New keys are added to `_MODULE_ACTIONS["hrms"]` in `app/modules/auth/permissions.py` (the ten existing keys stay
for compatibility): `worker_initiate`, `worker_submit`, `worker_verify`, `allocation_manage`, `attendance_record`,
`attendance_bulk`, `attendance_audit`, `attendance_view_own`, `overtime_approve`, `overtime_verify`,
`correction_initiate`, `correction_dispute`, `correction_approve`, `muster_generate`, `muster_view`,
`muster_verify`, `muster_lock`, `wage_view`, `wage_rate_view`, `wage_manage`, `invoice_submit`,
`invoice_verify_manpower`, `invoice_verify_records`, `payment_track`, `payment_coordinate`, `sensitive_view`,
`sensitive_reveal`. Frontend mirrors them in `src/modules/admin/config.ts`.

| Spec B function | Site Manager | Contractor | HR | Admin |
|---|---|---|---|---|
| Worker registration | initiate | submit details | verify | configure |
| Project allocation | manage | view | monitor | configure |
| Daily attendance | record and manage | view own workers | audit | configure |
| Bulk attendance | manage | none | audit | configure |
| Overtime | record, approve within limit | view | verify | configure |
| Muster roll | generate, submit | view | verify, lock | configure |
| Attendance correction | initiate | raise dispute | approve | audit |
| Daily wage calculation | view if authorised | view | manage | configure |
| Contractor billing | verify manpower | submit invoice | verify records | configure |
| Payment processing | none | track | coordinate with Finance | audit |

Default HRMS roles (keys): `hr_manager`, `payroll_officer`, `site_manager`, `site_supervisor`, `contractor`,
`employee`. Organization **Administrator** keeps every permission. Role-to-permission lists live in
`app/modules/auth/modules.py` (the registry) and are reviewed in ROLE-1.

---

## 7. User stories

Order of delivery: **E1 → E2 → E3 → E4 → E5 → E6 → E7 → E8 → E9**, then the later epics in section 8. Within an
epic, follow the ids. Story estimates are for one developer.

Common acceptance for every story (do not repeat in each): API tests in superuser and restricted modes, permission
denied returns 403, another organization's ids return 404, state changes are audited, lint/mypy/pytest or
`npm run check` pass.

---

### E1. Module registry and company entitlement

#### ENT-1: Module registry in code (3 days)
**As** a platform engineer **I want** one registry of modules **so that** adding a module later needs no schema change
and no hard-coded `crm`/`hrms` lists.
- **Depends on:** none.
- **Backend:** add `app/modules/auth/modules.py` with `ModuleDef(id, label, built, permission_prefixes,
  default_roles)` for all eleven catalog modules (`crm`, `hrms` built; the rest `built=False`). Replace every
  hard-coded tuple or Literal: `admin_router.py` (5), `auth/repository.py:173`, `auth/router.py:95`,
  `auth/schemas.py:63`, role seeding in `auth/service.py` (`create_organization`, `create_user`,
  `_module_permissions`). `module_id` path and query values are validated with a helper `module_id_or_404`
  against the registry. Keep behaviour for `crm` and `hrms` identical (D13).
- **Frontend:** `MODULE_IDS` in `src/shared/auth/session.ts` stops being a two-item list: accept any id the server
  sends that is in the shared catalog; unknown ids are dropped (as today). Source of truth for labels stays the
  frontend `MODULE_CATALOG` (`src/modules/overview/data.ts`).
- **Acceptance:** all existing tests pass unchanged; `GET /admin/module-roles?module_id=procurement` returns 404 while
  `module_id=crm` works; adding a registry entry with `built=False` changes no database schema; no remaining
  `"crm", "hrms"` literal in `app/modules/auth` (verify with a test that greps the package).
- **Agent notes:** no behaviour change for existing users is the goal. Do not rename ids.

#### ENT-2: Entitlement storage and backfill (3 days)
**As** a support engineer **I want** each company to have a list of modules it has **so that** we can sell HRMS only,
CRM only or both.
- **Depends on:** ENT-1.
- **Schema:** migration 0057 (section 4.1): `organization_modules`, `module_roles.key/is_default`.
- **Backend:** `AuthRepository` methods `list_enabled_modules(org)`, `is_module_enabled(org, module)`;
  `IdentityService.create_organization(name, context, modules=...)` takes the module ids and creates module roles
  only for enabled modules; `app/cli.py` seed and `app/modules/auth/support.py` create-organization accept `modules`
  (default `["crm", "hrms"]` to keep current behaviour).
- **Acceptance:** after the migration every existing organization has `crm` and `hrms` active; creating an
  organization with `modules=["hrms"]` creates HRMS roles and no CRM roles; an unknown module id is rejected with 422;
  `uv run alembic upgrade head` then `downgrade -1` round trips (`tests/test_migrations.py`).

#### ENT-3: Enforce entitlement on the server (5 days)
**As** a company that bought only HRMS **I want** CRM to be unavailable **so that** nobody can open what we do not have.
- **Depends on:** ENT-2.
- **Backend:** `require_module_permission` (auth/dependencies.py) checks the company has the module active
  **before** the member check (403 `module_not_enabled`). `GET /auth/me` returns `modules` = modules the company
  has **and** the person has an active membership in. `POST /admin/invitations` rejects a module target the company
  does not have. `/admin/modules/{id}/members` and `/admin/module-roles` return 404 for a module the company
  does not have. Per-request lookup is cached on the request (no extra query per route). Suspended entitlement
  blocks access but keeps data (D12).
- **Acceptance:** an HRMS-only organization: every `/crm`-backed route (leads, sales, marketing, inventory,
  finance, owners, partners, analytics, automations) returns 403 for every user, including the Administrator;
  HRMS routes work; `/auth/me.modules == ["hrms"]`; re-enabling CRM restores access with no data loss; existing
  organizations behave exactly as before.
- **Tests:** a parametrised test over every router that uses `require_module_permission`.

#### ENT-4: Support route to change a company's modules (2 days)
**As** support **I want** to enable or suspend a module for a company **so that** upgrades need no developer.
- **Depends on:** ENT-2.
- **Backend:** support-only routes in `auth/support.py` (same auth as organization creation): enable, suspend,
  list. Enabling creates the module's default roles (idempotent). Audited with category "Organization".
- **Acceptance:** enabling HRMS for a CRM-only company creates the HRMS default roles once; enabling twice creates
  no duplicates; suspending blocks that company's users on their next request.

#### ENT-5: Frontend: show only what the company has (4 days)
**As** a user of an HRMS-only company **I want** to see only HRMS **so that** the app is not cluttered with products we did not buy.
- **Depends on:** ENT-3.
- **Frontend:** `OverviewPage.tsx` and `ModuleCard.tsx` show modules the company does not have as hidden (or
  "Not in your plan" for admins), not "Module off"; `ModuleSwitcher.tsx` and `src/modules/admin/access/ModuleAccessPage.tsx`
  list only entitled built modules; `defaultLandingPath` in `src/shared/auth/access.ts` lands an HRMS-only user on
  `/hrms/dashboard`; the Roles and Invite screens list only entitled modules.
- **Acceptance (vitest):** with `modules: ["hrms"]` the CRM card, switcher entry and route are absent and
  `/crm/*` redirects to `/hrms/dashboard`; with both modules nothing changes; no "Module off" appears for a module
  the company does not have.

---

### E2. HRMS roles and permissions

#### ROLE-1: Permission verbs and default HRMS roles in code (4 days)
**As** an admin **I want** HRMS roles that match how a construction company works **so that** I give HR, Site
Managers and Contractors the right access.
- **Depends on:** ENT-1.
- **Backend:** add the section 6 permission keys to `_MODULE_ACTIONS["hrms"]` and `ALL_PERMISSIONS`; define default
  roles `hr_manager`, `payroll_officer`, `site_manager`, `site_supervisor`, `contractor`, `employee` with explicit
  permission sets in the registry; Administrator keeps all. `unknown_permissions` must still reject typos.
  Frontend `src/modules/admin/config.ts` mirrors keys.
- **Acceptance:** a test per role asserts its exact permission set against the section 6 matrix; `hrms:wage_rate_view`
  is held by HR Manager and Payroll Officer only; the ten old keys still exist.

#### ROLE-2: Seed the new roles (migration 0058) (3 days)
- **Depends on:** ROLE-1, ENT-2.
- **Backend:** migration 0058 inserts the six default roles (with `key`, `is_default = true`) and their permissions for
  each organization where `hrms` is active; `create_organization` and ENT-4 seed them for new organizations.
  Idempotent: re-running adds nothing.
- **Acceptance:** after upgrade each HRMS organization has the six roles; no `module_memberships` row changed; the
  Module access page lists the new roles through `GET /admin/module-roles?module_id=hrms` without frontend changes.

#### ROLE-3: Map existing HRMS memberships safely (3 days)
**As** an admin **I want** existing people moved to the right new role **so that** nobody loses or gains access by accident.
- **Depends on:** ROLE-2, decision D3.
- **Backend:** CLI `app/cli.py` command `hrms-roles-map` with `--dry-run` (default) printing a table of
  user, current HRMS role, proposed role, permissions lost, permissions gained; `--apply --file approved.csv`
  applies only the approved rows. Never runs automatically. Each change audited.
- **Acceptance:** dry run changes nothing; apply changes only rows in the file; a user whose proposed role would
  remove a permission is flagged, not changed, unless listed; re-running is safe.

#### ROLE-4: Stop copying organization roles into HRMS (2 days)
- **Depends on:** ROLE-2.
- **Backend:** `create_user` no longer creates HRMS membership from the organization role name; HRMS access is
  explicit (invitation with `module_role_id`, or Module access). Seed command and demo data updated.
- **Acceptance:** a new user with organization role Viewer has **no** HRMS membership until granted; existing
  memberships untouched; `tests/test_scoped_access.py` and admin tests updated accordingly.

#### ROLE-5: Frontend navigation and landing per HRMS role (4 days)
- **Depends on:** ROLE-1.
- **Frontend:** `src/shared/layout/navigation.ts` (`hrmsItems`) uses the new permissions; `defaultLandingPath`
  chooses: Site Manager → site dashboard, Contractor → contractor dashboard, Employee → My space, HR → HR dashboard.
  `HrmsModule.tsx` redirects a user without access to a page they can open.
- **Acceptance (vitest):** each role sees only its nav items and lands on its home; deep links to forbidden pages
  redirect.

---

### E3. Trades, contractors and workers

#### WRK-1: Trades master (3 days)
**As** HR **I want** a list of trades **so that** workers and rates use consistent trades.
- **Depends on:** migration 0059.
- **Backend:** `trades` model/repo/service/router (`GET/POST/PATCH /hrms/trades`), permission `hrms:manage` to write,
  `hrms:view` to read. Unique code per organization.
- **Frontend:** a Trades panel in the HRMS settings area (reuse `DepartmentsPage.tsx` patterns).
- **Acceptance:** duplicate code returns 409; archived trades stay on existing workers but cannot be chosen for new ones.

#### WRK-2: Contractor master expansion (4 days)
- **Depends on:** WRK-1.
- **Backend:** extend `labour_contractors` model, schemas and `labour_safety_*` code with the section 4.3 fields;
  sensitive PAN and bank account are encrypted, shown masked (`last4`), revealed only with `hrms:sensitive_reveal`
  and each reveal audited. `POST/PATCH /hrms/labour/contractors` accept the new fields.
- **Frontend:** `LabourPage.tsx` contractor form and detail view gain the new sections.
- **Acceptance:** bank account and PAN never appear in list responses or logs; a reveal without permission is 403; a
  duplicate `contractor_code` is 409; existing contractors still load.

#### WRK-3: Contractor users (optional login) (3 days)
- **Depends on:** ROLE-2, WRK-2.
- **Backend:** `contractor_users` link; invite a contractor user through the existing invitation flow with module
  `hrms` and role `contractor` **and** a contractor id (new field on the invitation target); on accept, create the link.
  New dependency `current_contractor` resolving the contractor(s) of the signed-in account.
- **Acceptance:** a contractor user can only ever resolve their own contractor; an account linked to two contractors
  sees both; revoking the link removes access immediately.

#### WRK-4: Worker registration, verification (6 days)
**As** a Site Manager **I want** to start a worker's registration **so that** the contractor can complete it and HR can verify.
- **Depends on:** WRK-1, WRK-2, ROLE-1.
- **Backend:** `contractor_workers` and documents (migration 0059). Endpoints:
  `POST /hrms/workers` (Site Manager `worker_initiate` creates a stub with name, contractor, trade),
  `PATCH /hrms/workers/{id}` (contractor `worker_submit` fills details for their own workers, Site Manager can
  edit stubs), `POST /hrms/workers/{id}/verify` and `/reject` (`worker_verify`, HR), `GET /hrms/workers`
  (scoped, section 7 SITE-3). Worker code auto-generated per organization. ID number encrypted, duplicates by keyed
  hash return 409. Status machine: `pending_verification` → `active` | `blocked`; `active` ↔ `inactive`;
  → `demobilised`.
- **Frontend:** Site Manager "Worker Registration" screen and HR verification queue under `src/modules/hrms/`.
- **Acceptance:** attendance cannot be recorded for a worker who is not `active` (checked in ATT-3); only the
  worker's own contractor can edit submitted details; HR verification stores who and when; a duplicate ID number
  is rejected without echoing the number.

#### WRK-5: Worker documents and compliance status (3 days)
- **Depends on:** WRK-4.
- **Backend:** `contractor_worker_documents` CRUD with expiry; computed `compliance_status` (`ok`, `expiring`,
  `expired`, `missing`) on worker responses; list filter by status.
- **Acceptance:** a worker with an expired mandatory document shows `expired`; documents are file keys, never raw URLs.

#### WRK-6: Optional importer for existing contract employees (2 days, only if D10 says yes)
- **Backend:** CLI `hrms-import-contract-workers --dry-run` lists `employees` with `employment_type='contract'` and
  proposes workers; `--apply` creates them with a link in `contractor_workers.employee_id`. Never automatic.

---

### E4. Work orders, rates and allocations

#### WO-1: Work orders (4 days)
- **Depends on:** WRK-2, migration 0060.
- **Backend:** `contractor_work_orders` CRUD (`hrms:allocation_manage` or HR `hrms:manage`); `work_order_no`
  unique; balance = authorised manpower − active allocations.
- **Frontend:** Work orders tab on `LabourPage.tsx`.
- **Acceptance:** closing a work order with active allocations returns 409; balance is correct.

#### WO-2: Effective-dated wage rates (4 days)
- **Depends on:** WO-1, WRK-1.
- **Backend:** `work_order_rates` CRUD; exclusion constraint for overlaps returns 409 with a clear message; helper
  `rate_for(work_order, trade, skill, date)` in the repository, used by attendance. Rates readable only with
  `hrms:wage_rate_view` (D5): other roles get the field omitted, not zero.
- **Acceptance:** two overlapping ranges are rejected; a date between ranges returns "no rate" and attendance
  recording for it fails with 422 and a message; a Site Manager without `wage_rate_view` never receives a rate.

#### WO-3: Worker allocation (4 days)
- **Depends on:** WRK-4, WO-1.
- **Backend:** `worker_allocations` endpoints: allocate, end, list. Allocating checks the worker is `active`, the work
  order is `active`, the manager is assigned to the project (SITE-3), and no overlapping active allocation exists
  (409). `GET /hrms/workers/{id}/allocation?date=` used by attendance.
- **Frontend:** "Workforce deployment" screen (SITE-ATT-011).
- **Acceptance:** attendance later fails (422) for a worker with no active allocation on the date.

#### WO-4: Allocation inside a work order's authorised manpower (2 days)
- **Depends on:** WO-3.
- **Backend:** allocating beyond authorised manpower returns 409 unless `override_reason` is given by HR.
- **Acceptance:** limit enforced; override is audited with its reason.

#### WO-5: Convert legacy deployments (2 days)
- **Depends on:** WO-2.
- **Backend:** verify the 0060 backfill (section 4.4); `GET /hrms/labour/deployments` stays read only and returns
  its `work_order_id`.
- **Acceptance:** row counts: deployments = legacy work orders = rate rows; no legacy data lost; new deployments
  cannot be created (`POST /hrms/labour/deployments` returns 410 with a pointer to work orders).

---

### E5. Site structure and scope

#### SITE-1: Locations and activities (3 days)
- **Depends on:** migration 0061.
- **Backend:** `site_locations` (tower, floor, zone) under a work site and `construction_activities` under a project
  (`GET/POST/PATCH`, `hrms:allocation_manage` or `hrms:manage`).
- **Frontend:** location and activity managers inside the Site configuration area (`SitesPanel.tsx`).
- **Acceptance:** unique constraints give 409; activities can be nested by `parent_id` without loops.

#### SITE-2: Site assignments and delegation (4 days)
**As** HR **I want** to assign a Site Manager to projects and sites **so that** they can only act there; **and** a
manager can delegate to a supervisor.
- **Depends on:** SITE-1, ROLE-2.
- **Backend:** `site_assignments` endpoints: assign (HR), delegate (a Site Manager may create `site_supervisor`
  assignments only inside their own scope and only until their own `valid_to`), revoke, list mine.
- **Acceptance:** a supervisor can never be granted more than the manager holds; revoking the manager revokes their
  delegations; expired assignments stop granting access.

#### SITE-3: Scope enforcement at API and query level (6 days)
**As** the business **I want** attendance and worker data limited by site and contractor **so that** UI hiding is not the only protection.
- **Depends on:** SITE-2, WRK-3.
- **Backend:** one reusable scope layer in `app/modules/hrms/scope.py`: `visible_projects(ctx)`,
  `visible_sites(ctx)`, `visible_contractors(ctx)`. Repository list and get functions for workers, allocations,
  attendance, muster rolls, invoices take the scope as a filter in the **query** (not after fetching). HR Manager
  and Administrator are unscoped; Site Manager/Supervisor by `site_assignments`; Contractor by `contractor_users`.
  Fix the existing over-broad reads (`GET /hrms/attendance/records`, `/attendance/daily`, `/timesheets`) so they use it.
- **Acceptance:** a Site Manager sees nothing from another project even with a guessed id (404); a contractor sees
  only their own workers; HR sees all; a test matrix per role and per endpoint; `hrms:view` alone no longer
  lists every attendance record.

---

### E6. Site Manager attendance

#### ATT-1: Record one worker's daily attendance (6 days)
**As** a Site Manager **I want** to mark a worker present, absent or half-day for a day **so that** the day is on record.
- **Depends on:** WO-2, WO-3, SITE-3, SITE-1, migration 0062.
- **Backend:** `POST /hrms/site-attendance` (`hrms:attendance_record`). Request: date, project, site, optional
  location and activity, contractor, work order, worker, shift, status, optional times, break, overtime, source,
  remarks, `client_ref`. The service: loads worker, checks allocation (WO-3), resolves the rate for the date
  (WO-2) and **snapshots** rate and wage, computes regular hours and payable days from shift rules, sets `state =
  'recorded'`, `recorded_by`, `recorded_at`. Rate fields are returned only to holders of `hrms:wage_rate_view`.
  `GET /hrms/site-attendance` (filters: date, project, contractor, trade, activity), `GET /{id}`.
- **Frontend:** SITE-ATT-001 "Daily contractor attendance" in `src/modules/hrms/` with the Spec B field set
  (auto-populated worker, trade, skill; conditional tower, floor, zone, work order, WBS).
- **Acceptance:** present with times computes regular hours and payable days; half-day gives 0.5; absent gives 0 and no
  wage; missing allocation or rate returns 422 with the reason; recorded_by is always the caller; a response to a
  Site Manager without `wage_rate_view` has no rate fields.

#### ATT-2: Bulk attendance and idempotent offline create (5 days)
- **Depends on:** ATT-1.
- **Backend:** `POST /hrms/site-attendance/bulk` takes a shared header (date, project, site, contractor, work order,
  shift, activity) and up to 200 worker lines; returns per-line results (`created`, `duplicate`, `rejected` with
  reason) in one response, all-or-per-line (default per-line). `client_ref` makes a resend return the original row.
- **Frontend:** SITE-ATT-002 bulk screen: pick contractor, shift, activity, tick workers, set present/absent/half-day.
- **Acceptance:** a resend of the same `client_ref` creates nothing new; one bad line does not block the others;
  a contractor-wise view (SITE-ATT-003) and trade-wise view (SITE-ATT-004) group the same data.

#### ATT-3: Business rules: duplicates, overlap, allocation, status (5 days)
- **Depends on:** ATT-1.
- **Backend:** worker must be `active` and allocated; unique `(worker, date, shift)` (409); overlapping hours across sites
  rejected by the exclusion constraint (409 with the conflicting record's code); times must fall in a valid range
  (check-out after check-in, not in the future beyond slack); only recording for dates not locked.
- **Acceptance:** each rule has a failing-case test and a boundary test (exactly adjacent intervals are allowed).

#### ATT-4: Attendance exceptions (3 days)
- **Depends on:** ATT-1.
- **Backend:** `GET /hrms/site-attendance/exceptions` computes: allocated workers with no record for a past day,
  records with missing out-time, biometric punches with no matching worker record, status/time mismatches.
- **Frontend:** SITE-ATT-006 list with a "record now" shortcut.
- **Acceptance:** each exception type is returned for a seeded case and not for a clean day.

#### ATT-5: Corrections with history (6 days)
**As** a Site Manager **I want** to request a change to a submitted record **so that** changes are controlled and traceable.
- **Depends on:** ATT-1, migration 0062.
- **Backend:** while `state = 'recorded'` the Site Manager may edit directly; every edit writes
  `worker_attendance_changes` rows (field, previous, new, reason NOT NULL, user, time). When `submitted` or later,
  edits are only through `attendance_correction_requests`: Site Manager `correction_initiate`, Contractor
  `correction_dispute` (own workers), HR `correction_approve`/reject. Approval applies the change and records it. A
  `locked` record can only be changed by an HR correction that is itself audited.
- **Frontend:** SITE-ATT-007 request and review screens; history tab (SITE-ATT-014).
- **Acceptance:** direct edit of a submitted record returns 409; every field change has a history row with the
  reason; rejected requests change nothing; the history table cannot be updated or deleted (trigger test).

#### ATT-6: Overtime within limits (3 days)
- **Depends on:** ATT-1, decision D4.
- **Backend:** overtime beyond `work_order.max_overtime_hours_per_day` is accepted as `pending_hr` and excluded from
  wages until HR verifies (`overtime_verify`); within limit, the Site Manager's approval is enough.
- **Frontend:** SITE-ATT-008 overtime register.
- **Acceptance:** limit boundary respected; wage totals exclude unverified overtime.

#### ATT-7: Attendance sources: manual, biometric, QR (4 days)
- **Depends on:** ATT-1, existing biometric push.
- **Backend:** biometric punches for an enrolled **worker** (extend `biometric_enrolments` to point at a worker
  or an employee, CHECK exactly one) create or complete the day's `worker_attendance` as `source='biometric'` and
  `state='recorded'` for the Site Manager to confirm; manual entry remains. Existing employee punches into
  `attendance_records` stay unchanged.
- **Acceptance:** a repeated punch is idempotent; a punch for a worker without allocation lands in exceptions
  (ATT-4), not as attendance; employee attendance is unaffected.

#### ATT-8: History, register and audit views (3 days)
- **Depends on:** ATT-5.
- **Backend/Frontend:** monthly attendance register (SITE-ATT-005) per worker and attendance history with audit trail
  (SITE-ATT-014).
- **Acceptance:** register totals equal the sum of daily records; history shows every change for a record.

---

### E7. Muster roll

#### MR-1: Generate a muster roll from attendance (6 days)
**As** a Site Manager **I want** the muster roll built from my attendance **so that** nothing is typed twice.
- **Depends on:** ATT-1, migration 0063.
- **Backend:** `POST /hrms/muster-rolls/generate` (`hrms:muster_generate`) for contractor, work order, date, shift:
  collects `recorded` attendance, creates `muster_rolls` (`status='draft'`, `source='generated'`) and
  `muster_roll_lines` snapshots, computes counts, hours, regular and overtime wages. Regeneration while `draft`
  replaces the lines and bumps `version`. No endpoint accepts hand-typed lines.
- **Frontend:** SITE-ATT-009 "Daily muster roll" preview and generate.
- **Acceptance:** totals equal the sum of the lines and the attendance; a day with no attendance returns 422; hand-typed
  data is impossible (route rejects any `lines` body).

#### MR-2: Submit (3 days)
- **Depends on:** MR-1.
- **Backend:** `POST /hrms/muster-rolls/{id}/submit` (`hrms:muster_generate`): all included attendance becomes
  `submitted`, roll `status='submitted'`, `submitted_by/at`. Blocks submission if the roll has unresolved exceptions
  for that contractor and day.
- **Acceptance:** after submission the Site Manager cannot edit included attendance directly (409); the contractor can
  now view it.

#### MR-3: HR verification and lock (4 days)
- **Depends on:** MR-2.
- **Backend:** `POST /hrms/muster-rolls/{id}/verify` (`muster_verify`) then `/lock` (`muster_lock`), or `/return`
  with a mandatory reason (back to the Site Manager as `returned`). Lock sets included attendance `locked`
  (DB trigger enforces). One transition per call, each audited.
- **Frontend:** HR "Pending muster rolls" queue (also surfaces on the HR dashboard approvals widget).
- **Acceptance:** only valid transitions work (draft→submitted→hr_verified→locked, submitted→returned); a locked
  roll and its attendance reject direct edits even from raw SQL (trigger test); return requires a reason.

#### MR-4: Monthly roll-up (3 days)
- **Depends on:** MR-3.
- **Backend/Frontend:** SITE-ATT-010: consolidated view of locked daily rolls per contractor and month (computed,
  not stored).
- **Acceptance:** monthly totals equal the sum of locked daily rolls; unlocked days are excluded.

#### MR-5: Contractor visibility (2 days)
- **Depends on:** MR-2, SITE-3.
- **Backend:** contractors list and read their own muster rolls (`muster_view`) once submitted; no write routes.
- **Acceptance:** a contractor never sees another contractor's roll; cannot see draft rolls; rates visible only if
  `wage_view` is held.

#### MR-6: Legacy muster rolls (2 days)
- **Depends on:** migration 0063.
- **Backend:** legacy rows listed with `source='legacy_manual'`, read only; `POST /hrms/labour/muster-rolls`
  (old) returns 410 pointing to the new flow.
- **Acceptance:** all legacy rows readable and unchanged; none can be edited.

---

### E8. Contractor portal

Contractor screens CTR-001…015 (Spec B). All data comes through the scope layer (SITE-3), so a contractor sees
only their own contractor.

#### CTR-1: Contractor dashboard (3 days)
- **Depends on:** MR-5, WO-3.
- **Backend/Frontend:** `GET /hrms/contractor/dashboard` (worker count, deployed count, project count, pending muster
  rolls, approved wages, pending invoices). Frontend `src/modules/hrms/contractor/` home.
- **Acceptance:** numbers match seeded data and exclude other contractors.

#### CTR-2: My workers and registration (4 days)
- **Depends on:** WRK-4, WRK-5.
- **Frontend:** CTR-002 list, CTR-003 register worker (submits details for a stub or creates a request), CTR-011
  compliance documents.
- **Acceptance:** a contractor can only edit workers in `pending_verification` that belong to them; submitted
  details are visible to HR for verification.

#### CTR-3: Attendance visibility and disputes (3 days)
- **Depends on:** ATT-5, MR-5.
- **Frontend:** CTR-005 muster view, CTR-006 raise a dispute (creates a `contractor_dispute` correction request).
- **Acceptance:** the contractor cannot mark or edit attendance (403 on every write route); a dispute appears in HR's queue.

#### CTR-4: Work orders and wage register view (3 days)
- **Depends on:** WO-1, WAGE-1.
- **Frontend:** CTR-004 deployment, CTR-007 wage register, CTR-008 work orders (read only).
- **Acceptance:** read only; amounts only for permitted roles.

#### CTR-5: Worker replacement (3 days)
- **Depends on:** WO-3.
- **Backend:** request replacement of an allocated worker (reason, effective date); approved by Site Manager, completes
  by ending one allocation and creating another.
- **Acceptance:** an unapproved request changes nothing; approval is atomic.

#### CTR-6: Profile, safety training view (2 days)
- **Frontend:** CTR-015 contractor profile (editable contact fields only), CTR-012 safety training view.

---

### E9. Wages, invoices, payments, labour cost

#### WAGE-1: Wage register from locked muster rolls (5 days)
- **Depends on:** MR-3, migration 0064.
- **Backend:** HR (`wage_manage`) builds a `wage_registers` period for a contractor/project from **locked** rolls only;
  lawful deductions are an explicit input per line, with reason. Approve, then lock the register.
- **Frontend:** HR wage register screen.
- **Acceptance:** an unlocked muster roll cannot enter a register; totals equal roll totals minus deductions;
  an approved register cannot be edited.

#### INV-1: Contractor submits an invoice (5 days)
- **Depends on:** WAGE-1, WO-1, WRK-3.
- **Backend:** `POST /hrms/contractor/invoices` (`invoice_submit`): contractor, work order, period, selected locked
  muster rolls, tax, retention, supporting documents. Amount is **computed** from the rolls and the work order rates;
  a declared amount that differs is rejected (422). A muster roll can belong to one invoice only (unique).
- **Frontend:** CTR-009 invoice submission.
- **Acceptance:** an invoice with an unlocked or already billed roll is rejected; amount equals roll totals; the
  contractor can only invoice their own work orders.

#### INV-2: Verification by Site Manager and HR (4 days)
- **Depends on:** INV-1.
- **Backend:** Site Manager `invoice_verify_manpower` confirms manpower; HR `invoice_verify_records` approves or
  rejects with reason; statuses move `submitted → manpower_verified → records_verified → approved`.
- **Acceptance:** wrong order is 409; rejection needs a reason; each step audited.

#### INV-3: Payment tracking (3 days)
- **Depends on:** INV-2.
- **Backend:** HR (`payment_coordinate`) records payments against an approved invoice (amount, mode, reference);
  contractor tracks (`payment_track`). Over-payment is 422; balance and retention computed.
- **Frontend:** CTR-010 payment tracking.
- **Acceptance:** paid + balance = approved amount; the invoice becomes `paid` only at full payment.

#### INV-4: Reconciliation report (2 days)
- **Depends on:** INV-2.
- **Backend:** report of locked muster rolls not yet invoiced and invoices whose totals differ from rolls.
- **Acceptance:** each category appears for a seeded case.

#### INV-5: Daily labour cost (3 days)
- **Depends on:** MR-3.
- **Backend/Frontend:** `labour_cost_entries` written when a muster roll is locked; SITE-ATT-013 daily labour cost view
  and project cost totals.
- **Acceptance:** each locked roll creates exactly one entry; entries are never edited, only reversed by a correction.

#### INV-6: Finance hand-off (decision D6)
- **Depends on:** INV-5.
- **Backend:** expose `labour_cost_entries` through `app/modules/hrms/interface.py` for Finance. Posting into the
  Finance module is a separate story once D6 is decided.

---

## 8. Later epics (lighter detail; write full stories when scheduled)

| Epic | Story ids | Scope | Depends on |
|---|---|---|---|
| OFF-1 | Offline capture | Browser queue of attendance with `client_ref`, retry and conflict screen (PWA) | ATT-2 |
| ESS | ESS-001…024 | Employee portal: dashboard, profile, check-in, attendance, regularisation (reuses `attendance_correction_requests`), leave, roster, timesheets, payslips, tax, reimbursements, goals, competencies, appraisal, documents, assets, requests, announcements, resignation, learning, settings. First: payslips and own-data endpoints (today an employee cannot read their own payslip) | ROLE-5, SITE-3 |
| SITE-PORTAL | SITE-001…016 (Spec A section 7) | Site dashboard, activity allocation, daily progress, checklist, clearance, site handover | E5, E6 |
| REPORTS | 22 reports in Spec B | One story per report group (attendance, workforce, labour cost, contractor, payroll, leave, recruitment, performance, compliance, safety, biometric, audit) | E6–E9 |
| PAYROLL | Spec A 5.11 | Component master, statutory rules by entity/jurisdiction/category/effective date (replaces the hardcoded ÷30 in `ops_service.py:397`), payroll input, reimbursements, advances, F&F, payment register | decision D11 |
| ORG-EMP | Spec A 5.2–5.3 | Employee master sections, tabbed profile, grade/band, cost centre, hierarchy | D11 |
| WORKER-PORTAL | Optional | Mobile OTP login to view own attendance, wages, gate pass, safety. View only | WRK-4 |
| BIO-INT | Biometric | Raw punch log, auto sync batches, device health, vendor connectors | ATT-7 |

---

## 9. Dependency map

```
ENT-1 → ENT-2 → ENT-3 → ENT-5
          └→ ENT-4
ENT-1 → ROLE-1 → ROLE-2 → ROLE-3, ROLE-4 ; ROLE-1 → ROLE-5
WRK-1 → WRK-2 → WRK-3 ; WRK-4 → WRK-5 → (WRK-6)
WO-1 → WO-2 → WO-3 → WO-4 ; WO-5
SITE-1 → SITE-2 → SITE-3
(WO-2, WO-3, SITE-1, SITE-3) → ATT-1 → ATT-2, ATT-3, ATT-4, ATT-5, ATT-6, ATT-7 → ATT-8
ATT-1 → MR-1 → MR-2 → MR-3 → MR-4 ; MR-5 ; MR-6
MR-3 → WAGE-1 → INV-1 → INV-2 → INV-3 ; INV-4 ; MR-3 → INV-5 → INV-6
CTR-1…6 need MR-5, WRK-4/5, ATT-5, WO-1/3, WAGE-1
```

## 9.1 Estimated effort (first release, E1–E9)

| Epic | Stories | Developer-days (approx.) |
|---|---|---|
| E1 Entitlement | 5 | 17 |
| E2 Roles | 5 | 16 |
| E3 Workers | 6 | 21 (+2 optional) |
| E4 Work orders | 5 | 16 |
| E5 Scope | 3 | 13 |
| E6 Attendance | 8 | 35 |
| E7 Muster roll | 6 | 20 |
| E8 Contractor portal | 6 | 18 |
| E9 Wages and invoices | 6 | 22 |
| **Total** | **50** | **about 178 days (≈ 36 developer-weeks)** |

Estimates are rough (±40%) for one developer who knows the codebase, and exclude later epics and review time.
With two developers in parallel (E1/E2 alongside E3/E4, then E5 onward) the first release is realistic in about
5–6 months.

## 10. Open questions to resolve before the first story starts

1. D1, D3, D4, D6 (marked DECISION NEEDED in section 1).
2. Can the production database create the `btree_gist` extension (D7)? If not, ATT-3 and WO-2/WO-3 enforce overlaps in the service.
3. Does Spec B replace Spec A's Site Manager screens SITE-001…016, or are those additional? This document assumes
   additional (later epic SITE-PORTAL).
4. Which module owns `finance` and `inventory` once they become separate modules (D13)?
