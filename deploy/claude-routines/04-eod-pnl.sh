#!/usr/bin/env bash
# End-of-day PnL summary (16:30 ET, weekdays).
# Burns 1 of 15 daily Claude routine runs.
#
# Claude pulls realized + unrealized PnL across all paper books,
# computes day-over-day change, and flags drawdown anomalies.

set -euo pipefail

ROUTINE=eod-pnl
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

claude --print --output-format text --dangerously-skip-permissions > "$LOGDIR/$ROUTINE-$DATE.log" 2>&1 <<'PROMPT'
You are Claude running the EOD PnL summary at 16:30 ET (after NYSE
close at 16:00). Pull the full P/L picture across all paper books and
flag anomalies.

1. Alpaca paper account state:
   cd /home/sibyl/sibyl && uv run python -c "
   import asyncio, os
   from sibyl.exchanges.alpaca.auth import AlpacaAuth
   from sibyl.exchanges.alpaca.client import AlpacaClient
   auth = AlpacaAuth(api_key=os.environ['ALPACA_API_KEY'],
                     api_secret=os.environ['ALPACA_API_SECRET'], paper=True)
   async def go():
     c = AlpacaClient(auth)
     try:
       bal = await c.get_balance_cents()
       positions = await c.get_positions()
       print(f'Buying power: \${bal/100:,.2f}')
       print(f'Open positions: {len(positions)}')
       for p in positions:
         cost = p.quantity * p.avg_entry_cents / 100
         print(f'  {p.contract_id:6s}  qty={p.quantity:4d}  avg=\${p.avg_entry_cents/100:8.2f}  cost=\${cost:9.2f}')
     finally: await c.close()
   asyncio.run(go())
   "

2. Other paper-book state (read JSON sidecars):
   for f in data/paper_*_state.json; do
     echo "--- $f ---"
     python3 -c "import json; d=json.load(open('$f')); print(f'realized=\${d.get(\"realized_pnl_cents\",0)/100:.2f}, unrealized=\${d.get(\"unrealized_pnl_cents\",0)/100:.2f}, n_pos={len(d.get(\"positions\",{}))}')" 2>/dev/null || echo "(no parseable)"
   done

3. Drawdown vs prior session: compare today's totals to yesterday's
   log if available at $LOGDIR/eod-pnl-$(date -u -d yesterday +%F).log
   (extract Buying power line, compute delta).

4. Any kill switch / circuit breaker trips today:
   journalctl --user --since=today --no-pager | grep -iE "kill_switch|circuit_breaker|halt|drawdown" | tail -10

Report:
- One-liner per paper book: PnL today, position count, notable changes.
- Cumulative net change across all books.
- Any drawdown concerns or circuit-breaker activity.

Target ~200 words. End with one of: GREEN / YELLOW / RED based on
your overall read.
PROMPT

# Always Slack EOD summary (it's the daily heartbeat).
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    SUMMARY=$(cat "$LOGDIR/$ROUTINE-$DATE.log")
    curl -fsS -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"Sibyl EOD $(date -u +%F):\n\`\`\`\n$SUMMARY\n\`\`\`\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — log: $LOGDIR/$ROUTINE-$DATE.log"
