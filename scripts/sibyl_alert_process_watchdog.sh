#!/usr/bin/env bash
# OpenClaw cron alert: process restart-loop detection.
#
# Catches services that flap (restart >3× in 1h). Would have fired on
# the 04-28 dx-paper restart loop (4× in 35 min). Reads systemd journal
# directly so we don't depend on the dashboard surfacing this metric.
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

STATE=/tmp/sibyl-alert-process-watchdog.state
COOLDOWN_S=3600  # 1h — restart loops don't usually fix themselves quickly
WINDOW="-1 hour"
WINDOW_S=3600
THRESHOLD=3
DEPLOY_LOG=/home/sibyl/sibyl/data/deploy/restart-events.log
DEPLOY_PAD=120  # ±s around each logged deploy treated as expected bounce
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
        telegram_notify "sibyl-process-watchdog" "$body"
    fi
}

# Load deploy timestamps from the last hour (+ pad) into a space-separated
# string. Watchdog subtracts any restart event within ±DEPLOY_PAD of a
# logged deploy as "expected bounce" (deploy-local.sh / restart_stale_daemons.sh
# append one line per run). Real post-deploy flap beyond the window still counts.
DEPLOY_TS=""
if [ -r "$DEPLOY_LOG" ]; then
    DEPLOY_TS=$(awk -v cutoff="$((NOW - WINDOW_S - DEPLOY_PAD))" \
                  '$1 >= cutoff' "$DEPLOY_LOG" \
                | tr '\n' ' ')
fi

# Count "Started sibyl-X.service" events per service in the last hour,
# minus deploy-suppressed events. `-o short-unix` puts an epoch on $1 so
# awk can filter by timestamp. `|| true` is critical: with set -o pipefail
# + set -e, grep returning 1 (no matches) propagates and aborts the
# script before the empty-restarts check below. Pre-fix every fire
# silently exit-coded out, never wrote STATE, never alerted (or, if it
# did alert via FAST=1 telegram, the cooldown state file never got
# persisted).
RESTARTS=$(
    journalctl --user --since="$WINDOW" --no-pager -o short-unix 2>/dev/null \
    | grep -E 'Started sibyl-[a-z-]+\.service' \
    | awk -v ts="$DEPLOY_TS" -v pad="$DEPLOY_PAD" -v t="$THRESHOLD" '
        BEGIN { n = split(ts, dt, " ") }
        {
            ev_ts = int($1)
            if (!match($0, /sibyl-[a-z-]+\.service/)) next
            unit = substr($0, RSTART, RLENGTH)
            for (i = 1; i <= n; i++) {
                if (ev_ts >= dt[i] - pad && ev_ts <= dt[i] + pad) next
            }
            counts[unit]++
        }
        END {
            for (u in counts) if (counts[u] >= t) printf "%d\t%s\n", counts[u], u
        }
      ' \
    | sort -rn \
    | awk '{printf "%s (%d×)\n", $2, $1}'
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
        exit 42
    fi
fi

{ echo "$NOW"; echo "$KEY"; } > "$STATE"
emit_alert "🚨 services flapping in last 1h (≥${THRESHOLD} restarts):"$'\n'"$RESTARTS"
  # Detection, not failure: the alert has ALREADY been emitted above.
  # Exit 2 (SuccessExitStatus) so systemd records the run as the success
  # it was. Before #1613 this was `exit 1`, which marked the unit FAILED
  # on every legitimate alert — and since `set -e` also surfaces crashes
  # as exit 1, a working watchdog and a dead one were indistinguishable.
exit 42
