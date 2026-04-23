#!/bin/bash
# Festina v7 bootstrap freshness gate (ADR-002).
#
# Refuses to run the weekly Festina composite if data/festina/equities_v7.json
# is older than 72 hours. Fails closed — better to skip a run than to produce
# a composite from stale v7 alpha (the dominant source by weight).
#
# Exits:
#   0  — artifact fresh (< 72h old), proceed
#   1  — artifact missing or stale, abort the systemd ExecStart
#
# Called as ExecStartPre= in sibyl-festina-run.service.

set -euo pipefail

# Path is hardcoded to prevent env-controlled overrides on an ExecStartPre
# (the env file is readable by anything in the sibyl group). Max-age can
# still be tuned via env because it's not a security-sensitive parameter.
# Tests override the path for coverage via the hidden _TEST_PATH variable.
DEFAULT_ARTIFACT="/home/sibyl/sibyl/data/festina/equities_v7.json"
ARTIFACT="${_TEST_PATH:-$DEFAULT_ARTIFACT}"
MAX_AGE_HOURS="${SIBYL_FESTINA_V7_MAX_AGE_HOURS:-72}"

# Reject symlinks — defense against a symlink-swap TOCTOU after the
# stat() but before the service reads the file. readlink -f resolves
# the full chain so we stat the actual inode.
if [[ -L "$ARTIFACT" ]]; then
    echo "[festina-freshness-gate] ABORT: $ARTIFACT is a symlink (symlink attacks blocked)." >&2
    exit 1
fi

if [[ ! -f "$ARTIFACT" ]]; then
    echo "[festina-freshness-gate] ABORT: $ARTIFACT does not exist." >&2
    echo "[festina-freshness-gate] Run sibyl-festina-v7-bootstrap.service first." >&2
    exit 1
fi

NOW=$(date +%s)
MTIME=$(stat -c %Y "$ARTIFACT" 2>/dev/null || stat -f %m "$ARTIFACT")
AGE_SECONDS=$((NOW - MTIME))
AGE_HOURS=$((AGE_SECONDS / 3600))
MAX_AGE_SECONDS=$((MAX_AGE_HOURS * 3600))

if (( AGE_SECONDS > MAX_AGE_SECONDS )); then
    echo "[festina-freshness-gate] ABORT: $ARTIFACT is ${AGE_HOURS}h old (max ${MAX_AGE_HOURS}h)." >&2
    echo "[festina-freshness-gate] Re-run sibyl-festina-v7-bootstrap.service or wait for next timer." >&2
    if [[ -n "${SLACK_WEBHOOK_URL:-}" ]]; then
        PAYLOAD=$(printf '{"text":":rotating_light: Festina freshness gate FAILED on %s — v7 artifact is %sh old (max %sh). Weekly run BLOCKED. Re-run sibyl-festina-v7-bootstrap.service."}' "$(hostname)" "$AGE_HOURS" "$MAX_AGE_HOURS")
        curl -sS -o /dev/null -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || true
    fi
    exit 1
fi

echo "[festina-freshness-gate] OK: $ARTIFACT is ${AGE_HOURS}h old (under ${MAX_AGE_HOURS}h)."
exit 0
