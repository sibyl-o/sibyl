#!/usr/bin/env bash
# SessionStart hook: print a one-screen "you are here" banner and hard-abort
# if the terminal is configured for the 2026-05-14 bug-class precursor
# (main checkout on a claude/* branch).
#
# Exit 0 to allow the session to proceed; exit 2 to abort with stderr surfaced.
#
# Quiet-mode: if SIBYL_SESSION_BANNER_QUIET=1, only print on the abort path.
# Bypass: SIBYL_SESSION_GUARD_DISABLE=1 short-circuits to exit 0.
set -uo pipefail

if [[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]]; then
    exit 0
fi

# Claude Code on the web runs in an ephemeral isolated container. Each remote
# session has its own checkout, branch, and filesystem — the parallel-session
# bug class is impossible there by construction. Skip the assertion.
if [[ "${CLAUDE_CODE_REMOTE:-}" == "true" ]]; then
    exit 0
fi

# Not in a git repo (rare for this project, but: empty container, weird cwd) —
# nothing to assert, nothing to show.
if ! git rev-parse --git-dir >/dev/null 2>&1; then
    exit 0
fi

repo_root=$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)
session_file="$repo_root/.claude-session.json"
current_branch=$(git branch --show-current 2>/dev/null || echo "<detached>")

_gitdir=$(cd "$(git rev-parse --git-dir)" 2>/dev/null && pwd -P)
_common=$(cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)
is_main_checkout=0
if [[ "$_gitdir" == "$_common" ]]; then
    is_main_checkout=1
fi

registry="$HOME/.claude/plans/active-sessions.json"

# Bug-class precursor: main checkout + claude/* branch. Hard abort.
if [[ $is_main_checkout -eq 1 ]] && [[ "$current_branch" == claude/* ]]; then
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  SESSION-START ABORT: main checkout sitting on claude/* branch" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  Checkout: $repo_root  (main)" >&2
    echo "  Branch:   $current_branch" >&2
    echo "" >&2
    echo "  This is the 2026-05-14 bug-class precursor — two Claude Code" >&2
    echo "  sessions sharing the main checkout collide on staging/branch state." >&2
    echo "" >&2
    echo "  Switch back to main, then start a worktree session:" >&2
    echo "" >&2
    echo "    cd $repo_root && git checkout main" >&2
    echo "    scripts/new-claude-session.sh <tag>" >&2
    echo "    cd ../$(basename "$repo_root")-<tag> && claude" >&2
    echo "" >&2
    echo "  Bypass (not recommended): SIBYL_SESSION_GUARD_DISABLE=1 claude" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    exit 2
fi

# Worktree but no .claude-session.json — stale worktree from a crashed session.
# Warn but allow (Claude Code may legitimately be re-entered into a worktree
# whose metadata was cleaned up by `end-claude-session.sh`).
if [[ $is_main_checkout -eq 0 ]] && [[ ! -f "$session_file" ]]; then
    if [[ -z "${SIBYL_SESSION_BANNER_QUIET:-}" ]]; then
        echo "" >&2
        echo "  ⚠ session warning: worktree has no .claude-session.json" >&2
        echo "    worktree: $repo_root" >&2
        echo "    branch:   $current_branch" >&2
        echo "    Pre-commit guard is OFF here. Sweep stale registry entries:" >&2
        echo "      just session-gc --apply" >&2
        echo "" >&2
    fi
    exit 0
fi

# Banner (suppressed in quiet mode).
if [[ -n "${SIBYL_SESSION_BANNER_QUIET:-}" ]]; then
    exit 0
fi

if [[ -f "$session_file" ]] && command -v jq >/dev/null 2>&1; then
    session_id=$(jq -r '.id // "<unknown>"' "$session_file")
    echo ""
    echo "  ── claude session: $session_id ──"
    echo "    worktree: $repo_root"
    echo "    branch:   $current_branch"
    if [[ -f "$registry" ]]; then
        peers=$(jq -r --arg id "$session_id" '
            .sessions[]? | select(.id != $id) | "      - \(.id) @ \(.branch)"
        ' "$registry" 2>/dev/null)
        if [[ -n "$peers" ]]; then
            echo "    peers:"
            echo "$peers"
        fi
    fi
    echo ""
else
    # Main checkout on a non-claude/* branch: short banner only.
    echo ""
    echo "  ── claude session: main checkout ──"
    echo "    cwd:    $repo_root"
    echo "    branch: $current_branch"
    echo "    For real work, spin up a worktree: scripts/new-claude-session.sh <tag>"
    echo ""
fi

exit 0
