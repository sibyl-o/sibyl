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
#                 --squash is added unless gh would PARSE a merge method from
#                 those args (-s/-m/-r, their long forms, bundled like -dm), so
#                 pinning a merge (`-- --match-head-commit <sha>`) keeps the
#                 default, and so does `-- -t -m` (there -m is subject text),
#                 `--merge=false`, or a method after a second `--`.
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

command -v jq >/dev/null 2>&1 || { echo "safe-merge: 'jq' not found" >&2; exit 127; }

FORCE=0
GATE_ONLY=0
PR=""
PASSTHROUGH=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --gate-only) GATE_ONLY=1; shift ;;
    --) shift; PASSTHROUGH=("$@"); break ;;
    -h|--help) sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "safe-merge: unknown flag '$1' (put gh args after '--')" >&2; exit 2 ;;
    *) if [[ -z "$PR" ]]; then PR="$1"; shift; else
         echo "safe-merge: unexpected arg '$1'" >&2; exit 2; fi ;;
  esac
done

if [[ "$GATE_ONLY" -eq 0 ]]; then
  command -v gh >/dev/null 2>&1 || { echo "safe-merge: 'gh' CLI not found" >&2; exit 127; }
fi

# Default merge method: --squash, unless gh would parse a method from the args.
#
# This used to read `if PASSTHROUGH is empty`, which held only while nobody
# passed gh args — and the one caller who must is the one this repo's own guard
# creates: the action predicate REFUSES a merge carrying no
# `--match-head-commit <sha>`. The pin made PASSTHROUGH non-empty, the default
# vanished, and `gh pr merge` got no merge method. It then prints its help AND
# EXITS 0, so the failure reads as "the merge ran and said nothing". A default
# that applies only when a REQUIRED argument is absent is not a default.
#
# The scan reads the args the way gh's flag parser (pflag) will, not by token
# equality: in `-t -m`, `-m` is the SUBJECT TEXT, gh sees no method, and a token
# match would suppress the default and land back on help-and-exit-0. So a flag
# that takes a value consumes the next token, and a short cluster (`-dm`) is
# read letter by letter, stopping at a value-taking letter (`-tm`: "m" is the
# subject). Value-taking flags are those `gh help pr merge` lists with an
# argument (gh 2.101): -A -b -F -t --match-head-commit, and inherited -R.
#
# Two more pflag rules (panel round 2, 2026-09-24). A method flag is a BOOL:
# `--merge=false` / `-m=0` set it OFF, and the last occurrence wins, so each
# method's final value is tracked rather than "was it mentioned". And `--` ends
# flag parsing: `-- -- --merge` hands gh a POSITIONAL "--merge", no method.
# `--squash=false` with no other method on is refused outright — prepending
# `--squash` cannot help, because the caller's later `=false` overrides it.
_truthy() {  # strconv.ParseBool's true set, which is what pflag bools accept
  case "$1" in 1 | t | T | TRUE | true | True) return 0 ;; *) return 1 ;; esac
}
_m_squash="" _m_merge="" _m_rebase=""
_method_set() {  # $1 = s|m|r|squash|merge|rebase, $2 = the flag's value text
  local v=0
  if _truthy "$2"; then v=1; fi
  case "$1" in
    s | squash) _m_squash=$v ;;
    m | merge) _m_merge=$v ;;
    r | rebase) _m_rebase=$v ;;
  esac
}
_skip_value=0
for _arg in ${PASSTHROUGH[@]+"${PASSTHROUGH[@]}"}; do
  if [[ "$_skip_value" -eq 1 ]]; then _skip_value=0; continue; fi
  case "$_arg" in
    --) break ;;
    --squash | --merge | --rebase) _method_set "${_arg#--}" true ;;
    --squash=* | --merge=* | --rebase=*)
      _n="${_arg#--}"
      _method_set "${_n%%=*}" "${_arg#*=}"
      ;;
    --subject | --body | --body-file | --author-email | --match-head-commit | --repo) _skip_value=1 ;;
    --*) ;;
    -?*)
      _cluster="${_arg#-}"
      while [[ -n "$_cluster" ]]; do
        _c="${_cluster:0:1}"
        _cluster="${_cluster:1}"
        case "$_c" in
          t | b | F | A | R)
            if [[ -z "$_cluster" ]]; then _skip_value=1; fi
            break
            ;;
        esac
        # A bool shorthand followed by `=` takes the rest as its value and ends
        # the cluster (`-m=false`, `-dm=0`).
        _val=true
        if [[ "${_cluster:0:1}" == "=" ]]; then
          _val="${_cluster:1}"
          _cluster=""
        fi
        case "$_c" in
          s | m | r) _method_set "$_c" "$_val" ;;
        esac
      done
      ;;
  esac
done
if [[ "$_m_squash" == 1 || "$_m_merge" == 1 || "$_m_rebase" == 1 ]]; then
  :  # gh will parse a method from the caller's own args
elif [[ "$_m_squash" == 0 ]]; then
  echo "safe-merge: --squash is switched off and no other merge method is on — name one (--merge or --rebase)" >&2
  exit 2
else
  PASSTHROUGH=(--squash ${PASSTHROUGH[@]+"${PASSTHROUGH[@]}"})
fi
unset _m_squash _m_merge _m_rebase _skip_value _arg _n _cluster _c _val
unset -f _truthy _method_set

