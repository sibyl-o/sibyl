#!/bin/bash
# Daily MLB data update — called by sibyl-mlb-ingest.timer
#
# Runs after games complete (~6 AM ET) to ingest the current season's
# latest results, stats, and standings.
#
# Usage:
#   ./scripts/daily_mlb_update.sh
#   SEASON=2025 ./scripts/daily_mlb_update.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
INGESTION_DIR="${SCRIPT_DIR}/src/sibyl/domains/mlb/ingestion"
SEASON="${SEASON:-$(date +%Y)}"

# roadmap B0: run an R ingest with a telemetry sentinel; WARN on a silent 0-row run.
run_mlb_ingest() {
  local label="$1"; shift
  local tel
  tel="$(mktemp "${TMPDIR:-/tmp}/sibyl-mlb-tel.XXXXXX")"
  SIBYL_TELEMETRY_FILE="$tel" Rscript "$@" || { rm -f "$tel"; return 1; }
  local rows=""
  if [[ -s "$tel" ]]; then
    rows="$(grep -oE '"rows":[[:space:]]*[0-9]+' "$tel" | grep -oE '[0-9]+' | head -1 || true)"
  fi
  rm -f "$tel"
  if [[ -z "${rows:-}" ]]; then
    echo "  NOTE: ${label} emitted no telemetry sentinel"
  elif [[ "$rows" -eq 0 ]]; then
    echo "  WARNING: ${label} ingested 0 rows (possible silent no-data)"
  else
    echo "  ${label}: ${rows} rows"
  fi
}

echo "=== MLB Daily Update (season ${SEASON}) ==="
echo "Timestamp: $(date -Iseconds)"
echo ""

# Core game data (games, standings)
echo "--- Ingesting games ---"
run_mlb_ingest games "${INGESTION_DIR}/ingest_games.R" --seasons "${SEASON}"

echo "--- Ingesting standings ---"
run_mlb_ingest standings "${INGESTION_DIR}/ingest_standings.R" --seasons "${SEASON}"

# Player stats (batting, pitching)
echo "--- Ingesting batting stats ---"
run_mlb_ingest batting "${INGESTION_DIR}/ingest_batting.R" --seasons "${SEASON}"

echo "--- Ingesting pitching stats ---"
run_mlb_ingest pitching "${INGESTION_DIR}/ingest_pitching.R" --seasons "${SEASON}"

echo ""
echo "=== MLB Daily Update Complete ==="
echo "Timestamp: $(date -Iseconds)"
