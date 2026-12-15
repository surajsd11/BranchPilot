#!/usr/bin/env bash
# Dumps the production Postgres database and prunes old local backups.
# Meant to run ON the Azure VM via cron (see claude/deployment-plan.md
# section 6) -- single-node self-hosted Postgres is this design's one
# real single point of failure, so this is the one place the deployment
# deliberately spends effort rather than cutting the corner.
#
# Install as a daily cron job, e.g. /etc/cron.d/cloudagent-backup:
#   0 3 * * * root /opt/cloudagent/backup.sh >> /var/log/cloudagent-backup.log 2>&1
#
# Optional offsite copy: set AZURE_STORAGE_ACCOUNT + AZURE_STORAGE_CONTAINER
# in the environment (or export them above the cron line) to also push
# each dump to Azure Blob Storage via `az storage blob upload` -- cheap
# insurance against losing the VM itself, not just the disk.

set -eo pipefail
cd "$(dirname "$0")"

BACKUP_DIR="./backups"
RETENTION_DAYS=14
DATE="$(date +%F)"

mkdir -p "$BACKUP_DIR"

echo "==> Dumping database ($DATE)"
# --env-file matches deploy.sh's invocation -- not load-bearing for `exec`
# itself (the running container already has its env baked in), but keeps
# every compose invocation in this repo consistent about how .env.prod
# is passed.
docker compose --env-file .env.prod -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U cloudagent cloudagent | gzip > "$BACKUP_DIR/$DATE.sql.gz"

echo "==> Pruning local backups older than $RETENTION_DAYS days"
find "$BACKUP_DIR" -name "*.sql.gz" -mtime "+$RETENTION_DAYS" -delete

if [ -n "$AZURE_STORAGE_ACCOUNT" ] && [ -n "$AZURE_STORAGE_CONTAINER" ]; then
  echo "==> Uploading to Azure Blob Storage ($AZURE_STORAGE_ACCOUNT/$AZURE_STORAGE_CONTAINER)"
  az storage blob upload \
    --account-name "$AZURE_STORAGE_ACCOUNT" \
    --container-name "$AZURE_STORAGE_CONTAINER" \
    --name "$DATE.sql.gz" \
    --file "$BACKUP_DIR/$DATE.sql.gz" \
    --overwrite
else
  echo "==> Skipping offsite upload (AZURE_STORAGE_ACCOUNT/AZURE_STORAGE_CONTAINER not set)"
fi

echo "==> Backup complete: $BACKUP_DIR/$DATE.sql.gz"
