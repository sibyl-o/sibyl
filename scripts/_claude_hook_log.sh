#!/usr/bin/env bash
# Bash-only appender for the hook telemetry log — sourced by the SHELL hooks.
#
# WHY (panel round 2, R3): the registered Bash hook is the shell pre-filter, not
# the Python predicate. Every path where the WRAPPER gives up — no python3, a
# grep that errors — used to exit 0 with no row at all, so "no merge fail-open
# path remains" was false at the system boundary and, worse, invisible: the log
# recorded only failures of the layer that had already started. These functions
# let a shell hook write the same row a Python hook writes, without python3.
#
# Resolution mirrors _claude_hook_common.state_file(): $SIBYL_HOOK_BLOCKS_LOG
# wins; otherwise <config>/projects/<slug of the MAIN checkout>/hook_blocks.log,
# where the slug is the path with every non-alphanumeric byte turned into "-".
#
# Every function here is fail-soft: telemetry must never change a hook's verdict,
# so a failed write is swallowed.

# The `outcome` enum, pinned to _claude_hook_common.OUTCOME_* (#2170's telemetry
# fold allowlists "blocked"; a row spelled "block" is invisible to it).
HOOK_OUTCOME_BLOCKED="blocked"
HOOK_OUTCOME_FAIL_OPEN="fail_open"
HOOK_OUTCOME_OK="ok"

hook_log_slug() { printf '%s' "$1" | sed -E 's/[^A-Za-z0-9]/-/g'; }

hook_log_path() {
    if [[ -n "${SIBYL_HOOK_BLOCKS_LOG:-}" ]]; then
        printf '%s' "$SIBYL_HOOK_BLOCKS_LOG"
        return 0
    fi
    local proj config main _common
    proj="${1:-${CLAUDE_PROJECT_DIR:-$(pwd -P)}}"
    config="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
    main="$proj"
    if command -v git >/dev/null 2>&1; then
        _common=$(git -C "$proj" rev-parse --git-common-dir 2>/dev/null || true)
        if [[ -n "$_common" ]]; then
            [[ "$_common" != /* ]] && _common="$proj/$_common"
            main=$(cd "$_common" 2>/dev/null && cd .. && pwd -P || printf '%s' "$proj")
        fi
    fi
    printf '%s/projects/%s/hook_blocks.log' "$config" "$(hook_log_slug "$main")"
}

# JSON string escaping: backslash and quote escaped, control characters folded to
# spaces (an excerpt never needs them and an unescaped one would break the line).
hook_log_escape() {
    printf '%s' "$1" | tr '\n\r\t' '   ' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

hook_log_write() {  # <json object body, without the enclosing braces>
    local path dir
    path=$(hook_log_path "${HOOK_LOG_PROJECT_DIR:-}") || return 0
    [[ -z "$path" ]] && return 0
    dir=$(dirname "$path")
    mkdir -p "$dir" 2>/dev/null || return 0
    printf '{"ts":"%s",%s}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)" "$1" \
        >>"$path" 2>/dev/null || true
    return 0
}

hook_log_row() {  # <hook> <predicate> <command> <outcome>
    hook_log_write "$(printf '"command":"%s","hook":"%s","outcome":"%s","predicate":"%s"' \
        "$(hook_log_escape "$3")" "$(hook_log_escape "$1")" \
        "$(hook_log_escape "$4")" "$(hook_log_escape "$2")")"
}

# A session-lifecycle row. It uses the SAME SCHEMA as every enforcement row —
# {ts, hook, predicate, command, outcome} — plus one extra `source` field (panel
# round 3, T15/O1). It used to emit {ts, event, hook, outcome, source}, i.e. a
# SECOND schema in one log file: a reader that requires `predicate` would have
# choked on it, and no test on either side would have caught that, because each
# side only ever read its own shape. `command` is deliberately the empty string
# rather than omitted, so the key is always present.
#
# The outcome is "ok", never "blocked" — #2170's harvester allowlists
# outcome == "blocked", so a heartbeat is already classified as not-a-block by
# the reader it shares the file with.
hook_log_event() {  # <hook> <predicate> <outcome> [source]
    hook_log_write "$(printf '"command":"","hook":"%s","outcome":"%s","predicate":"%s","source":"%s"' \
        "$(hook_log_escape "$1")" "$(hook_log_escape "$3")" \
        "$(hook_log_escape "$2")" "$(hook_log_escape "${4:-}")")"
}
