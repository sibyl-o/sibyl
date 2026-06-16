#!/usr/bin/env bash
# One-time, idempotent reconcile of a prod checkout's models/ tree back to a
# clean working tree — ADR-011 addendum (skip-worktree for runtime-mutated model
# artifacts). DEFAULT IS DRY-RUN; pass --apply to act.
#
# LISTLESS by design: it skip-worktrees exactly the tracked model files that are
# *actually* runtime-mutated right now (modified or deleted in the worktree),
# never a maintained list of dirs. So it touches only what retrain/cleanup
# changed, never the frozen production dirs, and auto-covers any newly-promoted
# in-place-retrained model without an edit here.
#
# Two drift classes, one mechanism (git update-index --skip-worktree):
#   M  in-place retrain of a tracked dir (e.g. models/nhl_v1/*)
#   D  cleanup_models archived a tracked dir to the gitignored models/_archive/
#      (e.g. models/equities_v8c/*) — bytes live in _archive + borg; we only
#      hide git's view of the now-deleted tracked path.
#
# Non-model noise (uv.lock, untracked data/) is REPORTED, never touched.
set -uo pipefail

cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)" || { echo "not in a git repo" >&2; exit 1; }

APPLY=0
case "${1:-}" in
    --apply) APPLY=1 ;;
    --dry-run|"") APPLY=0 ;;
    *) echo "usage: $0 [--dry-run|--apply]" >&2; exit 2 ;;
esac
MODE=$([[ $APPLY -eq 1 ]] && echo APPLY || echo DRY-RUN)

skipworktree() {  # $1 = tracked path
    if [[ $APPLY -eq 1 ]]; then
        git update-index --skip-worktree -- "$1" 2>/dev/null \
            && echo "  skip-worktree: $1" || echo "  FAILED (not tracked?): $1"
    else
        echo "  [dry-run] would skip-worktree: $1"
    fi
}

echo "=== ADR-011-addendum model-tree reconcile ($MODE) ==="
total=0

# `git ls-files -m` already reports deleted files too, so take ONE deduped pass
# and classify each by whether it still exists on disk (modified vs archived).
mods=(); dels=()
while IFS= read -r f; do
    [[ -z "$f" ]] && continue
    if [[ -e "$f" ]]; then mods+=("$f"); else dels+=("$f"); fi
done < <(git ls-files -m -- "models/" | sort -u)

echo "-- in-place retrain (M → hidden) --"
[[ ${#mods[@]} -eq 0 ]] && echo "  (none)"
for f in "${mods[@]:-}"; do [[ -z "$f" ]] && continue; skipworktree "$f"; total=$((total+1)); done

echo "-- cleanup archived (D → hidden) --"
[[ ${#dels[@]} -eq 0 ]] && echo "  (none)"
for f in "${dels[@]:-}"; do [[ -z "$f" ]] && continue; skipworktree "$f"; total=$((total+1)); done

echo "-- non-model noise (reported, NOT touched) --"
noise=$(git status --porcelain | grep -vE '^.. +models/' || true)
[[ -n "$noise" ]] && echo "$noise" | sed 's/^/  /' || echo "  (none)"

echo "=== $total model file(s) $([[ $APPLY -eq 1 ]] && echo 'skip-worktreed' || echo 'would be skip-worktreed') ==="
[[ $APPLY -eq 0 ]] && echo "Re-run with --apply to act."
