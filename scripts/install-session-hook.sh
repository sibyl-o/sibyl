#!/usr/bin/env bash
# Install the session-guard pre-commit hook into a worktree.
#
# Idempotent: safe to re-run. Replaces any existing pre-commit hook with a
# symlink to scripts/_session-guard.sh — back up first if you have a custom
# pre-commit hook you want to preserve.
#
# Usage:
#   scripts/install-session-hook.sh [worktree-path]
#     worktree-path defaults to $PWD
#
# Called automatically by scripts/new-claude-session.sh; can be re-run on
# existing worktrees to upgrade them after the guard logic changes.
set -euo pipefail

target_worktree="${1:-$PWD}"
target_worktree=$(cd "$target_worktree" && pwd -P)

# Resolve the canonical repo root the guard script lives in (not the
# worktree being installed — they're different dirs after git worktree add).
main_repo=$(cd "$(dirname "$0")/.." && pwd -P)
guard_script="$main_repo/scripts/_session-guard.sh"

if [[ ! -f "$guard_script" ]]; then
    echo "ERROR: guard script not found at $guard_script" >&2
    exit 1
fi
if [[ ! -x "$guard_script" ]]; then
    echo "ERROR: guard script is not executable: $guard_script" >&2
    echo "       run: chmod +x $guard_script" >&2
    exit 1
fi

# A worktree's .git is a regular file pointing to the main repo's
# .git/worktrees/<name>/ dir. Hooks live under that subdir, not at the main
# repo's .git/hooks/. `git rev-parse --git-path hooks` resolves this correctly.
hooks_dir=$(cd "$target_worktree" && git rev-parse --git-path hooks)
hooks_dir=$(cd "$target_worktree" && cd "$hooks_dir" && pwd -P)

mkdir -p "$hooks_dir"
hook="$hooks_dir/pre-commit"

# Back up any existing non-session hook so we don't silently clobber user work
if [[ -e "$hook" && ! -L "$hook" ]]; then
    backup="$hook.bak.$(date +%s)"
    mv "$hook" "$backup"
    echo "  backed up existing pre-commit → $backup"
fi
if [[ -L "$hook" ]]; then
    rm "$hook"
fi

ln -s "$guard_script" "$hook"
echo "  ✓ session-guard installed: $hook → $guard_script"
