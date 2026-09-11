#!/usr/bin/env bash
# Bootstrap a new Claude Code session in an isolated git worktree.
#
# Solves the 2026-05-14 bug class: multiple Claude Code sessions sharing a
# single checkout collide on branch/staging state. Each session gets its own
# worktree + branch + pre-commit guard.
#
# Usage:
#   scripts/new-claude-session.sh <tag> [base-branch]
#
# Examples:
#   scripts/new-claude-session.sh dashboard           # off origin/main (fetched, default)
#   scripts/new-claude-session.sh audit main          # off LOCAL main, explicit
#   scripts/new-claude-session.sh hotfix origin/main  # off latest origin/main
#
# Creates:
#   ../sibyl-<tag>/                       — new git worktree
#   ../sibyl-<tag>/.claude-session.json   — per-worktree owner metadata
#   ~/.claude/plans/active-sessions.json  — global registry entry
#   ../sibyl-<tag>/.git/worktrees/<tag>/hooks/pre-commit  — session guard
#
# Next step (echoed at the end): `cd ../sibyl-<tag> && claude`
set -euo pipefail

tag="${1:-}"
# Default base is origin/main, not local main: the primary checkout is
# session-read-only and nobody owns a `git pull` on it, so local main drifts
# behind origin (63 commits, this session) and every worktree forked off it
# silently inherits stale code. Pass an explicit base (e.g. `main`) to override.
base="${2:-origin/main}"

if [[ -z "$tag" ]]; then
    echo "usage: new-claude-session.sh <tag> [base-branch]" >&2
    echo "  <tag>: short slug (alphanumeric + dash), e.g. 'dashboard' or 'audit-2'" >&2
    echo "  [base-branch]: branch to fork from (default: origin/main, auto-fetched)" >&2
    exit 2
fi

