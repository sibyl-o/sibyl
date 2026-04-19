#!/usr/bin/env bash
# Pre-Festina readiness check (Tuesdays 08:30 ET, 30 min before festina-run).
# Burns 1 of 15 daily Claude routine runs.
#
# Claude verifies the weekly pipeline has everything it needs BEFORE the
# composite fires. Catches problems like: v7 artifact stale, UW sources
# failing silently, broker auth expired, DB connectivity issues.

set -euo pipefail

ROUTINE=pre-festina
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

claude --print --output-format text --dangerously-skip-permissions > "$LOGDIR/$ROUTINE-$DATE.log" 2>&1 <<'PROMPT'
You are Claude running the Tuesday pre-Festina readiness check at
08:30 ET, 30 minutes before sibyl-festina-run.timer fires.

Inspect the pipeline's preconditions. Report PASS or FAIL per item.
If any FAIL, the operator will manually intervene before the 09:00
fire. Do not attempt fixes.

1. v7 artifact fresh (<24h old):
   stat -c "%Y %n" /home/sibyl/sibyl/data/festina/equities_v7.json
   (current epoch via `date +%s`; FAIL if age > 86400 seconds)
2. UW artifacts present + fresh:
   ls -l /home/sibyl/sibyl/data/festina/{insider,dark_pool,options_flow}.json
3. Last successful v7-bootstrap + uw-scoring runs:
   journalctl --user -u sibyl-festina-v7-bootstrap -n 15 --no-pager | tail -5
   journalctl --user -u sibyl-festina-uw-scoring -n 15 --no-pager | tail -5
4. Festina-run unit enabled + scheduled:
   systemctl --user status sibyl-festina-run.timer | head -5
5. Alembic at head:
   cd /home/sibyl/sibyl && uv run sibyl db status 2>&1 | tail -3
6. Alpaca paper broker reachable (quick sanity):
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
       print(f'buying_power=\${bal/100:,.0f}')
     finally: await c.close()
   asyncio.run(go())
   " 2>&1 | tail -3

Emit a table: item | status | evidence. Short output — this is a gate,
not analysis. If everything PASSES, a one-line "all checks PASS" reply
is fine.
PROMPT

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — log: $LOGDIR/$ROUTINE-$DATE.log"
