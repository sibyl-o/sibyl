#!/usr/bin/env bash
# wait_for_postgres.sh — block until the Sibyl Postgres container is
# accepting connections, then exit 0. Returns non-zero after the
# timeout so the caller's ExecStart can fail-fast rather than burn
# its own TimeoutStartSec.
#
# Used as a systemd ExecStartPre by services that fire near boot and
# depend on the docker-hosted Postgres being ready. The 2026-05-23 +
# 2026-05-24 reboots both surfaced races where sibyl-festina-execute
# (and other DB-dependent services) fired in the first 2-15 seconds
# of boot, before the sibyl-db-1 container had finished starting,
# and crashed with:
#
#   "connection to server at 127.0.0.1, port 5432, failed: Connection refused"
#
# Drop into a service [Service] section as:
#
#   ExecStartPre=/home/sibyl/sibyl/scripts/wait_for_postgres.sh
#
# Tunables via env (or just inline override in the unit):
#   PG_HOST  (default 127.0.0.1)
#   PG_PORT  (default 5432)
#   PG_MAX_WAIT_SEC (default 90)
#
# Why pg_isready and not psql: pg_isready ships with libpq-bin and
# returns standardized exit codes (0=accepting, 1=rejecting, 2=no
# response, 3=no attempt). No password, no schema knowledge needed.

set -euo pipefail

PG_HOST="${PG_HOST:-127.0.0.1}"
PG_PORT="${PG_PORT:-5432}"
PG_MAX_WAIT_SEC="${PG_MAX_WAIT_SEC:-90}"

start=$(date +%s)
while true; do
    if pg_isready -h "$PG_HOST" -p "$PG_PORT" -q; then
        elapsed=$(( $(date +%s) - start ))
        echo "wait_for_postgres: ready after ${elapsed}s (${PG_HOST}:${PG_PORT})" >&2
        exit 0
    fi
    elapsed=$(( $(date +%s) - start ))
    if [ "$elapsed" -ge "$PG_MAX_WAIT_SEC" ]; then
        echo "wait_for_postgres: GIVE UP after ${elapsed}s — ${PG_HOST}:${PG_PORT} still refusing" >&2
        exit 2
    fi
    sleep 3
done
