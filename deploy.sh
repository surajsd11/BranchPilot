#!/usr/bin/env bash
# Deploys to this VM: pull -> build -> migrate -> restart. Meant to run ON the
# Azure VM (in the repo clone at /opt/cloudagent or wherever it lives there),
# not on your laptop -- see claude/deployment-plan.md sections 4-5.
#
# `git pull` takes whatever branch this clone is checked out on, which is not
# necessarily the one you have been working on. The script prints it before
# and after, so a deploy is never ambiguous about what it shipped.
#
# Migrations run in a one-off `run --rm` container, so the app's worker count
# is irrelevant to them -- there is no concurrent-migration race regardless of
# how many uvicorn workers `backend` starts.
#
# Usage:  ./deploy.sh          (from the repo root, on the VM)

set -eo pipefail
cd "$(dirname "$0")"

if [ ! -f .env.prod ]; then
  echo "No .env.prod found. Copy .env.example as a starting point, fill in" \
       "real production values, and save it as .env.prod first."
  exit 1
fi

echo "==> Deploying branch '$(git rev-parse --abbrev-ref HEAD)' in $(pwd)"
echo "    before: $(git rev-parse --short HEAD)  $(git log -1 --format=%s)"
git pull
echo "    after:  $(git rev-parse --short HEAD)  $(git log -1 --format=%s)"

# --env-file is required here, not optional: Docker Compose only reads a
# file literally named `.env` for its own `${VAR}` substitution (used by
# docker-compose.prod.yml's postgres service for ${POSTGRES_PASSWORD}) --
# without this flag that variable silently resolves to empty instead of
# erroring, which is a much worse failure mode than it sounds.
COMPOSE="docker compose --env-file .env.prod -f docker-compose.prod.yml"

# Build BEFORE migrating, not after. The Dockerfile COPYs the source into the
# image and nothing is bind-mounted, so `compose run backend alembic ...`
# executes whatever migrations are in the image it finds. Run against a stale
# image that predates this pull and the new revisions are simply absent --
# alembic reports "already at head" and the deploy proceeds to start new code
# against an old schema. Silent, and exactly the kind of failure that is
# painful to diagnose after the fact.
echo "==> Building images from the pulled source"
$COMPOSE build

# Print the revision on both sides of the upgrade. The failure this guards
# against is silent by nature: alembic exits 0 and says "already at head" when
# the revisions it can see are already applied, so a migration that never ran
# looks exactly like one that had nothing to do. Seeing the before/after in the
# deploy output is what makes "did the schema actually move?" answerable
# without going and asking the database afterwards.
revision() {
  $COMPOSE exec -T postgres psql -U cloudagent -d cloudagent -tAc \
    "select version_num from alembic_version" 2>/dev/null || echo "(unavailable)"
}

echo "==> Applying database migrations"
echo "    schema before: $(revision)"
$COMPOSE run --rm backend \
  uv run --package cloudagent-core alembic -c cloudagent_core/alembic.ini upgrade head
echo "    schema after:  $(revision)"

echo "==> Restarting all services"
$COMPOSE up -d

echo "==> Done. Tail logs with: docker compose --env-file .env.prod -f docker-compose.prod.yml logs -f"
