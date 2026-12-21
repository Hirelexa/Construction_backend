# Running the planning jobs

## Local
```bash
uv run python -m app.cli run-forecasts      # work out queued forecasts (retries, recovers a lost worker)
uv run python -m app.cli process-outbox     # booking / approval / billing events (also drafts marketing budgets)
uv run python -m app.cli escalate-actions   # overdue demands become actions; late actions escalate once
uv run python -m app.cli scan-documents --trust   # local only: mark uploaded files clean
```
A forecast requested with `POST /cashflow-forecasts/recalculate` stays `queued` until `run-forecasts` runs.

## What the worker guarantees (all tested: `tests/test_planning_automation.py`, `tests/test_planning_concurrency.py`)
- one job per project, scenario, version and inputs (requests made together share it);
- a failed job waits (2, 4 minutes) and is tried up to 3 times; after that it is `failed` with the reason;
- a job whose worker died (locked for over 10 minutes) is requeued by the next run;
- two workers never run the same scenario at once (row lock `SKIP LOCKED` plus an advisory lock);
- a forecast whose inputs have not changed since is reused instead of rebuilt (`summary.fingerprint`); when
  they changed the forecast is rebuilt in full (no period-level partial rebuild: the full rebuild is the fallback
  and the only path), and an older forecast reads as `stale` in `source_status` until a fresh one exists;
- an older job finishing late never becomes current: the highest job sequence is current.

## Scheduler (review only)
`deploy/planning-schedule.example.crontab` is an example for the existing `run-job.sh`. It is not installed.

## Role grants
```bash
uv run python -m app.cli grant-planning-roles --organization <id> --mapping roles.json            # dry run
uv run python -m app.cli grant-planning-roles --organization <id> --mapping roles.json --apply
uv run python -m app.cli grant-planning-roles --organization <id> --mapping roles.json --apply --allow-sensitive
```
`roles.json`: `{"roles": {"Accounts": ["billing:submit"], "Project manager": ["billing:approve"]}}`. Only planning keys,
never the Administrator, idempotent, roles only (never a user), and a sensitive key (marked `!` in
`PERMISSION_MATRIX.md`) only with `--allow-sensitive` and only when named in the file.
Synthetic users for tests: the default roles of a test organization (`tests/finance_support.py`: Administrator,
Project manager, Sales executive, Accounts, Viewer) — no real user is ever granted anything.
