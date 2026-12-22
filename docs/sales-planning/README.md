# Sales planning, payments and cash flow: handoff

Files here: `IMPLEMENTATION_STATUS.md` (what is done and what is not), `ROUTE_MAP.md` (68 operations and the
legacy resources they build on), `Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json` (design input, unchanged),
`openapi.pre-change.json` and `openapi.json` (runtime exports before and after), `openapi_rc3.json` (the
operations RC3 adds to RC2), `rc2-to-rc3-changelog.md`, `manifest.json` (hashes, commits, operation list),
`contract-validation.md` (every operation: in RC2 or RC3, what it builds on, which tests call it),
`permissions-matrix.md`, `frontend-integration-guide.md`, `MODULE_INTERRELATIONS.md`, `OPERATIONS.md`,
`test-results.md`. Regenerate the exports with `uv run python -m scripts.export_planning_contract
[--share ../Implementation_References/backend_runtime_export]`.

## Rollout
1. `uv run alembic upgrade head` (0120, 0121 and 0122 are additive and reversible).
2. Grant the new permission keys to the roles that should hold them on the Roles screen. Keep maker and
   checker apart: Accounts holds submit/issue/verify, Project manager (and Administrator) approve.
3. Per project, set up the approval workflows for `sales_plan`, `marketing_plan`, `billing_batch` and
   `refund_request` (Project Management → workflow). Without them submission/approval fails closed.
4. Schedule `uv run python -m app.cli run-forecasts` and `process-outbox` every minute, and `scan-documents`.
5. Set the project's planning configuration (currency, reserve, default plan) and, if needed, a
   `restricted_cash_percent` finance configuration.
6. Map payment-plan stages to certified milestones (payment rules) before the first billing batch. A booking
   whose accepted schedule does not match a registered plan version is excluded (blocking issue), never billed.

## Local demo with synthetic data
`scripts/seed_planning_demo.py` fills a disposable local database through the running API (it refuses any
other database); see `frontend-integration-guide.md`.

## Rollback
`alembic downgrade 0122a->0122` drops the allocation and exclusion tables and the dispute-file purpose;
`alembic downgrade 0119` after deleting planning approval workflows/requests. Planning tables are dropped;
legacy invoices, receipts and targets are untouched, except that a downgrade keeps invoices a batch already
issued (they are ordinary invoices). Targets published by a plan stay as ordinary targets once `plan_id` is dropped.

## Legacy reconciliation
- `/cash-flow` counts every recorded receipt as cash. The forecast counts only cleared receipts (bank match
  or verified evidence) as actual and shows the rest as expected, so the two differ until receipts are
  reconciled. `/inflow-projections` and `/sales-targets/report` are untouched and are never added to the forecast.
- An invoice, its letter and its milestone are one obligation; a legacy draft letter is never a second one.
- A booking's stages governed by a payment rule are skipped by the legacy stage/milestone/automation producers
  (`managed_milestones`); everything else behaves exactly as before.

## Verification
Measured results with commands are in `test-results.md`.

## Not exercised
Real ClamAV, S3, live multi-level approval workflows on real people, any browser journey, any live message
or payment. No data from outside the disposable databases was read or changed.
