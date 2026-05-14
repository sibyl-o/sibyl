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
#   scripts/new-claude-session.sh dashboard           # off main
#   scripts/new-claude-session.sh audit main          # off main, explicit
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
base="${2:-main}"

if [[ -z "$tag" ]]; then
    echo "usage: new-claude-session.sh <tag> [base-branch]" >&2
    echo "  <tag>: short slug (alphanumeric + dash), e.g. 'dashboard' or 'audit-2'" >&2
    echo "  [base-branch]: branch to fork from (default: main)" >&2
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
if git show-ref --verify --quiet "refs/heads/$branch_name"; then
    echo "ERROR: branch already exists: $branch_name" >&2
    echo "       pick a different tag or delete the existing branch first" >&2
    exit 1
fi
if ! git show-ref --verify --quiet "refs/heads/$base" && \
   ! git show-ref --verify --quiet "refs/remotes/$base"; then
    echo "ERROR: base branch not found: $base" >&2
    exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
    echo "WARNING: jq not installed — pre-commit guard will be inert" >&2
    echo "         install with: brew install jq" >&2
fi

echo "═══ new claude session: $session_id ═══"
echo "  worktree: $worktree_dir"
echo "  branch:   $branch_name (off $base)"
echo

# Create worktree on a fresh branch
git worktree add -b "$branch_name" "$worktree_dir" "$base"
echo "  ✓ worktree created"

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
echo "    cd $worktree_dir"
echo "    # (optional) uv sync   — if you need a dev env"
echo "    claude"
echo
echo "  when done:"
echo "    scripts/end-claude-session.sh $tag"
echo "═══════════════════════════════════════════════════════════════"
