#!/usr/bin/env bash
# PreToolUse(Bash) pre-filter for _claude_action_predicates.py (panel round 1, A18).
#
# The Python predicate matches ~0.1% of Bash calls, but registering it directly
# paid a Python interpreter start-up on EVERY Bash call. This shell wrapper is
# what .claude/settings.json registers: it reads the hook payload once, greps it
# for the only tokens the predicates care about, and exits 0 (allow) without
# touching Python unless one is present. When one is, it exec's the Python hook
# with the same payload on stdin — the exit code (0 allow / 2 block / anything
# else = non-blocking error, stderr shown) and stderr are the Python hook's own.
#
# Fail-open on the wrapper's own account: no payload, no python3, grep failing —
# every path that is not "the predicate ran" exits 0.
#
# Hooks registered for one event run in PARALLEL, not in settings order — this
# wrapper runs beside _claude_git_pretool.sh and neither may assume the other
# ran first.
#
# Bypass (passes through to the Python hook): SIBYL_ACTION_PREDICATES_DISABLE=1.
set -uo pipefail

payload=""
if [[ ! -t 0 ]]; then
    payload=$(cat 2>/dev/null || true)
fi
if [[ -z "${payload//[[:space:]]/}" ]]; then
    payload="${CLAUDE_TOOL_INPUT:-}"
fi
if [[ -z "${payload//[[:space:]]/}" ]]; then
    exit 0
fi

# SEPARATOR CLASS: whitespace, a backslash, or the letter n.
#
# `gh pr \<LF>merge 2169` defeated a plain [[:space:]]+ class — the line
# continuation puts a BACKSLASH between the words (panel round 2, R4). And this
# grep reads the RAW JSON payload, where that continuation is ENCODED: the
# backslash is "\\" and the newline is "\n", so the four characters between
# "pr" and "merge" are \ \ \ n. Hence the letter n in the class.
#
# A pre-filter may over-match (it costs one Python start-up) but must never
# under-match (that is a silent hole), so the loose class is the right trade.
_SEP='[[:space:]\\n]'
if ! printf '%s' "$payload" | grep -qE \
    "gh${_SEP}+pr${_SEP}+merge|safe-merge|gh${_SEP}+issue${_SEP}+create|systemctl"; then
    exit 0
fi

py=$(command -v python3 2>/dev/null || true)
if [[ -z "$py" ]]; then
    echo "[action_predicates] python3 not on PATH — predicate cannot run; failing OPEN" >&2
    exit 0
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec "$py" "$here/_claude_action_predicates.py" <<<"$payload"
