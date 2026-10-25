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
#     probe's whole process GROUP; a SessionStart hook that hangs is worse than
#     one that says nothing.
#   * Never injects anything but a STRUCTURALLY VALID brief. The first line must
#     be `LIVE STATE host=` and the last `sha256=<64 hex>`, and the whole thing
#     must fit the cap. Anything else — a partial write, an ssh banner, a stray
#     `set` dump — is refused, not truncated into shape.
#   * Always exits 0: a SessionStart hook cannot block a session, and a non-zero
#     exit would only hide the one line that matters on failure.
#   * On timeout or ANY failure prints exactly ONE line —
#       LIVE STATE UNAVAILABLE: <reason> — gmk facts are UNVERIFIED this session; query before asserting.
#     The prefix is deliberately NOT `LIVE STATE host=`: a fallback that shares
#     the real brief's prefix can be cited as if it were a fact row.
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
#   SIBYL_STATE_TIMEOUT       seconds before giving up (default 20; a
#                             non-integer is IGNORED, not passed to sleep, and
#                             an integer is clamped to 1..600 — a value `sleep`
#                             would reject removes the wait, it does not extend it)
#   SIBYL_STATE_REMOTE_REPO   repo path on the remote (default /home/sibyl/sibyl)
set -uo pipefail

CAP_BYTES=8192
HOST="${SIBYL_STATE_HOST:-}"
REMOTE_REPO="${SIBYL_STATE_REMOTE_REPO:-/home/sibyl/sibyl}"

# An unvalidated value reached `sleep` directly: `sleep abc` fails INSTANTLY, so
# a typo'd timeout did not extend the wait, it removed it — the watchdog fired
# at once and every session got the unavailable line instead of the brief.
#
# `^[0-9]+$` alone re-admitted that failure through the integer door: `sleep
# 99999999999999999999` is rejected by GNU/BSD sleep just as `sleep abc` is, and
# the digits also overflow bash arithmetic. So the value is bounded on BOTH
# sides — a length check first (no arithmetic on an unbounded literal), then a
# clamp — and a hook can only ever wait between 1 second and MAX_TIMEOUT.
TIMEOUT="${SIBYL_STATE_TIMEOUT:-20}"
MAX_TIMEOUT=600
if ! [[ "$TIMEOUT" =~ ^[0-9]+$ ]]; then
    TIMEOUT=20
