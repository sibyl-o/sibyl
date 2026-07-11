#!/usr/bin/env bash
# Smart odds ingestion wrapper — runs every 15 minutes via systemd timer.
#
# Game-day logic:
#   In-season (Sep-Feb) + game day (Thu/Sun/Mon) → run hourly
#   In-season + non-game day → run at 2-hour boundaries only
#   Off-season (Mar-Aug) → skip entirely
#
# Credit cost is additionally bounded by the Python budget pacer (OddsBudget):
# even if this wrapper fires, the ingester skips the actual API call when the
# monthly free-tier allowance (500) is paced out. This wrapper just avoids
# spawning the process 96×/day for what the pacer would mostly reject anyway.
#
# Exits 0 on skip (systemd sees success).
set -euo pipefail

# Prefer the gmk deploy path; fall back to alternate layouts / PATH. The old
# hardcoded /opt/sibyl/current/... did not exist on gmk (silent exec failure).
SIBYL_BIN="${SIBYL_BIN:-/home/sibyl/sibyl/.venv/bin/sibyl}"
if [ ! -x "$SIBYL_BIN" ]; then
    for _cand in /opt/sibyl/current/.venv/bin/sibyl "$(command -v sibyl 2>/dev/null || true)"; do
        if [ -n "$_cand" ] && [ -x "$_cand" ]; then SIBYL_BIN="$_cand"; break; fi
    done
fi
LOG_PREFIX="[odds-smart]"

log() { echo "$LOG_PREFIX $(date '+%H:%M:%S') $*"; }

# --- Determine current month and day-of-week ---
# Use 10# to force base-10 (strips leading zeros portably on BSD + GNU).
MONTH=$((10#$(date '+%m')))   # 1-12, no leading zero
DOW=$(date '+%u')             # 1=Mon ... 7=Sun
HOUR=$((10#$(date '+%H')))    # 0-23
MINUTE=$((10#$(date '+%M')))  # 0-59

# --- Off-season handling ---
# Mar-May: schedule not out / no lines posted — skip entirely.
# Jun-Aug: bookmakers post lookahead lines for the UPCOMING season after the
# schedule release — capture ONCE A WEEK (Mon 12:xx LOCAL, matching the
# script's pre-existing local-time day/hour math) so the earliest
# available snapshot becomes each game's opening line (the v5 market-feature
# family trains on openings; #1248/#1258). Cost: 1 call x 2 markets weekly —
# trivial within the paid 20K/month plan (ODDS_API_MONTHLY_LIMIT).
if [ "$MONTH" -ge 3 ] && [ "$MONTH" -le 5 ]; then
    log "Off-season (month=$MONTH) — skipping"
    exit 0
fi
if [ "$MONTH" -ge 6 ] && [ "$MONTH" -le 8 ]; then
    if [ "$DOW" -ne 1 ] || [ "$HOUR" -ne 12 ] || [ "$MINUTE" -gt 14 ]; then
        log "Summer lookahead mode (month=$MONTH) — weekly Mon 12:00 cycle only, skipping"
        exit 0
    fi
    log "Summer lookahead capture (month=$MONTH) — running weekly odds ingestion"
    SEASON=$(($(date '+%Y')))
    log "Ingesting lookahead odds: season=$SEASON week=1"
    exec "$SIBYL_BIN" ingest nfl odds --season "$SEASON" --week 1
fi

# --- Game day detection ---
# NFL primary game days: Thursday (4), Sunday (7), Monday (1)
# Saturday games happen in weeks 15-18 (Dec-Jan)
IS_GAME_DAY=false
case $DOW in
    1|4|7) IS_GAME_DAY=true ;;                      # Mon/Thu/Sun
    6)     { [ "$MONTH" -eq 12 ] || [ "$MONTH" -eq 1 ]; } && IS_GAME_DAY=true ;;  # Sat in Dec/Jan
esac

# --- Frequency gating ---
if [ "$IS_GAME_DAY" = true ]; then
    # Hourly on game day (was every 15m = up to 96 runs/day). The budget pacer
    # bounds API spend regardless; this keeps process spawns ~24/day.
    if [ "$MINUTE" -gt 14 ]; then
        log "Game day (dow=$DOW), off-the-hour (minute=$MINUTE) — skipping"
        exit 0
    fi
    log "Game day (dow=$DOW), hourly cycle — running odds ingestion"
else
    # Non-game day: only run at even-hour boundaries (every 2 hours)
    if [ $((HOUR % 2)) -ne 0 ] || [ "$MINUTE" -gt 20 ]; then
        log "Non-game day, off-cycle (hour=$HOUR) — skipping"
        exit 0
    fi
    log "Non-game day, 2h cycle (hour=$HOUR) — running odds ingestion"
fi

# --- Determine current season/week ---
# Season year: Sep-Dec = current year, Jan-Feb = previous year
if [ "$MONTH" -ge 9 ]; then
    SEASON=$(($(date '+%Y')))
else
    SEASON=$(($(date '+%Y') - 1))
fi

# Approximate current week from date (rough — exact week comes from DB schedule)
# Week 1 starts first Thursday of September
# This is a rough heuristic; the ingester handles edge cases
if [ "$MONTH" -ge 9 ]; then
    DAY_OF_SEPT=$(( (MONTH - 9) * 30 + $((10#$(date '+%d'))) ))
    WEEK=$(( (DAY_OF_SEPT / 7) + 1 ))
else
    # Jan-Feb: weeks 18-22 (playoffs + Super Bowl)
    DAY_OF_JAN=$(( (MONTH - 1) * 30 + $((10#$(date '+%d'))) ))
    WEEK=$(( 18 + (DAY_OF_JAN / 7) ))
fi

# Clamp to valid range
[ "$WEEK" -lt 1 ] && WEEK=1
[ "$WEEK" -gt 22 ] && WEEK=22

log "Ingesting odds: season=$SEASON week=$WEEK"
exec "$SIBYL_BIN" ingest nfl odds --season "$SEASON" --week "$WEEK"
