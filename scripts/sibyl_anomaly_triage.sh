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

set -eEuo pipefail
# 1 = the script itself broke. Without this trap `set -e` propagates the FAILING
# COMMAND's status, so a helper exiting 42 would masquerade as a detection —
# the collision this contract exists to remove, at the new code. -E is required
# or the trap is not inherited into functions.
trap 'exit 1' ERR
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
    exit 42
fi
if SINCE=$(systemctl --user show sibyl-dashboard.service -p ActiveEnterTimestamp --value 2>/dev/null); then
    if [ -n "${SINCE:-}" ]; then
        ENTER_TS=$(date -d "$SINCE" +%s 2>/dev/null || echo 0)
        AGE=$((NOW - ENTER_TS))
        if [ "$AGE" -ge 0 ] && [ "$AGE" -lt "$RESTART_WARMUP_S" ]; then
            exit 42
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

# Filter the lesson list with a small Python helper. Pass values via env
# so we don't have to escape quotes inside the Python source — the prior
# bash-interpolated form had a Python 3.13 f-string SyntaxError that was
# silently swallowed by 2>/dev/null, so the script always reported "no
# fresh anomalies". stderr is no longer redirected — future errors surface.
SIBYL_TRIAGE_WINDOW_MIN="$WINDOW_MIN" SIBYL_TRIAGE_LAST_IDS="$LAST_ALERTED_IDS" \
SIBYL_TRIAGE_RESP="$RESP" /home/sibyl/sibyl/.venv/bin/python3 \
    /home/sibyl/sibyl/scripts/_anomaly_filter.py > /tmp/sibyl-anomaly-triage.fresh
if NEW_ANOMALIES=$(cat /tmp/sibyl-anomaly-triage.fresh) && [ -n "$NEW_ANOMALIES" ]; then
    :
else
    NEW_ANOMALIES="OK"
fi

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
            exit 42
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
        # If the agent produced any non-fallback verdicts, the triage flow
        # already recorded everything (manual lessons for DISMISS/WATCH;
        # chat_actions for OPEN_TICKET/HALT). Exit 0 so systemd doesn't
        # mark the unit as failed — the journal carries the verdict trail,
        # operator-action items surface via Telegram approval flows.
        # Drained, never `| grep -q` (#2492): a long agent transcript must not read
        # "no verdicts".
        if printf '%s\n' "$AGENT_OUT" | grep -E '^anomaly [0-9]+ → (DISMISS|WATCH|OPEN_TICKET|HALT)' >/dev/null; then
            echo "agent-triage:"
            echo "$AGENT_OUT"
            exit 0
        fi
        echo "agent-triage fallback (no verdicts): $AGENT_OUT" >&2
    else
        echo "agent-triage script failed (continuing to Telegram fallback)" >&2
    fi
fi

emit_alert "🚨 $N_FRESH fresh anomaly lessons in last ${WINDOW_MIN}m"$'\n'"$BODY"
# 42, not 1: this is a DETECTION (the alert fired), not a broken script. It
# exited 1 until 2026-08-26, so every successful alert rendered the unit FAILED
# and the liveness sweeper filed an incident about the watchdog — the #1613
# defect, still live here because this script inverted the house rule in its
# BODY while its unit blessed the no-op code.
exit 42
