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

ARTIFACT="${SIBYL_FESTINA_V7_ARTIFACT:-/home/sibyl/sibyl/data/festina/equities_v7.json}"
MAX_AGE_HOURS="${SIBYL_FESTINA_V7_MAX_AGE_HOURS:-72}"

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
    exit 1
fi

echo "[festina-freshness-gate] OK: $ARTIFACT is ${AGE_HOURS}h old (under ${MAX_AGE_HOURS}h)."
exit 0
