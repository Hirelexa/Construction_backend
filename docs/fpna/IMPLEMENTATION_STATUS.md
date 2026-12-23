# Financial planning, budgets, treasury and forecasting (RC4): implementation status

Branch `feat/rc4-fpna-be`, created from `main` at `e98174b` (RC2, RC3 and RC3.1 are already in `main`).
Nothing is committed, pushed or deployed. Contract: `Bonsai_RC4_OpenAPI.json`, sha256
`9113bc79f4a1c24958cb774765e0a15f00769b66ce4320430ce64774b081132e`, read and never changed.

## Preflight
* `check_rc4.py --previous` against `openapi.json`, `openapi_rc3.json` and `openapi_rc3_1.json`: no route, id or
  schema collision (966 + 20 + 6 earlier operations).
* The migration graph had **two revisions numbered 0122** after the team's merges (`deliverable_documents` and my
  `rc3_extensions`); every database test errored on it. The RC3 one is now `0122a` (chain 0121, 0122, 0122a,
  0123, 0124 `site_shapes`, 0125). It had only ever been applied to disposable databases.
* The served runtime is compared with the contract by `scripts/check_rc4_runtime.py` (resolves references:
  parameters, bodies, success and every error response, x-permission, x-screens): **0 differences, 61 of 61**.

## Built
| Area | Where | State |
|---|---|---|
| 61 operations, exact ids, status, permission, screens, typed errors | `app/modules/fpna/router.py` (generated from the contract by `scripts/generate_rc4.py`), `contract.py` (81 models) | all served |
| Records (24 tables, row level security, immutable snapshots, 7 approval subjects) | migration 0125a, `models.py` | up, down, up and the drift check clean |
| Calculators (allocation, schedules, utilization, closing balance) | `calc.py`, `tests/test_fpna_calc.py` | tested without a database |
| S01-S06 budgets, 12 months, utilization, allocations | `svc_budget.py` | live |
| S07-S09 carry, spread, transfer, reserve, defer, lapse, supplement; digest; apply once at final approval | `svc_move.py` | live |
| S10 revenue plans and measures | `svc_cash.py` | live (recognized revenue unavailable) |
| S11-S12 cash projection from the owning records | `svc_cash.py` | live |
| S13-S14 company facilities, schedules, draws, repayments, prepayment, reversal | `svc_debt.py` | live |
| S15-S16 bank rows, split and partial matches, reversal, checks, exceptions | `svc_cash.py` | live |
| S17-S18 forecasts, scenarios, jobs, snapshots, organization scope | `svc_forecast.py`, worker in `run-forecasts` | live |
| S19 insights (six rules services) | `svc_insight.py` | live, rules only |
| S20-S22 approvals, month close, locks, reopen, audit, exports | `svc_misc.py`, `base.py` | live |

## Not built or only partly built
* **No procurement, supplier-invoice, loan-register or accounting-recognition source exists**: those feeds are
  `unavailable` and named; the F09 purchase-order chain is shown with the contractor chain (commitment, bill,
  payment) that does exist.
* Lenders, source mappings, departments and cost codes have no operation in the contract: provisioned by tooling.
* Debt evidence reuses the `settlement_evidence` purpose (no treasury purpose or upload grant): contract dependency.
* A match clears the RC4 cash projection; the legacy `reconciliation_matches` are not written back.
* Period locks are enforced by the RC4 services; the upstream finance services (expenses, receipts) do not check them.
* Reopening keeps the snapshot and unlocks the month; later periods' snapshots are not recomputed (the forecast
  fingerprint marks the old forecast stale).
* Transfers between projects are eliminated only for rows keyed `transfer:<ref>` (no inter-project transfer source exists).
* Both-department-owner approval of a transfer is not modelled (departments have no owner).
* Exceptions are generated for bank and budget differences only.
* No model provider: insights are rules only (`confidence` null).
* The approvals queue has `assigned_to` null.
* `Idempotency-Key` is 8 to 100 characters (the contract allows 128).

## Local environment
See `../Implementation_References/RC4_runtime/READY.md`, `frontend-integration-guide.md` and `test-results.md`.
