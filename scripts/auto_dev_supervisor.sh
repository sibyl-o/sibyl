#!/usr/bin/env bash
# Autonomous dev-loop supervisor (Mac).
#
# Fills idle Max-plan quota while you're at your dayjob: it feeds opted-in
# TODOS.md items into the dispatch queue, then runs up to N worker
# iterations concurrently. Each worker claims one task, implements it in
# an isolated worktree, iterates against `just pre-push` until green
# (waiting out rate-limits via claude_resilient), opens a PR, and
# auto-merges it iff the diff is safe-path-only AND full CI is green.
#
# Run it wrapped in caffeinate so display-sleep doesn't pause it:
#   caffeinate -i bash scripts/auto_dev_supervisor.sh
# (Closing the lid / logging out still stops it — that's the Mac tradeoff.)
#
# Knobs (env):
#   SIBYL_AUTODEV_CONCURRENCY   parallel workers per pass   (default 3)
#   SIBYL_AUTODEV_HOURS         active window HH-HH, 24h     (default 08-18)
#   SIBYL_AUTODEV_DAYS          active ISO weekdays a-b      (default 1-5 = Mon-Fri)
#   SIBYL_AUTODEV_IDLE_SLEEP_S  sleep between passes         (default 600)
#   SIBYL_AUTODEV_REPO          repo root          (default: this worktree's root)
#
# Kill switch: `touch ~/.claude/AUTODEV_DISABLE` parks the loop until removed.
set -uo pipefail

REPO="${SIBYL_AUTODEV_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
CONCURRENCY="${SIBYL_AUTODEV_CONCURRENCY:-3}"
HOURS="${SIBYL_AUTODEV_HOURS:-08-18}"
DAYS="${SIBYL_AUTODEV_DAYS:-1-5}"
IDLE_SLEEP_S="${SIBYL_AUTODEV_IDLE_SLEEP_S:-600}"
SENTINEL="${HOME}/.claude/AUTODEV_DISABLE"
LOG="${HOME}/.claude/plans/auto-dev.log"

# Auto-merge is the operator's opt-in for this loop (the worker library
# defaults it off so the gmk oneshot worker never merges unattended).
export SIBYL_AUTODEV_AUTOMERGE="${SIBYL_AUTODEV_AUTOMERGE:-1}"
# Keep `uv run` from rewriting uv.lock (within-range upgrades) during the
# agent's turn — otherwise lock churn leaks into every PR.
export UV_FROZEN="${UV_FROZEN:-1}"

mkdir -p "$(dirname "$LOG")"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$LOG" >&2; }

in_window() {
  local start end cur day dstart dend
  start="${HOURS%-*}"; end="${HOURS#*-}"
  cur="$(date +%H)"; cur="${cur#0}"; cur="${cur:-0}"
  start="${start#0}"; start="${start:-0}"; end="${end#0}"; end="${end:-0}"
  day="$(date +%u)"  # 1=Mon .. 7=Sun
  dstart="${DAYS%-*}"; dend="${DAYS#*-}"
  if (( day < dstart || day > dend )); then return 1; fi
  if (( cur < start || cur >= end )); then return 1; fi
  return 0
}

run_one_worker() {
  # Returns the worker status on stdout ("EMPTY" when the queue is drained).
  ( cd "$REPO" && unset VIRTUAL_ENV && uv run python -c '
from sibyl.dispatch.worker import run_once
r = run_once()
print(r.status if r else "EMPTY")
' 2>>"$LOG" )
}

drain_pass() {
  # Launch up to CONCURRENCY workers concurrently; return 0 if any did
  # work, 1 if every worker found the queue empty (so we can back off).
  local tmp did=1
  tmp="$(mktemp -d)"
  for i in $(seq 1 "$CONCURRENCY"); do
    ( run_one_worker > "$tmp/$i" ) &
  done
  wait
  did=1
  for i in $(seq 1 "$CONCURRENCY"); do
    local st; st="$(cat "$tmp/$i" 2>/dev/null || echo EMPTY)"
    [[ "$st" != "EMPTY" && -n "$st" ]] && { log "worker $i → $st"; did=0; }
  done
  rm -rf "$tmp"
  return $did
}

log "supervisor start: repo=$REPO concurrency=$CONCURRENCY window=$HOURS days=$DAYS automerge=$SIBYL_AUTODEV_AUTOMERGE"

while true; do
  if [[ -f "$SENTINEL" ]]; then
    log "disabled (sentinel $SENTINEL present) — parked"
    sleep "$IDLE_SLEEP_S"; continue
  fi
  if ! in_window; then
    log "outside active window ($HOURS, days $DAYS) — sleeping ${IDLE_SLEEP_S}s"
    sleep "$IDLE_SLEEP_S"; continue
  fi

  # Top up the queue from TODOS.md (idempotent — skips already-queued codes).
  ( cd "$REPO" && unset VIRTUAL_ENV && uv run python scripts/todos_to_dispatch.py >>"$LOG" 2>&1 ) \
    || log "feeder errored (continuing)"

  # Drain until a full concurrent pass finds nothing left, then back off.
  while in_window && [[ ! -f "$SENTINEL" ]]; do
    if drain_pass; then
      :  # did work — keep draining
    else
      log "queue empty — backing off ${IDLE_SLEEP_S}s"
      break
    fi
  done
  sleep "$IDLE_SLEEP_S"
done
