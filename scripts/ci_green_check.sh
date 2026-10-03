#!/usr/bin/env bash
# Shared CI-green gate (COR-1 / DEP-3 / DEP-4, audit 2026-05-29).
#
# Both `CI` and `Test` gate main, and `gh run list --commit <sha> --limit 1`
# returns whichever run was CREATED last — frequently a workflow_run-derived
# run (notify-red-main / ci-fail-dispatch) or the OTHER gating workflow, so
# the old single-query gate inspected the wrong conclusion (could deploy red
# code, or refuse on a `skipped` run). This checks EACH gating workflow
# explicitly and requires ALL green.
#
# Exit codes (caller decides fail-open vs fail-closed):
#   0 — every gating workflow that ran for the commit concluded success
#   1 — a gating workflow concluded non-success (failure/cancelled/timed_out)
#   2 — unverifiable: gh missing, a query failed, a run is still pending, or
#       no gating run exists at all (e.g. a paths-ignored doc-only commit)
#
# Usage: ci_green_check.sh <commit-sha> [repo]
set -uo pipefail

sha="${1:?usage: ci_green_check.sh <commit-sha> [repo]}"
repo="${2:-sibyl-o/sibyl}"
GATING_WORKFLOWS=("CI" "Test")

if ! command -v gh >/dev/null 2>&1; then
    echo "ci-green: gh CLI not available" >&2
    exit 2
fi

# EVERY gh query runs through here. On success, its output. On failure, gh's own first
# error line rides on an "unverifiable" verdict (an auth or token-scope failure reads
# "HTTP 403 ..."), so a caller showing our last line shows the cause. A failed query is
# never read as an empty answer: the conclusion query's failure used to read as "no run
# for this workflow", so the other workflow's green alone passed (release tooling round 1).
# It runs inside $( ): its `exit 2` leaves only that subshell, so each call adds `|| exit 2`.
gh_query() {
    local wf="$1" err out why
    shift
    err=$(mktemp)
    if ! out=$(gh run list "$@" 2>"$err"); then
        why=$(awk 'NF { print; exit }' "$err" | cut -c1-120)
        rm -f "$err"
        echo "ci-green: gh query failed for $wf (${why:-no error text}) — treating as unverifiable" >&2
        exit 2
    fi
    rm -f "$err"
    printf '%s' "$out"
}

any_green=0
for wf in "${GATING_WORKFLOWS[@]}"; do
    # Still-running run for this commit+workflow → unverifiable (pending).
    pending=$(gh_query "$wf" --repo "$repo" --workflow "$wf" --commit "$sha" \
        --json status --jq '[.[] | select(.status != "completed")] | length') || exit 2
    if [ "${pending:-0}" -gt 0 ]; then
        echo "ci-green: $wf has an in-progress/queued run for $sha (pending)"
        exit 2
    fi
    # Most recent COMPLETED run of THIS workflow for THIS commit.
    conclusion=$(gh_query "$wf" --repo "$repo" --workflow "$wf" --commit "$sha" \
        --status completed --limit 1 --json conclusion --jq '.[0].conclusion // ""') || exit 2
    if [ -z "$conclusion" ]; then
        # No run for this workflow — likely paths-ignored (doc-only). Not a
        # red; just nothing to assert from this workflow.
        echo "ci-green: no completed $wf run for $sha (paths-ignored or never triggered)"
        continue
    fi
    if [ "$conclusion" != "success" ]; then
        echo "ci-green: $wf concluded '$conclusion' for $sha" >&2
        exit 1
    fi
    echo "ci-green: $wf green for $sha"
    any_green=1
done

if [ "$any_green" = "1" ]; then
    exit 0
fi
echo "ci-green: no gating-workflow runs found for $sha" >&2
exit 2
