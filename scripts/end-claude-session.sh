#!/usr/bin/env bash
# Tear down a Claude Code session started by new-claude-session.sh.
#
# Usage:
#   scripts/end-claude-session.sh <tag> [--pr] [--keep-branch]
#
# What it does:
#   1. If the worktree has uncommitted changes, abort with instructions
#      (no auto-commit — the existing `claude-worktree-guard` subagent hook
#      handles that for subagent worktrees; top-level sessions should be
#      explicit about what they commit). A detached HEAD (a paused rebase, a
#      checkout of a commit) refuses too, exit 1: it names no branch to push. So
#      does an unborn branch (no commit yet). Both refuse before origin is asked.
#   2. Push the branch to origin if it carries unpushed work (so the work is
#      preserved even if you trash the worktree). What origin holds is read from
#      origin itself, once (`git ls-remote` of this branch and of main), never from
#      a local tracking ref, which can be stale either way; a tip this clone lacks
#      is fetched first. If origin cannot be asked or a tip cannot be fetched, it
#      refuses, exit 1. A branch on origin is pushed if it has commits origin's
#      lacks (a refused push, e.g. a diverged branch, exits 1). A branch NOT on
#      origin that carries commits beyond origin's main asks GitHub (`gh`, REQUIRED
#      on that path) whether its PR already merged or closed: a squash merge deletes
#      the remote branch, and pushing again would RE-CREATE it (#2347). If GitHub
#      cannot be asked, it refuses, exit 1.
#      Limit: origin is read once. If it changes between that read and the local
#      branch delete in step 4 (seconds), the delete follows the earlier state.
#   --pr opens a draft PR against main, unless the branch's PR already merged or closed at (or
#      after) this tip, or GitHub cannot say: then it skips, with the reason.
#   3. `git worktree remove` to clean up.
#   4. Delete the local branch once its work is safe: on origin, in a merged PR,
#      or no work beyond origin/main. A branch whose remote branch is gone and
#      whose PR was closed unmerged is kept. --keep-branch always keeps it.
#   5. Remove the session entry from ~/.claude/plans/active-sessions.json.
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

# #2347. With no live upstream, "unpushed" is true of two different branches: one
# never pushed (push it), and one whose PR GitHub squash-merged or closed and then
# deleted (pushing RE-CREATES the merged branch on origin). Only GitHub can tell them
# apart. Prints MERGED or CLOSED when a PR for branch $1 in that state has a head equal
# to the local tip, or a descendant of it (the tip's work is contained in it); MERGED
# wins when both exist. Prints nothing when there is no such PR. Returns non-zero, with
# the reason on stderr, when it cannot tell: gh missing or failing, or a MERGED/CLOSED
# PR head this clone has never seen (fail-closed, even if another row would decide).
# The caller then refuses rather than guesses.
landed_pr_state() {
    local branch_name="$1" tip rows state oid found=""
    if ! command -v gh >/dev/null 2>&1; then
        echo "  gh not on PATH: cannot tell a squash-merged branch from an unpushed one" >&2
        return 1
    fi
    tip=$(git rev-parse HEAD) || return 1
    if ! rows=$(gh pr list --head "$branch_name" --state all --limit 100 \
        --json state,headRefOid --jq '.[] | "\(.state) \(.headRefOid)"' 2>&1); then
        echo "  gh pr list failed: ${rows:-no output}" >&2
        return 1
    fi
    while read -r state oid; do
        [[ "$state" == MERGED || "$state" == CLOSED ]] || continue
        if [[ "$oid" != "$tip" ]] && ! git cat-file -e "${oid}^{commit}" 2>/dev/null; then
            echo "  PR head $oid ($state) is not in this clone: cannot tell whether the tip is contained in it" >&2
            return 1
        fi
        if [[ "$oid" == "$tip" ]] || git merge-base --is-ancestor "$tip" "$oid"; then
            if [[ "$state" == MERGED ]]; then
                found=MERGED
            elif [[ -z "$found" ]]; then
                found=CLOSED
            fi
        fi
    done <<< "$rows"
    printf '%s' "$found"
}

