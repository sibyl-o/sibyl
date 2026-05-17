#!/usr/bin/env bash
# Tear down a Claude Code session started by new-claude-session.sh.
#
# Usage:
#   scripts/end-claude-session.sh <tag>
#
# What it does:
#   1. If the worktree has uncommitted changes, abort with instructions
#      (no auto-commit — the existing `claude-worktree-guard` subagent hook
#      handles that for subagent worktrees; top-level sessions should be
#      explicit about what they commit).
#   2. Push the branch to origin if there are unpushed commits (so the
#      work is preserved even if you trash the worktree).
#   3. `git worktree remove` to clean up.
#   4. Remove the session entry from ~/.claude/plans/active-sessions.json.
#
# The branch is NOT deleted — it's preserved in case you want to reopen
# the session later or merge it via PR.
set -euo pipefail

tag=""
open_pr=0
keep_branch=0
for arg in "$@"; do
    case "$arg" in
        --pr) open_pr=1 ;;
        --keep-branch) keep_branch=1 ;;
        -h|--help)
            echo "usage: end-claude-session.sh <tag> [--pr] [--keep-branch]"
            echo "  --pr            open a draft PR via gh after pushing"
            echo "  --keep-branch   skip the post-push local branch delete"
            echo ""
            echo "By default, the local branch is deleted after a successful push"
            echo "(the work is preserved on origin). Pass --keep-branch to keep it"
            echo "around for fast re-checkout. The remote branch stays alive until"
            echo "its PR merges; with 'delete_branch_on_merge' enabled on the"
            echo "GitHub repo, the remote ref is auto-removed at merge time."
            exit 0
            ;;
        --*)
            echo "unknown flag: $arg" >&2
            exit 2
            ;;
        *)
            if [[ -z "$tag" ]]; then
                tag="$arg"
            else
                echo "unexpected positional arg: $arg" >&2
                exit 2
            fi
            ;;
    esac
done

if [[ -z "$tag" ]]; then
    echo "usage: end-claude-session.sh <tag> [--pr] [--keep-branch]" >&2
    exit 2
fi

script_dir=$(cd "$(dirname "$0")" && pwd -P)
main_repo=$(cd "$script_dir/.." && pwd -P)
parent_dir=$(dirname "$main_repo")
repo_name=$(basename "$main_repo")
worktree_dir="$parent_dir/${repo_name}-${tag}"

registry="$HOME/.claude/plans/active-sessions.json"

if [[ ! -d "$worktree_dir" ]]; then
    echo "  worktree dir not present: $worktree_dir"
    echo "  cleaning registry only"
else
    cd "$worktree_dir"
    if ! git diff --quiet || ! git diff --cached --quiet; then
        echo "ERROR: worktree has uncommitted changes:" >&2
        git status --short >&2
        echo "" >&2
        echo "  Commit, stash, or discard first, then re-run end-claude-session.sh" >&2
        exit 1
    fi

    # Push branch if it has unpushed commits — preserves the work
    branch=$(git branch --show-current)
    upstream_ok=0
    if git rev-parse --verify "@{u}" >/dev/null 2>&1; then
        upstream_ok=1
    fi
    if [[ $upstream_ok -eq 1 ]]; then
        ahead=$(git rev-list --count '@{u}..HEAD' 2>/dev/null || echo 0)
    else
        ahead=$(git rev-list --count HEAD 2>/dev/null || echo 0)
    fi
    # Track whether origin has every local commit — only then is local-branch
    # deletion safe (the work is durable on origin).
    branch_safe_to_delete=0
    if [[ "$ahead" -gt 0 ]]; then
        echo "  pushing $ahead unpushed commit(s) to origin/$branch..."
        git push -u origin HEAD
        branch_safe_to_delete=1
    elif [[ $upstream_ok -eq 1 ]]; then
        # No unpushed commits and upstream is set ⇒ origin is at-or-ahead.
        branch_safe_to_delete=1
    fi

    # Optional: open a draft PR. Skip if no commits ahead of main, or if a PR
    # already exists for this branch (gh exits non-zero — caught and reported).
    if [[ $open_pr -eq 1 ]]; then
        if ! command -v gh >/dev/null 2>&1; then
            echo "  WARNING: --pr requested but gh not on PATH; skipping" >&2
        else
            commits_vs_main=$(git rev-list --count "origin/main..HEAD" 2>/dev/null || echo 0)
            if [[ "$commits_vs_main" -eq 0 ]]; then
                echo "  --pr: no commits ahead of origin/main; skipping PR"
            else
                pr_body=$(git log "origin/main..HEAD" --pretty='- %s')
                echo "  opening draft PR for $branch..."
                if ! gh pr create --draft --title "$tag" --body "$pr_body" 2>&1; then
                    echo "  WARNING: gh pr create failed (perhaps a PR already exists)" >&2
                fi
            fi
        fi
    fi

    cd "$main_repo"
    # `git worktree remove` refuses if the dir has untracked files. We KNOW
    # there's at least one — .claude-session.json, written by new-claude-session.sh
    # and gitignored. Remove it explicitly so `git worktree remove` is happy;
    # any other untracked files surface as a real error (user should commit/discard).
    rm -f "$worktree_dir/.claude-session.json"
    git worktree remove "$worktree_dir"
    echo "  ✓ worktree removed: $worktree_dir"

    # Delete the local branch unless asked to keep it. The work is on origin
    # (we just verified or pushed it), so the local ref is dead weight.
    if [[ $keep_branch -eq 1 ]]; then
        echo "  --keep-branch: local branch '$branch' preserved"
    elif [[ $branch_safe_to_delete -eq 1 ]]; then
        git branch -D "$branch" >/dev/null
        echo "  ✓ local branch '$branch' deleted (still on origin until PR merges)"
    else
        echo "  WARNING: branch '$branch' has no upstream — keeping local ref" >&2
        echo "           push it manually or pass --keep-branch to silence this" >&2
    fi
fi

# Deregister from global registry
if [[ -f "$registry" ]] && command -v jq >/dev/null 2>&1; then
    tmp=$(mktemp)
    jq --arg id "$tag" '.sessions |= map(select(.id != $id))' "$registry" > "$tmp"
    mv "$tmp" "$registry"
    echo "  ✓ deregistered from $registry"
fi

echo
echo "═══ session '$tag' ended ═══"
