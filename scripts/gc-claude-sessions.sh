#!/usr/bin/env bash
# Garbage-collect stale entries from the global claude-session registry.
#
# Background: end-claude-session.sh is the canonical exit path and deregisters
# cleanly. But sessions die in other ways — terminal crash, `git worktree remove`
# run manually, machine reboot mid-session. The registry at
# ~/.claude/plans/active-sessions.json accumulates dead entries; the session
# guard's "dual-claim" check then falsely fires on next session create for the
# same tag.
#
# This script sweeps the registry, dropping any entry whose worktree directory
# OR per-worktree .claude-session.json file no longer exists. With
# --prune-stale-branches it also deletes the matching local claude/* branches
# (origin copies are preserved — they're the only durable record of the work).
#
# Usage:
#   scripts/gc-claude-sessions.sh                       # dry-run
#   scripts/gc-claude-sessions.sh --apply               # actually remove
#   scripts/gc-claude-sessions.sh --apply --prune-stale-branches
set -euo pipefail

apply=0
prune_branches=0
for arg in "$@"; do
    case "$arg" in
        --apply) apply=1 ;;
        --prune-stale-branches) prune_branches=1 ;;
        -h|--help)
            echo "usage: gc-claude-sessions.sh [--apply] [--prune-stale-branches]"
            echo "  default is dry-run; --apply mutates the registry"
            exit 0
            ;;
        *) echo "unknown flag: $arg" >&2; exit 2 ;;
    esac
done

if ! command -v jq >/dev/null 2>&1; then
    echo "ERROR: jq required" >&2
    exit 1
fi

registry="$HOME/.claude/plans/active-sessions.json"
if [[ ! -f "$registry" ]]; then
    echo "no registry at $registry — nothing to do"
    exit 0
fi

# Pull entries into an array of (id, worktree, branch) tuples (tab-separated).
entries=$(jq -r '.sessions[] | [.id, .worktree, .branch] | @tsv' "$registry")
if [[ -z "$entries" ]]; then
    echo "registry empty"
    exit 0
fi

stale_ids=()
stale_branches=()
live_count=0

while IFS=$'\t' read -r id worktree branch; do
    if [[ -d "$worktree" && -f "$worktree/.claude-session.json" ]]; then
        live_count=$((live_count + 1))
        continue
    fi
    stale_ids+=("$id")
    stale_branches+=("$branch")
    echo "  STALE: $id  ($worktree missing)"
done <<< "$entries"

echo
echo "  live:  $live_count"
echo "  stale: ${#stale_ids[@]}"

if [[ ${#stale_ids[@]} -eq 0 ]]; then
    exit 0
fi

if [[ $apply -eq 0 ]]; then
    echo
    echo "  dry-run only; re-run with --apply to mutate"
    exit 0
fi

# Filter the registry, dropping all stale ids in one jq pass.
ids_json=$(printf '%s\n' "${stale_ids[@]}" | jq -R . | jq -s .)
tmp=$(mktemp)
jq --argjson drop "$ids_json" '.sessions |= map(select(.id as $i | $drop | index($i) | not))' \
    "$registry" > "$tmp"
mv "$tmp" "$registry"
echo "  ✓ removed ${#stale_ids[@]} stale entries from $registry"

if [[ $prune_branches -eq 1 ]]; then
    script_dir=$(cd "$(dirname "$0")" && pwd -P)
    main_repo=$(cd "$script_dir/.." && pwd -P)
    cd "$main_repo"
    pruned=0
    for branch in "${stale_branches[@]}"; do
        if git show-ref --verify --quiet "refs/heads/$branch"; then
            git branch -D "$branch" >/dev/null
            echo "  ✓ deleted local branch $branch"
            pruned=$((pruned + 1))
        fi
    done
    echo "  ✓ pruned $pruned local branch(es); origin copies preserved"
fi
