# Sales planning, payments and cash flow: handoff

Files here: `IMPLEMENTATION_STATUS.md` (what is done and what is not), `ROUTE_MAP.md` (68 operations and the
legacy resources they build on), `Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json` (design input, unchanged),
`openapi.pre-change.json` and `openapi.json` (runtime exports before and after), `manifest.json` (hashes,
commits, operation list). Regenerate the last two with `uv run python -m scripts.export_planning_contract`.

## Rollout
1. `uv run alembic upgrade head` (0120 is additive and reversible).
2. Grant the new permission keys to the roles that should hold them on the Roles screen. Keep maker and
   checker apart: Accounts holds submit/issue/verify, Project manager (and Administrator) approve.
3. Per project, set up the approval workflows for `sales_plan`, `marketing_plan`, `billing_batch` and
   `refund_request` (Project Management → workflow). Without them submission/approval fails closed.
4. Schedule `uv run python -m app.cli run-forecasts` and `process-outbox` every minute, and `scan-documents`.
5. Set the project's planning configuration (currency, reserve, default plan) and, if needed, a
   `restricted_cash_percent` finance configuration.
6. Map payment-plan stages to certified milestones (payment rules) before the first billing batch. A booking
   whose accepted schedule does not match a registered plan version is excluded (blocking issue), never billed.

## Rollback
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

## Verification run on this branch (disposable PostgreSQL 16, no production data)
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy` (strict): clean.
- Contract: `tests/test_planning_contract.py` — 68/68 operations match RC2 (method, path, operationId, parameters,
  bodies, success schemas, bearer scheme); every legacy operation unchanged; only the 68 added.
- Calculator fixtures (no database): sales receipts to the paisa, funnel, cash flow arithmetic.
- API and database tests under both a superuser and a non-superuser role (row level security applies): plans,
  marketing, rules/batches, evidence, collections, loans, refunds, forecasts, imports/exports, files, events.
- Full suite result and the comparison with the failures that already exist on `f70d631`: see the final report.

## Not exercised
Real ClamAV, S3, live approval workflows with several levels, multi-session concurrency, any frontend, any
live message or payment. No data from outside the disposable database was read.
