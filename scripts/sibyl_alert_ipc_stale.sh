#!/usr/bin/env bash
# OpenClaw cron alert: IPC heartbeat staleness detection.
#
# Watches /tmp/sibyl-dx/heartbeat.json for sibyl_last_seen aging beyond
# threshold. The DX-paper service emits its own ipc_heartbeat_stale
# warnings every cycle but those don't reach the operator; this surfaces
# to Telegram only when sustained staleness indicates a real outage.
#
# Exit codes match sibyl_alert_killswitch.sh.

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
        # NO `|| true`: post-#1613 a detection exits 2 = SUCCESS, so swallowing a
        # delivery failure would leave the alert blackholed AND the unit green —
        # strictly worse than before, when a detection at least showed red. An
        # alerter that cannot deliver is the exact silence the liveness sweeper
        # exists to prevent, so let it crash: ERR trap -> exit 1 -> unit FAILED.
        telegram_notify "sibyl-ipc-staleness" "$body"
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
        exit 42
    fi
fi

{ echo "$NOW"; echo "$KEY"; } > "$STATE"
emit_alert "🚨 $AGE_DESC"$'\n'"DX-paper is operating blind to liveness signals. Investigate sibyl side IPC writer."
  # Detection, not failure: the alert has ALREADY been emitted above.
  # Exit 2 (SuccessExitStatus) so systemd records the run as the success
  # it was. Before #1613 this was `exit 1`, which marked the unit FAILED
  # on every legitimate alert — and since `set -e` also surfaces crashes
  # as exit 1, a working watchdog and a dead one were indistinguishable.
exit 42
