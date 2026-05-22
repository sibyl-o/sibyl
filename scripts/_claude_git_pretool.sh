#!/usr/bin/env bash
# PreToolUse(Bash) hook: catch session-coordination errors BEFORE git mutates state.
#
# The pre-commit hook (`_session-guard.sh`) is the final tripwire, but by the
# time it fires the wrong files are already staged on the wrong branch. This
# hook runs *before* the Bash tool executes, so we can refuse:
#
#   - `git checkout <ref>` / `git switch <ref>` that would leave the
#     session's owned branch (per `.claude-session.json`).
#   - `git add` / `git reset` in the main checkout when current branch is
#     claude/*  (you're staging on the wrong checkout).
#   - `git commit` that would fail the pre-commit guard anyway — surface
#     the abort here so Claude doesn't run a doomed commit.
#
# Input: PreToolUse passes a JSON document on stdin with `tool_input.command`.
# Output: stdout is ignored by Claude Code; stderr is shown to the model.
# Exit codes:
#   0  allow the command
#   2  block the command (Claude sees stderr and can adjust)
#
# Bypass: SIBYL_SESSION_GUARD_DISABLE=1 (matches the pre-commit guard convention).
set -uo pipefail

if [[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]]; then
    exit 0
fi

# Remote Claude Code container: no parallel-session collision possible.
if [[ "${CLAUDE_CODE_REMOTE:-}" == "true" ]]; then
    exit 0
fi

# Read tool input. PreToolUse always provides JSON on stdin. Fall back to env
# var $CLAUDE_TOOL_INPUT (some test harnesses use this) before giving up.
if ! command -v jq >/dev/null 2>&1; then
    # No jq = can't safely parse. Don't block — let the operator commit and
    # rely on the pre-commit guard's jq-required failure as a clear signal.
    exit 0
fi

payload=""
if [[ ! -t 0 ]]; then
    payload=$(cat)
fi
if [[ -z "$payload" && -n "${CLAUDE_TOOL_INPUT:-}" ]]; then
    payload="$CLAUDE_TOOL_INPUT"
fi
if [[ -z "$payload" ]]; then
    exit 0
fi

command_str=$(printf '%s' "$payload" | jq -r '.tool_input.command // empty' 2>/dev/null || echo "")
if [[ -z "$command_str" ]]; then
    exit 0
fi

# Only act when the command actually invokes git. Match `git <verb>` anywhere
# in the command — the user may chain with `&&` or `;`. Limit to verbs that
# mutate branch / index / commit state.
if ! [[ "$command_str" =~ (^|[^[:alnum:]_])git[[:space:]]+(checkout|switch|add|reset|commit)([[:space:]]|$) ]]; then
    exit 0
fi

# Resolve repo context. If we're not inside a git repo (cwd was changed by
# `cd /tmp && git init` etc.), skip — the operator is intentionally outside.
if ! git rev-parse --git-dir >/dev/null 2>&1; then
    exit 0
fi

repo_root=$(git rev-parse --show-toplevel)
session_file="$repo_root/.claude-session.json"
current_branch=$(git branch --show-current 2>/dev/null || echo "")

_gitdir=$(cd "$(git rev-parse --git-dir)" 2>/dev/null && pwd -P)
_common=$(cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)
is_main_checkout=0
if [[ "$_gitdir" == "$_common" ]]; then
    is_main_checkout=1
fi

block() {
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  SESSION PRE-TOOL BLOCK: $1" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    shift
    for line in "$@"; do
        echo "  $line" >&2
    done
    echo "" >&2
    echo "  Bypass: SIBYL_SESSION_GUARD_DISABLE=1 (or run the command manually" >&2
    echo "          outside Claude Code if you really know what you're doing)" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    exit 2
}

# Rule 1: never let claude/* commits leave the main checkout.
if [[ $is_main_checkout -eq 1 ]] && [[ "$current_branch" == claude/* ]]; then
    if [[ "$command_str" =~ git[[:space:]]+(add|reset|commit)([[:space:]]|$) ]]; then
        block "git $(echo "$command_str" | grep -oE 'git[[:space:]]+[a-z]+' | head -1 | awk '{print $2}') on claude/* from main checkout" \
            "Checkout: $repo_root  (main)" \
            "Branch:   $current_branch" \
            "Command:  $command_str" \
            "" \
            "Main checkout should commit to 'main' or named review branches only." \
            "For a claude/* branch, open it in its own worktree:" \
            "" \
            "    scripts/new-claude-session.sh <tag>"
    fi
fi

# Rule 2: if this is a session-owned worktree, refuse checkout/switch off the
# owned branch — that's how staging-on-the-wrong-branch starts.
if [[ -f "$session_file" ]]; then
    session_id=$(jq -r '.id // "<unknown>"' "$session_file")
    session_branch=$(jq -r '.branch // empty' "$session_file")
    if [[ -n "$session_branch" ]] && [[ "$command_str" =~ git[[:space:]]+(checkout|switch)([[:space:]]|$) ]]; then
        # Allow harmless forms: `git checkout -- <file>` (pathspec restore),
        # `git checkout .`, and explicit checkout BACK to session_branch.
        if [[ "$command_str" =~ git[[:space:]]+(checkout|switch)[[:space:]]+(--|\.)[[:space:]]* ]]; then
            : # path-only restore, allow
        elif [[ "$command_str" =~ git[[:space:]]+(checkout|switch)[[:space:]]+(-[bB][[:space:]]+)?${session_branch}([[:space:]]|$) ]]; then
            : # checking out the owned branch itself, allow
        else
            block "checkout would leave session-owned branch" \
                "Session:        $session_id" \
                "Owned branch:   $session_branch" \
                "Command:        $command_str" \
                "" \
                "Leaving the owned branch mid-session is the 2026-05-14 bug-class" \
                "precursor. If you genuinely need to inspect another branch:" \
                "" \
                "    git worktree add /tmp/inspect-<n> <ref>     # cheap, isolated" \
                "    git show <ref>:path/to/file                 # one-shot read" \
                "" \
                "Or start a fresh session for the other branch:" \
                "    scripts/new-claude-session.sh <other-tag>"
        fi
    fi
fi

exit 0
