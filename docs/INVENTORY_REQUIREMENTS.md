# Unit inventory: requirements

Status: proposal for review. Nothing here is implemented yet. Schema: `schema/inventory.sql`.

"Inventory" here means sellable units: flats and car parking. It does not mean construction materials.

## 1. Purpose and place in the roadmap

Inventory is the base that leads, bookings, invoices and owners all point to. It is plain data with no external
dependency, so it is the first business feature after auth.

| Step | Feature | Depends on |
|---|---|---|
| 1 | Auth, organizations, roles (in progress, see `AUTH_REQUIREMENTS.md`) | - |
| 2 | **Inventory (this document)** | Step 1 |
| 3 | Leads and lead sources, public intake endpoint | Step 1 |
| 4 | Marketing, manual version (channels, spend, cost per lead) | Step 3 |
| 5 | Sales: opportunities and bookings against units | Steps 2, 3 |
| 6 | Owners: customers, KYC, documents, extended fields, contracts | Step 5 |
| 7 | Partners: channel partners and brokers, commissions | Step 5 |
| 8 | Finance: invoices, payments, cash flow, P&L, then reconciliation | Steps 5, 6 |

Inventory needs from step 1: `organizations`, `users`, the permission check and the audit log. It needs from
later steps only two nullable links, both added by their own migration: `unit_holds.lead_id` (step 3) and a
booking reference on a unit (step 5).

## 2. Concepts

- **Project**: an existing table. Inventory hangs off a project.
- **Tower**: a building in a project (A, B, C). A unit sits on a floor at a position (column) in a tower, which
  is what the elevation grid draws.
- **Unit type**: data, not code (2 BHK, 3 BHK, later 4 BHK, duplex). Adding one needs no deploy.
- **Unit**: one flat. Has areas, a price formula, a status, and at most one active hold.
- **Parking area and slot**: a basement or level, and the bays in it. A slot is free, allotted to a unit, or for
  separate sale.

## 3. Unit status

Five states, stored on the unit (one source of truth for filters, counters and the dashboard):

`not_released` , `open` (shown as "Open for booking"), `hold`, `booked`, `registered`.

| From | To | Who (permission) | Notes |
|---|---|---|---|
| not_released | open | `inventory.open` | Single or bulk. This is the "open for booking" toggle. |
| open | not_released | `inventory.open` | Hold back a unit. Refused while it has an active hold. |
| open | hold | `inventory.hold` | Creates a hold (section 4). |
| hold | open | holder, or anyone with `inventory.open` | Release, or automatic on expiry. |
| open or hold | booked | `inventory.book` | Done by the booking service (step 5), never by a raw status edit. A hold held by someone else can be converted only by a manager. |
| booked | open | `inventory.open` | Only through booking cancellation (step 5). |
| booked | registered | step 5 | Registration is recorded on the booking. |

Rules:
- Status can only change through these transition endpoints. `PATCH /units/{id}` rejects `status` (`extra="forbid"`).
- Every transition writes a row to `unit_status_history` (from, to, who, why, when) in the same transaction.
  This is the answer to "who held or released this flat" and it is append-only.
- Transitions are conditional updates (`UPDATE units SET status = :to WHERE id = :id AND status = :from
  RETURNING ...`). Zero rows means 409. There is no read-then-write in Python.
- `booked` and `registered` units cannot be deleted, re-typed, re-priced or moved. Prices on a booked unit are
  frozen because the booking snapshots them (step 5).

## 4. Holds

- A hold blocks other sales executives from booking a unit while one person works the deal. Default length 48
  hours, a setting per organization (`inventory.hold_hours`).
- One active hold per unit, enforced by a partial unique index, not by a check in code. Two people pressing
  "Hold" at the same time: one gets 201, the other 409.
- Fields: unit, who placed it, optional lead (step 3), note, `expires_at`, released time, release reason
  (`released`, `expired`, `converted`, `replaced`).
- Release: by the holder, or by anyone with `inventory.open`. Extending is a manager action, at most once per
  hold, and is audited.
- Expiry must not depend on a scheduled job being on time:
  - Every read treats an expired hold as released.
  - Placing a hold or booking first releases an expired one for that unit in the same transaction.
  - A sweep job (every few minutes) writes the real release and history row and returns the unit to `open`.
    It reuses the existing job runner when there is one. Do not add a new timer for it.
- The API returns `expires_at` and `server_time`, so the countdown does not depend on the client clock.
- A user may hold a limited number of units at once (`inventory.max_active_holds_per_user`, default 5), so one
  person cannot hold back a whole tower.

## 5. Pricing

- Price of a unit = `saleable_area x base_rate + floor_rise_amount + view_charge_amount`. This matches the
  frontend price breakup (floor rise and view charge are flat amounts).
- Money is `numeric(14,2)`, never float, in the project's currency (INR). Areas are `numeric(10,2)` square feet.
  JSON returns money and areas as strings, so JavaScript never rounds them.
- The server computes the price breakup. The client never sends a total.
- Changing a rate needs `inventory.manage`, and is audited with old and new values. It affects only units that
  are not booked.
- A price list is a view over the units, filtered by tower or type. Versioned price lists with effective dates
  are later, not in this step.

## 6. Parking

- Areas (Basement 1, Basement 2, ...) and bays inside them, unique by area and bay number.
- Slot status: `free`, `allotted` (linked to exactly one unit), `separate_sale` (with a sale price).
- A unit can have several slots. Allotting a slot to a unit requires the unit and the slot to be in the same
  project. Moving a slot is a transition with a history row.
- Releasing parking happens as part of booking cancellation (step 5), in the same transaction.
- A slot already allotted cannot be allotted again (409), and a slot for separate sale cannot be allotted to a
  unit without first changing its status.

## 7. API

Under `/api/v1/projects/{project_id}/...`. Every call is scoped to the caller's organization, and another
organization's ids return 404.

| Method and path | Permission | Purpose |
|---|---|---|
| `GET /inventory/summary` | `inventory.view` | Status counts, per tower and type. One grouped query. |
| `GET /towers` , `POST /towers` , `PATCH /towers/{id}` | view, manage | Towers. |
| `GET /unit-types` , `POST` , `PATCH` | view, manage | Unit types. |
| `GET /units` | view | List with filters (tower, type, facing, status, floor, price range, search by number). Paginated, limit capped at 100. |
| `GET /towers/{id}/elevation` | view | Every unit of a tower in one response for the grid (capped at 1000). |
| `GET /units/{id}` | view | Detail, price breakup, linked parking, active hold. |
| `POST /units` , `PATCH /units/{id}` , `DELETE /units/{id}` | manage | Never touches status. Delete only for `not_released` units with no history. |
| `POST /units/open` | open | Bulk "open for booking": ids or a filter (tower, floor range). Only `not_released` units change. Returns the changed and skipped counts. One audit entry. |
| `POST /units/{id}/hold` , `POST /units/{id}/release` , `POST /units/{id}/hold/extend` | hold, open | Holds. |
| `GET /units/{id}/history` | view | Status history. |
| `GET /parking-areas` , `GET /parking-slots` , `POST` , `PATCH` | view, manage | Parking. |
| `POST /parking-slots/{id}/allot` , `POST /parking-slots/{id}/free` | manage | Link or unlink a slot and a unit. |
| `POST /inventory/import` | manage | Section 8. |

"Book this flat" is `POST /bookings` in step 5. It calls the inventory transition `open or hold to booked`.

Permission keys follow the frontend catalogue: `inventory.view`, `inventory.open`, `inventory.hold`,
`inventory.book`. The frontend has no key for editing units, prices, parking or imports, so this adds
`inventory.manage` (Administrator by default). The auth document writes keys as `module:action`; the frontend
uses `module.action`. Pick one before step 1 ships, and this document follows the frontend.

## 8. Import

