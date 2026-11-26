#!/usr/bin/env bash
# Run one scheduled backend command on the server. Called from cron (see docs/DEPLOYMENT.md):
#   ./run-job.sh <command> [args...]        e.g. ./run-job.sh send-messages
# It uses the production compose file and .env.prod, and runs as the database superuser because the
# jobs work across every organization. A job never runs twice at the same time: if the previous run is
# still busy, this run is skipped (flock -n) instead of piling up behind it.
set -euo pipefail
cd "$(dirname "$0")"
export COMPOSE_FILE=docker-compose.prod.yml

JOB="${1:?usage: run-job.sh <command> [args...]}"
[ -f .env.prod ] || { echo "Missing .env.prod (copy .env.prod.example and fill it in)."; exit 1; }
set -a
. ./.env.prod
set +a

exec flock -n "/tmp/construction-job-${JOB}.lock" \
  docker compose run --rm \
    -e DATABASE_URL="postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@db:5432/construction" \
    api python -m app.cli "$@"
