#!/usr/bin/env bash
# SessionStart hook CANDIDATE — NOT WIRED into .claude/settings.json by the PR
# that adds it; the operator wires it (see the PR body for the exact entry).
#
# Injects `sibyl doctor state --brief` — the ≤8 KB live-state oracle — so a
# session can QUOTE which SIBYL_* flags are present, which units are enabled /
# active / when they last fired, which model is production per domain, what the
# ledger holds per domain, and what today's date is in three zones, instead of
# re-deriving any of that from a cheaper proxy (the failure measured in the
# 2026-09-08/09 transcript forensics).
#
# CONTRACT
#   * Never blocks: a hard timeout (SIBYL_STATE_TIMEOUT, default 20 s) kills the
#     probe; a SessionStart hook that hangs is worse than one that says nothing.
#   * Never exceeds 8 KB: the renderer guarantees it; `head -c` is the backstop.
#   * Always exits 0: a SessionStart hook cannot block a session, and a non-zero
#     exit would only hide the one line that matters on failure.
#   * On timeout or ANY failure prints exactly ONE line —
#       LIVE STATE: unavailable (<reason>) — gmk facts are UNVERIFIED this session; query before asserting.
#     so the session knows the facts are absent, rather than silently absent.
#
# WHERE THE FACTS LIVE
#   The five fact classes are gmk-resident. On the Mac, set SIBYL_STATE_HOST=gmk
#   (or gmk-ts off-LAN) and the probe runs over ssh in the daemons' own env
#   (/etc/sibyl/env sourced, so the registry backend and DB match production —
#   a bare ssh shell has neither). Unset, it runs locally, which on a laptop
#   reports the local checkout and local docker DB and says so in its header.
#
# ENV
#   SIBYL_STATE_HOST          ssh host to run on (empty = local)
#   SIBYL_STATE_TIMEOUT       seconds before giving up (default 20)
#   SIBYL_STATE_REMOTE_REPO   repo path on the remote (default /home/sibyl/sibyl)
set -uo pipefail

TIMEOUT="${SIBYL_STATE_TIMEOUT:-20}"
CAP_BYTES=8192
HOST="${SIBYL_STATE_HOST:-}"
REMOTE_REPO="${SIBYL_STATE_REMOTE_REPO:-/home/sibyl/sibyl}"

unavailable() {
    echo "LIVE STATE: unavailable ($1) — gmk facts are UNVERIFIED this session; query before asserting."
    exit 0
}

repo="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)}"

# The remote command sources the daemons' env file INTO ITS OWN PROCESS (never
# printed) so SIBYL_REGISTRY_BACKEND / DB_* match what production reads. The
# probe itself emits flag NAMES only; values never leave the remote.
remote_cmd="set -a; [ -r /etc/sibyl/env ] && . /etc/sibyl/env; set +a; cd '${REMOTE_REPO}' && exec .venv/bin/sibyl doctor state --brief"

if [[ -n "$HOST" ]]; then
    cmd=(ssh -o BatchMode=yes -o ConnectTimeout=5 "$HOST" -- bash -c "$remote_cmd")
elif [[ -x "$repo/.venv/bin/sibyl" ]]; then
    cmd=("$repo/.venv/bin/sibyl" doctor state --brief)
elif command -v uv >/dev/null 2>&1; then
    cmd=(uv run --directory "$repo" --quiet sibyl doctor state --brief)
else
    unavailable "no sibyl runner: neither $repo/.venv/bin/sibyl nor uv on PATH"
fi

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

cd "$repo" 2>/dev/null || true
"${cmd[@]}" >"$tmp" 2>/dev/null &
pid=$!
# Portable watchdog: macOS has no `timeout` without coreutils. The probe is run
# directly (no subshell) so $pid IS the process the watchdog kills.
(
    sleep "$TIMEOUT"
    kill "$pid" 2>/dev/null
) &
watchdog=$!
wait "$pid"
rc=$?
pkill -P "$watchdog" 2>/dev/null
kill "$watchdog" 2>/dev/null
wait "$watchdog" 2>/dev/null

if (( rc == 143 || rc == 137 )); then
    unavailable "timed out after ${TIMEOUT}s"
fi
if (( rc != 0 )); then
    unavailable "sibyl doctor state exited ${rc}${HOST:+ on $HOST}"
fi
if [[ ! -s "$tmp" ]]; then
    unavailable "empty output${HOST:+ from $HOST}"
fi

head -c "$CAP_BYTES" "$tmp"
exit 0
