#!/usr/bin/env bash
# Install the session git hooks into a worktree:
#   pre-commit → scripts/_session-guard.sh        (branch/worktree safety)
#   pre-push   → scripts/_session-prepush-gate.sh  (fast ruff gate before CI)
#
# Idempotent: safe to re-run. Replaces an existing session hook (symlink)
# in place; backs up any existing NON-session hook first so user work isn't
# silently clobbered.
#
# Usage:
#   scripts/install-session-hook.sh [worktree-path]
#     worktree-path defaults to $PWD
#
# Called automatically by scripts/new-claude-session.sh; can be re-run on
# existing worktrees to upgrade them after the hook logic changes.
set -euo pipefail

target_worktree="${1:-$PWD}"
target_worktree=$(cd "$target_worktree" && pwd -P)

# Resolve the canonical repo root the hook scripts live in (not the worktree
# being installed — they're different dirs after git worktree add).
main_repo=$(cd "$(dirname "$0")/.." && pwd -P)

# A worktree's .git is a regular file pointing to the main repo's
# .git/worktrees/<name>/ dir. Hooks live under that subdir, not at the main
# repo's .git/hooks/. `git rev-parse --git-path hooks` resolves this correctly.
hooks_dir=$(cd "$target_worktree" && git rev-parse --git-path hooks)
hooks_dir=$(cd "$target_worktree" && cd "$hooks_dir" && pwd -P)
mkdir -p "$hooks_dir"

# install_hook <hook-name> <script-path>: symlink one git hook, backing up an
# existing real (non-symlink) hook so we never silently clobber user work.
install_hook() {
    local name="$1" script="$2" hook="$hooks_dir/$1"
    if [[ ! -f "$script" ]]; then
        echo "ERROR: hook script not found at $script" >&2
        exit 1
    fi
    if [[ ! -x "$script" ]]; then
        echo "ERROR: hook script is not executable: $script" >&2
        echo "       run: chmod +x $script" >&2
        exit 1
    fi
    if [[ -e "$hook" && ! -L "$hook" ]]; then
        local backup="$hook.bak.$(date +%s)"
        mv "$hook" "$backup"
        echo "  backed up existing $name → $backup"
    fi
    [[ -L "$hook" ]] && rm "$hook"
    ln -s "$script" "$hook"
    echo "  ✓ $name installed: $hook → $script"
}

install_hook pre-commit "$main_repo/scripts/_session-guard.sh"
install_hook pre-push   "$main_repo/scripts/_session-prepush-gate.sh"
