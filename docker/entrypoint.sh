#!/bin/bash
set -e

# Wait for PostgreSQL if DB_HOST is configured
if [ -n "$DB_HOST" ]; then
    echo "Waiting for PostgreSQL at ${DB_HOST}:${DB_PORT:-5432}..."
    timeout=30
    elapsed=0
    until pg_isready -h "$DB_HOST" -p "${DB_PORT:-5432}" -U "${DB_USER:-sibyl}" -q; do
        elapsed=$((elapsed + 1))
        if [ "$elapsed" -ge "$timeout" ]; then
            echo "ERROR: PostgreSQL not ready after ${timeout}s"
            exit 1
        fi
        sleep 1
    done
    echo "PostgreSQL is ready."

    # Apply any pending Alembic migrations.
    # `heads` (plural) — the migration tree has multiple branch tips, and
    # `upgrade head` (singular) errors on a branched tree (audit 2026-05-29).
    if [ -f migrations/alembic.ini ]; then
        echo "Running Alembic migrations..."
        alembic -c migrations/alembic.ini upgrade heads 2>&1 || echo "WARN: Alembic migration skipped (tables may already exist from init scripts)"
    fi
fi

exec sibyl "$@"
