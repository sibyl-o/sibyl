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

echo "=== MLB Daily Update (season ${SEASON}) ==="
echo "Timestamp: $(date -Iseconds)"
echo ""

# Core game data (games, standings)
echo "--- Ingesting games ---"
Rscript "${INGESTION_DIR}/ingest_games.R" --seasons "${SEASON}"

echo "--- Ingesting standings ---"
Rscript "${INGESTION_DIR}/ingest_standings.R" --seasons "${SEASON}"

# Player stats (batting, pitching)
echo "--- Ingesting batting stats ---"
Rscript "${INGESTION_DIR}/ingest_batting.R" --seasons "${SEASON}"

echo "--- Ingesting pitching stats ---"
Rscript "${INGESTION_DIR}/ingest_pitching.R" --seasons "${SEASON}"

echo ""
echo "=== MLB Daily Update Complete ==="
echo "Timestamp: $(date -Iseconds)"
