#!/usr/bin/env bash
# safe-merge.sh — refuse to merge a PR whose required checks aren't green.
#
# WHY THIS EXISTS
# ---------------
# This repo is private, so GitHub branch protection / required-status-checks
# are Pro-gated and return 403 — there is NO server-side block on merging a red
# PR. The 2026-06-03 red main (#674) was a reflex-click "Merge" past a visible
# red `test (non-domains)` check. The notify-red-main + ci-fail-dispatch
# workflows are DETECTIVE (they fire after main is already red); this is the
# missing PREVENTIVE guardrail: a client-side gate on the merge itself.
#
# It is intentionally a thin wrapper around `gh pr merge` — defeatable (use
# plain `gh pr merge`, or pass --force) but it catches the reflex click, which
# is the actual failure mode.
#
# USAGE
#   scripts/safe-merge.sh [<pr>] [--force] [-- <extra gh pr merge args>]
#
#   <pr>          PR number. Default: the PR for the current branch.
#   --force       Merge even if blocking checks are red/pending (logs a reason).
#   -- <args>     Everything after `--` is passed through to `gh pr merge`.
#                 Default merge method is --squash if you pass none.
#
# Known-flaky checks are treated as ADVISORY (warn, don't block). Extend the
# default advisory list (substring match on check name) with:
#   SIBYL_SAFE_MERGE_ADVISORY="integration,some-other-flaky-job"
#
# Examples
#   scripts/safe-merge.sh                 # gate + squash-merge current branch's PR
#   scripts/safe-merge.sh 678             # gate + squash-merge PR #678
#   scripts/safe-merge.sh 678 -- --merge  # gate, then merge with a merge commit
#   scripts/safe-merge.sh 678 --force     # override the gate (records why)
set -euo pipefail

command -v gh >/dev/null 2>&1 || { echo "safe-merge: 'gh' CLI not found" >&2; exit 127; }
command -v jq >/dev/null 2>&1 || { echo "safe-merge: 'jq' not found" >&2; exit 127; }

FORCE=0
PR=""
PASSTHROUGH=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --) shift; PASSTHROUGH=("$@"); break ;;
    -h|--help) sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "safe-merge: unknown flag '$1' (put gh args after '--')" >&2; exit 2 ;;
    *) if [[ -z "$PR" ]]; then PR="$1"; shift; else
         echo "safe-merge: unexpected arg '$1'" >&2; exit 2; fi ;;
  esac
done

# Default merge method when the caller passes no gh args.
if [[ ${#PASSTHROUGH[@]} -eq 0 ]]; then PASSTHROUGH=(--squash); fi

# Resolve the PR number from the current branch if not given.
if [[ -z "$PR" ]]; then
  PR=$(gh pr view --json number --jq '.number' 2>/dev/null) || {
    echo "safe-merge: no PR number given and none found for the current branch" >&2
    exit 2
  }
fi

# Advisory allowlist: known-flaky checks that warn but never block.
# 'integration' is the postgres-service-container readiness flake (issue #751).
ADVISORY_DEFAULT="integration"
ADVISORY="${ADVISORY_DEFAULT}${SIBYL_SAFE_MERGE_ADVISORY:+,$SIBYL_SAFE_MERGE_ADVISORY}"

echo "safe-merge: inspecting checks for PR #$PR ..."

# Normalise the heterogeneous statusCheckRollup (CheckRun + StatusContext) into
# "<verdict>\t<name>" lines where verdict ∈ pass | fail | pending.
ROLLUP_JSON=$(gh pr view "$PR" --json statusCheckRollup --jq '.statusCheckRollup')
NORMALISED=$(printf '%s' "$ROLLUP_JSON" | jq -r '
  .[] |
  if .__typename == "CheckRun" then
    {name: .name,
     verdict: (if .status != "COMPLETED" then "pending"
               elif (.conclusion // "" | ascii_upcase) as $c
                    | ($c == "SUCCESS" or $c == "NEUTRAL" or $c == "SKIPPED")
               then "pass" else "fail" end)}
  else
    {name: (.context // .name // "status"),
     verdict: ((.state // "" | ascii_upcase) as $s
               | if $s == "SUCCESS" then "pass"
                 elif ($s == "PENDING" or $s == "EXPECTED") then "pending"
                 else "fail" end)}
  end
  | "\(.verdict)\t\(.name)"
')

if [[ -z "$NORMALISED" ]]; then
  echo "safe-merge: no checks reported for PR #$PR" >&2
  [[ "$FORCE" -eq 1 ]] || { echo "  (use --force to merge anyway)"; exit 1; }
fi

# Split advisory substrings into a regex alternation for matching.
ADV_RE=$(printf '%s' "$ADVISORY" | tr ',' '|')

blocking=()
advisory_red=()
while IFS=$'\t' read -r verdict name; do
  [[ -z "${verdict:-}" ]] && continue
  case "$verdict" in
    pass) ;;
    fail|pending)
      if [[ -n "$ADV_RE" ]] && echo "$name" | grep -qiE "$ADV_RE"; then
        advisory_red+=("$verdict  $name")
      else
        blocking+=("$verdict  $name")
      fi
      ;;
  esac
done <<< "$NORMALISED"

if [[ ${#advisory_red[@]} -gt 0 ]]; then
  echo "safe-merge: ADVISORY checks not green (not blocking):"
  printf '  - %s\n' "${advisory_red[@]}"
fi

if [[ ${#blocking[@]} -gt 0 ]]; then
  echo "safe-merge: BLOCKING — these required checks are not green:" >&2
  printf '  ✗ %s\n' "${blocking[@]}" >&2
  if [[ "$FORCE" -eq 1 ]]; then
    echo "safe-merge: --force given — merging past ${#blocking[@]} red/pending check(s)." >&2
  else
    echo "safe-merge: refusing to merge. Re-run with --force to override." >&2
    exit 1
  fi
else
  echo "safe-merge: all required checks green ✓"
fi

echo "safe-merge: gh pr merge $PR ${PASSTHROUGH[*]}"
exec gh pr merge "$PR" "${PASSTHROUGH[@]}"
