# Construction Backend

FastAPI + PostgreSQL backend for the Bonsai OS construction platform (frontend: `Construction_frontend`).

Stack: Python 3.13, FastAPI, SQLAlchemy 2 (async, asyncpg), Alembic, Pydantic v2, uv, pytest, ruff, mypy (strict).

## Quick start

```bash
uv sync                                  # install dependencies
cp .env.example .env                     # then edit if your Postgres differs
docker compose up -d db                  # Postgres on :5432 (or use any local Postgres, see .env)
uv run alembic upgrade head              # create the schema
uv run python -m app.cli seed-dev        # local only: a demo organization and Administrator to sign in as
uv run uvicorn app.main:create_app --factory --reload
```

Optional demo data, so every screen has something to show (local only; needs the API above running): 48 leads
with repeat enquiries, spend, lists, segments, scoring, campaigns, templates, consents, a WhatsApp send to the
local log and automations, in one project (created if missing). Running it twice changes nothing.

```bash
uv run python scripts/seed_demo.py                  # project "my home" on http://localhost:8000
uv run python scripts/seed_demo.py --api http://localhost:8001 --project "Cedar"
```

`seed-dev` prints the login it created (`admin@demo.test` / `Construction-Dev-2026` by default; override with
`--email`, `--password`, `--organization`, `--name`). It refuses to run outside the local and test environments, and
needs a database user that can see every organization (the owner or a superuser), because it runs outside any tenant.
Sign in with it on the frontend (`Construction_frontend`, `VITE_API_URL=http://localhost:8000`).

Operator commands (they need the same database access as `seed-dev`):

```bash
# Support registration from a shell: creates the organization and emails its first Administrator an invitation.
uv run python -m app.cli register-organization --name "Acme Builders" --admin-name "Asha Rao" --admin-email asha@acme.example
# Delete spent tokens, old rate limit counters and notifications older than 90 days. Run it daily from a scheduler (cron, Task Scheduler, ...).
uv run python -m app.cli purge-expired
# Write the in-app reminders that have come due (follow-ups, site visits, holds, overdue invoices). Run it every 5 minutes.
uv run python -m app.cli notify-due
# Owner documents: virus scan new uploads with ClamAV (CLAMAV_HOST); a file cannot be downloaded until it is clean.
# Run it every minute. Locally without ClamAV, `scan-documents --trust` marks files clean (local/test only).
uv run python -m app.cli scan-documents
# Remove files of owner documents deleted more than 30 days ago. Run it daily.
uv run python -m app.cli purge-documents
# Send queued campaign and automation messages, and place queued AI calls (docs/OUTREACH.md). Run it every minute.
uv run python -m app.cli send-messages
# Run every active automation once (docs/AUTOMATIONS.md). Run it every minute.
uv run python -m app.cli run-automations
```

New customers ask for access on the public form (`/request-access` in the frontend). The platform team reviews
the requests, and approving one registers the organization and emails its first Administrator:

```bash
uv run python -m app.cli access-requests               # pending requests (--status approved|rejected)
uv run python -m app.cli approve-request <id>          # creates the organization, sends the invitation
uv run python -m app.cli reject-request <id> --reason "Could not verify the company"
```

Set `SUPPORT_NOTIFY_EMAIL` to have new requests announced to the platform team's inbox.

Leads (`docs/LEADS_REQUIREMENTS.md`): the team enters or imports leads, and outside systems post them to
`POST /api/v1/intake/leads` with an `X-Intake-Key` (create one per source and project with
`POST /api/v1/projects/{id}/lead-sources/{source_id}/intake-keys`; the key is shown once). Intake payloads hold
personal data and are cleared after `INTAKE_PAYLOAD_RETENTION_DAYS` (default 90) by `purge-expired`, so keep that
daily job running. `DEFAULT_PHONE_REGION` (default `IN`) is the country phone numbers are read in.

Sales (`docs/SALES_REQUIREMENTS.md`): a lead is converted to an opportunity (`POST .../leads/{id}/convert`), moves
through per-project stages, can be quoted with a cost sheet and is finally booked (`POST .../bookings`, which needs an
`Idempotency-Key` header). A booking moves the unit, its hold, parking bays, the opportunity and the lead together in
one transaction; registering, cancelling, reassigning and repricing are manager actions (`sales:manage_bookings`).

Organization logo (`docs/ORGANIZATION_LOGO.md`): one PNG or JPEG per organization, set by an Administrator
(`PUT /api/v1/organization/logo`, `roles:manage`) or by support (`PUT /internal/v1/organizations/{id}/logo`), read by
every user (`GET /api/v1/organization/logo`) and announced as `organization.logo_version` in the session data.

Notifications (`docs/NOTIFICATIONS.md`): the bell's own list per person (`GET /api/v1/notifications`, unread count, mark
read, clear, and the bulk versions). Any signed-in user may call them; they only ever see their own. Other modules create
them through `app/modules/notifications/interface.py`.

