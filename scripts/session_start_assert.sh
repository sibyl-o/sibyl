#!/usr/bin/env bash
# SessionStart hook: print a one-screen "you are here" banner and a loud WARNING
# if the main checkout is sitting on a non-main branch (the shared-tree hijack
# precursor). NOTE: SessionStart hooks cannot block a session — the actual
# enforcement is the PreToolUse guard (_claude_git_pretool.sh). This is signal,
# not a gate.
#
# Exit 0 / exit 2 both let the session proceed; exit 2 just surfaces stderr.
#
# Quiet-mode: if SIBYL_SESSION_BANNER_QUIET=1, only print on the abort path.
# Bypass: SIBYL_SESSION_GUARD_DISABLE=1 short-circuits to exit 0.
set -uo pipefail

# A globally-EXPORTED SIBYL_SESSION_GUARD_DISABLE silently turns off ALL the
# session guards (this banner, the PreToolUse main-read-only guard, AND the
# pre-commit guard). It is meant as a per-command/one-shot escape, NOT a
# global setting — if it's leaking from the launching shell or `claude`
# process env, EVERY session runs unprotected and the parallel-collision
# class is back. Surface it LOUDLY before honoring it (2026-05-30: found set
# process-wide for a whole session, masking the new guards entirely).
if [[ -n "${SIBYL_SESSION_GUARD_DISABLE:-}" ]]; then
    echo "" >&2
    echo "  ⚠⚠  SIBYL_SESSION_GUARD_DISABLE=1 — ALL sibyl session guards are OFF" >&2
    echo "      (main-checkout read-only + pre-commit + this banner). If you did" >&2
    echo "      not mean to disable them, it is leaking from your shell/launch env." >&2
    echo "      Check with:  env | grep SIBYL_SESSION_GUARD_DISABLE" >&2
    echo "      Then:        unset SIBYL_SESSION_GUARD_DISABLE   # and relaunch" >&2
    echo "" >&2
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

# Bug-class precursor: main checkout sitting on a non-main branch. SessionStart
# hooks CANNOT abort a session (exit 2 only surfaces stderr, then the session
# proceeds), so this is a loud WARNING, not a gate. The real enforcement is the
# PreToolUse guard (_claude_git_pretool.sh), which makes the main checkout
# git-read-only. Branch-name-agnostic (the 2026-05-29 rename evaded claude/*).
if [[ $is_main_checkout -eq 1 ]] && [[ "$current_branch" != "main" ]]; then
    echo "" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  ⚠ MAIN CHECKOUT on '$current_branch' (not 'main')" >&2
    echo "═══════════════════════════════════════════════════════════════" >&2
    echo "  Checkout: $repo_root  (main / primary worktree)" >&2
    echo "  Branch:   $current_branch" >&2
    echo "" >&2
    echo "  Git here is READ-ONLY for this session (the PreToolUse guard denies" >&2
    echo "  checkout/commit/etc.) — the shared tree is what parallel sessions" >&2
    echo "  collide on. Do work in your own worktree:" >&2
    echo "" >&2
    echo "    sibyl <tag>          # or: scripts/new-claude-session.sh <tag>" >&2
    echo "" >&2
    echo "  Deliberate main maintenance: SIBYL_ALLOW_MAIN_GIT=1 <git cmd>" >&2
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
