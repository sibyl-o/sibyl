#!/usr/bin/env bash
# Daily morning health check (06:00 ET) — SHELL-ONLY, NO LLM COST.
#
# Gathers Sibyl system state and posts a structured summary to Slack.
# Operator inspects Slack; if something looks worth investigating,
# they open Claude interactively and ask about it.
#
# The prior pattern (claude --print with evidence piped in) was being
# billed as API usage rather than consumed from the Anthropic subscription
# quota. This shell-only version has zero LLM cost.

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

ROUTINE=morning-health
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# ─── Gather evidence ──────────────────────────────────────────────────────
# Each probe has a short label + terse output. Slack renders them as a
# bulleted block. The full log at $LOGDIR has the verbose version.

# Service state: count active/failed/inactive of sibyl-*.
SVC_STATES=$(systemctl --user list-units --all --type=service --no-pager 2>&1 | grep -E "sibyl-" | awk '{print $4}' | sort | uniq -c | tr '\n' ' ')

# Timer fires + failures in last 24h.
TIMER_FIRES=$(journalctl --user --since="-24 hours" --no-pager 2>&1 | grep -c "Started sibyl-" || echo 0)
TIMER_FAILS=$(journalctl --user --since="-24 hours" --no-pager 2>&1 | grep -c "Failed to start sibyl-" || echo 0)

# Festina latest.
FESTINA_LATEST=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
from sibyl.db import get_db
try:
    db = get_db()
    with db.get_connection() as c:
        with c.cursor() as cur:
            cur.execute('SELECT run_id, run_at, n_tickers, n_sources FROM festina_runs ORDER BY run_at DESC LIMIT 1')
            row = cur.fetchone()
            if row:
                print(f'run {row[0]} at {row[1]} ({row[2]}t×{row[3]}src)')
            else:
                print('no festina_runs rows yet')
except Exception as e:
    print(f'DB error: {type(e).__name__}')
" 2>&1
} || echo "(probe failed)")

# Artifact freshness (hours since last touch).
ART_AGE_H=$(find data/festina/ -type f -name "*.json" -printf '%T@\n' 2>/dev/null | sort -rn | head -1 | awk -v now=$(date +%s) 'NF {printf "%.1f", (now - $1) / 3600}' || echo "?")

# DB revision.
DB_REV=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run sibyl db status 2>&1 | grep "Current revision:" | awk '{print $NF}'
} || echo "?")

# Alpaca paper.
ALPACA=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    uv run python -c "
import asyncio, httpx, sys
sys.path.insert(0,'src')
from sibyl.exchanges.alpaca.auth import AlpacaAuth
a = AlpacaAuth.from_env()
async def g():
    async with httpx.AsyncClient(base_url=a.base_url, headers=a.headers()) as c:
        r = await c.get('/v2/account')
        d = r.json()
        p = await c.get('/v2/positions')
        print(f'equity=\${float(d[\"equity\"]):,.0f} bp=\${float(d[\"buying_power\"]):,.0f} opts=\${float(d[\"options_buying_power\"]):,.0f} pos={len(p.json())}')
asyncio.run(g())
" 2>&1
} || echo "(probe failed)")

# Recent failures by service.
RECENT_FAILS=$(journalctl --user --since="-24 hours" --no-pager 2>&1 | grep -iE "error|exception|traceback|watchdog|oom" 2>/dev/null | grep -oE "sibyl-[a-z-]+" 2>/dev/null | sort | uniq -c | sort -rn | head -5 | sed 's/^/  /' || echo "  (none)")

# ─── Compose report ───────────────────────────────────────────────────────
REPORT=$(cat <<EOF
Sibyl morning check — $DATE

Services:      $SVC_STATES
Timer fires:   $TIMER_FIRES started, $TIMER_FAILS failed (24h)
Festina:       $FESTINA_LATEST
Artifacts:     ${ART_AGE_H}h since last refresh
DB:            revision $DB_REV (head=007)
Alpaca paper:  $ALPACA
Top 24h errors by service:
$RECENT_FAILS
EOF
)

echo "$REPORT" > "$LOGDIR/$ROUTINE-$DATE.log"

# Post to Slack. Only on "interesting" days — if all looks normal,
# reduce noise by only posting the one-line summary. Interesting =
# failed timer fires, wrong DB revision, stale artifacts >30h.
FLAGGED=$(
    [ "$TIMER_FAILS" -gt 0 ] && echo "TIMER_FAILS"
    [ "$DB_REV" != "007" ] && echo "DB_BEHIND"
    awk -v a="$ART_AGE_H" 'BEGIN{if (a+0 > 30) print "STALE_ARTIFACTS"}'
    echo ""
)

if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    PAYLOAD=$(python3 -c "
import json, sys
report = sys.stdin.read()
flags = '$FLAGGED'.strip()
text = (':red_circle: ' if flags else ':white_check_mark: ') + 'Sibyl morning check' + (' — flags: ' + flags if flags else '')
print(json.dumps({'text': text + '\n\`\`\`\n' + report + '\n\`\`\`'}))
" <<< "$REPORT")
    # Capture HTTP status so a silent Slack failure surfaces.  Never log
    # curl stderr — it includes the resolved URL on TLS/DNS failures,
    # which means the secret webhook path can land in a world-readable log
    # if Slack rotates the hook. Log only the HTTP status code.
    HTTP=$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H 'Content-type: application/json' --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || echo "000")
    if [ "$HTTP" != "200" ]; then
        echo "[$ROUTINE] SLACK POST FAILED: http=$HTTP" >&2
        echo "$(date -u +%FT%TZ) $ROUTINE http=$HTTP" >> "$LOGDIR/slack_failures.log"
    fi
fi

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — log: $LOGDIR/$ROUTINE-$DATE.log"

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="01-morning-health $DATE: $SVC_STATES"
ROUTINE_DETAIL_JSON=$(jq -nc --arg date "$DATE" --arg states "$SVC_STATES" '{date: $date, service_states: $states}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome
