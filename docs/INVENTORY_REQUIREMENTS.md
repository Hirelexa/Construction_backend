# Unit inventory: requirements

Status: backend built (build order steps 1 to 4, section 13). The frontend Inventory page is connected in
`Construction_frontend` (step 5). Schema: `schema/inventory.sql`.

"Inventory" here means sellable units: flats and car parking. It does not mean construction materials.

## 1. Purpose and dependencies

Inventory is the list of what can be sold, and its state: which flats are not released, open for booking, held,
booked or registered, and which parking bays go with them.

It needs from auth: `organizations`, `users`, the permission check and the audit log. It also needs
`projects.organization_id` (see `schema/inventory.sql`). Two links to other records are added later by their
own migrations and are nullable until then: `unit_holds.lead_id`, and a booking reference on a unit.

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

`not_released`, `open` (shown as "Open for booking"), `hold`, `booked`, `registered`.

| From | To | Who (permission) | Notes |
|---|---|---|---|
| not_released | open | `inventory.open` | Single or bulk. This is the "open for booking" toggle. |
| open | not_released | `inventory.open` | Hold back a unit. Refused while it has an active hold. |
| open | hold | `inventory.hold` | Creates a hold (section 4). |
| hold | open | the holder, or anyone with `inventory.open` | Release, or automatic on expiry. |
| open or hold | booked | `inventory.book` | Done by the booking flow, never by a raw status edit. A hold held by someone else can be converted only by a manager. |
| booked | open | `inventory.open` | Only through booking cancellation. |
| booked | registered | booking flow | Registration is recorded on the booking. |

Rules:
- Status changes only through the transition endpoint (section 7). `PATCH /units/{id}` rejects `status`
  (`extra="forbid"`).
- Every transition writes a row to `unit_status_history` (from, to, who, why, when) in the same transaction.
  This answers "who held or released this flat". It is append-only.
- A transition is a conditional update (`UPDATE units SET status = :to WHERE id = :id AND status = :from
  RETURNING ...`). Zero rows means 409. There is no read-then-write in Python.
- `booked` and `registered` units cannot be deleted, re-typed, re-priced or moved. Their prices are frozen
  because a booking keeps its own copy of the price.

## 4. Holds

- A hold keeps other sales executives off a unit while one person works the deal. Default length 48 hours, a
  setting per organization (`inventory.hold_hours`).
- One active hold per unit, enforced by a partial unique index, not by a check in code. Two people pressing
  "Hold" at the same time: one succeeds, the other gets 409.
- Fields: unit, who placed it, optional lead, note, `expires_at`, released time, release reason (`released`,
  `expired`, `converted`, `replaced`).
- Release: by the holder, or by anyone with `inventory.open`. Extending is a manager action, at most once per
  hold, and is audited.
- Expiry must not depend on a scheduled job being on time:
  - Every read treats an expired hold as released.
  - Placing a hold or booking first releases an expired one for that unit in the same transaction.
  - A sweep job (every few minutes) writes the real release and history row and returns the unit to `open`.
    It reuses the existing job runner if there is one. Do not add a new timer for it.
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
- A price list is a filtered view over the units. Versioned price lists with effective dates are not part of
  this feature.

## 6. Parking

- Areas (Basement 1, Basement 2, ...) and bays inside them, unique by area and bay number.
- Slot status: `free`, `allotted` (linked to exactly one unit), `separate_sale` (with a sale price).
- A unit can have several slots. A slot and the unit it is allotted to must be in the same project.
- A slot already allotted cannot be allotted again (409). A slot for separate sale cannot be allotted without
  first changing its status.
- Releasing parking when a booking is cancelled happens in the same transaction as the cancellation.

## 7. API

Few endpoints, built on shared code, so there is one place to get each rule right and one query path to keep
fast. Under `/api/v1/projects/{project_id}/...`. Every call is scoped to the caller's organization, and another
organization's ids return 404.

### Reads (four endpoints, all `inventory.view`)