Nobody should type 240 flats and 260 parking bays. `POST /inventory/import` accepts a CSV or XLSX (size and row
limits, content type checked, never executed or stored after parsing).

- Two phases: `dry_run=true` validates every row and returns all errors with row numbers, writes nothing.
  The real run is all or nothing in one transaction.
- Upsert by `(project, unit number)`. A unit that is `booked` or `registered` is never changed by an import, and
  the row is reported as skipped.
- Unknown towers or unit types are errors, not silently created.
- Audited as one entry with counts.

## 9. Integrity and security rules

- Tenant isolation is enforced two ways: repository methods take the organization, and the schema uses composite
  foreign keys `(id, organization_id)` so a unit can never point at another organization's project, tower or
  slot even if a bug passes the wrong id. Row level security is applied as described in the auth document.
- A unit's tower, project and type must agree (same project, same organization), checked by the composite keys.
- Optimistic concurrency on edits: `units.version` is incremented on each edit and `PATCH` requires the version
  it was based on (409 if stale), so two managers editing a rate do not overwrite each other silently.
- Check constraints in the database for areas (`> 0`, saleable >= carpet), amounts (`>= 0`), status values, and
  the parking status and link combination. Application validation is a second line, not the only one.
- Audit entries (category `Inventory`) for: open or hold back, bulk open, hold, release, extend, edit, rate
  change, import, parking allot or free. The auth `audit_log` category list needs `Inventory` added in a
  migration.
- Responses use explicit schemas. No ORM objects, no internal ids beyond what the UI needs.

## 10. Performance and resources

- The grid and counters are the hot paths. Indexes: `(project_id, status)`, `(tower_id, floor, position)`,
  `(project_id, unit_type_id)`. The summary is one `GROUP BY`, not a loop of queries.
- The elevation endpoint loads a tower in one query with its type name joined, so no per-unit lookups (the N+1
  pattern this workspace has been bitten by).
- List endpoints are paginated and capped. Import streams rows and processes in batches.
- The expiry sweep processes holds in bounded batches and is safe to run twice at once (it uses the same
  conditional updates).
- No new long-lived task, timer or cache. If realtime updates to the grid are wanted later, publish an event
  after commit through the existing messaging, not polling.

## 11. Tests required

- Status machine: every allowed transition, and every disallowed one returns 409 with history unchanged.
- Race: two simultaneous holds on one unit (one wins), hold and open-back at once, two bulk opens overlapping.
- Hold expiry: expired hold is invisible to reads, can be replaced, and the sweep returns the unit to `open`
  with a history row, with and without the sweep having run.
- Import: dry run writes nothing, all or nothing on error, booked units skipped, a repeated import is idempotent.
- Pricing: breakup matches the formula, money serialises as a string, negative or zero values rejected.
- Tenancy: another organization's unit, tower and slot return 404, and the composite foreign key rejects a
  cross-organization link at the database level.
- Permissions: each endpoint with and without its permission.
- History and audit rows exist for every transition and cannot be edited.
- `alembic check` and the migration round trip pass for the new migrations.

## 12. Build order

1. Migration and models: towers, unit types, units, parking, holds, history. Needs the auth migration first.
2. Read APIs: summary, units list, elevation, detail.
3. Admin writes: towers, types, units, parking, import.
4. Status transitions: open (single and bulk), holds, release, extend, expiry sweep.
5. Connect the frontend Inventory page and the Book-this-flat hand-off to leads and bookings (steps 3 and 5).

## 13. Defaults chosen (change here if wrong)

- Hold length 48 hours, extendable once by a manager, at most 5 active holds per user.
- One hold per unit, a hold does not need a lead (the lead link is added in step 3).
- "Open for booking" is the `open` status, not a separate flag, so the two cannot disagree.
- A unit can have several parking slots, and a slot belongs to at most one unit.
- Prices are per unit, not per price-list version, until a version is needed.
- Currency is INR for the whole project, one currency per project.
