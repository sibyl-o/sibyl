#!/usr/bin/env bash
# Weekly meta-review (Saturdays 10:00 ET) — shell-only.
#
# The one routine where Claude analysis would be most valuable, but
# we've deferred that to operator-interactive because the subscription
# quota model bills API credits for tool-using prompts.
#
# This shell version gathers the evidence the operator would want to
# feed into an interactive Claude session, and posts it to Slack so
# they can 'claude' it in context when ready.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

ROUTINE=weekly-meta
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
SINCE=$(date -u -d "7 days ago" +%F)
mkdir -p "$LOGDIR"
cd /home/sibyl/sibyl

# 1. Festina runs last 7 days.
FESTINA_RUNS=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
from sibyl.db import get_db
with get_db().get_connection() as c:
    with c.cursor() as cur:
        cur.execute(\"SELECT run_id, run_at, n_tickers, n_sources, config_hash FROM festina_runs WHERE run_at > now() - interval '7 days' ORDER BY run_at DESC\")
        rows = cur.fetchall()
        print(f'{len(rows)} runs in last 7d')
        for r in rows[:10]: print(f'  run_id={r[0]} at {r[1]} n_tickers={r[2]} n_sources={r[3]} hash={r[4][:8]}')
" 2>&1
} || echo "(probe failed)")

# 2. Composite IC for last 7 days.
COMPOSITE_IC=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run sibyl festina backtest-composite --start "$SINCE" --end "$DATE" 2>&1 | tail -10
} || echo "(probe failed)")

# 3. Per-source IC stats.
SOURCE_STATS=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
from sibyl.trading.festina.repo import FestinaRunRepository
try:
    stats = FestinaRunRepository().get_source_stats()
    for src, row in stats.items():
        m = row['mean_ic'] if row['mean_ic'] is not None else 0.0
        print(f'  {src:20s} n_periods={row[\"n_periods\"]:3d} mean_ic={m:+.4f} ic_ir={row[\"ic_ir\"]:+.3f}')
    if not stats: print('  (no source stats yet)')
except Exception as e:
    print(f'  probe failed: {type(e).__name__}')
" 2>&1
} || echo "(probe failed)")

# 4. Ledger activity last 7 days.
LEDGER_WEEK=$(awk -v since=$(date -u -d "7 days ago" +%s) '
    {
        match($0, /"recorded_at":"([^"]+)"/, m);
        if (m[1] != "") {
            cmd = "date -u -d \"" m[1] "\" +%s"
            cmd | getline ts
            close(cmd)
            if (ts > since) print
        }
    }' data/festina_order_ledger.jsonl 2>/dev/null | wc -l)

# 5. Risk gate trips this week.
GATE_TRIPS=$(journalctl --user -u sibyl-festina-execute --since="-7 days" --no-pager 2>&1 | grep -ciE "BLOCKED|REFUS|fail" || echo 0)

# 6. Retrain activity.
RETRAIN=$(journalctl --user -u sibyl-retrain-equities --since="-7 days" --no-pager 2>&1 | grep -oE "PROMOTION_DECISION=[A-Z]+|new_ic=[0-9.]+|FAIL" | tr '\n' ' ' || echo "(none)")

REPORT=$(cat <<EOF
Sibyl weekly meta-review — $DATE (covering $SINCE → $DATE)

Festina runs (7d):
$FESTINA_RUNS

Composite IC backtest:
$COMPOSITE_IC

Per-source IC stats:
$SOURCE_STATS

Ledger events (7d): $LEDGER_WEEK
Risk gate trips/fails (7d): $GATE_TRIPS
Retrain activity: $RETRAIN

---
For deep analysis: ssh gmk, then pipe this log into claude:
  cat /home/sibyl/claude-routines/logs/weekly-meta-$DATE.log | claude --print
EOF
)

echo "$REPORT" > "$LOGDIR/$ROUTINE-$DATE.log"

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':':bar_chart: Sibyl weekly review $DATE\n\`\`\`\n'+sys.stdin.read()[:2800]+'\n\`\`\`'}))" <<< "$REPORT")
    curl -fsS -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete"
