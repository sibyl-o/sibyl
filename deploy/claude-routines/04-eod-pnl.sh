#!/usr/bin/env bash
# EOD PnL summary (16:30 ET, weekdays) — SHELL-ONLY, NO LLM COST.
#
# Gathers paper-book PnL across all Sibyl domains + Alpaca, posts a
# structured summary to Slack. Computes day-over-day delta from
# yesterday's log when available.

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

ROUTINE=eod-pnl
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
YESTERDAY=$(date -u -d yesterday +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# Alpaca paper (equities + options).
ALPACA=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
import asyncio, httpx, sys, json
sys.path.insert(0,'src')
from sibyl.exchanges.alpaca.auth import AlpacaAuth
a = AlpacaAuth.from_env()
async def g():
    async with httpx.AsyncClient(base_url=a.base_url, headers=a.headers()) as c:
        r = await c.get('/v2/account')
        d = r.json()
        p = await c.get('/v2/positions')
        positions = p.json()
        total_upl = sum(float(pos.get('unrealized_pl', 0)) for pos in positions)
        print(f'equity=\${float(d[\"equity\"]):,.2f}')
        print(f'buying_power=\${float(d[\"buying_power\"]):,.2f}')
        print(f'positions={len(positions)}  unrealized_pl=\${total_upl:+,.2f}')
asyncio.run(g())
" 2>&1
} || echo "(probe failed)")

# Other paper-books (state sidecars).
OTHER_BOOKS=$(for f in data/paper_*_state.json; do
    [ -f "$f" ] || continue
    domain=$(basename "$f" | sed 's/paper_\(.*\)_state.json/\1/')
    python3 -c "
import json
try:
    d = json.load(open('$f'))
    rp = d.get('realized_pnl_cents', 0) / 100
    up = d.get('unrealized_pnl_cents', 0) / 100
    n = len(d.get('positions', {}))
    print(f'  $domain: realized=\${rp:+,.2f} unrealized=\${up:+,.2f} pos={n}')
except Exception as e:
    pass
" 2>/dev/null
done)

# Kill-switch trips today. Match structured log events or explicit
# KillSwitch class references — NOT bare "halt" (hits watchdog noise)
# or "drawdown" (hits metrics logging). Narrower regex gives true
# count of actual kill-switch activations.
KS_TRIPS=$(journalctl --user --since=today --no-pager 2>&1 | grep -cE "kill_switch triggered|KillSwitch\.trigger|\"kill_switch_active\":true|circuit_breaker_tripped")
# `grep -c` always outputs a single integer; no fallback needed.
KS_TRIPS=${KS_TRIPS:-0}

# Day-over-day equity delta (if yesterday's log exists).
DOD=""
if [ -f "$LOGDIR/$ROUTINE-$YESTERDAY.log" ]; then
    YEQ=$(grep "equity=" "$LOGDIR/$ROUTINE-$YESTERDAY.log" | head -1 | grep -oE 'equity=\$[0-9,\.]+' | tr -d '$,' | cut -d= -f2 || echo "")
    TEQ=$(echo "$ALPACA" | grep -oE 'equity=\$[0-9,\.]+' | tr -d '$,' | cut -d= -f2 || echo "")
    if [ -n "$YEQ" ] && [ -n "$TEQ" ]; then
        DOD=$(python3 -c "d=$TEQ-$YEQ; pct=d/$YEQ*100; sign='+' if d>=0 else ''; print(f'DoD: {sign}{d:,.2f} ({sign}{pct:.2f}%)')" 2>/dev/null)
    fi
fi

# Festina last-24h runs + executes. grep -c always prints one integer.
FESTINA_24H=$(journalctl --user -u sibyl-festina-run -u sibyl-festina-execute --since="-24 hours" --no-pager 2>&1 | grep -cE "Persisted as festina_runs|Placed:")
FESTINA_24H=${FESTINA_24H:-0}

# Summary color.
TOTAL_UPL=$(echo "$ALPACA" | grep -oE 'unrealized_pl=\$[+-]?[0-9,\.]+' | head -1 | tr -d '$+,' | cut -d= -f2 || echo "0")
VERDICT="GREEN"
if [ "$KS_TRIPS" -gt 0 ]; then VERDICT="RED"; fi
if python3 -c "import sys; sys.exit(0 if float('$TOTAL_UPL' or 0) < -500 else 1)" 2>/dev/null; then VERDICT="YELLOW"; fi

REPORT=$(cat <<EOF
Sibyl EOD — $DATE $VERDICT

Alpaca paper:
  $(echo "$ALPACA" | head -3)
  $DOD

Paper books (other domains):
$OTHER_BOOKS

Festina activity (24h): $FESTINA_24H events
Kill-switch trips today: $KS_TRIPS
EOF
)

echo "$REPORT" > "$LOGDIR/$ROUTINE-$DATE.log"

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    EMOJI=":white_check_mark:"
    [ "$VERDICT" = "YELLOW" ] && EMOJI=":warning:"
    [ "$VERDICT" = "RED" ] && EMOJI=":red_circle:"
    PAYLOAD=$(python3 -c "
import json, sys
report = sys.stdin.read()
print(json.dumps({'text': '$EMOJI Sibyl EOD $VERDICT\n\`\`\`\n' + report[:2800] + '\n\`\`\`'}))
" <<< "$REPORT")
    curl -fsS -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — $VERDICT"

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="04-eod-pnl $VERDICT for $DATE"
ROUTINE_DETAIL_JSON=$(jq -nc --arg verdict "$VERDICT" --arg date "$DATE" '{verdict: $verdict, date: $date}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome
