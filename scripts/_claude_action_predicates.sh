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
# Fail-open on the wrapper's own account — with ONE exception and always with a
# row. The registered hook is THIS script, so every place it gives up is a
# boundary fail-open the Python layer can neither reach nor record (panel round
# 2, R3):
#
#   * no python3 AND the payload carries a MERGE token  ⇒ exit 2. "Cannot
#     verify" is a BLOCK for a merge (round-1 A2); a merge is the one action
#     whose oracle failure must not become a pass.
#   * no python3 otherwise, or a grep that ERRORS       ⇒ a hook_error row via
#     the bash-only appender, then allow (grep errors fall through to Python
#     rather than guessing).
#
# Hooks registered for one event run in PARALLEL, not in settings order — this
# wrapper runs beside _claude_git_pretool.sh and neither may assume the other
# ran first.
#
# Bypass (passes through to the Python hook): SIBYL_ACTION_PREDICATES_DISABLE=1.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=/dev/null
if [[ -r "$here/_claude_hook_log.sh" ]]; then
    . "$here/_claude_hook_log.sh"
else  # the appender is telemetry; its absence must not change any verdict
    hook_log_row() { :; }
    HOOK_OUTCOME_BLOCKED="blocked"
    HOOK_OUTCOME_FAIL_OPEN="fail_open"
fi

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
_MERGE_TOKENS="gh${_SEP}+pr${_SEP}+merge|safe-merge"
_ALL_TOKENS="${_MERGE_TOKENS}|gh${_SEP}+issue${_SEP}+create|systemctl"

printf '%s' "$payload" | grep -qE "$_ALL_TOKENS"
grep_rc=$?
if [[ "$grep_rc" == 1 ]]; then
    exit 0
fi
if [[ "$grep_rc" != 0 ]]; then
    # grep ERRORED (not "no match"): we cannot know whether a token is present,
    # so hand it to Python rather than guessing — and say so in the log.
    hook_log_row action_predicates hook_error \
        "prefilter: grep failed (rc=$grep_rc) — falling through to the Python hook" \
        "$HOOK_OUTCOME_FAIL_OPEN"
fi

py=$(command -v python3 2>/dev/null || true)
if [[ -z "$py" ]]; then
    if [[ -z "${SIBYL_ACTION_PREDICATES_DISABLE:-}" ]] &&
        printf '%s' "$payload" | grep -qE "$_MERGE_TOKENS"; then
        hook_log_row action_predicates merge:prefilter_no_python3 \
            "python3 not on PATH; a merge cannot be verified" "$HOOK_OUTCOME_BLOCKED"
        echo "" >&2
        echo "  ACTION PREDICATE BLOCK: merge predicate failed: python3 is not on PATH" >&2
        echo "  The verdict record cannot be checked, and 'cannot verify' is a BLOCK" >&2
        echo "  for a merge — see docs/CI_GATES.md. Fix PATH and retry." >&2
        echo "  Bypass (deliberate): SIBYL_ACTION_PREDICATES_DISABLE=1" >&2
        exit 2
    fi
    hook_log_row action_predicates hook_error \
        "prefilter: python3 not on PATH — predicate skipped" "$HOOK_OUTCOME_FAIL_OPEN"
    echo "[action_predicates] python3 not on PATH — predicate cannot run; failing OPEN" >&2
    exit 0
fi

exec "$py" "$here/_claude_action_predicates.py" <<<"$payload"
