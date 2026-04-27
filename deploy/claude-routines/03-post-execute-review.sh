#!/usr/bin/env bash
# Post-execute review (Tue 11:00 ET, 75 min after festina-execute) — shell-only.
#
# Summarizes what fired, slippage, any gate-blocks; Slack to operator.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

ROUTINE=post-execute
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"
cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# Execute service output (last 4h).
EXEC_LOG=$(journalctl --user -u sibyl-festina-execute --since="-4 hours" --no-pager 2>&1 | tail -50)

# Key metrics from the log.
ORDERS_PLACED=$(echo "$EXEC_LOG" | grep -oE "Placed: [0-9]+" | tail -1 || echo "Placed: ?")
ORDERS_FAILED=$(echo "$EXEC_LOG" | grep -oE "failed: [0-9]+" | tail -1 || echo "failed: ?")
GATE_VERDICT=$(echo "$EXEC_LOG" | grep -oE "Risk gate: (PASS|BLOCKED).*" | head -1 || echo "(no gate verdict found)")
BROKER=$(echo "$EXEC_LOG" | grep -oE "broker=[a-z-]+" | head -1 || echo "broker=?")

# Latest run.
LATEST=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
from sibyl.db import get_db
with get_db().get_connection() as c:
    with c.cursor() as cur:
        cur.execute('SELECT run_id, run_at, n_tickers, n_sources FROM festina_runs ORDER BY run_at DESC LIMIT 1')
        r = cur.fetchone()
        if r: print(f'run_id={r[0]} at {r[1]} ({r[2]}t × {r[3]}src)')
" 2>&1
} || echo "(probe failed)")

# Alpaca positions count.
POS=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
import asyncio, httpx, sys; sys.path.insert(0,'src')
from sibyl.exchanges.alpaca.auth import AlpacaAuth
a = AlpacaAuth.from_env()
async def g():
    async with httpx.AsyncClient(base_url=a.base_url, headers=a.headers()) as c:
        r = await c.get('/v2/positions'); print(f'alpaca_positions={len(r.json())}')
asyncio.run(g())
" 2>&1
} || echo "?")

# Ledger tail for context.
LEDGER_RECENT=$(tail -15 data/festina_order_ledger.jsonl 2>/dev/null | grep -oE '"ticker":"[^"]+","side":"[^"]+","qty":[0-9]+' | tail -10 | sed 's/^/  /' || echo "  (empty ledger)")

REPORT=$(cat <<EOF
Sibyl post-execute review — $DATE

Latest run: $LATEST
Broker: $BROKER
Gate: $GATE_VERDICT
$ORDERS_PLACED · $ORDERS_FAILED
$POS

Recent ledger entries:
$LEDGER_RECENT
EOF
)

echo "$REPORT" > "$LOGDIR/$ROUTINE-$DATE.log"

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':':mag: Sibyl post-execute review\n\`\`\`\n'+sys.stdin.read()[:2800]+'\n\`\`\`'}))" <<< "$REPORT")
    curl -fsS -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

ROUTINE_SUMMARY="03-post-execute-review $DATE: $ORDERS_PLACED · $ORDERS_FAILED"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg date "$DATE" \
    --arg placed "$ORDERS_PLACED" \
    --arg failed "$ORDERS_FAILED" \
    --arg gate "$GATE_VERDICT" \
    --arg broker "$BROKER" \
    '{date: $date, placed: $placed, failed: $failed, gate: $gate, broker: $broker}')
LESSON_DOMAIN="equities"
emit_lesson_routine_outcome

echo "[$ROUTINE] complete"
