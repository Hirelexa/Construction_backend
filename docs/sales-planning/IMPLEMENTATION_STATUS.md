# Sales planning, payments and cash flow: implementation status

Branch `feat/sales-planning-payments-cashflow-be` (from `origin/development` at `f70d631`). Nothing is
committed, pushed or deployed. Contract: RC2 (`Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json`, sha256
`63bf2cf1…761c9`, kept byte for byte beside this file). Full runtime export: `openapi.json`;
hashes and the operation list: `manifest.json`; route by route: `ROUTE_MAP.md`.

| | Before | After |
|---|---|---|
| Operations | 872 | 940 (the 68 RC2 operations added, nothing removed) |
| Alembic head | 0119 | 0120 |
| Runtime export sha256 | `6b1c899b…d797d02` | `10c09906…cc04a` |

## Decisions that follow the runtime-validation report
- `Performance` → `SalesPlanPerformance`, `RowIssue` → `PlanningImportRowIssue`; every other RC2 name
  is unchanged and no legacy component name changed (tested).
- Wire DTOs are **generated** from RC2 (`app/core/planning_contract.py`), including its conditional
  rules (`allOf` if/then, `minProperties`, `uniqueItems`), which are enforced as validators **and**
  shown in the served schema. Amounts are decimal strings.
- Authentication reuses `HTTPBearer`; permissions are the new registered keys (`sales_planning:*`,
  `marketing_planning:*`, `billing_rules:*`, `billing:*`, `payment_evidence:*`, `collections:*`,
  `loans:*`, `refunds:*`, `forecast:*`, `planning:*`) on top of the untouched `finance:*` and `sales:*`.
  Granular submit/approve/issue/verify/confirm keys keep maker and checker apart. `roles:manage` untouched.
- Approvals use the existing engine (`/approval-requests`): a binding table ties a request to the
  record **and version**; one decision path (a registered hook applies the outcome in the engine's own
  transaction), no self-approval, no matching by text. Without a workflow, submitting a plan or batch
  fails closed (`503 approval_unavailable`), as does approving a refund.
- Payment status values `recorded/bounced/void` are mirrored, not remapped; a legacy receipt is never
  assumed cleared. A submission never makes a second receipt (verify records once through the legacy
  service, key derived from the submission).

## Operations (68/68)
All 68 are implemented with real persistence and guards and exercised by the integration tests below.
Replays of a keyed write return the stored answer; a changed body under the same key is `409`.

| Area | Operations | Where |
|---|---|---|
| Sales plans | list/create/get/update/act/preview/performance | `app/modules/sales/plan_*` |
| Marketing plans | list/create/get/update/act/preview/performance | `app/modules/marketing/plan_*`, `funnel.py` |
| Payment rules | version lookup, list/create/get/update | `app/modules/finance/rcv_billing.py` |
| Billing batches | preview/create/get/act | same |
| Payment evidence | list/create/get/act/evidence | `rcv_evidence.py` |
| Position, statement, ageing, follow-ups | 7 | `rcv_position.py` |
| Loans and refunds | 9 | `rcv_credit.py` |
| Scenarios, jobs, forecasts | 13 | `app/modules/forecast/` |
| Hub: access, approvals, audit, exceptions, configuration, files, import, export | 11 | `app/modules/planhub/` |

## Business rules
| Rule | State |
|---|---|
| Sales receipts: booking, agreement, construction stages, catch-up and increments; exact to the paisa on the shared fixture (₹302,628,000; 123,738,050 to April; 163,682,550 to June) | done, pure calculator tests |
| Weighted target rate = base value ÷ eligible area, zero area has no rate | done |
| Plan activation publishes `sales_targets` (new `plan_id`), legacy `PUT` cannot change published months (409), two active plans cannot overlap (DB exclusion constraint) | done |
| Immutable plan and marketing versions (trigger), audit with request id | done |
| Real booking replaces its assumption (exact unit → configuration → tower), cancellations free the place, carry counted once | done (`booking.changed` event) |
| Funnel worked backwards with exact ratios; fixture 9/45/180/600 and ₹300,000 | done |
| Billing delta `max(0, eligible − prior net)`; ₹8,250,000 example; preview has no side effects; one batch per preview; stale certificate/digest → 409 | done |
| Single billing producer: legacy stage/milestone/automation paths skip stages governed by a payment rule | done |
| Payment evidence: duplicate proof/reference refused, bounce mirrored, clearance needs bank evidence | done |
| Ageing buckets, promise/snooze/dispute/escalate, dispute stops legacy reminders | done |
| Loans: sanction and request are not receipts; money counts only via a linked recorded payment | done |
| Refunds: separate approved outflow, never edits the receipt | done |
| Forecast: one obligation once, opening anchored to reconciled balance, unknown ≠ zero, unscheduled/outside-range kept apart, closing carried not summed, scenarios never write facts | done, engine fixtures |
| Jobs coalesce per project/scenario/version; newest job sequence is current | done |
| Marketing spend already in Finance reports (verified) so it is read once, not linked twice | done |
| XLSX import (sales): explicit period year, mapping, typed validation, preview, draft-only confirm, formulas not run, summary rows ignored | done |
| Exports sanitized, permission-scoped, private storage | done |

## Not done or only partly done (be careful before relying on these)
- Import kinds `marketing` and `receivables` return 422 "not available yet"; only `sales` imports.
- No live feeds for purchase/work orders, certified bills, vendor payments or payroll: the forecast
  reports them `missing` in `source_status` and its notices; the approved budget (no dates) appears as
  unscheduled spending. Outflows are therefore **incomplete** until those feeds exist.
- Certificates come from approved project milestones (`milestone.approved`); there is no separate
  certificate registry, WBS integration or revocation path yet (a re-certification is the next version).
- Rebuilds are whole-forecast, not period-incremental; repeated requests are coalesced.
- Forecast jobs need the worker: `uv run python -m app.cli run-forecasts` every minute. Files need
  `scan-documents` (it now also scans planning files).
- Notification read-state, budget draft creation on plan approval, HRMS/payroll adapters and customer-facing
  authorised-customer views are not built.
- Reminder policy: only the dispute check was added to the legacy reminder run; consent and
  template re-checks at dispatch are not implemented (no live sends exist).
- Concurrency is protected by advisory locks, unique/exclusion constraints and `FOR UPDATE`, but the
  test harness shares one transaction, so true multi-session races are **not** exercised by tests.
- Existing organizations keep their roles as set: grant the new keys on the Roles screen (the
  frontend's permission catalogue must also learn them; `tests/test_permissions.py` records the list).

## Migration 0120 (additive)
31 tables, `sales_targets.plan_id`, 4 approval subjects, `btree_gist`, RLS on every new table,
append-only triggers on version/certificate/audit rows. Checked on a clean and an upgraded database,
down to 0119 and back, and by the drift test. Rollback: `alembic downgrade 0119` (delete planning
approval workflows and requests first; the downgrade refuses otherwise).

## Verification actually run
See `README.md` in this folder for the commands and results.
