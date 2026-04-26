#!/usr/bin/env bash
# Weekly meta-review (Saturdays 10:00 ET).
#
# Shell script gathers the evidence (festina runs, composite IC,
# per-source IC, ledger activity, gate trips, retrain events).
#
# Opt-in Claude analysis: when CLAUDE_WEEKLY_ANALYSIS=1 in /etc/sibyl/env,
# runs `claude --print` ONCE on the evidence to produce a short narrative
# analysis and posts THAT to Slack instead of raw evidence.  Default OFF
# so merging this change can't surprise-bill the operator — historically
# `claude --print` billed against API credits rather than subscription.
#
# This one weekly invocation is well within any reasonable quota and
# is the routine where LLM synthesis has highest value (the operator's
# mental model of why something changed vs last week).

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

ROUTINE=weekly-meta
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
SINCE=$(date -u -d "7 days ago" +%F)
mkdir -p "$LOGDIR"
cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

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

# Opt-in Claude analysis.  Off by default; operator enables by setting
# CLAUDE_WEEKLY_ANALYSIS=1 in /etc/sibyl/env.  When on, feed the evidence
# into `claude --print` with a short instruction and swap the Slack
# payload to the analysis instead of raw evidence.
ANALYSIS=""
if [ "${CLAUDE_WEEKLY_ANALYSIS:-0}" = "1" ] && command -v claude >/dev/null 2>&1; then
    PROMPT=$(cat <<'PROMPT'
You are the weekly analyst for Sibyl (a systematic equities trading system
running Festina operating mode per ADR-002).  Below is the evidence from
the last 7 days: festina runs, composite IC backtest, per-source IC stats,
ledger activity, risk-gate trips, and retrain events.

Produce a short analysis (max 15 lines) covering:
 1. Did Festina behave as expected this week? (runs fired, sources stable)
 2. Is the composite IC trending up, flat, or down vs prior weeks?
 3. Which source is contributing vs dragging?
 4. Any risk-gate trips or retrain events that warrant operator attention?
 5. One concrete action for the operator this coming week.

Evidence:
PROMPT
)
    # Security hardening:
    #  - env -i scrubs secrets (ALPACA_*, KALSHI_PRIVATE_KEY, POLYMARKET_*,
    #    SLACK_WEBHOOK_URL) so a prompt-injected line in the evidence
    #    can't exfiltrate them via a tool call.
    #  - Drop --dangerously-skip-permissions; tool gating stays on.
    #  - Sanitize $REPORT: strip control chars (escape sequences used by
    #    some prompt-injection techniques) and cap length.
    SAFE_REPORT=$(printf '%s' "$REPORT" | tr -d '\000-\010\013\014\016-\037' | head -c 20000)
    ANALYSIS=$(
        printf '%s\n\n%s\n' "$PROMPT" "$SAFE_REPORT" \
        | env -i PATH="$PATH" HOME="$HOME" TERM=dumb \
            claude --print 2>&1 \
        | head -c 2500 || true
    )
fi

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    if [ -n "$ANALYSIS" ]; then
        BODY=":bar_chart: Sibyl weekly review $DATE (Claude analysis)\n\`\`\`\n$ANALYSIS\n\`\`\`"
    else
        BODY=":bar_chart: Sibyl weekly review $DATE\n\`\`\`\n$(printf '%s' "$REPORT" | head -c 2800)\n\`\`\`"
    fi
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$BODY")
    # Never log curl stderr — TLS/DNS failures include the webhook URL,
    # which is a secret. Log only the HTTP status.
    HTTP=$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || echo "000")
    if [ "$HTTP" != "200" ]; then
        echo "[$ROUTINE] SLACK POST FAILED: http=$HTTP" >&2
        echo "$(date -u +%FT%TZ) $ROUTINE http=$HTTP" >> "$LOGDIR/slack_failures.log"
    fi
fi

echo "[$ROUTINE] complete$([ -n "$ANALYSIS" ] && echo ' (with claude analysis)')"

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="05-weekly-meta review for $SINCE→$DATE${ANALYSIS:+ (claude analysis)}"
ROUTINE_DETAIL_JSON=$(jq -nc --arg since "$SINCE" --arg date "$DATE" --argjson analysis "$([ -n "$ANALYSIS" ] && echo true || echo false)" '{since: $since, until: $date, claude_analysis: $analysis}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome
