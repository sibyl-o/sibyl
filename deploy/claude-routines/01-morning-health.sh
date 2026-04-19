#!/usr/bin/env bash
# Daily morning health check (06:00 ET).
# Burns 1 of 15 daily Claude routine runs.
#
# Claude inspects overnight Sibyl system state and reports anomalies.
# Output goes to /home/sibyl/claude-routines/logs/ for operator review
# and — on anomaly — triggers a Slack/email notification via webhooks.

set -euo pipefail

ROUTINE=morning-health
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"

cd /home/sibyl/sibyl

# One-shot Claude — non-interactive, audit-focused prompt.
# --dangerously-skip-permissions lets Claude read logs + DB without
# per-command approvals; this routine runs as sibyl user and can only
# touch what sibyl already owns.
claude --print --output-format text --dangerously-skip-permissions > "$LOGDIR/$ROUTINE-$DATE.log" 2>&1 <<'PROMPT'
You are Claude running on the GMK production host for Sibyl. This is a
morning health-check routine — 06:00 ET daily.

Inspect the following and produce a single-paragraph status report
flagging any anomalies. Be concise. If everything is green, say so in
one sentence.

1. journalctl --user -u sibyl-festina-run --since=yesterday --no-pager | tail -20
2. journalctl --user -u sibyl-ingest-equities --since=yesterday --no-pager | tail -10
3. journalctl --user -u sibyl-festina-uw-scoring --since=yesterday --no-pager | tail -10
4. systemctl --user list-timers --all | grep -E "festina|ingest|supervisor" | head -10
5. ls -lht /home/sibyl/sibyl/data/festina/ | head -5
6. uv run sibyl db status 2>&1 | tail -3
7. Most recent 3 festina_runs via:
   uv run python -c "from sibyl.db import get_db; db=get_db()
   with db.get_connection() as c:
     with c.cursor() as cur:
       cur.execute('SELECT run_id, run_at, n_tickers, n_sources FROM festina_runs ORDER BY run_at DESC LIMIT 3')
       for row in cur.fetchall(): print(row)"

If you see: service failures, stale artifacts (>24h old), DB at wrong
revision, missing expected runs — call them out by name with the
journalctl evidence. If timers were disabled or missed fires, flag it.
Do NOT attempt fixes — this is read-only monitoring.
PROMPT

# Send summary to Slack if webhook configured (best-effort).
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    SUMMARY=$(tail -40 "$LOGDIR/$ROUTINE-$DATE.log")
    curl -fsS -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"Sibyl morning check $(date -u +%F):\n\`\`\`\n$SUMMARY\n\`\`\`\"}" \
        "$SLACK_WEBHOOK_URL" > /dev/null 2>&1 || true
fi

echo "[$ROUTINE] complete $(date -u +%FT%TZ) — log: $LOGDIR/$ROUTINE-$DATE.log"
