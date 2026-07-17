#!/usr/bin/env bash
# Daily Postgres backup for the docker-compose stack. Keeps the last 14 dumps.
#
# Install on the server crontab (crontab -e):
#   0 2 * * * /opt/kairos/scripts/backup_db.sh >> /opt/kairos/backups/backup.log 2>&1
#
# Restore:
#   gunzip -c backups/kairos_YYYY-MM-DD_HHMM.sql.gz | \
#     docker compose --env-file .env.production exec -T db psql -U kairos kairos
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p backups

STAMP=$(date +%F_%H%M)
OUT="backups/kairos_${STAMP}.sql.gz"

docker compose --env-file .env.production exec -T db \
    pg_dump -U kairos --clean --if-exists kairos | gzip > "$OUT"

# sanity: a real dump is never tiny
if [ "$(stat -c%s "$OUT")" -lt 1024 ]; then
    echo "ERROR: backup $OUT is suspiciously small — check pg_dump output" >&2
    exit 1
fi

# rotate: keep newest 14
ls -1t backups/kairos_*.sql.gz | tail -n +15 | xargs -r rm --

echo "$(date -Is) backup OK: $OUT ($(du -h "$OUT" | cut -f1))"