elif ((${#TIMEOUT} > 9)); then
    TIMEOUT=$MAX_TIMEOUT
else
    TIMEOUT=$((10#$TIMEOUT))
    if ((TIMEOUT <= 0)); then
        TIMEOUT=20
    elif ((TIMEOUT > MAX_TIMEOUT)); then
        TIMEOUT=$MAX_TIMEOUT
    fi
fi
# Grace between the group TERM and the group KILL, for a child that ignores TERM.
KILL_GRACE=3

unavailable() {
    echo "LIVE STATE UNAVAILABLE: $1 — gmk facts are UNVERIFIED this session; query before asserting."
    exit 0
}

repo="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)}"

# ONE argument after the host. `ssh host -- bash -c "$cmd"` hands `bash` the
# command and `$cmd`'s FIRST WORD as its own $0, so `set -a; . /etc/sibyl/env`
# became `set` with `-a` as $0 — which PRINTS the remote shell's entire variable
# table to stdout and leaves allexport OFF, so the env file's exports never
# reached sibyl. ssh concatenates its command words with spaces and hands the
# result to the remote LOGIN SHELL, so a single token is parsed exactly once, by
# one shell, with no $0 to lose.
#
# The env file is sourced into this process (never printed; its own output is
# discarded so a chatty env file cannot be injected as if it were state) so
# SIBYL_REGISTRY_BACKEND / DB_* match what production reads. The probe emits
# flag NAMES only; values never leave the remote.
remote_repo_q="$(printf '%q' "$REMOTE_REPO")"
remote_cmd="set -a; [ -r /etc/sibyl/env ] && . /etc/sibyl/env >/dev/null 2>&1; set +a; cd ${remote_repo_q} && exec .venv/bin/sibyl doctor state --brief"

if [[ -n "$HOST" ]]; then
    cmd=(ssh -o BatchMode=yes -o ConnectTimeout=5 -- "$HOST" "$remote_cmd")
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

# Job control gives each background job its own process GROUP, so the watchdog
# can signal the probe AND everything it spawned (ssh's own children, a shell
# wrapper's sleep). A single TERM to the immediate pid left a TERM-ignoring
# child running and `wait` blocking on it forever — a hook that cannot hang is
# the whole point.
#
# MEASURED, not assumed (round-2 O1: does `set -m` still create a group with NO
# controlling terminal, under macOS's ancient bash?). Run TTY-less (`tty` ->
# "not a tty"; every process `sess=0`) under BOTH bashes with a probe that
# outlives the timeout — `ps -o pid,ppid,pgid,command`:
#
#   /bin/bash 3.2.57   script 2137 pgid 2132 | probe 2142 pgid 2142 | that
#                      probe's `sleep 60` 2169 pgid 2142 | watchdog 2144/2144
#   bash 5.3.15        script 2136 pgid 2132 | probe 2146 pgid 2146 | that
#                      probe's `sleep 60` 2168 pgid 2146 | watchdog 2147/2147
#
# The probe DOES get a new PGID and its own children inherit it, so `kill -TERM
# -"$pid"` reaches them; both runs printed the one-line UNAVAILABLE at the
# timeout and left no survivors. (bash 3.2 additionally prints its own
# "Terminated: 15" job notice — on stderr, so stdout stays exactly the one line
# the contract promises.) The `|| kill -TERM "$pid"` fallback stays for a shell
# that cannot.
set -m
"${cmd[@]}" >"$tmp" 2>/dev/null </dev/null &
pid=$!
(
    sleep "$TIMEOUT"
    kill -TERM -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
    sleep "$KILL_GRACE"
    kill -KILL -"$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null
) &
watchdog=$!
set +m

wait "$pid"
rc=$?
# KILL, not TERM (#2707). A forked subshell carries this script's EXIT trap until
# it resets its signal state, and bash runs the EXIT trap on a fatal TERM. When
# the probe finished before the watchdog got that far, a TERM here ran
# `rm -f "$tmp"` inside the watchdog and deleted the probe's output, so a good
# brief came out as "empty output": 41 of 2000 fast runs under bash 5.2 at
# 32-way load, 0 of 6000 with KILL, which no trap can catch. The group redirect
# also silences bash's "Killed" job notice, which a KILL draws and a TERM did not.
{
    kill -KILL -"$watchdog" || kill -KILL "$watchdog"
    wait "$watchdog"
} 2>/dev/null

if ((rc == 143 || rc == 137)); then
    unavailable "timed out after ${TIMEOUT}s"
fi
if ((rc != 0)); then
    unavailable "sibyl doctor state exited ${rc}${HOST:+ on $HOST}"
fi
if [[ ! -s "$tmp" ]]; then
    unavailable "empty output${HOST:+ from $HOST}"
fi

# STRUCTURAL VALIDATION, before a byte is injected. `[ -s ]` blessed ANY
# non-empty stdout as live state; a truncated write, an ssh MOTD or a `set`
# dump would all have been injected under the LIVE SYSTEM STATE banner.
first_line="$(head -n 1 "$tmp")"
last_line="$(tail -n 1 "$tmp")"
size="$(wc -c <"$tmp" | tr -d ' ')"
if [[ "$first_line" != "LIVE STATE host="* ]]; then
    unavailable "unrecognised output${HOST:+ from $HOST}: first line is not 'LIVE STATE host='"
fi
if [[ ! "$last_line" =~ ^sha256=[0-9a-f]{64}$ ]]; then
    unavailable "unstamped output${HOST:+ from $HOST}: last line is not 'sha256=<64 hex>'"
fi
if ((size > CAP_BYTES)); then
    unavailable "oversized output${HOST:+ from $HOST}: ${size} bytes > ${CAP_BYTES}"
fi

# `head -c` is now a backstop only: a brief that reached here is already within
# the cap, so this can no longer cut a footer off a valid brief and pass the
# remains off as state.
head -c "$CAP_BYTES" "$tmp"
exit 0