# Origin's tip $1 of ref $2 must be in this clone before anything is counted against
# it: fetch it when absent. If that fails, or origin moved on in between, nothing can
# be counted, so refuse (exit 1) rather than guess.
fetch_origin_tip() {
    local tip="$1" ref="$2"
    if git cat-file -e "${tip}^{commit}" 2>/dev/null; then
        return 0
    fi
    if git fetch --quiet origin "$ref" && git cat-file -e "${tip}^{commit}" 2>/dev/null; then
        return 0
    fi
    echo "ERROR: cannot fetch origin's tip of $ref ($tip), so cannot tell what origin holds." >&2
    echo "  Not pushing and not removing the worktree. Check the remote, then re-run." >&2
    exit 1
}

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
    # A detached HEAD (a paused `rebase -i`, a `git checkout <sha>`) names no branch: there
    # is nothing to push or delete by name, and removing the worktree would lose a paused
    # rebase's state while the branch still holds its commits. Refuse before asking anyone.
    if [[ -z "$branch" ]]; then
        echo "ERROR: HEAD is detached (a rebase or a checkout of a commit in progress?)." >&2
        echo "  Nothing pushed or removed. Finish or abort it (git rebase --continue / --abort," >&2
        echo "  or git switch <branch>), then re-run." >&2
        exit 1
    fi
    # An unborn branch (`git switch --orphan`, no commit yet) is named, so it is not
    # detached, but it has nothing to push or count: every count below would die on HEAD.
    if ! git rev-parse --verify --quiet HEAD >/dev/null; then
        echo "ERROR: '$branch' has no commits yet (an unborn branch)." >&2
        echo "  Nothing pushed or removed. Commit, or switch to a branch with commits, then re-run." >&2
        exit 1
    fi
    # #2347. Every push and delete decision below reads ORIGIN, once: the tips of this
    # branch and of main, from one `git ls-remote`, and never a local tracking ref.
    # Those can be stale in either direction: fetch.prune is unset, so a squash-merged
    # branch's ref outlives it; a force-push back, a branch re-created elsewhere, or a
    # rewound main leaves a ref AHEAD of origin, and trusting it deletes local commits
    # origin never had. A new session's @{u} is origin/main (new-claude-session.sh
    # branches from it), so the upstream says nothing about this branch either. If
    # origin cannot be asked, refuse: a network error is not "gone". The FULL refs, and
    # only a line naming a ref EXACTLY counts: ls-remote matches a pattern against a
    # ref's tail, so refs/heads/x/<branch> would otherwise pass for this branch.
    # stderr is kept (2>&1): on a failure it is git's own reason; on success any warning line
    # is ignored below, since only a line naming a ref exactly counts.
    ls_rc=0
    remote_refs=$(git ls-remote --heads origin "refs/heads/$branch" refs/heads/main 2>&1) || ls_rc=$?
    if [[ $ls_rc -ne 0 ]]; then
        echo "ERROR: cannot tell whether origin still has '$branch' (git ls-remote exit $ls_rc):" >&2
        while IFS= read -r line; do
            echo "    $line" >&2
        done <<< "$remote_refs"
        echo "  Not pushing and not removing the worktree. Check the remote, then re-run." >&2
        exit 1
    fi
    branch_tip=""
    main_tip=""
    while read -r oid ref; do
        if [[ "$ref" == "refs/heads/$branch" ]]; then
            branch_tip=$oid
        elif [[ "$ref" == refs/heads/main ]]; then
            main_tip=$oid
        fi
    done <<< "$remote_refs"
    upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)
    # Track whether origin has every local commit — only then is local-branch
    # deletion safe (the work is durable on origin).
    ahead=0
    on_origin=0
    branch_safe_to_delete=0
    delete_note="still on origin until PR merges"
    landed=""
    if [[ -n "$branch_tip" ]]; then
        # The local commits origin's branch lacks: 0 when its tip is this tip or a
        # descendant of it. If origin diverged, the (unforced) push below is refused.
        on_origin=1
        fetch_origin_tip "$branch_tip" "refs/heads/$branch"
        ahead=$(git rev-list --count "$branch_tip..HEAD")
    else
        if [[ "$upstream" == "origin/$branch" ]]; then
            echo "  '$branch': its upstream is gone from origin (a stale tracking ref)"
        else
            echo "  '$branch': not on origin"
        fi
        if [[ -z "$main_tip" ]]; then
            echo "ERROR: origin has no main to measure '$branch' against." >&2
            echo "  Not pushing and not removing the worktree. Check the remote, then re-run." >&2
            exit 1
        fi
        fetch_origin_tip "$main_tip" refs/heads/main
        beyond_main=$(git rev-list --count "$main_tip..HEAD")
        if [[ "$beyond_main" -eq 0 ]]; then
            # No commits beyond origin's main: no work to preserve, nothing to ask.
            echo "  '$branch': no commits beyond origin/main — nothing to push"
            ahead=0
            branch_safe_to_delete=1
            delete_note="no commits beyond origin/main"
        else
            if ! landed=$(landed_pr_state "$branch"); then
                echo "ERROR: not pushing '$branch' and not removing the worktree (see above)." >&2
                echo "  Check the branch's PR by hand, then push it or remove the worktree yourself." >&2
                exit 1
            fi
            if [[ "$landed" == MERGED ]]; then
                echo "  '$branch': its PR merged at or after this tip — nothing to push"
                ahead=0
            elif [[ "$landed" == CLOSED ]]; then
                echo "  '$branch': its PR was closed at or after this tip — not pushing it again"
                ahead=0
            else
                ahead=$beyond_main
            fi
        fi
    fi
    if [[ "$ahead" -gt 0 ]]; then
        echo "  pushing $ahead unpushed commit(s) to origin/$branch..."
        if ! git push -u origin HEAD; then
            echo "ERROR: the push to origin failed (see above); not removing the worktree." >&2
            echo "  A branch that diverged on origin needs a merge or rebase first. Then re-run." >&2
            exit 1
        fi
        branch_safe_to_delete=1
    elif [[ $on_origin -eq 1 ]]; then
        # Nothing ahead of origin's own tip: origin holds every local commit.
        branch_safe_to_delete=1
    fi

    # Optional: open a draft PR. Skip if the branch's PR already merged or closed (in
    # a TTY `gh pr create` offers to push the head branch: the very re-creation this
    # script refuses, and a CLOSED PR would be opened again as a new one), if GitHub
    # cannot say, if no commits are ahead of main, or if a PR already exists for this
    # branch (gh exits non-zero — caught and reported).
    if [[ $open_pr -eq 1 ]]; then
        # Against origin's LIVE main, like everything above: a stale local origin/main would
        # misstate what the PR carries, or skip it as having nothing ahead.
        commits_vs_main=0
        if [[ -n "$main_tip" ]]; then
            fetch_origin_tip "$main_tip" refs/heads/main
            commits_vs_main=$(git rev-list --count "$main_tip..HEAD")
        fi
        if [[ "$commits_vs_main" -eq 0 ]]; then
            echo "  --pr: no commits ahead of origin/main; skipping PR"
        elif ! command -v gh >/dev/null 2>&1; then
            echo "  WARNING: --pr requested but gh not on PATH; skipping" >&2
        else
            pr_landed=$landed
            if [[ $on_origin -eq 1 ]]; then
                # A branch on origin never asked GitHub above: ask now. Only --pr acts on
                # the answer; the branch is on origin, so the teardown below is unchanged.
                if ! pr_landed=$(landed_pr_state "$branch"); then
                    pr_landed=UNKNOWN
                fi
            fi
            if [[ "$pr_landed" == MERGED ]]; then
                echo "  --pr: its PR already merged; skipping"
            elif [[ "$pr_landed" == CLOSED ]]; then
                echo "  --pr: its PR already closed; skipping"
            elif [[ "$pr_landed" == UNKNOWN ]]; then
                echo "  WARNING: --pr: cannot tell whether this branch's PR already landed (see above); skipping" >&2
            else
                pr_body=$(git log "$main_tip..HEAD" --pretty='- %s')
                echo "  opening draft PR for $branch..."
                # --base main, explicitly: without it gh chooses the base itself, and the
                # branch's config can steer that choice away from main (r6 panel).
                if ! gh pr create --draft --base main --title "$tag" --body "$pr_body" 2>&1; then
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

    # Delete the local branch unless asked to keep it, or unless its work exists
    # nowhere else (a PR closed unmerged, or a branch that was never pushed).
    if [[ $keep_branch -eq 1 ]]; then
        echo "  --keep-branch: local branch '$branch' preserved"
    elif [[ "$landed" == MERGED ]]; then
        git branch -D "$branch" >/dev/null
        echo "  ✓ local branch '$branch' deleted (its PR merged)"
    elif [[ "$landed" == CLOSED ]]; then
        echo "  local branch '$branch' kept (its PR was closed unmerged)"
    elif [[ $branch_safe_to_delete -eq 1 ]]; then
        git branch -D "$branch" >/dev/null
        echo "  ✓ local branch '$branch' deleted ($delete_note)"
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
