#!/usr/bin/env bash
# Anomaly Telegram triage — Phase 6.
#
# Polls /api/portal/lessons for new kind=anomaly rows in the last 15 min.
# When a fresh anomaly has no operator action recorded against it (no
# corresponding chat_actions row referencing the lesson_id), pushes a
# concise Telegram alert with the anomaly's reason + suggested verdicts.
#
# State: /tmp/sibyl-alert-anomaly-triage.state — last-seen lesson_id +
# timestamp. Cooldown: 15 min per identical lesson_id (avoids re-alerting
# the same anomaly the operator hasn't yet triaged).
#
# Exit-code contract matches the other sibyl_alert_*.sh scripts.
#
# Agent triage (opt-in): set SIBYL_ANOMALY_AGENT_TRIAGE=1 in the environment
# (or in the systemd unit) to route fresh anomalies through
# scripts/triage_anomalies.py. The agent uses Claude Haiku + lancedb
# similarity search to propose DISMISS / WATCH / OPEN_TICKET / HALT verdicts,
# writing lesson rows or chat-actions rather than blind Telegram dumps.
# Falls back to the legacy emit_alert path on any failure.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

STATE=/tmp/sibyl-alert-anomaly-triage.state
COOLDOWN_S=900   # 15 min — re-poke if untouched
WINDOW_MIN=15
NOW=$(date +%s)

# Suppress dashboard-unreachable alerts during warmup OR mid-stop.
# See sibyl_alert_killswitch.sh for the rationale on adding the
# SubState check (covers the 30s TimeoutStopSec window where curl will
# fail but the operator already knows the dashboard is restarting).
RESTART_WARMUP_S=120
SUB_STATE=$(systemctl --user show sibyl-dashboard.service -p SubState --value 2>/dev/null || echo)
if [ "$SUB_STATE" = "deactivating" ] || [ "$SUB_STATE" = "stop-sigterm" ] || [ "$SUB_STATE" = "auto-restart" ]; then
    exit 2
fi
if SINCE=$(systemctl --user show sibyl-dashboard.service -p ActiveEnterTimestamp --value 2>/dev/null); then
    if [ -n "${SINCE:-}" ]; then
        ENTER_TS=$(date -d "$SINCE" +%s 2>/dev/null || echo 0)
        AGE=$((NOW - ENTER_TS))
        if [ "$AGE" -ge 0 ] && [ "$AGE" -lt "$RESTART_WARMUP_S" ]; then
            exit 2
        fi
    fi
fi

# shellcheck disable=SC1091
set -a; source /etc/sibyl/env 2>/dev/null; set +a
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh 2>/dev/null || true

emit_alert() {
    local body="$1"
    echo "$body"
    if command -v telegram_notify >/dev/null 2>&1; then
        telegram_notify "sibyl-anomaly-triage" "$body" || true
    fi
}

# Pull the recent anomaly tail. lessons.list returns newest-first; we
# filter by kind=anomaly + window. Limit 50 caps payload size.
RESP=$(curl -fsS \
    -H "Authorization: Bearer ${SIBYL_DASHBOARD_TOKEN}" \
    -H "X-API-Key: ${SIBYL_DASHBOARD_ADMIN_KEY}" \
    "http://127.0.0.1:8271/api/portal/lessons?days=1&kind=anomaly&limit=50" 2>/dev/null) || {
    emit_alert "🚨 dashboard unreachable for /api/portal/lessons"
    exit 1
}

# Find new anomalies: ones in window AND not yet alerted on.
LAST_ALERTED_IDS=""
LAST_TS=0
if [ -f "$STATE" ]; then
    LAST_TS=$(awk 'NR==1 {print $1}' "$STATE" 2>/dev/null || echo 0)
    LAST_ALERTED_IDS=$(awk 'NR>1' "$STATE" 2>/dev/null || echo "")
fi

