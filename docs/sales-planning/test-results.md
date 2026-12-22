# Test results (measured 2026-12-21, disposable PostgreSQL 16 on 127.0.0.1:5599, no production data)

## Static checks (final code)
| Check | Result |
|---|---|
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 547 files already formatted |
| `uv run mypy` (strict) | Success: no issues found in 508 source files |

## Full suite (`uv run pytest`, database `bonsai_test`)
Run on the code as it stood before the RC3 gap work (RC3 tests were added afterwards and run separately below).

**16 failed, 3373 passed in 44 min.** Compared by test name with the 16 failures of the clean `f70d631` baseline:

| Result | Count | Tests |
|---|---|---|
| Same failure as baseline | 13 | analytics funnel (2), crm_w1b milestones template (2), identity permissions load (1), permissions default roles (1), sales_api (5 of 6), search (2) |
| Baseline failure that passed this time | 2 | `test_module_permissions_match_the_frontend_catalogue` (order/timing artefact), `test_the_cost_sheet_list_names_the_buyer_and_the_total[restricted]` (order-dependent; also fails on baseline when run alone) |
| Not in the baseline list | 2 | see below |

The two extra failures were re-run afterwards:
* `test_finance_billing.py::test_a_plan_can_be_changed_and_a_booking_keeps_its_own_copy[superuser]` passes on re-run (it ran while I was running other suites against the same server).
* `test_resources.py::test_traffic_leaves_no_connections_sessions_tasks_or_memory_growth` fails here and **also fails on a clean checkout of `f70d631`** in this environment: the leak probe stalls (8 requests, then ~15 minutes idle at 0 % CPU) until its 15-minute access token expires (401). It is an environment fault, not a change from this branch. It could not be shown to pass on either tree here.

No failure was introduced by this branch that could be reproduced.

## Targeted runs on the final code
| Area | Command | Result |
|---|---|---|
| RC3 operations and import kinds | `pytest tests/test_rc3_api.py tests/test_planning_import_kinds_api.py` | 16 passed (both DB roles) |
| Contract (RC2 68/68, RC3 file matches runtime, no untested operation) | `pytest tests/test_planning_contract.py` | 6 passed |
| Migrations (round trip, drift, chain), row level security | `pytest tests/test_migrations.py tests/test_row_level_security.py` | passed (run alone; one run alongside the full suite hit PostgreSQL `max_locks_per_transaction` exhaustion) |
| Independent-session concurrency | `pytest -m concurrency tests/test_planning_concurrency.py` | 10 passed |
| Workbook reconciliation | `tests/test_sales_plan_calc.py`, `tests/test_planning_transfer_api.py` | in the full suite: Nov to Apr receipts to the paisa (5,252,075 / 10,009,925 / 22,806,462.50 / 28,319,512.50 ...) and the 302,628,000 total |
| Migration 0122 | `alembic upgrade head`, `downgrade 0121`, `upgrade head`, `alembic check` | clean, no drift |

## Flakiness seen in this environment
The host's wall clock and disk made some runs slow or stall (a 21 s pytest run took 16 min wall time; one new test twice failed with an expired token and then passed on re-run, both times alone and in the group). Re-runs are recorded above; nothing was hidden by re-running.

## Live run
Real FastAPI on `127.0.0.1:8099` over the synthetic database: `app.cli run-forecasts` completed one job; planning access, sales plans, latest forecast, ageing, financial position, refund links, exceptions and allocations answered 200 for the Administrator.
