# Planning & Commercial API

The Planning & Commercial APIs live under `/api/v1/projects/{project_id}` and are available to
users with `roles:manage`. Project IDs are organization-scoped; records cannot be read or changed
through another organization's project.

## API count and reuse

There are **58 Planning & Commercial operations**: 12 register resources with list/create/replace/
delete routes (48 operations), plus 10 summary, defaults, seed, baseline, validation, and release
operations.
The original plan's **67 total** also counts 9 existing inventory/foundation operations that are
extended or reused; they remain shared/compatible rather than being duplicated.

| Mini-module | Register resources | Generic operations |
| --- | --- | ---: |
| Property Inventory | `inventory-batches` | 4 |
| Construction Planning & WBS | `wbs-packages`, `schedule-activities`, `schedule-milestones` | 12 |
| Feasibility & Budget | `budget-lines`, `budget-versions`, `feasibility-scenarios` | 12 |
| Cost Codes & Finance | `cost-codes`, `finance-configurations` | 8 |
| Commercial & Mortgage | `ownership-allocations`, `mortgages`, `commercial-rules` | 12 |
| **Total** | **12 registers** | **48** |

Page-specific routes:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/planning-summary` | Status and record counts for the five pages |
| GET | `/feasibility-scenarios/defaults` | Derived area, rate, cost, and budget defaults |
| POST | `/cost-codes/seed-standard` | Idempotently seed standard cost codes |
| POST | `/budget-versions/{version_id}/seed-standard` | Seed standard budget lines |
| GET, POST | `/schedule-baselines` | List and create schedule baselines |
| POST | `/schedule-baselines/{baseline_id}/submit` | Submit a baseline for approval |
| POST | `/schedule-baselines/{baseline_id}/approve` | Approve and snapshot a baseline |
| POST | `/inventory-batches/{batch_id}/validate` | Validate a generated inventory batch |
| POST | `/mortgages/{mortgage_id}/release` | Partially or fully release mortgaged units |

The implementation reuses existing inventory and finance data rather than copying it: unit and
construction fields extend the inventory APIs; commercial rules use the existing
`price_configurations` and `price_components`; financial-year settings update
`projects.financial_year`; mortgage references may point to existing investments and legal risks.
The existing `/price-configs` routes remain available for compatibility.

## Planning summary

`GET /planning-summary` returns one object per page (`property_inventory`, `construction_planning`,
`feasibility_budget`, `cost_codes_finance`, `commercial_mortgage`), each
`{status, records, kpis}` where `status` is `not_started`, `in_progress` or `complete` and `kpis`
holds integer counts for the page cards:

| Page | Started when | Complete when | `kpis` keys |
| --- | --- | --- | --- |
| Property Inventory | units exist | every unit has an allocation and every batch is approved with no pending checks | `units`, `developer_units`, `landowner_units`, `other_units`, `unallocated_units`, `mortgaged_units`, `batches`, `batches_pending` |
| Construction Planning & WBS | WBS packages exist | the latest schedule baseline is approved | `wbs_packages`, `activities`, `milestones`, `baselines` |
| Feasibility & Budget | a budget version or scenario exists | an approved `approved_baseline` version and a primary scenario exist | `budget_versions`, `budget_lines`, `scenarios`, `approved_baseline_versions`, `primary_scenarios` |
| Cost Codes & Finance | cost codes exist | every active code is mapped and every finance configuration is approved | `cost_codes` (active), `root_categories`, `mapped_codes`, `unmapped_codes`, `finance_configurations` |
| Commercial & Mortgage | a rule, allocation or mortgage exists | approved allocations total 100%, all allocations and active-rule charges are approved, no draft mortgages | `developer_units`, `landowner_units`, `mortgage_blocks`, `charge_types`, `commercial_rules`, `ownership_allocations`, `mortgages` |

Cost codes list in `sort_order, code` order and WBS packages in `sort_order, wbs_code` order; the
other registers list newest first. An ownership allocation's `unit_count` counts the units linked to
it, or, while no unit links to an allocation of that owner type, the units with that `allocation`.

## Register routes

Every register supports:

- `GET /{register}?q=&status=&limit=&offset=` (paginated)
- `POST /{register}` (201)
- `PUT /{register}/{row_id}`
- `DELETE /{register}/{row_id}` (204)

Inputs reject unknown fields. Derived response values (for example allocation counts, budget
totals, feasibility results, and unit statuses) are computed by the service and are not duplicated
in storage. Mortgage actions synchronize `units.is_mortgaged` in the same transaction.

## Data and migration

Revision `0119` adds the Planning & Commercial tables, extends units and price components, assigns
inventory numbers to existing units, backfills price-component tenancy, and enables forced
organization RLS for the new tenant tables. It also retains existing land-allocation records and
the `/land-allocation` endpoint for compatibility. New records use project-scoped foreign keys,
database checks, and tenant RLS.

The project deletion guard includes all new project-owned Planning & Commercial records. A project
containing any such data must be archived rather than deleted.

## Scope note

This documents the backend API contract. Frontend pages and typed UI clients are separate work;
the existence of these routes alone does not mean they are wired into the UI.