# Validate tag — used in branch names + dir names, keep conservative
if ! [[ "$tag" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "ERROR: tag must be alphanumeric + ._- (got: $tag)" >&2
    exit 2
fi

# Resolve repo + paths
script_dir=$(cd "$(dirname "$0")" && pwd -P)
main_repo=$(cd "$script_dir/.." && pwd -P)
parent_dir=$(dirname "$main_repo")
repo_name=$(basename "$main_repo")
worktree_dir="$parent_dir/${repo_name}-${tag}"

date_tag=$(date +%Y-%m-%d)
session_id="$tag"
branch_name="claude/${tag}-${date_tag}"

registry="$HOME/.claude/plans/active-sessions.json"
mkdir -p "$(dirname "$registry")"

# Pre-flight checks
if [[ -e "$worktree_dir" ]]; then
    echo "ERROR: worktree path already exists: $worktree_dir" >&2
    echo "       end-claude-session.sh $tag  (to clean it up first)" >&2
    exit 1
fi

cd "$main_repo"
# Freshen origin so the default base (origin/main) is current. Best-effort:
# offline → fall back to whatever origin ref we already have. fetch is read-only
# (the session guards allow it). Parity with the dispatch worker, which already
# bases off origin/main for exactly this reason.
git fetch origin --quiet 2>/dev/null || true
if git show-ref --verify --quiet "refs/heads/$branch_name"; then
    echo "ERROR: branch already exists: $branch_name" >&2
    echo "       pick a different tag or delete the existing branch first" >&2
    exit 1
fi
# Origin-side claim probe — catches the "tag reused, local worktree gone but
# origin/claude/<tag>-<date> still alive" case. end-claude-session.sh deletes
# the local branch by default; the remote branch survives until its PR merges.
if git ls-remote --exit-code --heads origin "$branch_name" >/dev/null 2>&1; then
    echo "ERROR: origin already has refs/heads/$branch_name" >&2
    echo "       tag was used previously; PR may still be open or branch un-deleted" >&2
    echo "" >&2
    echo "       Resolve one of these ways:" >&2
    echo "         - pick a different tag (date suffix YYYY-MM-DD differs by day)" >&2
    echo "         - merge / close the existing PR (auto-deletes the remote branch)" >&2
    echo "         - 'git push origin --delete $branch_name' if it's truly orphaned" >&2
    exit 1
fi
if ! git show-ref --verify --quiet "refs/heads/$base" && \
   ! git show-ref --verify --quiet "refs/remotes/$base"; then
    echo "ERROR: base branch not found: $base" >&2
    exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
    echo "ERROR: jq not installed — pre-commit guard requires it" >&2
    echo "       install with: brew install jq" >&2
    exit 1
fi

# VIRTUAL_ENV leaks across worktrees (see feedback_uv_run_worktree_venv_leak.md):
# if the calling shell has the main checkout's .venv activated, `uv run pytest`
# inside the new worktree picks up the wrong pytest binary. Warn loudly.
if [[ -n "${VIRTUAL_ENV:-}" ]]; then
    echo "WARNING: VIRTUAL_ENV is set: $VIRTUAL_ENV" >&2
    echo "         Run 'unset VIRTUAL_ENV' before 'cd $worktree_dir'" >&2
    echo "         or 'uv run pytest' in the worktree will use the wrong .venv." >&2
fi

echo "═══ new claude session: $session_id ═══"
echo "  worktree: $worktree_dir"
echo "  branch:   $branch_name (off $base)"
echo

# Enable per-worktree config so `git config --worktree` works below. Idempotent
# (no-op if already true). Affects only this main repo, not other clones.
git config --local extensions.worktreeConfig true

# Create worktree on a fresh branch
git worktree add -b "$branch_name" "$worktree_dir" "$base"
echo "  ✓ worktree created"

# Disable commit/tag signing in this worktree only. Yubikey touch is per-signature
# and not cacheable, which blocks AFK Claude commits. The user's main checkout
# keeps commit.gpgsign=true; signing happens at merge time (squash-merge UI signs
# with GitHub's verified key, or `git rebase --signoff` before fast-forward).
git -C "$worktree_dir" config --worktree commit.gpgsign false
git -C "$worktree_dir" config --worktree tag.gpgsign false
echo "  ✓ commit signing disabled (claude/* worktree convention — re-sign at merge)"

# Carry the per-machine Claude settings into the worktree.
#
# `.claude/settings.local.json` is gitignored (`.gitignore` line 11, added
# 7f01c847e / 2026-03-08), so `git worktree add` cannot materialise it — a fresh
# worktree starts with the machine-local `env` block missing. That is
# load-bearing: the merge predicate (`scripts/_claude_action_predicates.py`,
# PR #2169) reads `SIBYL_PANEL_AUTHORS` from the harness environment and fails
# CLOSED when unset, and `docs/CI_GATES.md` names this file as where an operator
# sets it. Without this copy every worktree session is refused at `gh pr merge`.
#
# Source is the checkout that RAN this helper ($main_repo = $0/..), normally the
# primary. A chained bootstrap from inside a worktree therefore seeds the child
# from THAT worktree's copy, session-local permission grants included.
#
# A COPY, not a symlink: a session may add worktree-specific permissions, and a
# symlink would write those back into the source checkout (and every other
# worktree sharing it). `cp` dereferences a symlinked source deliberately — never
# `cp -a`/`-d` — so the destination is a real file, and its mode is the source's
# narrowed by umask, never widened.
#
# Two guards, each closing a way the copy could do harm:
#   * `! -e && ! -L` on the destination — never overwrite. `-L` is not idle:
#     `-e` follows symlinks, so a DANGLING symlink reads as absent and `cp`
#     writes straight THROUGH it to whatever it points at (reproduced).
#   * `check-ignore` — the whole "these bytes cannot be committed" argument is the
#     WORKTREE's own `.gitignore`, and `$base` is caller-supplied. Off a base that
#     predates 2026-03-08 the path is not ignored and a plain `git add -A` would
#     sweep the operator's env block into a commit. There, don't copy — say why.
#
# The two overlap on purpose. `check-ignore` is INDEX-AWARE (verified, git
# 2.50.1): a TRACKED path that matches the pattern is reported NOT ignored, which
# is the right answer to "would a commit from here carry these bytes?" — and
# since a symlink can only reach a fresh worktree by being tracked in the base,
# either guard alone already refuses that case. Keep both.
local_settings_rel=".claude/settings.local.json"
local_settings_src="$main_repo/$local_settings_rel"
local_settings_dst="$worktree_dir/$local_settings_rel"
if [[ -f "$local_settings_src" && ! -e "$local_settings_dst" && ! -L "$local_settings_dst" ]]; then
    if git -C "$worktree_dir" check-ignore -q -- "$local_settings_rel"; then
        mkdir -p "$(dirname "$local_settings_dst")"
        cp "$local_settings_src" "$local_settings_dst"
        echo "  ✓ $local_settings_rel copied from $main_repo (per-machine, gitignored)"
    else
        echo "  ⚠ $local_settings_rel NOT copied: base '$base' does not ignore it," >&2
        echo "    so a plain 'git add -A' in this worktree would commit your env block." >&2
        echo "    Export SIBYL_PANEL_AUTHORS in the shell instead — docs/CI_GATES.md." >&2
    fi
fi

# Write per-worktree session metadata
created_at=$(date -Iseconds)
cat > "$worktree_dir/.claude-session.json" <<EOF
{
  "id": "$session_id",
  "worktree": "$worktree_dir",
  "branch": "$branch_name",
  "created_at": "$created_at",
  "pid": 0
}
EOF
echo "  ✓ .claude-session.json written"

# Install pre-commit guard
bash "$script_dir/install-session-hook.sh" "$worktree_dir"

# Update global registry — create with empty .sessions array if missing
if [[ ! -f "$registry" ]]; then
    echo '{"sessions": []}' > "$registry"
fi

if command -v jq >/dev/null 2>&1; then
    tmp=$(mktemp)
    jq --arg id "$session_id" \
       --arg wt "$worktree_dir" \
       --arg br "$branch_name" \
       --arg ts "$created_at" \
       '.sessions += [{"id": $id, "worktree": $wt, "branch": $br, "created_at": $ts}]' \
       "$registry" > "$tmp"
    mv "$tmp" "$registry"
    echo "  ✓ registered in $registry"
fi

echo
echo "═══════════════════════════════════════════════════════════════"
echo "  next steps:"
echo "    unset VIRTUAL_ENV               # avoid parent-shell .venv leak"
echo "    cd $worktree_dir"
echo "    uv sync --extra dev             # seed worktree-local .venv"
echo "    claude"
echo
echo "  before pushing:"
echo "    just pre-push                   # local mirror of CI gates"
echo
echo "  when done:"
echo "    scripts/end-claude-session.sh $tag         # remove worktree"
echo "    scripts/end-claude-session.sh $tag --pr    # also open draft PR"
echo "═══════════════════════════════════════════════════════════════"