| Endpoint | Serves |
|---|---|
| `GET /structure` | Towers, unit types and parking areas in one response. Small, changes rarely, returned with an `ETag` so an unchanged call is a cheap 304. The filter dropdowns, tower switcher and basement switcher all use it. |
| `GET /units` | The list, the elevation grid, and the price list. Filters: `tower_id`, `unit_type_id`, `facing`, `status`, `floor_min`, `floor_max`, `price_min`, `price_max`, `q` (number search). `view=full` (default, paginated, limit capped at 100) or `view=grid` (the compact fields the elevation grid needs, limit up to 1000, so one tower is one request). |
| `GET /units/stats` | Counts. `group_by=status` (the counters), `tower` or `unit_type`. Takes the same filters as `GET /units`. One grouped query. |
| `GET /units/{id}` | Detail: price breakup, its parking slots, the active hold, and `include=history` for the latest status changes. This is why there is no separate parking-by-unit or history endpoint. |
| `GET /parking-slots` | Slots, filtered by `area_id`, `status`, `unit_id`. Paginated, capped. |

### Writes

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /units/transitions` | per action | The only way to change status. Body: `action` (`open`, `hold_back`, `hold`, `release`, `extend`), and either `unit_ids` or the same filters as `GET /units`, plus an optional note. One unit and a bulk "open units for booking" use the same endpoint and the same code. Returns changed and skipped counts, with the reason for each skip. One audit entry per call. |
| `POST /units`, `PATCH /units/{id}`, `DELETE /units/{id}` | `inventory.manage` | Unit data. Never touches status. `PATCH` needs the `version` it was based on. Delete only for `not_released` units with no history. |
| `POST /towers`, `PATCH /towers/{id}`, same for `unit-types` and `parking-areas` | `inventory.manage` | Structure. |
| `POST /parking-slots`, `PATCH /parking-slots/{id}` | `inventory.manage` | Create slots, edit them, and allot or free one by setting or clearing `unit_id`. No separate allot or free endpoints. |
| `POST /inventory/import` | `inventory.manage` | Section 8. |

Permission keys follow the frontend catalogue: `inventory.view`, `inventory.open`, `inventory.hold`,
`inventory.book`. The frontend has no key for editing units, prices, parking or imports, so this adds
`inventory.manage` (Administrator by default). The auth document writes keys as `module:action` and the
frontend uses `module.action`. One format has to be chosen, and this document follows the frontend.

"Book this flat" belongs to the booking flow. It calls the inventory transition `open or hold to booked`.

## 8. Import

Nobody should type 240 flats and 260 parking bays. `POST /inventory/import` accepts a CSV or XLSX (size and row
limits, content type checked, never executed, and not kept after parsing).

- Two phases: `dry_run=true` validates every row and returns all errors with row numbers, writing nothing. The
  real run is all or nothing in one transaction.
- Upsert by project and unit number. A unit that is `booked` or `registered` is never changed by an import, and
  the row is reported as skipped.
- Unknown towers or unit types are errors, not silently created.
- Audited as one entry with counts.

## 9. Code structure: reuse without slowing it down

Module `app/modules/inventory/`, same layout as the other modules, with these shared pieces:

- **One filter object** (`UnitFilters`) and **one function** (`apply_unit_filters(statement, filters)`) in the
  repository. The list, the grid, the stats and the bulk transition all use it, so a filter is defined and
  tested once, and "bulk open everything on floor 5" selects exactly what the list showed.
- **One transition function** in the service. Single and bulk are the same call. It locks nothing for long: a
  conditional update per status, then the history and audit rows in the same transaction.
- **Projections, not entities, on the read paths.** The list and grid select only the columns they return and
  map them straight to schemas. Full ORM objects are used only for writes and `GET /units/{id}`. This keeps the
  work and the memory per request small.
- **One response mapper** per shape (full, grid, detail) so the price breakup is computed in one place.
- **No per-request lookups in a loop.** Type names are joined in the same query, parking slots for a unit
  come from one query, and the stats come from one `GROUP BY` with `count(*) FILTER (WHERE ...)`.

What reuse must not do: no generic "do everything" endpoint with optional behaviour. Each endpoint keeps its own
schema, permission and limit. Sharing happens inside the repository and service, never by widening an API.

## 10. Integrity and security rules

- Tenant isolation is enforced two ways: repository methods take the organization, and the schema uses
  composite foreign keys `(id, organization_id)`, so a unit can never point at another organization's project,
  tower or slot even if a bug passes the wrong id. Row level security is applied as described in the auth
  document.
- Optimistic concurrency on edits: `units.version` is incremented on each edit and `PATCH` requires the version
  it was based on (409 if stale), so two managers editing a rate do not overwrite each other silently.
- Check constraints in the database for areas (`> 0`, saleable >= carpet), amounts (`>= 0`), status values, and
  the parking status and link combination. Application validation is a second line, not the only one.
- Audit entries (category `Inventory`) for: open or hold back, bulk transitions, hold, release, extend, edit,
  rate change, import, parking allot or free. The auth `audit_log` category list needs `Inventory` added in a
  migration.
- Responses use explicit schemas. No ORM objects, and no internal ids beyond what the UI needs.

## 11. Performance and resources

- Indexes: `(project_id, status)`, `(tower_id, floor, position)`, `(project_id, unit_type_id)`.
- Every list is bounded: `limit` has a maximum, the grid view has its own larger maximum, and import processes
  rows in batches and streams the file.
- No module-level caches, dictionaries or lists that grow, and no in-process cache of results. The one
  cache-like feature is the `ETag` on `GET /structure`, which is computed from the data and holds nothing in
  memory. A cache in the process would go stale across workers and grow without bound.
- Database sessions are per request and closed by the existing dependency. Nothing is held across requests.
- The expiry sweep works in bounded batches and is safe to run twice at once (it uses the same conditional
  updates).
- No new long-lived task or timer. If realtime updates to the grid are wanted later, publish an event after
  commit through the existing messaging, not polling.
- The leak probe (`tests/leak_probe.py`) gets a run of the read endpoints, and the existing zero-growth
  assertions must still pass.

## 12. Tests required

- Status machine: every allowed transition, and every disallowed one returns 409 with history unchanged.
- Race: two simultaneous holds on one unit (one wins), hold and hold-back at once, two overlapping bulk opens.
- Hold expiry: an expired hold is invisible to reads, can be replaced, and the sweep returns the unit to `open`
  with a history row, with and without the sweep having run.
- Reuse: the list, the grid, the stats and the bulk transition return consistent results for the same filters.
- Import: a dry run writes nothing, all or nothing on error, booked units skipped, a repeated import changes
  nothing.
- Pricing: the breakup matches the formula, money serialises as a string, negative or zero values are rejected.
- Tenancy: another organization's unit, tower and slot return 404, and the composite foreign keys reject a
  cross-organization link at the database level.
- Permissions: each endpoint with and without its permission.
- History and audit rows exist for every transition and cannot be edited.
- Query count: listing 1,000 units runs a fixed number of queries, not one per unit.
- `alembic check` and the migration round trip pass for the new migrations.

## 13. Build order

1. Migration and models: towers, unit types, units, parking, holds, history.
2. Read side: `GET /structure`, `/units`, `/units/stats`, `/units/{id}`, `/parking-slots`, with the shared filter.
3. Writes: structure, units, parking, import.
4. Transitions: the single transition function, holds, and the expiry sweep.
5. Connect the frontend Inventory page.

## 14. Defaults chosen (change here if wrong)

- Hold length 48 hours, extendable once by a manager, at most 5 active holds per user.
- One hold per unit, and a hold does not need a lead.
- "Open for booking" is the `open` status, not a separate flag, so the two cannot disagree.
- A unit can have several parking slots, and a slot belongs to at most one unit.
- Prices are per unit, not per price-list version.
- One currency per project, INR.
