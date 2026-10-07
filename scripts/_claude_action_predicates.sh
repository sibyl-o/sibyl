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
# "Is there anything but whitespace?" as a regex test that stops at the first
# non-space character. `${payload//[[:space:]]/}` rebuilt the whole payload, and macOS's
# /bin/bash 3.2 (which `#!/usr/bin/env bash` picks under a minimal PATH) took 24 s on a
# 50 KB payload with spaces and over 30 s on 200 KB: past this hook's 30 s timeout, and a
# timed-out hook does not block (#2492, measured 2026-10-07).
_nonblank='[^[:space:]]'
if [[ ! $payload =~ $_nonblank ]]; then
    payload="${CLAUDE_TOOL_INPUT:-}"
fi
if [[ ! $payload =~ $_nonblank ]]; then
    exit 0
fi

# SEPARATOR CLASS: whitespace, a backslash, or the letters n / r / t.
#
# `gh pr \<LF>merge 2169` defeated a plain [[:space:]]+ class — the line
# continuation puts a BACKSLASH between the words (panel round 2, R4). And this
# grep reads the RAW JSON payload, where that continuation is ENCODED: the
# backslash is "\\" and the newline is "\n", so the four characters between
# "pr" and "merge" are \ \ \ n. Hence the letter n in the class.
#
# The letters r and t are round 3's T2, and t is the one with force. A TAB is a
# word separator under bash's default IFS, so `gh<TAB>pr<TAB>merge 2169` RUNS —
# and JSON encodes it as "\t", which this class did not admit. The grep missed,
# the wrapper exit 0'd, and the merge predicate never ran: no gate, and no row to
# notice it by. A silent TOTAL bypass of the one predicate that fails closed.
#
# That also retires round 2's reasoning for declining the same class of finding
# ("the shell grep is a pre-filter only"): this grep does not narrow what Python
# sees, it DECIDES whether Python runs at all. A pre-filter may over-match (it
# costs one Python start-up) but an under-match is a hole, so the class is loose.
_SEP='[[:space:]\\nrt]'
# The REST surface of the same action (T12/O3): `gh api … pulls/<N>/merge`. The
# path is precise rather than a bare "gh api" so ordinary API reads still skip
# Python; the Python matcher then blocks only a WRITE method.
_MERGE_TOKENS="gh${_SEP}+pr${_SEP}+merge|safe-merge|pulls/[0-9]+/merge"
_ALL_TOKENS="${_MERGE_TOKENS}|gh${_SEP}+issue${_SEP}+create|systemctl"

# Drained, never `| grep -q` (#2492): grep -q exits at its first match, the producer
# then takes SIGPIPE (141), and under pipefail the pipeline reads FALSE on a large input.
# Here a SIGPIPE read as "grep failed" and logged a false hook_error row (Python still
# ran); at the no-python3 merge check below it read as "no merge" and failed OPEN.
printf '%s' "$payload" | grep -E "$_ALL_TOKENS" >/dev/null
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
        printf '%s' "$payload" | grep -E "$_MERGE_TOKENS" >/dev/null; then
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