# Advisory allowlist: known-flaky checks that warn but never block.
# 'integration' is the postgres-service-container readiness flake (issue #751).
ADVISORY_DEFAULT="integration"
ADVISORY="${ADVISORY_DEFAULT}${SIBYL_SAFE_MERGE_ADVISORY:+,$SIBYL_SAFE_MERGE_ADVISORY}"

if [[ "$GATE_ONLY" -eq 1 ]]; then
  # Test seam (tests/unit/scripts/test_safe_merge_rollup.py): read the rollup on
  # stdin and run the real gate without touching gh or merging. The tests drive
  # the SHIPPED jq below — a Python twin of it would stay green while this broke.
  PR="${PR:-<stdin>}"
  ROLLUP_JSON=$(cat)
else
  # Resolve the PR number from the current branch if not given.
  if [[ -z "$PR" ]]; then
    PR=$(gh pr view --json number --jq '.number' 2>/dev/null) || {
      echo "safe-merge: no PR number given and none found for the current branch" >&2
      exit 2
    }
  fi
  echo "safe-merge: inspecting checks for PR #$PR ..."
  ROLLUP_JSON=$(gh pr view "$PR" --json statusCheckRollup --jq '.statusCheckRollup')
fi

# Normalise the heterogeneous statusCheckRollup (CheckRun + StatusContext) into
# "<verdict>\t<name>" lines where verdict ∈ pass | fail | cancelled | pending.
#
# The rollup can hold SEVERAL entries per check name: a force-push during review
# makes the workflow's own `cancel-in-progress` concurrency group kill the
# in-flight run, and its COMPLETED/CANCELLED row stays in the rollup next to the
# re-run's SUCCESS row. Only the LATEST entry describes the branch's current
# state, so group by name and keep it — without this the superseded row blocked
# the merge FOREVER (terminal state ⇒ waiting never clears it), and the only
# printed way out was --force, which drops the gate entirely (#1865, PR #1861).
# `ts` sorts on the run's START, the one ordering key that is monotone in
# re-runs; completedAt would rank a long earlier run above a newer short one.
# StatusContext entries carry `createdAt` and NO startedAt/completedAt.
#
# Three ways "keep the latest" can still pass a red PR, all fixed here rather
# than trusted (each was reproduced against the real gate via --gate-only):
#  1. A PENDING row wins its group outright. An unorderable entry (empty ts)
#     sorts BEFORE every ISO timestamp, so a queued re-run beside a stale
#     SUCCESS was discarded in favour of the stale green. Never resolve an
#     in-flight check to "pass"; ordering cannot rank what has not started.
#     (Not by mapping "" to "9999…" — that reinstates #1865's stale-blocks-
#     forever bug from the other side.)
#  2. `ts` TIES break toward NOT-pass. `startedAt` is the workflow-RUN start at
#     1-second granularity, so every job in one workflow shares a timestamp —
#     live rollup for this PR: all CI jobs 19:42:35Z, all Test jobs 19:42:34Z.
#     Without the tiebreak a tie silently degrades to `gh` array order, the
#     exact dependence the tests forbid.
#  3. Group on (name, workflow). Two workflows may expose the same check name
#     (a FAILURE `lint` in Test masked by a SUCCESS `lint` in CI); `.name`
#     alone merges them. Latent today — no collision exists — but the payload
#     already carries `workflowName`, so keying on it costs nothing.
NORMALISED=$(printf '%s' "$ROLLUP_JSON" | jq -r '
  [ .[] |
    if .__typename == "CheckRun" then
      (.conclusion // "" | ascii_upcase) as $c
      | {name: .name,
         workflow: (.workflowName // ""),
         ts: (.startedAt // .completedAt // ""),
         verdict: (if .status != "COMPLETED" then "pending"
                   elif ($c == "SUCCESS" or $c == "NEUTRAL" or $c == "SKIPPED") then "pass"
                   elif $c == "CANCELLED" then "cancelled"
                   else "fail" end)}
    else
      (.state // "" | ascii_upcase) as $s
      | {name: (.context // .name // "status"),
         workflow: "",
         ts: (.createdAt // .startedAt // ""),
         verdict: (if $s == "SUCCESS" then "pass"
                   elif ($s == "PENDING" or $s == "EXPECTED") then "pending"
                   else "fail" end)}
    end
  ]
  | group_by([.name, .workflow])
  | map( (map(select(.verdict == "pending")) | first)
         // (sort_by([.ts, (.verdict != "pass")]) | last) )
  | .[]
  | "\(.verdict)\t\(.name)"
')

if [[ "$GATE_ONLY" -eq 1 ]]; then printf '%s\n' "$NORMALISED"; fi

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
    # EVERYTHING that is not exactly "pass" blocks, including a verdict word
    # this script has never heard of. 'cancelled' (a LATEST cancelled run — no
    # evidence the tests are broken, but none that they passed either) is
    # reported under its own word rather than as "fail", because calling it
    # "fail" is what made #1861 slow to diagnose; but it is NOT enumerated
    # here. Enumerating the known words alongside `*` makes the catch-all
    # unreachable and therefore untestable, so a future verdict dropped from
    # the list would silently un-gate a merge with the suite still green.
    *)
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

if [[ "$GATE_ONLY" -eq 1 ]]; then exit 0; fi

echo "safe-merge: gh pr merge $PR ${PASSTHROUGH[*]}"
exec gh pr merge "$PR" "${PASSTHROUGH[@]}"
