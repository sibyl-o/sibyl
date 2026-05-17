#!/usr/bin/env bash
# Git pre-commit hook: enforce one Claude Code session = one branch = one worktree.
#
# Background: 2026-05-14 — two parallel Claude Code sessions sharing a single
# `/Users/dro/rice/sibyl` checkout. Session A switched branches; Session B's
# `git commit` landed on Session A's branch with Session A's staged files but
# Session B's message. Recovery required `git commit --amend` + branch switching.
#
# This hook makes that bug class loud:
#   1. Read .claude-session.json at worktree root (per-worktree owner metadata)
#   2. Verify current branch matches session.branch
#   3. Verify $PWD matches session.worktree
#   4. Verify no OTHER session in ~/.claude/plans/active-sessions.json owns
#      the same branch (catches cross-checkout dual-claim)
#
# Worktrees without .claude-session.json are unaffected (legacy main checkout,
# subagent worktrees that don't use this convention, etc.).
#
# Bypass: `git commit --no-verify`. Intentional — this is a tripwire, not a lock.
set -euo pipefail

# Allow disabling for emergencies without --no-verify
if [[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]]; then
    exit 0
fi

repo_root=$(git rev-parse --show-toplevel)
session_file="$repo_root/.claude-session.json"

# Legacy/main checkout — no session metadata, no enforcement
if [[ ! -f "$session_file" ]]; then
    exit 0
fi

# Need jq for safe JSON parsing. Refuse the commit loudly rather than silently
# noop — silent skip is exactly how the 2026-05-14 bug-class slips through.
if ! command -v jq >/dev/null 2>&1; then
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  SESSION-GUARD ABORT: jq not installed" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  install: brew install jq" >&2
    echo "  bypass:  git commit --no-verify  (or SIBYL_SESSION_GUARD_DISABLE=1)" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    exit 1
fi

session_id=$(jq -r '.id' "$session_file")
session_worktree=$(jq -r '.worktree' "$session_file")
session_branch=$(jq -r '.branch' "$session_file")

current_branch=$(git branch --show-current)
# Resolve to real path so /var ↔ /private/var, symlinks, etc. don't trip us
current_pwd=$(cd "$repo_root" && pwd -P)
session_worktree_real=$(cd "$session_worktree" 2>/dev/null && pwd -P || echo "$session_worktree")

fail() {
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  SESSION-GUARD ABORT: $1" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    shift
    for line in "$@"; do
        echo "  $line" >&2
    done
    echo "" >&2
    echo "  Bypass for emergencies: git commit --no-verify" >&2
    echo "  Disable persistently:   export SIBYL_SESSION_GUARD_DISABLE=1" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    exit 1
}

# Check 1: branch matches session owner
if [[ "$current_branch" != "$session_branch" ]]; then
    fail "branch mismatch" \
        "Session '$session_id' owns branch:  $session_branch" \
        "                you are now on:    ${current_branch:-<detached>}" \
        "" \
        "Either switch back (git checkout $session_branch)" \
        "or start a new session: scripts/new-claude-session.sh <new-tag>"
fi

# Check 2: cwd matches session worktree
if [[ "$current_pwd" != "$session_worktree_real" ]]; then
    fail "worktree mismatch" \
        "Session '$session_id' worktree:    $session_worktree_real" \
        "        committing from:           $current_pwd" \
        "" \
        "If you intentionally moved the worktree, update .claude-session.json"
fi

# Check 3: no other session in the global registry claims this branch
registry="$HOME/.claude/plans/active-sessions.json"
if [[ -f "$registry" ]]; then
    other=$(jq -r --arg id "$session_id" --arg branch "$session_branch" '
        .sessions[]
        | select(.branch == $branch and .id != $id)
        | "\(.id)@\(.worktree)"
    ' "$registry" 2>/dev/null || true)
    if [[ -n "$other" ]]; then
        fail "dual-session claim on branch '$session_branch'" \
            "This session:  $session_id @ $session_worktree_real" \
            "Other session: $other" \
            "" \
            "Two sessions on one branch is exactly the 2026-05-14 bug." \
            "Pick a different branch or end-claude-session.sh the other."
    fi
fi

# All checks passed — let the commit proceed
exit 0
