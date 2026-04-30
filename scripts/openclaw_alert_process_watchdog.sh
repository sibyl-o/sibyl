#!/usr/bin/env bash
# OpenClaw cron alert: process restart-loop detection.
#
# Catches services that flap (restart >3× in 1h). Would have fired on
# the 04-28 dx-paper restart loop (4× in 35 min). Reads systemd journal
# directly so we don't depend on the dashboard surfacing this metric.
#
# Exit codes match openclaw_alert_killswitch.sh.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

STATE=/tmp/sibyl-alert-process-watchdog.state
COOLDOWN_S=3600  # 1h — restart loops don't usually fix themselves quickly
WINDOW="-1 hour"
THRESHOLD=3
NOW=$(date +%s)

# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh 2>/dev/null || true

emit_alert() {
    local body="$1"
    echo "$body"
    if command -v telegram_notify >/dev/null 2>&1; then
        telegram_notify "sibyl-process-watchdog" "$body" || true
    fi
}

# Count "Started sibyl-X.service" events per service in the last hour.
# `|| true` is critical here: with set -o pipefail + set -e, grep
# returning 1 (no matches) propagates through the assignment and
# aborts the script before the empty-restarts check below. Pre-fix
# every fire silently exit-coded out, never wrote STATE, never
# alerted (or, if it did alert via FAST=1 telegram, the cooldown
# state file never got persisted).
#
# Field map for `<count> Started <unit>.service`: $1=count $2="Started"
# $3=unit. Earlier code used $4 → empty alert body (no field 4 exists).
RESTARTS=$(
    journalctl --user --since="$WINDOW" --no-pager 2>/dev/null \
    | grep -oE 'Started sibyl-[a-z-]+\.service' \
    | sort | uniq -c | sort -rn \
    | awk -v t="$THRESHOLD" '$1 >= t {printf "%s (%d×)\n", $3, $1}'
) || true

if [ -z "$RESTARTS" ]; then
    exit 0
fi

# Hash the SET OF SERVICE NAMES (not their counts) to dedup across
# firings. Pre-fix the key included counts like 'svc (3×)\nsvc (4×)'
# which changed every minute as restarts accumulated, defeating the
# 1h cooldown — caused 11 alerts to fire over an hour today as the
# count drifted 3→4→5→6→5→4→3.
KEY=$(echo "$RESTARTS" | sed 's/ ([0-9]*×)//g' | sort -u | md5sum | awk '{print $1}')

if [ -f "$STATE" ]; then
    LAST_TS=$(awk 'NR==1 {print $1}' "$STATE" 2>/dev/null || echo 0)
    LAST_KEY=$(awk 'NR==2 {print $1}' "$STATE" 2>/dev/null || echo "")
    AGE=$((NOW - LAST_TS))
    if [ "$AGE" -lt "$COOLDOWN_S" ] && [ "$LAST_KEY" = "$KEY" ]; then
        exit 2
    fi
fi

{ echo "$NOW"; echo "$KEY"; } > "$STATE"
emit_alert "🚨 services flapping in last 1h (≥${THRESHOLD} restarts):"$'\n'"$RESTARTS"
exit 1
