#!/usr/bin/env bash
# Post-execute review (Tuesdays 11:00 ET, 75 min after sibyl-festina-execute).
# Burns 1 of 15 daily Claude routine runs.
#
# Claude analyzes what actually fired vs what was intended:
#   - Did the risk gate block anything, and if so why?
#   - Were fills at expected prices (slippage analysis)?
#   - Any tickers skipped (no_price, zero_diff, below_min_trade)?
#   - Current position vs target weights — drift worth flagging?

set -euo pipefail

ROUTINE=post-execute
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

claude --print --output-format text --dangerously-skip-permissions > "$LOGDIR/$ROUTINE-$DATE.log" 2>&1 <<'PROMPT'
You are Claude running the Tuesday post-execute review at 11:00 ET
(75 min after sibyl-festina-execute.timer fires at 09:45). The paper
orders should have been placed and — given NYSE opens 09:30 — most
market orders should have filled.

Analyze what happened:

1. Execute service output:
   journalctl --user -u sibyl-festina-execute --since="-4 hours" --no-pager | tail -60
   (Look for: broker= line, order plan table, risk gate verdict,
   Placed/skipped_idempotent/failed counts.)

2. Latest festina_runs row:
   cd /home/sibyl/sibyl && uv run python -c "
   from sibyl.db import get_db; db=get_db()
   with db.get_connection() as c:
     with c.cursor() as cur:
       cur.execute('SELECT run_id, run_at, n_tickers, n_sources, operator_override FROM festina_runs ORDER BY run_at DESC LIMIT 1')
       print(cur.fetchone())"

3. Ledger entries (what fired):
   tail -30 /home/sibyl/sibyl/data/festina_order_ledger.jsonl 2>/dev/null | head -30

4. Current Alpaca paper positions + intended target weights:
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
       print(f'Buying power: \${bal/100:,.0f}')
       for p in positions: print(f'  {p.contract_id}: {p.quantity} shares @ \${p.avg_entry_cents/100:.2f}')
     finally: await c.close()
   asyncio.run(go())
   "

Report:
- Did the execute fire as expected? (orders placed, broker label, gate PASS)
- Anything unexpected (failed orders, risk-gate block, weird skips)?
- Fill-quality notes if Alpaca returned average-fill prices in the ledger.
- Position drift from target weights — if any ticker diverges by >20%
  from its intended weight, call it out.

Keep it under 300 words.
PROMPT

# Send to Slack if configured.
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    SUMMARY=$(cat "$LOGDIR/$ROUTINE-$DATE.log")
    curl -fsS -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"Sibyl Festina post-execute $(date -u +%F):\n\`\`\`\n$SUMMARY\n\`\`\`\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — log: $LOGDIR/$ROUTINE-$DATE.log"
