#!/usr/bin/env bash
# Restore Sibyl PostgreSQL database from backup via Docker
# Usage: ./scripts/db-restore.sh [backup_file]
#   If backup_file is specified, copies it to backups/latest.dump first.
set -euo pipefail

if [ "${1:-}" != "" ]; then
    echo "Using backup file: $1"
    cp "$1" backups/latest.dump
fi

if [ ! -f backups/latest.dump ]; then
    echo "ERROR: No backup file found. Run db-backup.sh first or provide a file."
    exit 1
fi

echo "Restoring from backups/latest.dump ($(du -h backups/latest.dump | cut -f1))..."
docker compose run --rm restore
echo "Restore complete."
