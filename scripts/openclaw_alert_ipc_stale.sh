#!/usr/bin/env bash
# OpenClaw cron alert: IPC heartbeat staleness detection.
#
# Watches /tmp/sibyl-dx/heartbeat.json for sibyl_last_seen aging beyond
# threshold. The DX-paper service emits its own ipc_heartbeat_stale
# warnings every cycle but those don't reach the operator; this surfaces
# to Telegram only when sustained staleness indicates a real outage.
#
# Exit codes match openclaw_alert_killswitch.sh.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

HEARTBEAT=/tmp/sibyl-dx/heartbeat.json
STATE=/tmp/sibyl-alert-ipc-stale.state
COOLDOWN_S=1800
STALE_S=240  # 4 min — bumped 2026-04-30 from 180s after spurious 182s alerts;
             # Python writes heartbeat ~every 60s, OCaml threshold is 60s, so
             # 240s gives 4× cushion vs 3× — eliminates margin-of-error noise
             # without masking real outages (which look like minutes/hours).
NOW=$(date +%s)

# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh 2>/dev/null || true

emit_alert() {
    local body="$1"
    echo "$body"
    if command -v telegram_notify >/dev/null 2>&1; then
        telegram_notify "sibyl-ipc-staleness" "$body" || true
    fi
}

if [ ! -f "$HEARTBEAT" ]; then
    # File entirely missing is its own alert — different cause vs stale.
    KEY="missing"
    AGE_DESC="heartbeat.json MISSING"
else
    SIBYL_TS=$(python3 -c '
import json, sys
from datetime import datetime, UTC
try:
    d = json.load(open("'"$HEARTBEAT"'"))
    ts = d.get("sibyl_last_seen")
    if not ts:
        print("missing")
    else:
        ago = (datetime.now(UTC) - datetime.fromisoformat(ts.replace("Z","+00:00"))).total_seconds()
        print(f"{int(ago)}")
except Exception as e:
    print(f"parse-error:{type(e).__name__}")
' 2>/dev/null) || SIBYL_TS="parse-error"

    case "$SIBYL_TS" in
        missing|parse-error*)
            KEY="parse"
            AGE_DESC="sibyl_last_seen $SIBYL_TS"
            ;;
        *)
            if [ "$SIBYL_TS" -lt "$STALE_S" ]; then
                exit 0
            fi
            KEY="stale"
            AGE_DESC="sibyl_last_seen aged ${SIBYL_TS}s (threshold=${STALE_S}s)"
            ;;
    esac
fi

if [ -f "$STATE" ]; then
    LAST_TS=$(awk 'NR==1 {print $1}' "$STATE" 2>/dev/null || echo 0)
    LAST_KEY=$(awk 'NR==2 {print $1}' "$STATE" 2>/dev/null || echo "")
    AGE=$((NOW - LAST_TS))
    if [ "$AGE" -lt "$COOLDOWN_S" ] && [ "$LAST_KEY" = "$KEY" ]; then
        exit 2
    fi
fi

{ echo "$NOW"; echo "$KEY"; } > "$STATE"
emit_alert "🚨 $AGE_DESC"$'\n'"DX-paper is operating blind to liveness signals. Investigate sibyl side IPC writer."
exit 1
