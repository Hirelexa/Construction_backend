# Project setup

A company that has just registered has no project. Its Administrator (the head of the organization) sets one
up from the app: the project itself, then its structure (towers, floors, flats). More projects can be added
later from Settings. This page is the contract the frontend builds against.

Everything is under `/api/v1`, needs a signed-in user, and is limited to the caller's organization: another
organization's project is a `404`, never a `403`. Errors use the usual envelope
(`{"error": {"code", "message", "details", "request_id"}}`).

## Who can do what

| Action | Needs |
| --- | --- |
| Read projects (`GET /projects`, `GET /projects/{id}`) | any signed-in member |
| Read the setup status (`GET /projects/{id}/setup`) | any signed-in member |
| Create, change or delete a project | `roles:manage` (the Administrator). The permission catalogue has no projects permission yet, so site configuration rights are used. |
| Generate towers and flats | `inventory:manage` |

## Projects

Fields of a project: `id`, `code`, `name`, `city`, `address`, `rera_number`, `launch_date`, `possession_date`,
`status`, `created_at`, `updated_at`.

| Field | Rules |
| --- | --- |
| `name` | required on create, 1 to 120 characters |
| `code` | optional on create (see below), 2 to 40 of `a-z`, `0-9` and `-`; **cannot be changed** afterwards |
| `city` | optional, 1 to 80 characters, `null` clears it |
| `address` | optional, up to 300 characters, `null` or an empty string clears it |
| `rera_number` | optional, up to 60 characters, `null` or an empty string clears it |
| `launch_date`, `possession_date` | optional dates (`YYYY-MM-DD`), `null` clears them |
| `status` | `planning` (default), `active`, `completed` or `archived` |

### `POST /projects`

The body `{"code": "...", "name": "..."}` keeps working. When `code` is left out the server makes it from the
name: lowercase letters and digits, words joined by `-`, at most 40 characters and at least 2. Accents are
dropped (`Café` becomes `cafe`). A name with nothing usable gives `project`, and a one character result such
as `x` gives `x-project`. If that code is already used in the organization, `-2`, `-3`, ... is appended until it
is free (the base is shortened when needed so the result stays within 40 characters):

```
"Cedar Heights"  ->  cedar-heights, then cedar-heights-2, cedar-heights-3, ...
```

A code that the client sends is checked as before: the pattern is enforced and a taken code is a `409`.
Returns `201` with the project.

### `PATCH /projects/{id}`

Any of `name`, `city`, `address`, `rera_number`, `launch_date`, `possession_date`, `status` (at least one).
Setting `status` to `archived` is how a project is retired. The `code` is rejected (`422`). Archived
projects still appear in `GET /projects`; the frontend hides them.

### `DELETE /projects/{id}`

Allowed only for a project that holds no data. Otherwise the answer is `409` with the message

```
This project has data (towers, flats, leads or bookings). Archive it instead.
```

"Has data" means at least one row for the project in any of these tables: `towers`, `units`,
`parking_areas` (a bay always sits in an area), `leads`, `opportunities`, `site_visits`, `cost_sheets`,
`bookings`, `payment_plans`, `bank_accounts`, `invoices`, `payments`, `spend_entries` (marketing spend),
`inventory_batches`, `mortgages`, `mortgage_units`, `cost_codes`, `finance_configurations`,
`wbs_packages`, `schedule_baselines`, `schedule_activities`, `activity_dependencies`,
`schedule_milestones`, `budget_versions`, `budget_lines`, `feasibility_scenarios`,
`ownership_allocations`, or `price_configurations`. If some other table still points at the project
and the database refuses the delete, the answer is the same `409`. A project with no data returns `204`.

## Setup status: `GET /projects/{project_id}/setup`

```json
{ "project_id": "<uuid>", "complete": false,
  "steps": [
    {"id": "project",      "label": "Project details",    "required": true,  "done": true,  "detail": null},
    {"id": "structure",    "label": "Towers",             "required": true,  "done": false, "detail": "No towers yet"},
    {"id": "units",        "label": "Flats",              "required": true,  "done": false, "detail": "No flats yet"},
    {"id": "parking",      "label": "Parking",            "required": false, "done": false, "detail": "No parking bays yet"},
    {"id": "bank_account", "label": "Escrow bank account","required": false, "done": false, "detail": "No bank account yet"},
    {"id": "payment_plan", "label": "Payment plan",       "required": false, "done": false, "detail": "No payment plan yet"}
  ] }
```

