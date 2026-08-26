#!/usr/bin/env bash
# OpenClaw cron alert: kill switch trip detection.
#
# Fired by ~/.openclaw/cron/jobs.json -> agent invokes this script.
# Exit codes:
#   0  no trip, script writes nothing; agent replies NO_REPLY
#   1  trip detected, script prints alert to stdout; agent forwards to Telegram
#   2  rate-limited (already alerted within cooldown); agent replies NO_REPLY
#
# State: /tmp/sibyl-alert-killswitch.state — last alert timestamp.
# Cooldown: 30 min between identical alerts so a stuck trip doesn't spam.

# `-E` (errtrace) is LOAD-BEARING, not style: without it bash does NOT inherit
# the ERR trap into shell functions, command substitutions or subshells, so a
# failure inside `emit_alert` would exit with the FAILING COMMAND's status.
# Verified: with `set -euo pipefail` a helper doing `sys.exit(2)` exits 2 — which
# SuccessExitStatus=2 would render as a DETECTION. `set -eEuo pipefail` exits 1.
set -eEuo pipefail
# Force crashes to exit 1, so the exit code space is unambiguous:
#   0 = ran clean, nothing found
#  42 = ran to completion AND detected something (alerted, or cooldown-suppressed)
#   1 = the script itself broke
#
# The detection code is 42, NOT 2, because 2 is the getopt usage-error
# convention: `grep` exits 2 on error, `curl` on bad usage, argparse/click on a
# bad flag, and bash on a parse error. While the detection code WAS 2, any of
# those crashes rendered as "detected and handled" = SUCCESS (#1613).
#
# DO NOT DELETE THIS TRAP as "now redundant". The collision MOVED to 42; it did
# not disappear. 42 is the blessed code now, so a helper or child that exits 42
# incidentally would masquerade as a detection, and this trap is the only thing
# that forces it to 1. What changed is which code it protects, not whether it is
# load-bearing. It also still collapses every other crash status to 1, which is
# what keeps "1 = the script itself broke" honest.
# Pinned by test_trap_semantics (`sys.exit(42)` -> 1).
#
#
# HONEST SCOPE — this does NOT catch everything. The ERR trap is suppressed in
# exactly the contexts `set -e` is: an `if` condition, the non-final member of
# `&&`/`||`, a `!`-negated command, and anything guarded by `|| true`. The
# collection pipelines here still use `|| true`, so a BROKEN collector (missing
# binary, bad flag) yields empty output and takes the "nothing found" path to
# exit 0. That is pre-existing and is tracked separately — do not read the line
# above as "no crash can ever escape".
#
# Deliberate `exit 0`/`exit 42` statements do NOT fire the ERR trap — verified.
trap 'exit 1' ERR
# systemd SYSTEM-scope services run as root with no HOME set, which crashes the
# line below under `set -u`. Default to the deploy user's home so
# $HOME/.local/bin still resolves. Same fix as scripts/dashboard_audit_runner.sh.
#
# This was a LIVE dead watchdog: sibyl-ipc-staleness.service is system-scope, so
# every run died here — and its old `SuccessExitStatus=1 2` reported that crash
# as SUCCESS, so the IPC staleness checker was non-functional and invisible
# until #1613 narrowed the unit to `2`. Applied to all three alert scripts, not
# just the system-scope one, so moving a unit between scopes cannot resurrect it.
: "${HOME:=/home/sibyl}"
export PATH="$HOME/.local/bin:$PATH"

STATE=/tmp/sibyl-alert-killswitch.state
COOLDOWN_S=1800
NOW=$(date +%s)

# Suppress UNREACHABLE alerts during the dashboard warmup OR while the
# unit is currently deactivating. Two checks because:
#   1. ActiveEnterTimestamp covers post-start warmup
#   2. SubState=deactivating catches the dashboard mid-stop (TimeoutStopSec=30)
#      where curl WILL fail but the operator already knows about the restart.
# Without (2), a 5-min-old dashboard that's restarting would always alert.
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
        # NO `|| true`: post-#1613 a detection exits 2 = SUCCESS, so swallowing a
        # delivery failure would leave the alert blackholed AND the unit green —
        # strictly worse than before, when a detection at least showed red. An
        # alerter that cannot deliver is the exact silence the liveness sweeper
        # exists to prevent, so let it crash: ERR trap -> exit 1 -> unit FAILED.
        telegram_notify "sibyl-killswitch-monitor" "$body"
    fi
}

