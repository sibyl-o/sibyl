#!/usr/bin/env bash
# Weekly IN-SEASON NFL odds backfill — the missing producer of the
# `market_type='opening'` rows the NFL v5 market features read.
#
# Why this exists (measured 2026-09-08): `market_features.py` says its opening
# rows "appear only once the weekly in-season backfill has run inside its
# T−7d window (v5 ops checklist item)" — but no such timer existed anywhere in
# deploy/. The only odds unit was sibyl-ingest-odds.{service,timer}, the
# 15-minute LIVE scraper, which writes API market keys ('spreads', 'totals'),
# never 'opening'. Consequence: season 2026 had 0 of 272 games with an opening
# line, so every v5 market feature would have been NaN in Week 1. (2024:
# 265/285, 2025: 262/285 — both from ad-hoc manual runs.)
#
# What it does: `sibyl ingest nfl odds-backfill` is TARGETED —
# get_missing_snapshot_dates() returns only (date, opening|closing) pairs for
# games with no odds_history coverage, so a caught-up re-run is nearly free.
# run_backfill additionally drops snapshot dates in the FUTURE (default cutoff
# = today UTC), which is what makes a weekly schedule affordable: the raw
# needed-list mid-season is ~146 dates, of which only the handful already
# elapsed are fetchable. Historical calls bill 20 credits each (2 markets x 10),
# and a snapshot the venue serves with ZERO events is recorded terminal so it
# is not re-billed weekly for the rest of the season.
#
# Exits 0 on an off-season skip (systemd sees success). A real backfill failure
# propagates its non-zero exit.
set -euo pipefail

# Prefer the gmk deploy path; fall back to alternate layouts / PATH — same
# resolution block as deploy/scripts/ingest-odds-smart.sh (the old hardcoded
# /opt/sibyl/current/... path did not exist on gmk: silent exec failure).
SIBYL_BIN="${SIBYL_BIN:-/home/sibyl/sibyl/.venv/bin/sibyl}"
if [ ! -x "$SIBYL_BIN" ]; then
    for _cand in /opt/sibyl/current/.venv/bin/sibyl "$(command -v sibyl 2>/dev/null || true)"; do
        if [ -n "$_cand" ] && [ -x "$_cand" ]; then SIBYL_BIN="$_cand"; break; fi
    done
fi
LOG_PREFIX="[odds-backfill]"

log() { echo "$LOG_PREFIX $(date '+%H:%M:%S') $*"; }

# --- Determine current month/year ---
# Use 10# to force base-10 (strips leading zeros portably on BSD + GNU) —
# same idiom as ingest-odds-smart.sh.
MONTH=$((10#$(date '+%m')))   # 1-12, no leading zero
YEAR=$((10#$(date '+%Y')))

# --- Season window ---
# In-season is September (9) through early February (2): the 2026 season's
# last snapshot dates (Super Bowl kickoff−7d) land in early Feb 2027.
#
# MARCH ALSO RUNS, deliberately. February is in-season and March is not, so a
# skip that started on Mar 1 would strand any February snapshot the February
# runs had not yet taken — the Super Bowl's kickoff−7d/−1d among them — and
# strand it PERMANENTLY, because the next scheduled run is in September and
# September computes the NEW season year. That is the seven-month silent gap
# this unit exists to end, rebuilt at the season boundary. A March run drains
# that tail: every February snapshot date has elapsed, so the future filter
# lets them all through, and four Tuesdays is ample.
#
# The cost of extending is ~nil. A caught-up March run is one SQL query and
# exits without touching the API: get_missing_snapshot_dates() returns the
# uncovered games, the future filter drops nothing (it is all past), and any
# date the venue answered empty is now terminal — so there is nothing left to
# ask for. April-August is skipped because by then the tail is drained and the
# next season's schedule has not landed.
# (Distinct from ingest-odds-smart.sh's Jun-Aug "summer lookahead" mode: that
# captures live lookahead lines for the UPCOMING season; this unit backfills
# the historical opening/closing snapshots of games already on the schedule.)
if [ "$MONTH" -ge 4 ] && [ "$MONTH" -le 8 ]; then
    log "Off-season (month=$MONTH) — skipping"
    exit 0
fi

# --- Season year ---
# NFL seasons are labeled by START year: Sep-Dec = this calendar year,
# Jan-Mar (playoffs, Super Bowl, and the March catch-up) = the PREVIOUS one.
# This mirrors the rule in src/sibyl/domains/nfl_props/parser.py (`season =
# cal_year - 1 if month <= 2 else cal_year`, ~line 119) and
# ingest-odds-smart.sh's own season block — it is duplicated here deliberately
# (shell cannot import it), not by oversight. March lands on the `else` branch
# and so already targets the season that just ENDED, which is exactly the
# backlog the March window exists to drain.
if [ "$MONTH" -ge 9 ]; then
    SEASON=$YEAR
else
    SEASON=$((YEAR - 1))
fi

log "In-season (month=$MONTH) — backfilling missing odds snapshots for season $SEASON"
exec "$SIBYL_BIN" ingest nfl odds-backfill --start-season "$SEASON" --end-season "$SEASON"
