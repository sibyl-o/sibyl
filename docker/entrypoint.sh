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
fi

exec sibyl "$@"
