#!/usr/bin/env bash
# Nightly backup to S3: the database (pg_dump) and the uploaded files. Run from cron on the server
# (see docs/DEPLOYMENT.md). Needs the AWS CLI and an instance role that may write to the bucket.
# Keep only 14 days with an S3 lifecycle rule on the bucket, not in this script.
set -euo pipefail
cd "$(dirname "$0")"
export COMPOSE_FILE=docker-compose.prod.yml
set -a
. ./.env.prod
set +a

: "${BACKUP_BUCKET:?set BACKUP_BUCKET in .env.prod}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

docker compose exec -T db pg_dump -U postgres -Fc construction \
  | aws s3 cp - "s3://${BACKUP_BUCKET}/db/construction-${STAMP}.dump"

docker run --rm -v construction_appdata:/data:ro alpine tar czf - -C /data . \
  | aws s3 cp - "s3://${BACKUP_BUCKET}/files/appdata-${STAMP}.tar.gz"

echo "Backed up as ${STAMP}."
