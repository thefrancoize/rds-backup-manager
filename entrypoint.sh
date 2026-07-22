#!/bin/bash
set -e

mkdir -p /data
touch /data/backup.log /data/manifest.json

CRON_SCHEDULE="${BACKUP_CRON:-0 4 * * *}"
echo "$CRON_SCHEDULE cd /app && python backup.py >> /data/backup.log 2>&1" > /etc/cron.d/rds-backup
chmod 0644 /etc/cron.d/rds-backup
crontab /etc/cron.d/rds-backup
echo "Cron scheduled: $CRON_SCHEDULE"

cron

exec uvicorn app.web:app --host 0.0.0.0 --port 8080
