#!/usr/bin/env bash
# Backup Sibyl PostgreSQL database via Docker
# Usage: ./scripts/db-backup.sh
set -euo pipefail

mkdir -p backups
echo "Starting PostgreSQL backup..."
docker compose run --rm backup
echo "Backup complete. Files in backups/"
ls -lh backups/latest.dump
