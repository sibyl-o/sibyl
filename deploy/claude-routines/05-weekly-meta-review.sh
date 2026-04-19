#!/usr/bin/env bash
# Weekly meta-review (Saturdays 10:00 ET).
# Burns 1 of 15 daily Claude routine runs.
#
# Claude does the deep analysis work the daily routines don't have
# budget for: IC realization vs expected, signal decay, calibration
# trends, suggestions for next-week investigation.
#
# This is the "online learning" feedback loop the operator asked for —
# Claude reviews the week's data and suggests model/strategy changes.

set -euo pipefail

ROUTINE=weekly-meta
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

# This routine has a longer prompt + larger evidence set; allow more
# tokens. Claude Code's daily routine slot is one slot regardless of
# duration.
claude --print --output-format text --dangerously-skip-permissions > "$LOGDIR/$ROUTINE-$DATE.log" 2>&1 <<'PROMPT'
You are Claude doing the weekly Sibyl meta-review on Saturday morning.
This is the longer-form analysis the daily routines defer to you. Goal:
identify what's working, what's not, and what to investigate next week.

Inspect:

1. Last 7 days of festina_runs:
   uv run python -c "
   from sibyl.db import get_db; db=get_db()
   with db.get_connection() as c:
     with c.cursor() as cur:
       cur.execute(\"SELECT run_id, run_at, n_tickers, n_sources, jsonb_object_keys(scores)::text[] FROM festina_runs WHERE run_at > now() - interval '7 days' ORDER BY run_at DESC LIMIT 5\")
       for r in cur.fetchall(): print(r)"

2. Composite IC backtest (if any rows exist for this week):
   uv run sibyl festina backtest-composite --start "$(date -u -d '7 days ago' +%F)" --end "$(date -u +%F)" 2>&1 | tail -20

3. Per-source IC stats (autofit tracker):
   uv run python -c "
   from sibyl.trading.festina.repo import FestinaRunRepository
   stats = FestinaRunRepository().get_source_stats()
   for src, row in stats.items():
     print(f'{src:20s}  n_periods={row[\"n_periods\"]:3d}  mean_ic={row[\"mean_ic\"] or 0:+.4f}  ic_ir={row[\"ic_ir\"]:+.3f}')"

4. Festina order ledger (what fired this week):
   tail -100 /home/sibyl/sibyl/data/festina_order_ledger.jsonl 2>/dev/null | head -100

5. Risk-gate trips this week:
   journalctl --user -u sibyl-festina-execute --since="-7 days" --no-pager 2>&1 | grep -iE "BLOCKED|REFUS|fail" | head -20

6. Most recent paper-equities state for cross-reference:
   tail -1 /home/sibyl/sibyl/data/paper_equities_state.json 2>/dev/null | python3 -m json.tool 2>/dev/null | head -30

Produce a structured report:

## What worked
- (bullet points: top winners, signals with positive realized IC,
  successful diff plans)

## What didn't
- (bullet points: losers, sources with negative IC drift, gate trips,
  failed orders)

## Specific suggestions for next week
- 1-3 concrete actions: ticker exclusions, threshold tweaks, source
  weight overrides via 'sibyl festina weights --autofit', ingest
  jobs to investigate, etc.

## Trust signal
- One sentence: should we be more aggressive (raise --capital, lower
  --max-position diversification), more conservative (reduce capital,
  tighten risk-gate thresholds), or hold steady?

Be honest. If the loop isn't producing an edge yet, say so. ~600 words max.
PROMPT

# Always Slack the weekly review.
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    SUMMARY=$(cat "$LOGDIR/$ROUTINE-$DATE.log")
    curl -fsS -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"Sibyl weekly review $(date -u +%F):\n\`\`\`\n$SUMMARY\n\`\`\`\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — log: $LOGDIR/$ROUTINE-$DATE.log"
