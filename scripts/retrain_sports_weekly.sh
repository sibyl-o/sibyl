#!/usr/bin/env bash
# Weekly auto-retrain + autonomous promotion gate for sports domains (mlb / nhl).
#
# Autonomous learning loop for sports models (ADR-005 extended to non-equities).
# Replaces the manual `sibyl train <domain>` cadence that fell 15 days behind on
# 2026-05-25 and contributed to the mlb drawdown trip (acc=0.5309, ~random).
#
# What this does:
#   1. Computes seasons window: trailing 4 + current year. The current
#      year MUST be in --seasons or the trainer aborts with
#      "Validation set is empty" (caught 2026-05-25 in NHL retry).
#   2. Runs `sibyl train <domain> --output models/<domain>_<UTC-date>` — a
#      *versioned* candidate dir (NOT the fixed models/<domain>_v1). This is
#      load-bearing: it stops a retrain from blind-overwriting a production
#      artifact pinned to the same name (the nhl_v1 case), and each retrain
#      mints a fresh model_id registered `status=experimental` (dodging the
#      _auto_register_model stale-status-preservation trap that buried better
#      mlb retrains as `deprecated`).
#   3. Phase 2 — runs `sibyl model auto-promote <domain> --candidate <id>`:
#      gates the fresh candidate against the current production model and flips
#      it to production iff it clears the documented thresholds (Δacc ≥ +0.01,
#      ΔAUC ≥ +0.015, Brier not worse) on a trustworthy out-of-sample holdout.
#      Fail-closed. Sports are paper-only, so this is the ADR-005
#      paper-autonomous step — no live capital is touched.
#   4. Logs result for journalctl + structured webhook (when configured).
#
# Schedule: Sunday early morning (mlb 02:00 UTC, nhl 02:30 UTC) — after
# Saturday games settle, before Monday paper traders fire.
#
# Manual gate (operator, any domain — same gate the script runs):
#   uv run sibyl model auto-promote <domain> --dry-run   # see the decision
#   uv run sibyl model auto-promote <domain>              # apply it
#
# Failure semantics:
#   - Trainer errors → set -e exits non-zero → systemd marks failed → next
#     scheduled fire retries. Production stays in place (the gate never ran).
#   - Trainer succeeds but metrics regressed → candidate registered
#     experimental, the gate HOLDS it (logs why), production unchanged.

set -euo pipefail

# System-scope systemd units run as root with no $HOME; under `set -u` the
# UV_BIN default below ($HOME/.local/bin/uv) would abort with an unbound
# variable. Default HOME so the script is safe in that context too — the
# retrain units now also set HOME explicitly (belt-and-suspenders). Matches
# the deploy/ systemd-root-no-HOME pattern.
: "${HOME:=/home/sibyl}"

DOMAIN="${1:-}"
if [[ -z "$DOMAIN" ]]; then
    echo "usage: $0 <mlb|nhl|nfl>" >&2
    exit 64
fi
if [[ "$DOMAIN" != "mlb" && "$DOMAIN" != "nhl" && "$DOMAIN" != "nfl" ]]; then
    echo "unsupported domain: $DOMAIN (expected: mlb, nhl, nfl)" >&2
    exit 64
fi

REPO="${SIBYL_REPO_DIR:-/home/sibyl/sibyl}"
UV_BIN="${SIBYL_UV_BIN:-$HOME/.local/bin/uv}"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
CURRENT_YEAR="$(date -u +%Y)"

# NFL seasons span calendar years and are labeled by their START year
# (the R ingest scripts use the same month>=9 convention). Passing the
# bare calendar year as --val-season would fail all offseason runs
# (Jan-Aug: zero completed games for the new label) — e.g. an August 2026
# run must validate on the COMPLETE 2025 season, which is exactly the v5
# gate's pre-season holdout. Post-Super-Bowl the arithmetic still lands
# on the freshest complete season (Feb 2027: 2027-1 = 2026).
#
# Early-September gap: NFL Week 1 opens on the Thursday after Labor Day
# (Labor Day is the first Monday of September, Sep 1-7; so the Week-1
# Thursday kickoff is Sep 4-10 and Monday Night Football closes Week 1 no
# later than Sep 14). Game results are ingested by sibyl-ingest-nfl.timer on
# Tuesdays 09:00 UTC, so Week 1 is in the DB no earlier than Tue Sep 9 and
# no later than Tue Sep 15. A Sunday retrain on Sep 6 2026 (OPS #3173; Labor
# Day was Sep 7) targeted val_season=2026 with zero ingested games -> empty
# validation split -> exit 1. Stepping back while day < 15 in September
# guarantees no Sunday run targets the current season before Week 1 has been
# ingested: every Sunday with day >= 15 is after the latest possible Week-1
# ingest. The cutoff is year-invariant and deliberately conservative — when
# Labor Day is Sep 1, Week 1 is ingested by Tue Sep 9 yet the Sun Sep 14 run
# still steps back (one week of freshness traded for a rule with no calendar
# lookup).
#
# This REPLACES the #1253 fail-and-wait canary for Sep 1-14 (that run used
# to fail loudly by design). Consequence, stated so nobody mistakes an early-
# September success for the old behaviour: an NFL ingestion outage is now
# first detectable at the first Sunday with day >= 15, exactly as on main
# from that date on — a delay of at most two weeks. Accepted because the old
# early-September failure was EXPECTED in every Labor-Day position and so
# carried no outage information, and the stepped-back run retrains on the
# same complete prior season the late-August run already used (paper
# registry; an identical retrain cannot clear the sports promotion gate's
# +0.01 accuracy delta).
#
# 10# forces base-10: date +%m/%d zero-pads, and bare "08"/"09" are INVALID
# octal in bash arithmetic (bash errors) — "06" is valid octal (= 6), but 10#
# is kept on both expansions for uniformity. Caught by the anchor-date tests;
# ingest-odds-smart.sh guards the same hazard.
#
# MLB off-season window (documented 2026-07-11): MLB seasons are calendar-year
# and start late March, so every Sunday run Jan..late-Mar passes a --val-season
# with zero completed games -> temporal split raises "Validation set is empty"
# -> set -e aborts pre-gate: fail-and-wait by design, ~13 weeks long; the
# first post-Opening-Day Sunday self-heals.
if [[ "$DOMAIN" == "nfl" ]]; then
    _MONTH="$((10#$(date -u +%m)))"
    _DAY="$((10#$(date -u +%d)))"
    if [[ "$_MONTH" -lt 9 ]] || [[ "$_MONTH" -eq 9 && "$_DAY" -lt 15 ]]; then
        CURRENT_YEAR="$((CURRENT_YEAR - 1))"
    fi
fi
TRAILING_4="$((CURRENT_YEAR - 4))"

# On any non-zero exit, emit a one-liner summary as the last journal line.
# The Python trainer can produce hundreds of structlog lines before the error;
# the OPS journal_tail is byte-capped, so the actual traceback is frequently
# truncated (forensic: OPS #3200 showed only a partial timestamp before EOF).
# A trap guarantees the final line is a short, parseable failure notice with
# the exact domain and val-season that were used — actionable without digging
# through the full journal. Fires on set -e exits; not on SIGKILL/OOM-kill.
_retrain_fail_summary() {
    local rc=$?
    [[ $rc -eq 0 ]] && return
    printf '[%s] retrain-sports: FAILED exit %d — domain=%s val=%s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$rc" "${DOMAIN:-?}" "${CURRENT_YEAR:-?}" >&2
}
trap _retrain_fail_summary EXIT

# Build seasons list: trailing 4 + current. Current year MUST be in the
# list or the temporal split returns empty val set (regression 2026-05-25).
SEASONS="$TRAILING_4"
for offset in 3 2 1 0; do
    SEASONS+=",$((CURRENT_YEAR - offset))"
done

cd "$REPO"

# Versioned candidate dir (UTC date) — never the fixed models/<domain>_v1.
MODEL_ID="${DOMAIN}_$(date -u +%Y%m%d)"
OUTPUT_DIR="models/${MODEL_ID}"
echo "[$TS] retrain-sports: domain=$DOMAIN seasons=$SEASONS val=$CURRENT_YEAR out=$OUTPUT_DIR"

# 1) Train into the versioned dir. Output streams to journal. The trainer
#    registers the result as status=experimental in models/registry.json.
#    Not `exec` — we run the Phase-2 gate after it. set -e aborts (production
#    untouched) if training fails.
"$UV_BIN" run sibyl train "$DOMAIN" \
    --seasons "$SEASONS" \
    --val-season "$CURRENT_YEAR" \
    --output "$OUTPUT_DIR"

# 2) Phase-2 gate: compare the fresh candidate vs current production and
#    auto-promote iff it clears the thresholds. Fail-closed inside the gate;
#    a non-promoting decision is a normal (exit 0) outcome — production stays.
echo "[$TS] retrain-sports: gating candidate $MODEL_ID against production"
"$UV_BIN" run sibyl model auto-promote "$DOMAIN" --candidate "$MODEL_ID"
