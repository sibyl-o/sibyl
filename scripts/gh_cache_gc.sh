#!/usr/bin/env bash
# PERF-1 (audit 2026-05-29): keep the GitHub Actions cache under the 10GB
# hard per-repo limit by deleting redundant cache entries.
#
# Why: the per-runner cache scoping (gmk-nucbox-{1..8}) × multiple venv
# flavors (dev / dev-dashboard / dev-dashboard-db-ml / dev-prod) × opam +
# dune + mypy + pytest caches pushes the repo to/over 10GB, where GitHub
# silently LRU-evicts WARM caches → cold `uv sync` / `opam install` on the
# CPU-starved prod host. This GC keeps only the newest KEEP entries per
# (runner, flavor) group so the LRU never has to touch a live cache.
#
# Group = cache key with any trailing `-<hexhash>` stripped, so all the
# lockfile-hash variants of one (runner, flavor) collapse to one group.
#
# Usage:
#   scripts/gh_cache_gc.sh            # dry-run (prints what it would delete)
#   scripts/gh_cache_gc.sh --apply    # actually delete
# Env: CACHE_GC_KEEP (default 2), GITHUB_REPOSITORY (required).
set -euo pipefail

KEEP="${CACHE_GC_KEEP:-2}"
REPO="${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)}"
[ -n "$REPO" ] || { echo "gh_cache_gc: set GITHUB_REPOSITORY or run inside a gh-authed repo" >&2; exit 2; }

apply=0
[ "${1:-}" = "--apply" ] && apply=1

# Newest-first so the first KEEP we see per group are the ones to keep.
mapfile -t rows < <(
  gh cache list --repo "$REPO" --limit 100 \
    --json id,key,createdAt,sizeInBytes \
    --jq '.[] | "\(.id)\t\(.key)\t\(.createdAt)\t\(.sizeInBytes)"' \
    | sort -t$'\t' -k3,3r
)

declare -A seen
deleted=0
freed=0
for row in "${rows[@]}"; do
  id="${row%%$'\t'*}"; rest="${row#*$'\t'}"
  key="${rest%%$'\t'*}"; rest="${rest#*$'\t'}"
  size="${rest##*$'\t'}"
  # Strip a trailing -<hexhash> (lockfile hash or commit sha) to get the group.
  group="$(printf '%s' "$key" | sed -E 's/-[0-9a-f]{16,}$//')"
  seen["$group"]=$(( ${seen["$group"]:-0} + 1 ))
  if [ "${seen["$group"]}" -le "$KEEP" ]; then continue; fi
  echo "GC delete: $key  ($(( size / 1024 / 1024 ))MB, group=$group, rank=${seen["$group"]})"
  deleted=$(( deleted + 1 ))
  freed=$(( freed + size ))
  if [ "$apply" = "1" ]; then
    gh cache delete "$id" --repo "$REPO" >/dev/null 2>&1 || echo "  (delete failed for id=$id)"
  fi
done

echo "gh_cache_gc: ${deleted} entr(ies) over KEEP=$KEEP, ~$(( freed / 1024 / 1024 ))MB"
[ "$apply" = "0" ] && echo "(dry-run — pass --apply to delete)"
exit 0