# Read kill switch via dashboard API (avoids importing python).
# Bounded curl + 1 retry: dashboard restarts take ~5s and during that
# window the old uvicorn is shutting down + new isn't bound yet. A bare
# unbounded curl during this window emitted UNREACHABLE alerts twice
# during the 04-30 dashboard restart — false-positive noise.
fetch_gates() {
    curl -fsS --max-time 5 \
        -H "Authorization: Bearer ${SIBYL_DASHBOARD_TOKEN}" \
        -H "X-API-Key: ${SIBYL_DASHBOARD_ADMIN_KEY}" \
        "http://127.0.0.1:8271/api/portal/risk-gates" 2>/dev/null
}
if ! RESP=$(fetch_gates); then
    sleep 5
    if ! RESP=$(fetch_gates); then
        # Apply cooldown to UNREACHABLE alerts too — pre-fix this path
        # didn't write to STATE so every minute the dashboard was down
        # would fire a fresh Telegram alert. Now uses the same 30-min
        # cooldown the gate-trip path uses, keyed under "UNREACHABLE"
        # so a real gate-trip after recovery still alerts (different key).
        UNREACHABLE_KEY="UNREACHABLE"
        if [ -f "$STATE" ]; then
            LAST_TS=$(awk 'NR==1 {print $1}' "$STATE" 2>/dev/null || echo 0)
            LAST_STATE=$(awk 'NR>1' "$STATE" 2>/dev/null || echo "")
            AGE=$((NOW - LAST_TS))
            if [ "$AGE" -lt "$COOLDOWN_S" ] && [ "$LAST_STATE" = "$UNREACHABLE_KEY" ]; then
                exit 42
            fi
        fi
        { echo "$NOW"; echo "$UNREACHABLE_KEY"; } > "$STATE"
        emit_alert "🚨 dashboard /api/portal/risk-gates UNREACHABLE (2 attempts)"
  # Detection, not failure: the alert has ALREADY been emitted above.
  # Exit 2 (SuccessExitStatus) so systemd records the run as the success
  # it was. Before #1613 this was `exit 1`, which marked the unit FAILED
  # on every legitimate alert — and since `set -e` also surfaces crashes
  # as exit 1, a working watchdog and a dead one were indistinguishable.
        exit 42
    fi
fi

# Schema: {"layers": [{"name": "KillSwitch"|..., "last_trip_ts": iso|null, "trips_recent": int}]}
# Alert if any layer tripped in the last 5 min — ts comparison handles wallclock drift.
TRIPPED=$(echo "$RESP" | python3 -c '
import json, sys
from datetime import datetime, UTC, timedelta
d = json.load(sys.stdin)
fresh = []
cutoff = datetime.now(UTC) - timedelta(minutes=5)
for layer in d.get("layers", []):
    ts = layer.get("last_trip_ts")
    if not ts:
        continue
    try:
        when = datetime.fromisoformat(ts.replace("Z","+00:00"))
    except Exception:
        continue
    if when >= cutoff:
        fresh.append(f"{layer[\"name\"]}: tripped at {ts} ({layer.get(\"trips_recent\",0)} total recent)")
print("\n".join(fresh) if fresh else "OK")
' 2>/dev/null) || TRIPPED="OK"

if [ "$TRIPPED" = "OK" ]; then
    exit 0
fi

# Rate-limit: skip if last alert was within cooldown AND state matches.
if [ -f "$STATE" ]; then
    LAST_TS=$(awk 'NR==1 {print $1}' "$STATE" 2>/dev/null || echo 0)
    LAST_STATE=$(awk 'NR>1' "$STATE" 2>/dev/null || echo "")
    AGE=$((NOW - LAST_TS))
    if [ "$AGE" -lt "$COOLDOWN_S" ] && [ "$LAST_STATE" = "$TRIPPED" ]; then
        exit 42
    fi
fi

# Write new state and emit alert.
{ echo "$NOW"; echo "$TRIPPED"; } > "$STATE"
emit_alert "🚨 gate(s) TRIPPED"$'\n'"$TRIPPED"
  # Detection, not failure: the alert has ALREADY been emitted above.
  # Exit 2 (SuccessExitStatus) so systemd records the run as the success
  # it was. Before #1613 this was `exit 1`, which marked the unit FAILED
  # on every legitimate alert — and since `set -e` also surfaces crashes
  # as exit 1, a working watchdog and a dead one were indistinguishable.
exit 42
