# Sales planning, payments and cash flow: implementation status

Branch `feat/sales-planning-payments-cashflow-be` (from `origin/development` at `f70d631`). Nothing is
committed, pushed or deployed. Contract: RC2 (`Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json`, sha256
`63bf2cf1…761c9`, kept byte for byte beside this file). Full runtime export: `openapi.json`;
hashes and the operation list: `manifest.json`; route by route: `ROUTE_MAP.md`.

| | Before | After |
|---|---|---|
| Operations | 872 | 966 (68 RC2 + 20 RC3 + 6 RC3.1, nothing removed) |
| Alembic head | 0119 | 0123 |
| Runtime export sha256 | `6b1c899b…a797d02` | `0ca3044f…c154d84` |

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

## Cash flow outflows (RC3.1, migration 0123)
Forecast outflows now come from the ERP's own records (`outflow-integration.md`, `rc3-to-rc3_1-changelog.md`).

| Requirement | State |
|---|---|
| 1-2 Procurement, purchase orders, supplier payment schedules | **no such module in this ERP**: reported `missing` (named dependency), forecast `incomplete`, never zero |
| 3 Contractor and subcontractor certified bills | done: stages committed (claimed), certified (`records_verified`), approved, scheduled (queued payment), actual, overdue; retention undated and `committed` |
| 4 Vendor invoices | contractor bills only; other vendor invoices `missing` (no accounts-payable module); vendor payments entered as expenses are counted as paid |
| 5 Payroll | done: pay runs (paid / approved) and, for months without a run, salary structures as `planned`; organization-level payroll is split over assigned projects, unassigned pay is reported |
| 6 Site labour, contractor wages | unbilled labour `committed`; billed muster rolls not counted twice; wage registers deliberately not counted (the contractor's bill covers them) |
| 7-8 Project expenses, marketing | actual expenses and spend (as before); approved marketing budget less spend as `planned` |
| 9 Customer refunds | approved / actual; a settled refund already entered as a refund expense is counted once |
| 10 Loans | simple monthly interest as `planned`; principal repayment `missing` (no schedule exists) |
| 11 Other liabilities | `missing`: statutory fees, land consideration and legal obligations carry no amounts or paid status |
| Double counting | one chain per bill (paid / queued / payable); labour vs bill by muster roll; expense vs contractor payment by reference and amount; refund vs refund expense |
| Categories | planned, committed, certified, approved, scheduled, actual, overdue on every entry; `getOutflowSummary` keeps actual, committed and projected apart and checks opening + in - out = closing |
| Project-wise and consolidated | per project as before; `getConsolidatedForecast` adds the latest forecast of each project (unknown stays unknown) |
| Shortage alerts, drill-down, scenarios, audit history | reserve-breach action (existing) with first breach and peak gap in the summary; `listOutflowEntries`; scenarios apply cost multiplier and payable shift to outflows; `listForecastRuns` and a `forecast_job` audit row per publication |
| Recalculation when sources change | the worker's stale sweep (fingerprint of every source read) queues one fresh run; tested for a change in another module's records |
| Jobs: scheduling, retry, concurrency, duplicates, recovery | retry with back-off, lost-worker recovery, coalesced duplicates (existing tests) plus three workers sweeping one change: one refresh, one run, then nothing |
| Settings | `forecast-settings` (contractor payment days, restricted cash share); previously unsettable |

## Gap resolution (RC3, migration 0122a)
Everything below is implemented and has an automated test. RC2 is untouched (68/68 operations, sha256 in
`manifest.json`); RC3 is `openapi_rc3.json` (20 operations that are not in RC2). See `rc2-to-rc3-changelog.md`.

| # | Gap reported by the frontend | Resolution | Test |
|---|---|---|---|
| 1 | server-side marketing Excel import | `previewImport`/`confirmImport` `kind=marketing` -> one draft plan, nothing spent | `test_planning_import_kinds_api.py` |
| 2 | customer collection Excel import | `kind=receivables` -> collection follow-ups; refuses paid/unknown/duplicate/amount-mismatch rows; no money posted | same |
| 3 | dispute document attachments | `uploadDisputeDocument`, `listDisputeDocuments`; purpose `dispute_evidence`, sniffed, scanned, download needs a clean scan | `test_rc3_api.py` |
| 4 | refund linkage | `listRefundLinks`: customer, booking, flat, original receipt | `test_rc3_api.py` |
| 5 | latest forecast | `getLatestForecast` by project and optional scenario | `test_rc3_api.py` |
| 6 | notification deep links | server writes the frontend routes, with `focus=<record>` / `/crm/sales/planning/<id>` | `test_planning_automation.py` |
| 7 | certification permissions | `certification:view/certify/revoke/adjust` gate every certificate and adjustment operation; legacy milestone approval needs none of them | `test_planning_supplement_api.py`, `test_permissions.py` |
| 8 | salesperson and channel-partner targets | `getPlanAllocations`/`setPlanAllocations` (capped by the plan's month totals, per kind) | `test_rc3_api.py` |
| 9 | inventory exclusion reasons | `getPlanExclusions`/`setPlanExclusions`, seven reasons, blocking `unit_excluded` | `test_rc3_api.py` |
| 10 | revision history with mandatory reasons | `listPlanRevisions`; `revise` needs a reason (sales and marketing plans) | `test_rc3_api.py`, `test_sales_plans_api.py` |
| 11 | budget drafts on approval | done in the first follow-up pass (once per plan version and month) | `test_planning_automation.py` |
| 12 | reminder consent and templates | done in the first follow-up pass | `test_planning_automation.py` |
| 13 | notification read state | existing notifications module; reading never resolves an action | `test_planning_automation.py` |
| 14 | independent-session concurrency | `tests/test_planning_concurrency.py`, own database, committed data | same |
| 15 | forecast worker | `app.cli run-forecasts`; run live on the demo database | `test_planning_automation.py`, live run |

A live demo backend with synthetic data is described in `frontend-integration-guide.md`
(`scripts/seed_planning_demo.py`); module-by-module flow and its protections are in
`MODULE_INTERRELATIONS.md`.

## First follow-up pass (migration 0121 and supplement 1)
| Item | State |
|---|---|
| RBAC: keys for every module, `PERMISSION_MATRIX.md`, `grant-planning-roles` (dry run by default, idempotent, sensitive keys only with `--allow-sensitive`, never touches real users' roles unless a mapping names them), `/planning-access` and `/planning-permission-catalogue` for the frontend | done |
| Action centre = the exception queue: create, assign, escalate (`escalate-actions`), resolve for sales plans, marketing budgets, payment verification, milestone certification, collections, refunds, reserve breaches (cash shortage); notification read state stays in the notifications module, separate from action and approval state | done |
| Marketing budget drafts on final sales-plan approval (funnel targets, monthly targets, reviewer action); replay creates no duplicate; approved versions untouched; spends nothing | done |
| Milestone certification: reference, evidence, versions (append-only), revision, revocation, history, affected agreements/invoice/demand preview, financial impact; issued invoices change only through adjustment proposals | done |
| Reminders: consent, approved template, payment status, outstanding, dispute, cancellation and preference re-checked at dispatch; duplicates prevented; external adapters stay disabled | done |
| Cash reconciliation: recorded, verified, bank-cleared, unreconciled, allocated, unallocated, available, restricted, with a breakdown of differences; legacy API unchanged; a payment is never counted twice | done |
| Forecast worker `run-forecasts`: dedupe, retry with backoff, recovery of lost workers, stale detection, concurrent-run protection; example schedule in `deploy/planning-schedule.example.crontab` (not activated) | done |
| Real multi-session concurrency tests (`-m concurrency`, own database): unit bookings, payment submissions, allocations, milestone approvals, invoice and demand generation, refund requests, forecast recalculation | done |
| Frontend gaps: owner lookup, opening cash source (existing `/bank-accounts`), permission catalogue, booking id mapping, affected-agreements preview. New operations are in `openapi_rc3.json`; RC2 itself is unchanged | done |

## Not done or only partly done (be careful before relying on these)
- No live feeds for purchase/work orders, certified bills, vendor payments or payroll: the forecast
  reports them `missing` in `source_status`; outflows are therefore **incomplete** until those exist.
- Forecast rebuilds are whole-forecast (coalesced, and reused when the input fingerprint is unchanged);
  period-incremental recalculation is not implemented.
- Forecast jobs need the worker (`uv run python -m app.cli run-forecasts`, every minute) and files need
  `scan-documents`. No production schedule is activated.
- HRMS/payroll adapters and customer-facing authorised views are not built.
- Existing organizations keep their roles as set; apply the documented mapping deliberately.
- Pre-existing test failures (16 in the clean baseline, unrelated to this work) are listed in `README.md`;
  the cost-sheet test is order-dependent and also fails on baseline in isolation.

## Migration 0120 (additive)
31 tables, `sales_targets.plan_id`, 4 approval subjects, `btree_gist`, RLS on every new table,
append-only triggers on version/certificate/audit rows. Checked on a clean and an upgraded database,
down to 0119 and back, and by the drift test. Rollback: `alembic downgrade 0119` (delete planning
approval workflows and requests first; the downgrade refuses otherwise).

## Verification actually run
Measured results with commands: `test-results.md` (full suite 16 failed / 3373 passed, 13 identical to the clean-baseline failures; the leak-probe test also fails on clean f70d631 here; RC3, contract, migration, RLS and concurrency tests pass; ruff, format and strict mypy clean).