How it is computed (nothing is stored; it is read each time from the current data):

| Step | `done` when the project has... | `detail` when done |
| --- | --- | --- |
| `project` | always (the project exists) | `null` |
| `structure` | at least one tower | `1 tower`, `2 towers`, ... |
| `units` | at least one flat, in any status | `1 flat`, `96 flats`, ... |
| `parking` | at least one parking bay (a parking area alone is not a bay) | `1 bay`, `120 bays`, ... |
| `bank_account` | at least one bank account, active or not | `1 account`, `2 accounts`, ... |
| `payment_plan` | at least one payment plan, active or not | `1 plan`, `2 plans`, ... |

When a step is not done, `detail` is the "No ... yet" text shown above. `complete` is `true` when every step
with `required: true` is done, that is, the project has at least one tower and at least one flat. The optional
steps never affect `complete`.

The counts come from the public `interface.py` of the inventory and finance modules, so the projects module
never reads another module's tables.

## Generate towers and flats: `POST /projects/{project_id}/structure/generate`

Needs `inventory:manage`. Creates the towers and **all** their flats in one transaction: everything is created
or nothing is. Unit types already have their own endpoints (`POST /projects/{id}/unit-types`); create them
first.

```json
{ "towers": [ { "name": "A", "floors": 10, "flats_per_floor": 4, "unit_type_id": "<uuid>",
                "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00" } ] }
```

Response `201`: `{"towers": 1, "flats": 40}`.

- **Flat numbers** are `<tower name>-<floor, 2 digits><position, 2 digits>`. Floors run `1..floors` and positions
  `1..flats_per_floor` on every floor, so for tower `A` with 10 floors of 4: `A-0101`, `A-0102`, ..., `A-0104`,
  `A-0201`, ..., `A-1004`.
- Every flat starts `not_released`, with no floor rise or view charge, and takes the carpet area, saleable area,
  base rate and unit type from its tower's entry. No status history is written (a new flat is not a status
  change). Open flats for booking afterwards with `POST /units/transitions`.
- Facing is required for every flat but is not part of this request, so generated flats start as `North`.
  Edit a flat (`PATCH /units/{id}`) to change it.
- The tower gets `floors` as given and sort order `0`, like a tower created by hand.
- One audit entry is written (category `Inventory`, action `Generated towers and flats`, with the counts and
  the layout of each tower).
- Not idempotent: sending the same request twice is a `409` (the towers exist).

### Limits (all `422` unless noted)

| Limit | Value |
| --- | --- |
| Towers per request | 1 to 20 |
| `floors` | 1 to 100 |
| `flats_per_floor` | 1 to 20 |
| Flats per request, all towers together | at most 3000 (the message gives the number the request would create) |
| `name` | 1 to 24 characters (so `<name>-<floor><position>` always fits the 30 characters of a flat number), spaces at the ends are trimmed |
| `carpet_area`, `saleable_area` | greater than 0, at most 2 decimals; `saleable_area` at least `carpet_area` |
| `base_rate` | 0 or more, at most 2 decimals |
| `unit_type_id` | must be a unit type of this project (`422`) |
| Unknown fields | refused |

### Conflicts (`409`, nothing is written)

- the same tower name twice in the request (the message names it);
- a tower name already used in the project (the message names it);
- a flat number that already exists in the project (the message names the first one), for example a flat
  added by hand earlier.

Two requests that race each other are caught by the database constraints; the loser gets a `409` and leaves
nothing behind.

## Typical order for a new company

1. `POST /projects` with a name (and optionally the details above).
2. `POST /projects/{id}/unit-types` for each flat type ("2 BHK", "3 BHK", ...).
3. `POST /projects/{id}/structure/generate` with the towers.
4. `GET /projects/{id}/setup` to show what is left (parking, escrow bank account, payment plan).
5. Later: open flats for booking, add parking bays, bank accounts and payment plans through their own endpoints.
