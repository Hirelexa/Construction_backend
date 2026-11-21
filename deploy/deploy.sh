#!/usr/bin/env bash
# Deploy one image tag on the server. Run by the GitHub deploy workflow over SSH:
#   ./deploy.sh <image-tag>
# Steps: pull the image, start the database, run the migrations, restart the API, wait for it to be
# healthy. If the API does not become healthy, the previous image is put back.
# (Migrations only move forward: a rollback restores the code, not the schema. Keep migrations
# backward compatible for one release, and use the backup for anything worse.)
set -euo pipefail
cd "$(dirname "$0")"
export COMPOSE_FILE=docker-compose.prod.yml

NEW_TAG="${1:?usage: deploy.sh <image-tag>}"
[ -f .env.prod ] || { echo "Missing .env.prod (copy .env.prod.example and fill it in)."; exit 1; }
set -a
. ./.env.prod
set +a

PREVIOUS_TAG="$(cat .current_tag 2>/dev/null || true)"
export TAG="$NEW_TAG"

echo "Deploying $API_IMAGE:$NEW_TAG (previous: ${PREVIOUS_TAG:-none})"
# SKIP_PULL=1 is for a manual first deploy with an image built on the server; CI always pulls.
if [ "${SKIP_PULL:-}" != "1" ]; then
  docker compose pull api migrate
fi
docker compose up -d db
docker compose run --rm migrate

docker compose up -d --remove-orphans api caddy

healthy() {
  docker compose exec -T api python -c \
    "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/ready').status == 200 else 1)" \
    >/dev/null 2>&1
}

for _ in $(seq 1 30); do
  if healthy; then
    echo "$NEW_TAG" > .current_tag
    docker image prune -f >/dev/null
    echo "Deployed $NEW_TAG."
    exit 0
  fi
  sleep 3
done

echo "The API did not become healthy within 90 seconds."
docker compose logs --tail=60 api || true
if [ -n "$PREVIOUS_TAG" ]; then
  echo "Putting back $PREVIOUS_TAG"
  TAG="$PREVIOUS_TAG" docker compose up -d api
fi
exit 1