Projects belong to an organization: every signed-in member can read their organization's projects, and changing them
needs the `roles:manage` permission until a dedicated projects permission is defined. Another organization's projects
are invisible (404), enforced in the queries and again by row level security.

Project setup (`docs/PROJECT_SETUP.md`): a new company has no project, so its Administrator adds one
(`POST /api/v1/projects`, the code is optional), sees what is still missing (`GET /api/v1/projects/{id}/setup`) and
generates towers and all their flats in one request (`POST /api/v1/projects/{id}/structure/generate`).

Global search (`docs/SEARCH.md`): one box over leads, opportunities, buyers, bookings, units, partners and invoices
(`GET /api/v1/search?q=...`), each group only for a member who may read that kind of record, with phone numbers and
emails masked.

API docs: http://localhost:8000/docs (disabled when `ENVIRONMENT=production`).
Probes: `/health/live`, `/health/ready` (checks the database).

## Security configuration

Local and test run with development defaults. **Staging and production refuse to start** unless
`JWT_SECRET` (32+ random characters), `SUPPORT_KEY_HASHES`, an explicit `CORS_ORIGINS` (no `*`), an
`SMTP_HOST` (the console email backend is refused), `AUTH_COOKIE_SECURE=true`, and production-grade
argon2 settings are configured. See `.env.example` and `docs/AUTH_REQUIREMENTS.md` (the auth work is built in the order of its section 12).

## Checks (run before every commit)

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Tests use a real Postgres (`TEST_DATABASE_URL`, name must end in `_test`; created automatically). The schema is
built by the Alembic migrations, and `test_migrations.py` fails if a model changed without a migration or a
migration cannot be reversed. Each test runs in a rolled-back transaction.

Install the git hooks once with `uv run pre-commit install`: ruff and mypy run on every commit. The full pytest suite (about 15 minutes) runs in CI with coverage (90% minimum); run it yourself with `uv run pytest` or `uv run pre-commit run --hook-stage manual pytest`. Postgres must be running (see above).

## Code graph

`graphify-out/graph.json` is a map of the code (files, functions, classes and who calls whom). An AI
assistant can ask it "what calls `lead_stage`?" instead of searching many files, which saves time
and tokens. It is built on your machine from the code alone: no AI model, no network, no API key.

**One-time setup per machine** (the version is pinned; it is also in `scripts/graph_tool.py`):

```
uv tool install "graphifyy==0.9.121"      # then open a new terminal (or: uv tool update-shell)
uv run python scripts/graph_tool.py setup # registers the merge rule for the graph in this clone
uv run pre-commit install                 # the commit hook that keeps the graph current
```

**Day to day you do nothing extra.** When you commit, the hook updates the graph (about 10 to 15
seconds) and adds it to the same commit, so the code and its graph arrive on GitHub together and a
`git pull` gives you both. If a commit does not change the code's shape, the graph file is left
exactly as it was. Without Graphify installed a commit still works; the hook only says the graph was
not updated, and the "Code graph" check on the pull request reports it.

**Ask it things** (use exact names; they are much better than free text):

```
graphify explain "lead_stage"             # where it is, who imports it, who calls it
graphify path "LeadService" "lead_stage"  # how two things are connected
graphify query "lead stage"               # broader, noisier
```

If `git pull` reports a conflict in `graphify-out/graph.json`, run the `setup` line above (it was
missing), then `git checkout --theirs graphify-out/graph.json && graphify update .` and commit.
Skip the hook once with `GRAPHIFY_SKIP_HOOK=1 git commit ...`. The graph holds names and paths from
the code, so do not publish it outside the team. Remove everything with `graphify uninstall`.

## Layout

```
app/
  main.py            app factory (middleware, error handlers, routers)
  core/              settings, logging, error envelope, pagination, request-id middleware
  db/                declarative base + mixins, session, model registry for Alembic
  api/               shared dependencies and the /api/v1 router
  modules/<name>/    one folder per business module
migrations/          Alembic (async), one revision per schema change
tests/
```

### Module rules

A module owns its `models.py`, `schemas.py`, `repository.py` (queries only), `service.py` (rules and commits) and
`router.py` (HTTP only). Modules must not import each other's internals; shared code goes in `app/core` or
`app/db`. `modules/projects` is the reference implementation.

Adding a module:

1. Create `app/modules/<name>/` following `projects`.
2. Import its models in `app/db/registry.py` and its router in `app/api/router.py`.
3. `uv run alembic revision --autogenerate -m "<what changed>"`, review the file, then `alembic upgrade head`.
4. Add tests under `tests/`.

## Conventions

- Errors are always `{"error": {"code", "message", "details", "request_id"}}`; raise `AppError` subclasses from services.
- Every response carries `X-Request-ID`; the id is also in each log line.
- Configuration comes only from environment variables (see `.env.example`). Never commit `.env`.
