#!/usr/bin/env bash
# Idempotent first-run for Mac dev. Brings up PG, waits healthy, applies
# migrations, and runs a consistency self-check.
#
# Designed to be runnable from a fresh clone:
#   cp .env.example .env
#   ./scripts/sibyl-dev-bootstrap.sh
#
# Re-runnable: already-running services are detected and skipped, migrations
# are no-op when already at head.
#
# Exit codes:
#   0  — success
#   1  — required file missing (.env not created)
#   2  — docker compose unavailable
#   3  — PG never became healthy within timeout
#   4  — alembic upgrade failed

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

PG_WAIT_SECS=60
PG_SERVICE=db

# ── colors ───────────────────────────────────────────────────────────
if [ -t 1 ]; then
    BLUE=$'\033[34m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RED=$'\033[31m'; RESET=$'\033[0m'
else
    BLUE=""; GREEN=""; YELLOW=""; RED=""; RESET=""
fi

say()   { printf "%s[bootstrap]%s %s\n" "${BLUE}"  "${RESET}" "$*"; }
warn()  { printf "%s[bootstrap]%s %s\n" "${YELLOW}" "${RESET}" "$*"; }
fail()  { printf "%s[bootstrap]%s %s\n" "${RED}"   "${RESET}" "$*" >&2; }
done_() { printf "%s[bootstrap]%s %s\n" "${GREEN}" "${RESET}" "$*"; }

# ── step 1: .env must exist + DB_PASSWORD must be set ───────────────
if [ ! -f .env ]; then
    fail ".env not found"
    fail "  cp .env.example .env  # then edit DB_PASSWORD"
    exit 1
fi
# Refuse to proceed with the literal placeholder — `.env.example` ships
# DB_PASSWORD=changeme as a "you must override" signal. If the user
# copied without editing, the PG volume gets initialized with that
# string and they'll hit auth failures on every subsequent run.
if grep -qE '^DB_PASSWORD=changeme\s*$' .env; then
    fail ".env still has the placeholder DB_PASSWORD=changeme"
    fail "  Edit .env and pick a value (anything works for dev; PG is loopback-only)"
    exit 1
fi
say ".env present + DB_PASSWORD set"

# ── step 2: docker compose available ────────────────────────────────
if ! command -v docker >/dev/null 2>&1; then
    fail "docker not in PATH; install Docker Desktop or colima"
    exit 2
fi
if ! docker compose version >/dev/null 2>&1; then
    fail "docker compose plugin missing"
    exit 2
fi
say "docker compose available"

# ── step 3: bring up PG ──────────────────────────────────────────────
if docker compose ps --status running --services 2>/dev/null | grep -qx "$PG_SERVICE"; then
    say "PG container already running (skipping up)"
else
    say "starting PG (docker compose up -d $PG_SERVICE)"
    docker compose up -d "$PG_SERVICE"
fi

# ── step 4: wait for healthy ─────────────────────────────────────────
say "waiting up to ${PG_WAIT_SECS}s for PG healthy..."
ELAPSED=0
while [ "$ELAPSED" -lt "$PG_WAIT_SECS" ]; do
    HEALTH=$(docker compose ps --format json "$PG_SERVICE" 2>/dev/null \
        | python3 -c 'import json,sys;d=sys.stdin.read().strip();
print(json.loads(d.splitlines()[0]).get("Health","")) if d else print("")' 2>/dev/null || true)
    if [ "$HEALTH" = "healthy" ]; then
        done_ "PG healthy"
        break
    fi
    sleep 2
    ELAPSED=$((ELAPSED + 2))
done

if [ "${HEALTH:-}" != "healthy" ]; then
    fail "PG did not become healthy within ${PG_WAIT_SECS}s"
    fail "  docker compose logs $PG_SERVICE  # to diagnose"
    exit 3
fi

# ── step 5: alembic migrations ───────────────────────────────────────
say "applying alembic migrations..."
if uv run alembic upgrade head 2>&1 | tail -3; then
    done_ "schema at head"
else
    fail "alembic upgrade failed"
    exit 4
fi

# ── step 6: registry consistency self-check ──────────────────────────
say "running registry consistency check..."
if [ -f scripts/check_registry_consistency.py ]; then
    SIBYL_TEST_MODE=1 uv run python scripts/check_registry_consistency.py 2>&1 | sed 's/^/  /'
else
    warn "scripts/check_registry_consistency.py not yet on this branch"
fi

# ── done ─────────────────────────────────────────────────────────────
done_ "bootstrap complete"
echo
echo "Next:"
echo "  just test          # run unit tests"
echo "  just dev-status    # see what's running"
echo "  just dev-sync-prod # rsync state from gmk (optional)"
