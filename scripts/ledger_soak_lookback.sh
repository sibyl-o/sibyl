#!/usr/bin/env bash
# ADR-013 phase-2 shadow-soak lookback (one-shot, scheduled 2026-06-03).
# Runs the cutover gate + reports the verdict to Slack. Read-only — never
# sets SIBYL_PAPER_LEDGER_CANONICAL (cutover stays an explicit operator action).
set -uo pipefail
cd /home/sibyl/sibyl || exit 1

# 1. Event accumulation
ROWS=$(.venv/bin/python -c "
from sibyl.db import get_db
with get_db().transaction() as c, c.cursor() as cur:
    cur.execute('SELECT count(*), count(distinct domain) FROM paper_ledger_events')
    n, d = cur.fetchone(); print(f'{n} events across {d} domains')
" 2>&1 | tail -1)

# 2/3. Soak + the --require-all cutover gate (exit 0 = every book non-empty + matching)
SOAK=$(.venv/bin/python scripts/paper_ledger_soak.py --json --no-webhook 2>&1 | tail -c 1500)
.venv/bin/python scripts/paper_ledger_soak.py --require-all --no-webhook >/dev/null 2>&1
GATE=$?

if [ "$GATE" -eq 0 ]; then
    VERDICT="✅ CUTOVER GATE CLEAN — every book has a non-empty, matching log. Ready to set SIBYL_PAPER_LEDGER_CANONICAL=1 (still an explicit operator step)."
else
    VERDICT="⏳ NOT READY — --require-all failed (a book is still skipped/empty or drifting). Keep soaking; do NOT cut over."
fi

MSG="*ADR-013 paper-ledger soak lookback* (2026-06-03)
Events: ${ROWS}
Gate (--require-all) exit: ${GATE}
${VERDICT}"

# 4. Report to Slack (webhook is in /etc/sibyl/env; loaded by the service)
if [ -n "${SLACK_WEBHOOK_URL:-}" ]; then
    curl -s -X POST -H 'Content-type: application/json' \
        --data "$(printf '{"text": %s}' "$(printf '%s' "$MSG" | .venv/bin/python -c 'import json,sys; print(json.dumps(sys.stdin.read()))')")" \
        "$SLACK_WEBHOOK_URL" >/dev/null 2>&1
fi
# Also log to journal for the record.
echo "$MSG"
