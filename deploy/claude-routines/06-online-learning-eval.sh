#!/usr/bin/env bash
# Daily online-learning evaluator (17:00 ET, weekdays) — SHELL-ONLY, NO LLM COST.
#
# Reads each paper book's last-24h activity, festina_runs deltas, and
# model performance signals. Posts a Slack digest the operator scans
# for retrain candidates and signal-quality drift.
#
# This is the daily scrappy version of 05-weekly-meta-review.sh.
# Source-of-truth for what's worth pulling: per-domain paper state files
# + festina_composite_stats / festina_source_stats PG tables + journal.

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

ROUTINE=online-learning-eval
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# ─── Paper book scoreboard ────────────────────────────────────────────────
# Each per-domain paper trader writes data/paper_<domain>_state.json with
# realized_pnl_cents, unrealized_pnl_cents, trade_count, winning_trades.
BOOK_LINES=$(for f in data/paper_*_state.json; do
    [ -f "$f" ] || continue
    domain=$(basename "$f" | sed 's/paper_\(.*\)_state.json/\1/')
    python3 -c "
import json
try:
    d = json.load(open('$f'))
    rp = d.get('realized_pnl_cents', 0) / 100
    up = d.get('unrealized_pnl_cents', 0) / 100
    tc = d.get('trade_count', 0)
    wins = d.get('winning_trades', 0)
    hr = (wins / tc * 100) if tc > 0 else 0
    pos = len(d.get('positions', {}))
    print(f'  {\"$domain\":<14s}: realized=\${rp:+,.2f} unrealized=\${up:+,.2f} trades={tc} hit={hr:5.1f}% pos={pos}')
except Exception as e:
    print(f'  {\"$domain\":<14s}: read failed ({type(e).__name__})')
" 2>/dev/null
done)

# ─── Festina source IC & composite stats (PG-backed) ──────────────────────
FESTINA_STATS=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
from sibyl.db import get_db
try:
    with get_db().get_connection() as c:
        with c.cursor() as cur:
            # Source-level IC stats (from autofit-backfill snapshots)
            cur.execute(\"\"\"
                SELECT source, n_observations, n_periods, mean_ic, std_ic, ic_ir, refit_at
                FROM festina_source_stats
                ORDER BY refit_at DESC NULLS LAST
            \"\"\")
            print('Source IC stats:')
            for row in cur.fetchall():
                src, n_obs, n_per, ic, sd, ir, ts = row
                ic = ic if ic is not None else 0.0
                ir = ir if ir is not None else 0.0
                print(f'  {src:<22s}: n_obs={n_obs:4d} n_per={n_per:3d} mean_ic={ic:+.4f} ic_ir={ir:+.3f}')
            cur.execute(\"\"\"
                SELECT run_id, run_at, rank_ic, hit_rate, n_tickers, mean_excess
                FROM festina_composite_stats
                ORDER BY run_at DESC LIMIT 5
            \"\"\")
            print()
            print('Recent composite IC (last 5 runs):')
            for row in cur.fetchall():
                rid, ts, ic, hr, n, mex = row
                ic = ic if ic is not None else 0.0
                hr = (hr or 0) * 100
                mex = (mex or 0) * 100
                print(f'  run_id={rid:<5d} {ts}  rank_ic={ic:+.4f} hit={hr:5.1f}% n={n} excess={mex:+.2f}%')
except Exception as e:
    print(f'  PG probe failed: {type(e).__name__}: {e}')
" 2>&1
} || echo "(probe failed)")

# ─── Retrain candidates (by registry + recent failure) ────────────────────
# Heuristic: any production model whose last performance check shows
# Brier degradation > 0.05 vs registered baseline is a candidate.
RETRAIN_CANDIDATES=$(python3 -c "
import json
try:
    d = json.load(open('models/registry.json'))
    prod = [(k, v) for k, v in d.items() if isinstance(v, dict) and v.get('status') == 'production']
    if not prod:
        print('  (no production models in registry.json)')
    for k, v in sorted(prod):
        ic = v.get('rank_ic') or v.get('accuracy') or '?'
        print(f'  {k:<24s}: ic/acc={ic}  (review ModelPerformanceMonitor for live drift)')
except Exception as e:
    print(f'  registry probe failed: {type(e).__name__}: {e}')
" 2>&1)

# ─── Service-level health (24h) ───────────────────────────────────────────
# Count failures + restarts; surface anything anomalous for the operator.
SERVICE_FAIL_COUNT=$(journalctl --user --since="-24 hours" --no-pager 2>&1 | grep -cE "Failed with result|Main process exited.*status=[1-9]" || echo 0)
# Strip whitespace — `grep -c` over an empty stream emits "0\n" and the
# `|| echo 0` fallback can also emit a trailing newline. Both bleed into
# the lesson summary as "0\n0" without this scrub.
SERVICE_FAIL_COUNT=$(echo "${SERVICE_FAIL_COUNT:-0}" | tr -d '[:space:]')
SERVICE_FAIL_COUNT=${SERVICE_FAIL_COUNT:-0}

INGESTION_LAST=$(journalctl --user -u sibyl-ingest-equities --since="-2 days" --no-pager 2>&1 | grep -E "Finished|Failed" | tail -1 | cut -c1-80 || echo "(no recent runs)")

# ─── Festina shadow vs actual divergence ──────────────────────────────────
# Cheap comparison — number of festina_runs in last 7d vs paper_equities
# fills in same window.
SHADOW_DRIFT=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
from sibyl.db import get_db
try:
    with get_db().get_connection() as c:
        with c.cursor() as cur:
            cur.execute(\"SELECT count(*) FROM festina_runs WHERE run_at > now() - interval '7 days'\")
            n_runs = cur.fetchone()[0]
            cur.execute(\"SELECT count(*) FROM festina_shadow_positions WHERE recorded_at > now() - interval '7 days'\")
            n_shadow = cur.fetchone()[0]
            print(f'  festina_runs(7d)={n_runs}  shadow_positions(7d)={n_shadow}')
except Exception as e:
    print(f'  shadow probe failed: {type(e).__name__}')
" 2>&1
} || echo "  (PG unavailable)")

# ─── Compose report ───────────────────────────────────────────────────────
REPORT=$(cat <<EOF
Sibyl daily online-learning eval — $DATE

Paper book scoreboard (current state):
$BOOK_LINES

Festina:
$FESTINA_STATS
$SHADOW_DRIFT

Production models (retrain candidates surface here when monitor data accumulates):
$RETRAIN_CANDIDATES

System:
  Ingestion last: $INGESTION_LAST
  Service failures (24h): $SERVICE_FAIL_COUNT

---
For deep analysis: ssh gmk, then 'claude' interactively with this log.
EOF
)

echo "$REPORT" > "$LOGDIR/$ROUTINE-$DATE.log"

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':':brain: Sibyl learning eval $DATE\n\`\`\`\n'+sys.stdin.read()[:2800]+'\n\`\`\`'}))" <<< "$REPORT")
    curl -fsS -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

ROUTINE_SUMMARY="06-online-learning-eval $DATE: svc_fails_24h=$SERVICE_FAIL_COUNT"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg date "$DATE" \
    --arg svc_fails "$SERVICE_FAIL_COUNT" \
    --arg ingestion_last "$INGESTION_LAST" \
    '{date: $date, service_failures_24h: $svc_fails, ingestion_last: $ingestion_last}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome

echo "[$ROUTINE] complete"