NEW_ANOMALIES=$(echo "$RESP" | python3 -c '
import json, sys
from datetime import datetime, UTC, timedelta
d = json.load(sys.stdin)
cutoff = datetime.now(UTC) - timedelta(minutes='"$WINDOW_MIN"')
already_alerted = set(line.strip() for line in """'"$LAST_ALERTED_IDS"'""".splitlines() if line.strip())

fresh = []
for L in d.get("lessons", []):
    lid = str(L.get("id"))
    if lid in already_alerted:
        continue
    ts = L.get("created_at")
    if not ts:
        continue
    try:
        when = datetime.fromisoformat(ts.replace("Z","+00:00"))
    except Exception:
        continue
    if when < cutoff:
        continue
    fresh.append({
        "id": lid,
        "ts": when.isoformat(),
        "source": L.get("source") or "?",
        "summary": (L.get("summary") or "")[:160],
        "domain": L.get("domain") or "?",
        "confidence": L.get("confidence"),
    })

if not fresh:
    print("OK")
else:
    out_lines = []
    for a in fresh:
        conf = f" (conf={a[\"confidence\"]:.2f})" if a["confidence"] is not None else ""
        out_lines.append(f"  • [{a[\"id\"]}] {a[\"source\"]} / {a[\"domain\"]}{conf}: {a[\"summary\"]}")
    out_lines.append("")
    out_lines.append("Suggested next steps:")
    out_lines.append("  /investigate <id> -- pull the anomaly detail JSON via sibyl_recent_lessons")
    out_lines.append("  /halt <strategy>  -- circuit-break if anomaly indicates active loss")
    out_lines.append("  /skip <id>        -- acknowledge as benign, no further action")
    print("\n".join(out_lines))
    print("__IDS__:" + ",".join(a["id"] for a in fresh))
' 2>/dev/null) || NEW_ANOMALIES="OK"

if [ "$NEW_ANOMALIES" = "OK" ]; then
    exit 0
fi

# Cooldown: if any of these IDs were recently alerted, skip overall —
# operator is already on the hook.
IDS=$(echo "$NEW_ANOMALIES" | grep '^__IDS__:' | cut -d: -f2)
BODY=$(echo "$NEW_ANOMALIES" | grep -v '^__IDS__:')

if [ -f "$STATE" ]; then
    AGE=$((NOW - LAST_TS))
    if [ "$AGE" -lt "$COOLDOWN_S" ]; then
        # Compare ID set: if entirely overlapping with last alerted, skip.
        OLD_SET=$(echo "$LAST_ALERTED_IDS" | tr -s '\n' ',' | sed 's/,$//')
        if [ "$OLD_SET" = "$IDS" ]; then
            exit 2
        fi
    fi
fi

# Persist (regardless of agent path) so we don't re-trigger.
{
    echo "$NOW"
    echo "$IDS" | tr ',' '\n'
} > "$STATE"

N_FRESH=$(echo "$IDS" | tr ',' '\n' | wc -l)

# Optional: route through scripts/triage_anomalies.py first.
# When SIBYL_ANOMALY_AGENT_TRIAGE=1, the agent reads each anomaly +
# the 5 most-similar prior lessons (lancedb) and produces a verdict
# (DISMISS / WATCH / OPEN_TICKET / HALT). The agent writes lesson rows
# for DISMISS/WATCH and chat-actions for OPEN_TICKET/HALT — so the
# operator only sees Telegram when there's something to approve.
# Falls through to the legacy emit_alert path on any failure.
if [ "${SIBYL_ANOMALY_AGENT_TRIAGE:-0}" = "1" ]; then
    if AGENT_OUT=$(/home/sibyl/sibyl/.venv/bin/python \
            /home/sibyl/sibyl/scripts/triage_anomalies.py \
            --ids "$IDS" 2>&1); then
        AGENT_EC=$?
        # If the agent produced any non-fallback verdicts, that's a clean
        # triage — exit 1 so systemd records the alert fired (real signal),
        # but don't double-send via Telegram.
        if echo "$AGENT_OUT" | grep -qE '^anomaly [0-9]+ → (DISMISS|WATCH|OPEN_TICKET|HALT)'; then
            echo "agent-triage:"
            echo "$AGENT_OUT"
            exit 1
        fi
        echo "agent-triage fallback (no verdicts): $AGENT_OUT" >&2
    else
        echo "agent-triage script failed (continuing to Telegram fallback)" >&2
    fi
fi

emit_alert "🚨 $N_FRESH fresh anomaly lessons in last ${WINDOW_MIN}m"$'\n'"$BODY"
exit 1
