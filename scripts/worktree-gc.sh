#!/usr/bin/env bash
# Safely remove merged claude/* worktrees — EXCLUDING any that are live.
#
# The recurring footgun (2026-06-04): a hand-rolled `git worktree remove`
# loop that deletes the worktree the current session is running from →
# Stop hooks + shells then fail with `posix_spawn '/bin/sh'` ENOENT. This
# helper makes cleanup a single safe command. It removes a worktree ONLY when
# ALL hold: not the current session's ($PWD / $CLAUDE_PROJECT_DIR); not a
# harness-managed `.claude/worktrees/*` (the Claude Code harness owns + GCs
# those); not a LIVE session (registered in the active-sessions registry OR
# with a process cwd'd inside — the 2026-06-04 cross-session reap that removed
# two other sessions' merged worktrees); and a claude/* branch whose PR is
# MERGED (squash-merge aware, via gh). Every removal runs from the MAIN
# checkout (never from inside a target).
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

# Liveness source of truth: the new-claude-session registry (overridable for
# tests). A worktree registered here, or with a live process cwd'd inside, is
# an ACTIVE session — never reap it even if its PR merged (the 2026-06-04
# cross-session footgun: a sweep removed two other sessions' merged worktrees).
registry="${SIBYL_SESSIONS_REGISTRY:-$HOME/.claude/plans/active-sessions.json}"

_is_live() {
    local wt="$1" br="$2"
    if [[ -f "$registry" ]] && command -v jq >/dev/null 2>&1; then
        jq -e --arg wt "$wt" --arg br "$br" \
            '.sessions[]? | select(.worktree == $wt or .branch == $br)' \
            "$registry" >/dev/null 2>&1 && return 0
    fi
    # Ground truth: a running process cwd'd at/under the worktree. Best-effort
    # — lsof absence is NOT proof of death, so this only ADDS protection.
    if command -v lsof >/dev/null 2>&1; then
        # Drained, never `| grep -q` (#2492): grep -q exits at its first match, the producer
        # then takes SIGPIPE (141), and under pipefail the pipeline reads FALSE on a large input.
        # Measured 2026-10-07 on the Mac: `lsof -d cwd` printed 80,630 bytes, and the
        # `| grep -q` form read a live worktree as idle. Captured first, so lsof's own
        # exit status cannot hide output it did produce either.
        local cwds
        cwds=$(lsof -d cwd 2>/dev/null || true)
        printf '%s\n' "$cwds" | grep -F -- "$wt" >/dev/null && return 0
    fi
    return 1
}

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

    # Never reap the Claude Code harness's own worktrees — it creates + GCs
    # those itself; manually removing one footguns whatever session owns it.
    case "$wt" in
        */.claude/worktrees/*) echo "skip (harness-managed): $wt"; skipped=$((skipped+1)); continue ;;
    esac

    br=$(git -C "$wt" branch --show-current 2>/dev/null || echo "")
    case "$br" in claude/*) ;; *) echo "skip (not claude/*): $wt [$br]"; skipped=$((skipped+1)); continue ;; esac

    # Never reap a LIVE session's worktree, even if its PR merged.
    if _is_live "$wt" "$br"; then
        echo "skip (live session): $wt [$br]"; skipped=$((skipped+1)); continue
    fi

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
