#!/usr/bin/env bash
# E5 — Cleanup stale `_work/` subdirectories in self-hosted runner roots.
#
# Background: `actions/checkout` already uses `clean: true` by default,
# but stops cleaning after the job exits. Long-lived feature branches
# accumulate one `_work/sibyl/sibyl/<branch>` tree per branch on each
# runner; old PRs branches stay forever even after the PR merges.
#
# Strategy: delete any `_work/<repo>/<workdir>` whose mtime is >14 days.
# `_work/_tool` and `_work/_temp` are deliberately left alone (managed
# by the runner itself).
set -uo pipefail

AGE_DAYS="${AGE_DAYS:-14}"
DRY_RUN="${DRY_RUN:-0}"

echo "═══ Runner _work cleanup — $(date -u +%FT%T) UTC ═══"
echo "Age threshold: ${AGE_DAYS} days  (DRY_RUN=${DRY_RUN})"
echo

# Per-runner _work roots: gh-runner, gh-runner-2..8
deleted=0
for runner_dir in /home/sibyl/gh-runner /home/sibyl/gh-runner-*; do
    work_root="${runner_dir}/_work"
    [ -d "$work_root" ] || continue

    # Find <repo>/<workdir> dirs older than threshold. mindepth/maxdepth
    # of 2 hits exactly the `<repo>/<workdir>` layer (not _tool / _temp,
    # which are sibling to <repo>).
    while IFS= read -r stale; do
        # Skip runner-managed paths
        case "$stale" in
            */\_tool/*|*/\_temp/*) continue ;;
        esac
        if [ "$DRY_RUN" = "1" ]; then
            echo "would delete: $stale"
        else
            rm -rf "$stale" && echo "deleted: $stale"
        fi
        deleted=$((deleted + 1))
    done < <(find "$work_root" -mindepth 2 -maxdepth 2 -type d -mtime "+${AGE_DAYS}" 2>/dev/null || true)
done

echo
if [ "$DRY_RUN" = "1" ]; then
    echo "RESULT: ${deleted} dir(s) would be deleted (dry run)"
else
    echo "RESULT: ${deleted} dir(s) deleted"
fi
exit 0
