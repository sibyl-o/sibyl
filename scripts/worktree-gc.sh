#!/usr/bin/env bash
# Safely remove merged claude/* worktrees — EXCLUDING the one you're in.
#
# The recurring footgun (2026-06-04): a hand-rolled `git worktree remove`
# loop that deletes the worktree the current session is running from →
# Stop hooks + shells then fail with `posix_spawn '/bin/sh'` ENOENT. This
# helper makes cleanup a single safe command: it skips the worktree
# containing $PWD / $CLAUDE_PROJECT_DIR by construction, runs every removal
# from the MAIN checkout (never from inside a target), and only touches
# claude/* branches whose PR is MERGED (squash-merge aware, via gh).
#
# Usage:
#   scripts/worktree-gc.sh            # dry-run (default) — prints the plan
#   scripts/worktree-gc.sh --apply    # actually remove + delete local branch
#
# Companion to the _claude_git_pretool.sh "Rule 0" guard, which hard-blocks
# the unsafe remove regardless of how it's invoked.
set -uo pipefail

APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1

if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "worktree-gc: not inside a git repo" >&2
    exit 1
fi

# Main checkout = parent of the shared .git common dir.
common=$(cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)
main=$(dirname "$common")
here=$(pwd -P 2>/dev/null || true)
proj=$(cd "${CLAUDE_PROJECT_DIR:-/nonexistent}" 2>/dev/null && pwd -P || true)

if ! command -v gh >/dev/null 2>&1; then
    echo "worktree-gc: gh not on PATH (needed for squash-merge detection)" >&2
    exit 1
fi

git -C "$main" fetch origin main >/dev/null 2>&1 || true

removed=0 skipped=0 planned=0
# git worktree list --porcelain emits a 'worktree <path>' line per entry.
while IFS= read -r line; do
    case "$line" in worktree\ *) wt=${line#worktree } ;; *) continue ;; esac
    wt=$(cd "$wt" 2>/dev/null && pwd -P || echo "$wt")

    [[ "$wt" == "$main" ]] && continue   # never the main checkout

    # Skip the current session's worktree (the footgun).
    if [[ -n "$here" && ( "$here" == "$wt" || "$here" == "$wt"/* ) ]] || \
       [[ -n "$proj" && ( "$proj" == "$wt" || "$proj" == "$wt"/* ) ]]; then
        echo "skip (current session): $wt"; skipped=$((skipped+1)); continue
    fi

    br=$(git -C "$wt" branch --show-current 2>/dev/null || echo "")
    case "$br" in claude/*) ;; *) echo "skip (not claude/*): $wt [$br]"; skipped=$((skipped+1)); continue ;; esac

    # Squash-merge aware: a merged PR for this branch is the truth (the
    # branch tip is NOT an ancestor of main after a squash, so git
    # merge-base --is-ancestor would wrongly say "unmerged").
    n_merged=$(gh pr list --head "$br" --state merged --json number -q 'length' 2>/dev/null || echo 0)
    if [[ "${n_merged:-0}" -lt 1 ]]; then
        echo "skip (no merged PR): $wt [$br]"; skipped=$((skipped+1)); continue
    fi

    if [[ $APPLY -eq 1 ]]; then
        # Run the removal from the MAIN checkout, never from inside a target.
        git -C "$main" worktree remove --force "$wt" 2>/dev/null \
            && git -C "$main" branch -D "$br" >/dev/null 2>&1
        echo "removed: $wt [$br]"; removed=$((removed+1))
    else
        echo "would remove: $wt [$br]"; planned=$((planned+1))
    fi
done < <(git -C "$main" worktree list --porcelain)

git -C "$main" worktree prune >/dev/null 2>&1 || true

if [[ $APPLY -eq 1 ]]; then
    echo "worktree-gc: removed $removed, skipped $skipped"
else
    echo "worktree-gc: $planned would be removed, $skipped skipped — pass --apply to act"
fi
