#!/usr/bin/env bash
# ADR-006 v1.0 GA readiness scorecard — runs all 12 C-criteria verification
# checks (docs/adr/006-v1.0-ga-readiness.md) and prints one PASS/FAIL/WARN/SKIP
# row per gate. Read-only w.r.t. the working tree and repo content (C11 runs
# `git fetch` to refresh the remote-tracking ref so it can't green-stamp a
# stale main, and C10's `uv run --extra dashboard` may add that extra to the
# project venv); no working-tree writes, no temp files.
#
# --v11 switches to the ADR-026 v1.1 readiness scorecard
# (docs/adr/026-v1.1-readiness.md). Since the 2026-09-17 amendment (R2 redefined
# 2026-09-23, #2317) that is, in order:
#   1. R1–R4, the reality-contact preconditions, one row per criterion per
#      domain (`R1/weather`, … plus `R2d/weather`). These are INPUTS to the
#      ANCHOR row and are not tallied themselves: v1.1 ships on ONE anchored
#      domain, so a red R-row on a domain nobody anchors on must not block.
#   2. ANCHOR — PASS when at least one domain has R1–R4 all PASS.
#   3. The nine M-criteria, demoted to CONSEQUENCES. "No M-criterion may be
#      evaluated for a domain until that domain's R-criteria pass": an M-row
#      bound to an unanchored domain reads VOID, never FAIL, and keeps its
#      measurement only as a labelled diagnostic. M7 re-runs the ADR-006
#      invariant class (C8/C10/C11) unchanged — those rows print under their
#      C-labels.
# Expected RED today: no domain is anchored (R3 and R4 have no instrument
# anywhere). Operator-judgment halves that cannot be mechanized print a
# "MANUAL:" marker in the row detail (e.g. M4's promotion-provenance
# attestation).
#
# Usage:
#   scripts/verify_release_criteria.sh [--v11] [--remote HOST | --no-remote] [--full] [--at-cut]
#   just release-check [flags]        # v1.0 scorecard
#   just release-check-v11 [flags]    # v1.1 scorecard
#
# Flags:
#   --v11          run the ADR-026 v1.1 M-criteria instead of the v1.0 C-criteria
#   --remote HOST  host for the production-side checks (default: gmk)
#   --no-remote    skip the gmk-dependent halves (C4 streak, C12; v11: R1/R2, M1/M2/M4/M5) → SKIP rows
#   --full         C11 runs the local integration suite instead of the CI proxy
#   --at-cut       C1/M6 strict (version must equal the tag); default WARNs on -dev
#
# Env knobs (v11):
#   M4_BASELINE    market (default) = mlb_20260712 look-1; forward = ADR-025 §4
#                  forward gate for a subsequent gate-passing promotion
#
# Statuses:
#   PASS — criterion verified green (a documented waiver counts: C8)
#   FAIL — criterion verified red; the cut is blocked
#   WARN — non-blocking caveat (e.g. C1's -dev version before the cut). In
#          --v11, WARN is non-blocking exactly where the ADR-026 row says so: M5
#          (a measurement-health `warn`) and M6 (a -dev version pre-cut).
#   SKIP — could not verify (remote unreachable / tooling missing / evidence
#          file moved). A SKIP is NEVER treated as a PASS — every unverifiable
#          state resolves to SKIP, never to a vacuous green.
#   NOT INSTRUMENTED — (R-rows, --v11) nothing measures this criterion for
#          this domain, or R1 coverage is below its threshold. Never a PASS.
#   VOID — (--v11) an M-row bound to an unanchored domain: listed and counted
#          in the M tally, never a FAIL — and never a PASS, so any VOID M-row
#          holds the verdict at NOT READY. v1.1 "ships when, and only when, all
#          nine M-criteria below pass" (ADR-026 Decision) and the amendment
#          demotes them without withdrawing them. On `R2d/<domain>` VOID means
#          that domain's scalar metrics (CRPS) are void; it does not gate R2.
#
# Exit codes: 0 = READY · 1 = NOT READY: at least one counted FAIL, or (--v11)
# a VOID M-row · 2 = INCOMPLETE: no FAIL and no VOID, but SKIPs prevented a
# full verdict. Counted rows are ANCHOR, the C-rows and every M-row that is not
# VOID.
#
# gmk reads (--v11): R1 runs gmk's scripts/check_determination_agreement.py
# per domain with PGOPTIONS default_transaction_read_only=on. R2 pipes THIS
# checkout's committed docs/adr/026-r2-weather.sql (HEAD's blob, byte for byte)
# into psql inside sibyl-db-1 after SET default_transaction_read_only = on.
#
# Deliberate deviations from the ADR-006 table (kept in sync with the amended
# table cells in the ADR):
#   C2 — P0 *audit* items live in the ledger (docs/audits/2026-05-14/
#        01-postmortem-action-status.md), not as GitHub issues — there is no
#        `p0` label convention in this repo. Mechanical form: zero P0 rows with
#        status MISSING/PARTIAL in the ledger. (The earlier "0 open p0-labeled
#        issues" clause was vacuous — gh silently returns 0 for a nonexistent
#        label — and was dropped 2026-06-10.)
#   C3 — the postmortem has no checkbox ledger; mechanical form is: zero
#        MISSING/PARTIAL P1 rows in the same status doc AND zero open
#        '- [ ] **P1-B' boxes in TODOS.md.
#   C4 — open P1-C issues counted via `gh issue list` (excludes PRs; the REST
#        /issues endpoint returns PRs too) + the streak half reads
#        /api/portal/v1_release_clock (c4.days/c4.ready), the endpoint built
#        for this gate, not the runbook's defunct /opt/sibyl/state path.
#   C5 — incident count uses the SEARCH API (`gh search issues`) with a
#        `created:>=` qualifier and OR over the two severity labels via two
#        calls. The REST /issues `labels=a,b` form is AND (no issue carries
#        both → structurally 0) and `since=` filters updated_at (would count
#        pre-tag issues that merely got a comment). PRs excluded via
#        isPullRequest. Fixed 2026-06-10.
#   C6 — pre-cut: '[Unreleased]' non-empty AND at most one '## [1.0.0]' heading
#        (release.sh's own preconditions — a second heading means the promote
#        step would corrupt the file); post-cut the dated heading satisfies it.
#   C7 — the ADR's original grep ('Status: Accepted') never matched the actual
#        markdown ('**Status:** Accepted'); 'Met' also accepted post-cut.
#   C10 — the checker runs with `--strict-added`, CI's lint-job gate. The ADR's
#        criterion, "covers all live routes", is what ADDED checks. It also runs
#        with `--json`: the verdict needs the report, so a checker that could not
#        load the app is SKIP. The ADR's "exits 0" reads an exit code that a
#        crash shares with drift. Fixed 2026-09-26.
#   C12 — the portal endpoints fail OPEN to benign-empty (ops_dashboard catches
#        read errors and returns count=0 / no tripped layers), so "0 halts" and
#        "halts unreadable" are indistinguishable from this side. C12 treats a
#        reachable+parseable response as authoritative; a corrupted audit trail
#        on gmk could still read as 0 (a known, documented limitation — the
#        deeper fix is portal-side error surfacing, tracked separately).
set -uo pipefail

REMOTE_HOST="gmk"
USE_REMOTE=1
FULL=0
AT_CUT=0
V11=0
REPO="sibyl-o/sibyl"
REMOTE_REPO="/home/sibyl/sibyl"

# Print the header comment block as help (skip only the shebang; stop at the
# first non-comment line).
usage() { awk 'NR<2{next} /^set -uo/{exit} {sub(/^# ?/,""); print}' "$0"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --v11) V11=1; shift ;;
        --remote) REMOTE_HOST="${2:?--remote needs a host}"; shift 2 ;;
        --no-remote) USE_REMOTE=0; shift ;;
        --full) FULL=1; shift ;;
        --at-cut) AT_CUT=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown arg: $1 (see --help)" >&2; exit 64 ;;
    esac
done

cd "$(git rev-parse --show-toplevel)" || exit 1

GATES=()
STATUSES=()
DETAILS=()
record() { GATES+=("$1"); STATUSES+=("$2"); DETAILS+=("$3"); }

run_remote() {
    ssh -o BatchMode=yes -o ConnectTimeout=5 "$REMOTE_HOST" "$@" 2>/dev/null
}

# Run a remote command with /etc/sibyl/env sourced (DB creds, registry
# backend, dashboard tokens). One helper so the env-load preamble can't
# drift between the portal probes and the CLI probes.
remote_with_env() {
    run_remote "set -a; . /etc/sibyl/env 2>/dev/null; set +a; $1"
}

# Portal endpoints require BOTH auth layers even on localhost (ops_dashboard
# two-layer auth): the Bearer middleware (SIBYL_DASHBOARD_TOKEN) and
# require_role's X-API-Key — ANALYST (read-only) suffices for every gate this
# script reads. Both secrets come from the sourced env, so neither crosses the
# wire or lands in argv here. $2 overrides the 5 s curl limit (M5's endpoint
# needs longer).
remote_portal_get() {
    remote_with_env "curl -fsS -m ${2:-5} \
-H \"Authorization: Bearer \$SIBYL_DASHBOARD_TOKEN\" \
-H \"X-API-Key: \$SIBYL_DASHBOARD_ANALYST_KEY\" \"localhost:8271$1\""
}

# GNU (linux) or BSD (mac) date → epoch seconds for YYYY-MM-DD.
epoch_of() {
    date -d "$1" +%s 2>/dev/null || date -j -f "%Y-%m-%d" "$1" +%s 2>/dev/null
}

# Count ledger rows for prefix $2 (P0|P1) whose STATUS column (3rd markdown
# column = awk $4 with the leading empty field) is MISSING/PARTIAL. Matching
# only the status column means a notes column mentioning "MISSING" can't
# false-positive a LANDED row. Prints "?" when the ledger file is absent — a
# moved/renamed evidence file is UNVERIFIABLE, never a vacuous "0 stale rows".
stale_ledger_rows() {
    local ledger="$1" prefix="$2"
    [ -f "$ledger" ] || { printf '?'; return; }
    awk -F'|' -v p="$prefix" \
        '$2 ~ ("^ *\\*{0,2}" p "-") && $4 ~ /MISSING|PARTIAL/' "$ledger" | grep -c .
}

# Count OPEN issues (NOT pull requests) carrying label $1. `gh issue list`
# excludes PRs natively (the REST /issues endpoint does not). Prints "?" on
# query failure (offline) so the caller maps it to SKIP.
count_open_label_issues() {
    gh issue list -R "$REPO" -l "$1" --state open --json number --jq length \
        2>/dev/null || printf '?'
}

# Count issues (NOT PRs) CREATED since $1 carrying ANY of labels $2.. — OR via
# one search per label, summed. Uses the search API: `created:>=` filters on
# creation (REST `since=` filters updated_at), and isPullRequest excludes PRs.
# Prints "?" if any sub-query fails (caller → SKIP). Over-counting an issue
# that somehow carried two labels is safe-direction (FAIL), but in practice
# severity labels are applied singly.
count_incident_issues() {
    local since="$1"; shift
    local total=0 lab n
    for lab in "$@"; do
        n=$(gh search issues --repo "$REPO" --label "$lab" "created:>=$since" \
            --limit 100 --json number,isPullRequest \
            --jq '[.[] | select(.isPullRequest | not)] | length' 2>/dev/null) || { printf '?'; return; }
        [ -z "$n" ] && { printf '?'; return; }
        total=$((total + n))
    done
    printf '%s' "$total"
}

# --- C1: pyproject version matches latest tag ------------------------------
check_c1() {
    local ver tag
    ver=$(awk -F'"' '/^version = /{print $2; exit}' pyproject.toml)
    tag=$(git describe --tags --abbrev=0 2>/dev/null || echo "")
    tag="${tag#v}"
    if [ -z "$ver" ] || [ -z "$tag" ]; then
        record C1 FAIL "could not read pyproject version ('$ver') or latest tag ('$tag')"
    elif [ "$ver" = "$tag" ]; then
        record C1 PASS "pyproject $ver == tag v$tag"
    elif [ "$AT_CUT" = 1 ]; then
        record C1 FAIL "pyproject $ver != tag v$tag (strict --at-cut mode; release.sh bumps this)"
    else
        case "$ver" in
            *-dev) record C1 WARN "pyproject $ver vs tag v$tag — satisfied at cut by release.sh (RELEASE.md §6 invariant)" ;;
            *)     record C1 FAIL "pyproject $ver != tag v$tag and not a -dev version" ;;
        esac
    fi
}

# --- C2: all P0 audit items closed -----------------------------------------
check_c2() {
    local ledger="docs/audits/2026-05-14/01-postmortem-action-status.md"
    local stale
    stale=$(stale_ledger_rows "$ledger" P0)
    if [ "$stale" = "?" ]; then
        record C2 SKIP "P0 audit ledger missing ($ledger) — cannot verify"
    elif [ "$stale" -eq 0 ]; then
        record C2 PASS "no MISSING/PARTIAL P0 rows in $ledger"
    else
        record C2 FAIL "$stale MISSING/PARTIAL P0 row(s) in $ledger"
    fi
}

# --- C3: postmortem P1 items closed or explicitly deferred ------------------
check_c3() {
    local ledger="docs/audits/2026-05-14/01-postmortem-action-status.md"
    local stale todos
    stale=$(stale_ledger_rows "$ledger" P1)
    if [ ! -f TODOS.md ]; then
        record C3 SKIP "TODOS.md missing — cannot verify P1-B closure"
        return
    fi
    if [ "$stale" = "?" ]; then
        record C3 SKIP "P1 audit ledger missing ($ledger) — cannot verify"
        return
    fi
    todos=$(grep -cE '^- \[ \] \*\*P1-B' TODOS.md)
    if [ "$stale" -eq 0 ] && [ "$todos" -eq 0 ]; then
        record C3 PASS "postmortem P1 ledger clean; no open P1-B boxes in TODOS.md"
    else
        record C3 FAIL "MISSING/PARTIAL P1 rows=$stale ($ledger); open P1-B TODOS boxes=$todos"
    fi
}

# --- C4: halt re-trip pattern eliminated ------------------------------------
check_c4() {
    local p1c clock days ready active
    p1c=$(count_open_label_issues P1-C)
    if [ "$p1c" = "?" ]; then
        record C4 SKIP "gh P1-C issue query failed (offline?)"
        return
    fi
    if [ "$p1c" -gt 0 ]; then
        record C4 FAIL "$p1c open P1-C issue(s)"
        return
    fi
    if [ "$USE_REMOTE" = 0 ]; then
        record C4 SKIP "issue half PASS (0 P1-C); halt-streak half skipped (--no-remote)"
        return
    fi
    clock=$(remote_portal_get /api/portal/v1_release_clock)
    if [ -z "$clock" ]; then
        record C4 SKIP "issue half PASS (0 P1-C); $REMOTE_HOST v1_release_clock unreachable (ssh/curl/auth)"
        return
    fi
    days=$(printf '%s' "$clock" | jq -r '.c4.days' 2>/dev/null)
    ready=$(printf '%s' "$clock" | jq -r '.c4.ready' 2>/dev/null)
    active=$(printf '%s' "$clock" | jq -r '.c4.any_halt_active' 2>/dev/null)
    if [ "$ready" = "true" ]; then
        record C4 PASS "0 P1-C issues; halt clean streak ${days}/7 days, no active halt"
    elif [ "$active" = "true" ]; then
        record C4 FAIL "0 P1-C issues but a halt is ACTIVE on $REMOTE_HOST (streak reset)"
    elif [ -n "$days" ] && [ "$days" != "null" ]; then
        record C4 FAIL "0 P1-C issues; halt clean streak ${days}/7 days — not yet 7"
    else
        record C4 SKIP "issue half PASS (0 P1-C); could not parse v1_release_clock response"
    fi
}

# --- C5: ≥30 days production soak without P0/P1 incident --------------------
check_c5() {
    local tag_date pm_count inc_count tag_s now_s days detail
    tag_date=$(git log -1 --format=%cd --date=short v0.4.0 2>/dev/null)
    if [ -z "$tag_date" ]; then
        record C5 FAIL "v0.4.0 tag not found"
        return
    fi
    pm_count=$(ls docs/postmortems/????-??-??-*.md 2>/dev/null | awk -F/ '{print $NF}' \
        | awk -v d="$tag_date" 'substr($0,1,10) > d' | grep -c .)
    inc_count=$(count_incident_issues "$tag_date" incident-p0 incident-p1)
    tag_s=$(epoch_of "$tag_date")
    now_s=$(date +%s)
    days=$(( (now_s - tag_s) / 86400 ))
    detail="soak day $days of 30 (v0.4.0 tagged $tag_date)"
    if [ "$inc_count" = "?" ]; then
        record C5 SKIP "$detail; gh incident-issue search failed (offline?)"
    elif [ "${pm_count:-0}" -gt 0 ] || [ "$inc_count" -gt 0 ]; then
        record C5 FAIL "$detail; postmortems-since-tag=$pm_count, incident-p0/p1 issues=$inc_count — clock resets"
    elif [ "$days" -lt 30 ]; then
        record C5 FAIL "$detail — clean so far (0 postmortems, 0 incident issues); matures at day 30"
    else
        record C5 PASS "$detail; 0 postmortems and 0 incident-labeled issues since tag"
    fi
}

# --- C6: CHANGELOG current and release.sh-safe ------------------------------
check_c6() {
    local headings dated unrel
    headings=$(grep -c '^## \[1\.0\.0\]' CHANGELOG.md)
    dated=$(grep -cE '^## \[1\.0\.0\] — 20[0-9]{2}-' CHANGELOG.md)
    unrel=$(awk '/^## \[Unreleased\]/{f=1; next} /^## \[/{f=0} f' CHANGELOG.md \
        | grep -cEv '^[[:space:]]*$|^-+$')
    if [ "${dated:-0}" -ge 1 ]; then
        record C6 PASS "dated [1.0.0] entry present (post-cut form)"
    elif [ "${headings:-0}" -gt 1 ]; then
        record C6 FAIL "$headings '## [1.0.0]' headings — release.sh promote/extract would corrupt (dedupe first)"
    elif [ "${unrel:-0}" -gt 0 ]; then
        record C6 PASS "[Unreleased] non-empty ($unrel content lines); ≤1 [1.0.0] heading (release.sh-safe)"
    else
        record C6 FAIL "[Unreleased] section empty — release.sh refuses to promote it"
    fi
}

# --- C7: ADR-006 accepted ----------------------------------------------------
check_c7() {
    if grep -qE '^\*\*Status:\*\* (Accepted|Met)' docs/adr/006-v1.0-ga-readiness.md; then
        record C7 PASS "ADR-006 status: $(grep -m1 -oE '^\*\*Status:\*\* \w+' docs/adr/006-v1.0-ga-readiness.md | awk '{print $2}')"
    else
        record C7 FAIL "ADR-006 status line not Accepted/Met"
    fi
}

# --- C8: branch protection or documented waiver ------------------------------
check_c8() {
    if gh api "repos/$REPO/branches/main/protection" >/dev/null 2>&1; then
        record C8 PASS "branch protection enforced on main"
    elif grep -q 'ADR-006 §C8 — branch-protection operator waiver' TODOS.md; then
        record C8 PASS "operator waiver documented in TODOS.md §C8 (GitHub Pro tier-gated)"
    else
        record C8 FAIL "no branch protection and no documented waiver in TODOS.md"
    fi
}

# --- C9: release tooling exists and exercised --------------------------------
check_c9() {
    local releases rel
    if ! { [ -x scripts/release.sh ] && bash -n scripts/release.sh 2>/dev/null; }; then
        record C9 FAIL "scripts/release.sh missing, not executable, or fails bash -n"
        return
    fi
    # Capture gh output separately so an offline failure (non-zero exit) maps
    # to SKIP, not to a vacuous "0 releases → never exercised" FAIL.
    releases=$(gh release list --limit 50 2>/dev/null) || {
        record C9 SKIP "release.sh OK; gh release list failed (offline?)"
        return
    }
    rel=$(printf '%s\n' "$releases" | grep -c 'v0\.4\.')
    if [ "${rel:-0}" -ge 1 ]; then
        record C9 PASS "release.sh executable + parses; v0.4.x GitHub release exists"
    else
        record C9 FAIL "release.sh OK but no v0.4.x GitHub release found (never exercised)"
    fi
}

# --- C10: OpenAPI spec covers all live dashboard routes ----------------------
# --- C10: declared portal OpenAPI spec vs the live FastAPI app -----------------
# The SAME criterion CI's lint job enforces (`--strict-added`): ADR-006 C10 reads
# "the OpenAPI spec covers all live dashboard routes", which an ADDED (served,
# undeclared) route breaks, as a REMOVED one does. CHANGED stays a warning.
# The checker exits 1 on drift, but ALSO on every failure to load the app (an
# uncaught import error, or its own SystemExit(<message>)). So the exit code alone
# cannot tell "drift" from "never reached a verdict": on 2026-09-26 a venv without
# the dashboard extra (no fastapi) printed "C10 FAIL portal API drift" at a main
# that had none. The checker's --json report is the proof it ran. With no report,
# C10 is SKIP. With one, the verdict is the checker's own exit policy,
# cross-checked against the report (REMOVED or ADDED ⇔ rc 1 under --strict-added).
# A disagreement is SKIP, because the policy moved or the run broke after printing.
# stderr is never shown: unknown content (a traceback can carry a DSN).
# `--extra dashboard` is the dependency the import needs (CI's lint job installs it
# for the same gate). `uv run` syncs inexactly, so it may ADD that extra to the
# project venv. It removes nothing.
C10_CHECK=(scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --strict-added)
check_c10() {
    if ! command -v uv >/dev/null 2>&1; then
        record C10 SKIP "uv not available to run the drift check"
        return
    fi
    local out rc counts n_decl n_live n_add n_rem n_chg drift
    out=$(uv run --extra dashboard python "${C10_CHECK[@]}" --json 2>/dev/null)
    rc=$?
    counts=$(printf '%s' "$out" | jq -r '
        select((.added | type) == "array" and (.removed | type) == "array"
               and (.changed | type) == "array"
               and (.n_declared | type) == "number" and (.n_actual | type) == "number")
        | "\(.n_declared) \(.n_actual) \(.added | length) \(.removed | length) \(.changed | length)"' \
        2>/dev/null)
    if [ -z "$counts" ]; then
        record C10 SKIP "the drift checker printed no JSON report (rc=$rc): it never reached a verdict — not a pass, not drift. Run by hand: uv run --extra dashboard python ${C10_CHECK[*]}"
        return
    fi
    read -r n_decl n_live n_add n_rem n_chg <<<"$counts"
    if [ "$rc" = 0 ] && [ "$n_rem" = 0 ] && [ "$n_add" = 0 ]; then
        record C10 PASS "the declared spec covers every live route: $n_decl declared / $n_live live endpoints, 0 REMOVED, 0 ADDED ($n_chg CHANGED: warnings)"
    elif [ "$rc" = 1 ] && [ $((n_rem + n_add)) -gt 0 ]; then
        drift=$(printf '%s' "$out" | jq -r '
            def part(k; what): (.[k] | length) as $n
                | if $n > 0 then "\($n) \(what): \(.[k][:5] | join(", "))\(if $n > 5 then ", …" else "" end)"
                  else empty end;
            [part("removed"; "REMOVED (declared, not served)"),
             part("added"; "ADDED (served, not declared)")] | join("; ")')
        record C10 FAIL "portal API drift: $drift — run: uv run --extra dashboard python ${C10_CHECK[*]}"
    else
        record C10 SKIP "the drift checker's exit code and report disagree (rc=$rc, $n_rem REMOVED, $n_add ADDED; under --strict-added it fails on either) — no verdict"
    fi
}

# --- C11: integration tests pass ---------------------------------------------
check_c11() {
    local sha rc fresh
    if [ "$FULL" = 1 ]; then
        # The extras .github/workflows/integration.yml installs for this suite (a test
        # pins the two equal). A venv without them cannot spawn pytest, and that
        # failure-to-run would read as "suite failed", C10's false red again.
        if uv run --extra dev --extra dashboard --extra db --extra crypto-ml pytest tests/integration/ -m integration -q; then
            record C11 PASS "local integration suite green (--full)"
        else
            record C11 FAIL "local integration suite failed (--full)"
        fi
        return
    fi
    # Refresh the remote-tracking ref before reading it — a stale checkout
    # would otherwise green-stamp an old main that predates a red merge.
    if git fetch -q origin main 2>/dev/null; then
        sha=$(git rev-parse FETCH_HEAD 2>/dev/null)
        fresh=1
    else
        sha=$(git rev-parse origin/main 2>/dev/null)
        fresh=0
    fi
    if [ -z "$sha" ]; then
        record C11 SKIP "main tip unresolvable (fetch failed and no cached origin/main)"
        return
    fi
    if [ "$fresh" = 0 ]; then
        # Can't trust a possibly-stale ref for a green-stamp → SKIP.
        record C11 SKIP "git fetch failed; cached origin/main ${sha:0:8} may be stale (can't verify CI is green for the real tip)"
        return
    fi
    scripts/ci_green_check.sh "$sha" "$REPO" >/dev/null 2>&1
    rc=$?
    case "$rc" in
        0) record C11 PASS "CI gating workflows green for main tip ${sha:0:8} (integration job included; --full for a local run)" ;;
        1) record C11 FAIL "a gating workflow is red for main tip ${sha:0:8}" ;;
        *) record C11 SKIP "CI state unverifiable for main tip ${sha:0:8} (run pending or no runs)" ;;
    esac
}

# --- C12: production runs the designed strategies ----------------------------
# C12 is "product evidence": the designed strategies are running and ≥1 domain
# sits in shadow. The authoritative "is the system halted" signal is
# `halts/active` (the KillSwitch latch) — NOT the per-layer `currently_tripped`
# flag. That flag is derived from the most-recent decisive RISK_CHECK per layer
# (portal_routes.py), so a designed per-signal screen — LiquidityGate rejecting a
# thin, wide-spread crypto scalar-bracket, or the weather correlation group just
# over its cap — sets it, and it flickers (or stays set through a rejection
# burst) as the live scanner walks the book. A tripped screen is the strategy
# WORKING, which is exactly what C12 wants to confirm — not a halt. So C12 gates
# on `halts==0 && shadow>=1`; `risk-gates` is sampled only to ANNOTATE which
# layers are screening (a genuine stuck latch still surfaces via halts/active +
# C4's clean-streak gate). ADR-006 C12 verification text amended to match (same
# de-drift practice as the 2026-06-02 C4/C5 amendment). The risk-gates read is
# now best-effort: a flaky sample no longer flips C12's verdict either way.
C12_RISK_SAMPLES="${C12_RISK_SAMPLES:-5}"
C12_RISK_SAMPLE_GAP="${C12_RISK_SAMPLE_GAP:-1}"
check_c12() {
    if [ "$USE_REMOTE" = 0 ]; then
        record C12 SKIP "production-evidence checks skipped (--no-remote)"
        return
    fi
    local halts shadow
    halts=$(remote_portal_get /api/portal/halts/active | jq -r '.count' 2>/dev/null)
    if [ -z "$halts" ] || [ "$halts" = "null" ]; then
        record C12 SKIP "$REMOTE_HOST halts/active unreachable (ssh/curl/auth)"
        return
    fi
    # Count rendered table BODY rows (rich body border '│'; the header row uses
    # the heavy '┃'). With --status shadow_production every body row IS a shadow
    # model, so the count is the model count — truncation-immune, unlike a
    # grep on the (rich-truncated) status text. (A `--json` flag on `model
    # list` would be the deeper fix; tracked separately.)
    shadow=$(remote_with_env \
        "/home/sibyl/sibyl/.venv/bin/sibyl model list --status shadow_production 2>/dev/null | grep -c '^│'")
    if [ -z "$shadow" ]; then
        record C12 SKIP "$REMOTE_HOST model probe blank (transient?)"
        return
    fi
    # Best-effort annotation only: sample risk-gates N times to surface which
    # layers are screening (persistent across all samples vs flickering). Does
    # NOT gate — a dropped/flaky read just yields no note.
    local i raw nlayers all_names counts persistent flicker risk_note=""
    all_names=""
    for i in $(seq 1 "$C12_RISK_SAMPLES"); do
        [ "$i" -gt 1 ] && sleep "$C12_RISK_SAMPLE_GAP"
        raw=$(remote_portal_get /api/portal/risk-gates)
        nlayers=$(printf '%s' "$raw" | jq -r '.layers | length' 2>/dev/null)
        if [ -z "$nlayers" ] || [ "$nlayers" = "null" ]; then all_names=""; break; fi
        all_names="$all_names$(printf '%s' "$raw" \
            | jq -r '.layers[] | select(.currently_tripped == true) | .name' 2>/dev/null)
"
    done
    if [ -n "$all_names" ]; then
        counts=$(printf '%s' "$all_names" | grep -v '^$' | sort | uniq -c)
        persistent=$(printf '%s\n' "$counts" | awk -v n="$C12_RISK_SAMPLES" '$1 == n {print $2}' | paste -sd ',' -)
        flicker=$(printf '%s\n' "$counts" | awk -v n="$C12_RISK_SAMPLES" '$1 > 0 && $1 < n {print $2}' | paste -sd ',' -)
        [ -n "$persistent" ] && risk_note="$risk_note; screening persistent: $persistent"
        [ -n "$flicker" ] && risk_note="$risk_note; screening flicker: $flicker"
    fi
    if [ "$halts" -eq 0 ] && [ "$shadow" -ge 1 ]; then
        record C12 PASS "0 active halts (KillSwitch latch); ≥1 shadow_production model ($shadow)$risk_note"
    else
        record C12 FAIL "halts=$halts shadow_models=$shadow (need 0 / ≥1)$risk_note"
    fi
}

# ==== ADR-026 v1.1 M-criteria (docs/adr/026-v1.1-readiness.md) ===============
# Same status vocabulary + exit codes as the C-criteria. RED today is the
# honest state: M1 is calendar-gated on the first pre-registered look
# (2026-08-19) and M4 on its n>=100 live window — mirrors ADR-006 C5's soak.

# --- M1: pre-registered decision-look verdict rendered (exit leg 1) ----------
# The authority for what the verdict MEANS is the locked protocol
# (docs/preregistration/2026-08-19-decision-protocol.md §§3-5); this check only
# verifies the artifact exists and was produced by the pre-registered machinery
# (scripts/generate_decision_look.py). Guards: look_date >= 2026-08-19 (first
# authorized look) and generated_at >= look_date (§1 look-cutoff: the artifact
# is generated AFTER the look date's accrual — a July dry-run stamped with an
# August look_date can never green-stamp this gate).
check_m1() {
    if [ "$USE_REMOTE" = 0 ]; then
        record M1 SKIP "decision-look artifact check skipped (--no-remote)"
        return
    fi
    local latest blob verdict look_date gen_date fam
    latest=$(remote_with_env \
        "ls -1 $REMOTE_REPO/data/research/decision_look_*.json 2>/dev/null | sort | tail -1")
    if [ -z "$latest" ]; then
        record M1 FAIL "no decision-look artifact on $REMOTE_HOST ($REMOTE_REPO/data/research/decision_look_*.json) — first pre-registered look 2026-08-19"
        return
    fi
    blob=$(remote_with_env "cat '$latest'")
    # The artifact EXISTS (we listed it), so an unparseable blob is a corrupt
    # release-gate input — FAIL, never SKIP. SKIP is reserved for "couldn't
    # reach gmk" (--no-remote / empty listing above); a SKIP here would drop
    # out of the exit-code tally and let a corrupt artifact green-stamp v1.1.
    if ! printf '%s' "$blob" | jq -e . >/dev/null 2>&1; then
        record M1 FAIL "artifact $latest is not valid JSON — corrupt/truncated"
        return
    fi
    verdict=$(printf '%s' "$blob" | jq -r '.verdict // empty' 2>/dev/null)
    look_date=$(printf '%s' "$blob" | jq -r '.look_date // empty' 2>/dev/null | cut -c1-10)
    gen_date=$(printf '%s' "$blob" | jq -r '.generated_at // empty' 2>/dev/null | cut -c1-10)
    fam=$(printf '%s' "$blob" | jq -r '.m_family_a // 0' 2>/dev/null)
    case "$verdict" in
        VALIDATED|FALSIFIED|CONTINUATION) : ;;
        "") record M1 FAIL "artifact $latest has no verdict field — not a rendered §5 look"; return ;;
        *)  record M1 FAIL "artifact $latest has unknown verdict '$verdict' (not a §5 branch)"; return ;;
    esac
    # look_date drives the calendar gate — a malformed value must FAIL, not
    # coerce into a lexicographic comparison with an undefined result. Both
    # dates are cut to YYYY-MM-DD (above) so a same-day generated_at carrying a
    # time component is not mis-ordered before the date-only look_date.
    if ! printf '%s' "$look_date" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'; then
        record M1 FAIL "artifact look_date='$look_date' is not YYYY-MM-DD — cannot verify the look date"
    elif [[ "$look_date" < "2026-08-19" ]]; then
        record M1 FAIL "artifact look_date=$look_date predates the first authorized look (2026-08-19)"
    elif [ -z "$gen_date" ]; then
        record M1 FAIL "artifact has no generated_at — cannot verify it is not a pre-look dry-run (§1 look-cutoff)"
    elif [[ "$gen_date" < "$look_date" ]]; then
        record M1 FAIL "artifact generated $gen_date BEFORE its look date $look_date (pre-look dry-run; §1 look-cutoff)"
    elif [ "${fam:-0}" -lt 1 ]; then
        record M1 FAIL "artifact has empty Family A (m_family_a=$fam) — no series was actually judged"
    else
        record M1 PASS "look $look_date verdict=$verdict (m_family_a=$fam, generated $gen_date) — an honest §5 verdict; CONTINUATION qualifies (ADR-026 clarification 1)"
    fi
}

# --- M2: verdict-family series non-starved -----------------------------------
# Floor = 30 daily rows (protocol §4 evaluability / ADR-023 invariant 5).
# PASS needs control_1n >= 30 AND >=1 non-control member >= 30 — the minimum
# for ANY evaluable paired test; detail reports full family accrual.
check_m2() {
    if [ "$USE_REMOTE" = 0 ]; then
        record M2 SKIP "sleeve-returns accrual check skipped (--no-remote)"
        return
    fi
    local listing dir ctl members ready
    dir="$REMOTE_REPO/data/research/options_sleeve_returns"
    listing=$(remote_with_env \
        "cd '$dir' 2>/dev/null && for f in *.jsonl; do [ -f \"\$f\" ] && printf '%s %s\n' \"\$f\" \"\$(grep -c . \"\$f\")\"; done")
    if [ -z "$listing" ]; then
        record M2 SKIP "$REMOTE_HOST returns dir unreadable/empty ($dir)"
        return
    fi
    # RESERVED names (sleeves/manifest.py) are comparators, never Family-A
    # members — excluding them means a long benchmark_putwrite history can't
    # satisfy the ">=1 member at floor" clause on its own.
    # WHY THE SUCCESSOR IS NOT SELECTED HERE YET.
    #
    # Wave 3's control_1n is frozen at 6 rows and cannot recover (its
    # date-INTERSECTION semantics froze when one member's NAV went non-positive
    # on 2026-07-16), so §9 amendment #1 (2026-08-16) authorized a Wave-3b
    # successor whose control writes a DISTINCT file. M2 will eventually have to
    # read that file, or it would sit at 6/30 forever while a healthy successor
    # accrued beside it.
    #
    # An earlier revision of this check selected the successor by FILE
    # PRESENCE. A 7-leg panel review (#1871) proved, by running this scorecard
    # against a stubbed listing, that presence-selection is both forgeable and
    # a regression:
    #   * 30 arbitrary lines in control_1n_w3b.jsonl plus ANY invented member
    #     filename produced M2 PASS — the member never had to be a real arm.
    #   * `[ -n "$w3b" ]` is TRUE for the string "0" and the remote loop does
    #     emit zero-count files, so a 0-row successor SUPPRESSED a Wave-3
    #     control that would otherwise have passed — strictly worse than the
    #     bug the re-point set out to fix.
    #
    # The correct selector is a FILED CAMPAIGN RECORD (frozen membership +
    # first look date), which is what §9 amendment #2 creates — and that
    # amendment is blocked on having a producer that trades at all (see
    # docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md: 9 of 11
    # arms have never placed an order). Selecting a campaign that cannot yet
    # exist buys nothing and carries a forgeable green, so the selector lands
    # WITH the amendment, validated against the roster it freezes.
    #
    # What IS fixed here: control_1n_w3b is excluded from the member count. A
    # control is a yardstick, never a Family-A member, and counting it as one
    # would let the control satisfy M2's own ">=1 member" clause by itself.
    # M2 reads Wave 3's control. The successor's control is deliberately NOT
    # selected here yet — see the note below.
    ctl=$(printf '%s\n' "$listing" | awk '$1 == "control_1n.jsonl" {print $2}')
    members=$(printf '%s\n' "$listing" \
        | grep -Evc '^(control_1n|control_1n_w3b|benchmark_putwrite)\.jsonl ')
    ready=$(printf '%s\n' "$listing" \
        | awk '$1 != "control_1n.jsonl" && $1 != "control_1n_w3b.jsonl" \
               && $1 != "benchmark_putwrite.jsonl" && $2 >= 30' | grep -c .)
    if [ "${ctl:-0}" -ge 30 ] && [ "$ready" -ge 1 ]; then
        record M2 PASS "wave-3 control_1n=$ctl rows; $ready/$members member series at the 30-row floor"
    else
        record M2 FAIL "accruing on wave-3 (control_1n, FROZEN): control=${ctl:-0}/30 rows; members at floor: $ready/$members"
    fi
}

# --- M3: DSR n_trials is the cumulative append-only counter -------------------
# The Gate-2 DSR must deflate by the global PG strategy_trials count (migration
# 051; counted at registration, never decremented), not the active-challenger
# roster. Repo-side invariant greps — cited code: strategy_trials.py::
# current_n_trials -> strategy_tournament.py::global_deflated_sharpe ->
# generate_decision_look.py. Works under --no-remote.
check_m3() {
    local missing=""
    [ -f migrations/versions/051_strategy_trials.py ] || missing="$missing migration-051"
    grep -q 'def current_n_trials' src/sibyl/research/strategy_trials.py 2>/dev/null \
        || missing="$missing strategy_trials.current_n_trials"
    grep -q 'from sibyl.research.strategy_trials import current_n_trials' \
        src/sibyl/research/strategy_tournament.py 2>/dev/null \
        || missing="$missing global_deflated_sharpe-wiring"
    grep -q 'strategy_trials' scripts/generate_decision_look.py 2>/dev/null \
        || missing="$missing decision-look-threading"
    if [ -z "$missing" ]; then
        record M3 PASS "cumulative n_trials wired: migration 051 + current_n_trials -> global_deflated_sharpe -> generate_decision_look"
    else
        record M3 FAIL "cumulative n_trials chain broken:$missing"
    fi
}

# --- M4: merit-based auto-promotion validated end-to-end (exit leg 2) ---------
# Runs the runbook §1 invocation READ-ONLY (no --json, so the watch timer's
# sidecar is never clobbered). Either-clause (ADR-026 clarification 2):
# mlb_20260712 look-1 PASS, or M4_BASELINE=forward for a subsequent
# gate-passing promotion under the ADR-025 §4 forward gate.
# The promotion-provenance half (auto-promoted by the sports_promotion gate,
# not hand-forced) is operator judgment -> printed as a MANUAL marker.
#
# NO MODEL IN PRODUCTION is a known state, not an infrastructure fault. Without
# --candidate the script resolves the registry's production model, and with none it
# exits 1 printing exactly this line, on STDERR
# (check_mlb_live_secondary._resolve_candidate). ADR-026 counts even INSUFFICIENT_N /
# ACCUMULATING as "pending, not met" (FAIL), and a revoked candidate (ADR-025 §4
# codification, item 3: "production falls back to the market-follower baseline")
# leaves M4 further from met.
# run_remote discards stderr, so the script's command alone has its stderr captured
# to a remote temp file, then printed AFTER its stdout with every line tagged
# M4_STDERR_TAG. A tagged line can never match the VERDICT parser, so VERDICT is
# read from the script's STDOUT only, and the no-production match is against the
# exact TAGGED line. The temp file can hold a secret (a DB traceback can print its
# DSN), so a trap removes it on EXIT and on HUP/INT/TERM too: a hung-up ssh skips
# the plain rm at the end. The trap is set BEFORE mktemp, so no signal can land
# between the file's creation and its trap (an early `rm -f ""` is harmless). The env-sourcing link keeps its own 2>/dev/null, so a
# broken env file cannot print its lines into $out. $out is only PARSED (a VERDICT
# line, this exact line), never echoed into a reason. The LAST stdout VERDICT line
# is the verdict.
M4_NO_PRODUCTION="no production model in registry for domain=mlb"
M4_STDERR_TAG="STDERR: "
M4_BASELINE="${M4_BASELINE:-market}"
check_m4() {
    if [ "$USE_REMOTE" = 0 ]; then
        record M4 SKIP "live-secondary check skipped (--no-remote)"
        return
    fi
    local cmd out verdict manual
    manual="MANUAL: attest promotion provenance (sports_promotion.promoted journal / registry history)"
    case "$M4_BASELINE" in
        market)  cmd="cd $REMOTE_REPO && .venv/bin/python scripts/check_mlb_live_secondary.py --baseline market --n-target 100 --tolerance 0.01 --brier-ceiling 0.25" ;;
        forward) cmd="cd $REMOTE_REPO && .venv/bin/python scripts/check_mlb_live_secondary.py --baseline forward" ;;
        *) record M4 SKIP "unknown M4_BASELINE='$M4_BASELINE' (market|forward)"; return ;;
    esac
    out=$(remote_with_env "trap 'rm -f \"\$e\"' EXIT HUP INT TERM; e=\$(mktemp) || exit 1; ($cmd) 2>\"\$e\"; sed 's/^/$M4_STDERR_TAG/' \"\$e\"; rm -f \"\$e\"")
    verdict=$(printf '%s\n' "$out" | sed -n 's/^[[:space:]]*VERDICT: //p' | tail -1)
    case "$verdict" in
        PASS)
            record M4 PASS "live-secondary VERDICT: PASS (baseline=$M4_BASELINE) — exit leg 2 satisfied; $manual" ;;
        FAIL)
            record M4 FAIL "live-secondary VERDICT: FAIL (baseline=$M4_BASELINE) — pre-declared action: revoke; criterion needs the NEXT gate-passing promotion (ADR-025 §4 forward gate; M4_BASELINE=forward)" ;;
        INSUFFICIENT_N|ACCUMULATING)
            record M4 FAIL "pending: VERDICT: $verdict (baseline=$M4_BASELINE) — live window still accruing (runbook §1: expected late Jul–Aug)" ;;
        "")
            if printf '%s\n' "$out" | grep -qxF "$M4_STDERR_TAG$M4_NO_PRODUCTION"; then
                record M4 FAIL "no MLB model in production (baseline=$M4_BASELINE; check_mlb_live_secondary: '$M4_NO_PRODUCTION') — M4 needs the NEXT gate-passing promotion to PASS its live check; once one exists, run with M4_BASELINE=forward (ADR-025 §4 forward gate)"
            else
                record M4 SKIP "$REMOTE_HOST check_mlb_live_secondary produced no VERDICT line (ssh/env/DB?)"
            fi ;;
        *)
            # Never the text itself: an unrecognized line is unknown content.
            record M4 SKIP "unrecognized live-secondary verdict (${#verdict} chars, not shown) — cannot map to a gate state" ;;
    esac
}

# --- M5: measurement-health invariants not failing, on the anchored domains ------
# ADR-021 observe-only invariants (cardinality/re-emission/accounting/freshness/
# stale_open) over model_performance_series vs the ledger. Evaluated over the
# ANCHORED domains only: "No M-criterion may be evaluated for a domain until
# that domain's R-criteria pass", and v1.1 needs R1–R4 on at least ONE domain,
# not all of them (ADR-026 amendment §Scope). Binding M5 to the report's
# all-domain headline would make READY need every domain anchored — the
# reading §Scope rejects (tau's clarification of the READY ruling, 2026-09-24).
#
# Per domain: the worst of its series[], coverage[] and bracket_coherence[]
# statuses and `info` for an unscored_ledger_domains[] entry — the fold the
# report's own .status makes (measurement_health.py), restricted to one domain.
# producer_liveness carries no domain and does not gate. No anchored domain →
# VOID. A degraded report (one of its reads failed), an anchored domain with no
# entry, or a status outside pass/info/warn/fail → SKIP: the report cannot
# attest that domain. warn is a non-blocking WARN; only fail FAILs. Every domain
# the report names also gets an uncounted M5/<domain> row, so an unanchored
# domain's failure is listed, never dropped and never gating.
#
# The endpoint takes ~4–5 s to build (measured 2026-09-24T22:37Z). The portal
# helper's 5 s curl limit made M5 a coin-flip SKIP, so it gets 60 s.
M5_TIMEOUT=60

m5_rank() {
    case "$1" in pass) echo 0 ;; info) echo 1 ;; warn) echo 2 ;; fail) echo 3 ;; *) echo -1 ;; esac
}
m5_status() {
    case "$1" in pass|info) echo PASS ;; warn) echo WARN ;; fail) echo FAIL ;; *) echo SKIP ;; esac
}

check_m5() {
    local raw="" lines kind d s top="" degraded="" domains=() v cur a worst=-1 wname="" r
    local parts="" missing="" unknown="" found
    # With no anchored domain M5 is VOID whether or not gmk is reachable (as
    # M1/M2/M4 are under --no-remote): the fetch below only feeds its diagnostic.
    [ "$USE_REMOTE" = 1 ] && raw=$(remote_portal_get /api/portal/measurement-health "$M5_TIMEOUT")
    lines=$(printf '%s' "$raw" | jq -r '
        (.report // .) as $r
        | if ($r | type) != "object" or ($r.status | type) != "string" then empty else
            "top\t\($r.status)\t\($r.degraded == true)",
            ( [($r.series // [])[], ($r.coverage // [])[], ($r.bracket_coherence // [])[]][]
              | "entry\t\(.domain // "?")\t\(.status // "?")" ),
            ( ($r.unscored_ledger_domains // [])[] | "entry\t\(.domain // "?")\tinfo" )
          end' 2>/dev/null)
    while IFS=$'\t' read -r kind d s; do
        case "$kind" in
            top) top="$d"; degraded="$s" ;;
            entry)
                d=$(printf '%s' "$d" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9_' '_')
                v="M5W_$d"; cur="${!v:-}"
                found=0; for a in ${domains[@]+"${domains[@]}"}; do [ "$a" = "$d" ] && found=1; done
                [ "$found" = 1 ] || domains+=("$d")
                if [ "$(m5_rank "$s")" -lt 0 ]; then
                    printf -v "$v" '%s' "?$s"          # an unknown status sticks
                elif [ -z "$cur" ] || { [ "${cur#\?}" = "$cur" ] && [ "$(m5_rank "$s")" -gt "$(m5_rank "$cur")" ]; }; then
                    printf -v "$v" '%s' "$s"
                fi
                ;;
        esac
    done <<<"$lines"
    if [ "${#ANCHORED[@]}" -eq 0 ]; then
        if [ "$USE_REMOTE" = 0 ]; then
            r="SKIP — measurement-health check skipped (--no-remote)"
        elif [ -n "$top" ]; then
            r="$(m5_status "$top") — all-domain headline status=$top"
        else
            r="SKIP — $REMOTE_HOST measurement-health unreachable/unparseable"
        fi
        record M5 VOID "no anchored domain — M5 is evaluated over the anchored domains only (ADR-026 §Scope). Diagnostic only, not a verdict: $r"
        M_VOIDS+=("M5 VOID: no anchored domain")
    elif [ "$USE_REMOTE" = 0 ]; then
        record M5 SKIP "measurement-health check skipped (--no-remote)"
    elif [ -z "$top" ]; then
        record M5 SKIP "$REMOTE_HOST measurement-health unreachable/unparseable"
    else
        for a in "${ANCHORED[@]}"; do
            v="M5W_$a"; s="${!v:-}"
            if [ -z "$s" ]; then missing="$missing${missing:+, }$a"; continue; fi
            if [ "${s#\?}" != "$s" ]; then unknown="$unknown${unknown:+, }$a=${s#\?}"; continue; fi
            parts="$parts${parts:+, }$a=$s"
            [ "$(m5_rank "$s")" -gt "$worst" ] && { worst=$(m5_rank "$s"); wname="$s"; }
        done
        if [ "$degraded" = true ]; then
            record M5 SKIP "measurement-health report is degraded (a read failed) — it cannot attest the anchored domains (${ANCHORED[*]})"
        elif [ -n "$missing" ]; then
            record M5 SKIP "no measurement-health entry for anchored domain(s): $missing — nothing attests them"
        elif [ -n "$unknown" ]; then
            record M5 SKIP "unrecognised measurement-health status on anchored domain(s): $unknown"
        else
            case "$wname" in
                fail) record M5 FAIL "anchored domains: $parts — a verdict on a series failing its own accounting is not honest" ;;
                warn) record M5 WARN "anchored domains: $parts (non-blocking; inspect /api/portal/measurement-health)" ;;
                *)    record M5 PASS "anchored domains: $parts (no failing invariant)" ;;
            esac
        fi
    fi
    for d in ${domains[@]+"${domains[@]}"}; do
        v="M5W_$d"; s="${!v:-}"; s="${s#\?}"
        if domain_anchored "$d"; then
            record "M5/$d" "$(m5_status "$s")" "measured $s — aggregated into M5"
        else
            v="RBLOCK_$d"
            record "M5/$d" VOID "measured $s — not gating: $d is not anchored (${!v:-no R-criteria for it})"
        fi
    done
}

# --- M6: CHANGELOG + version/tag discipline for 1.1.0 --------------------------
# Mirrors C1+C6 for the 1.1.0 cut: pre-cut '[Unreleased]' non-empty and <=1
# '## [1.1.0]' heading (release.sh preconditions); post-cut the dated heading.
# Version half follows C1's convention (-dev WARNs pre-cut, strict at --at-cut).
check_m6() {
    local headings dated unrel ver tag cl_ok cl_detail
    headings=$(grep -c '^## \[1\.1\.0\]' CHANGELOG.md)
    dated=$(grep -cE '^## \[1\.1\.0\] — 20[0-9]{2}-' CHANGELOG.md)
    unrel=$(awk '/^## \[Unreleased\]/{f=1; next} /^## \[/{f=0} f' CHANGELOG.md \
        | grep -cEv '^[[:space:]]*$|^-+$')
    if [ "${dated:-0}" -ge 1 ]; then
        cl_ok=1; cl_detail="dated [1.1.0] entry present (post-cut form)"
    elif [ "${headings:-0}" -gt 1 ]; then
        cl_ok=0; cl_detail="$headings '## [1.1.0]' headings — release.sh promote/extract would corrupt (dedupe first)"
    elif [ "${unrel:-0}" -gt 0 ]; then
        cl_ok=1; cl_detail="[Unreleased] non-empty ($unrel content lines); ≤1 [1.1.0] heading (release.sh-safe)"
    else
        cl_ok=0; cl_detail="[Unreleased] empty — release.sh refuses to promote it"
    fi
    ver=$(awk -F'"' '/^version = /{print $2; exit}' pyproject.toml)
    tag=$(git describe --tags --abbrev=0 2>/dev/null || echo ""); tag="${tag#v}"
    if [ "$cl_ok" = 0 ]; then
        record M6 FAIL "$cl_detail"
    elif [ "$ver" = "1.1.0" ] && [ "$tag" = "1.1.0" ]; then
        record M6 PASS "$cl_detail; pyproject 1.1.0 == tag v1.1.0"
    elif [ "$AT_CUT" = 1 ]; then
        record M6 FAIL "$cl_detail; pyproject $ver vs tag v$tag (strict --at-cut; release.sh bumps to 1.1.0)"
    else
        case "$ver" in
            *-dev) record M6 WARN "$cl_detail; pyproject $ver (satisfied at cut by release.sh, RELEASE.md §6)" ;;
            *)     record M6 FAIL "$cl_detail; pyproject $ver != 1.1.0 and not a -dev version" ;;
        esac
    fi
}

# --- M7: v1.0 invariant gates re-verified (C8/C10/C11) -------------------------
# ADR-006's invariant class only — the v1.0 soak/debt criteria (C2-C5) were
# release-scoped and C12's product evidence is superseded by M1/M4. Rows print
# under their C-labels (same checks, zero drift between the two scorecards).
check_m7() {
    check_c8
    check_c10
    check_c11
}

# --- M8: C8 waiver revisit disposition recorded --------------------------------
# TODOS.md granted the v1.0 waiver "Re-visit at v1.1". Either protection is now
# enabled (waiver struck) or a dated v1.1 disposition block exists. An
# undocumented rollover breaks the waiver's own terms.
check_m8() {
    if gh api "repos/$REPO/branches/main/protection" >/dev/null 2>&1; then
        record M8 PASS "branch protection enabled on main (waiver struck)"
    elif grep -q 'ADR-006 §C8 waiver — v1.1 revisit' TODOS.md; then
        record M8 PASS "v1.1 revisit disposition documented in TODOS.md (§C8 waiver block)"
    else
        record M8 FAIL "TODOS.md:C8 waiver says 'Re-visit at v1.1' — no disposition yet (enable protection, or append an 'ADR-006 §C8 waiver — v1.1 revisit' block)"
    fi
}

# --- M9: ADR-026 accepted -------------------------------------------------------
check_m9() {
    if grep -qE '^\*\*Status:\*\* (Accepted|Met)' docs/adr/026-v1.1-readiness.md 2>/dev/null; then
        record M9 PASS "ADR-026 status: $(grep -m1 -oE '^\*\*Status:\*\* \w+' docs/adr/026-v1.1-readiness.md | awk '{print $2}')"
    else
        record M9 FAIL "ADR-026 status line not Accepted/Met (accept — with the re-deferral table — before the cut)"
    fi
}

# ==== ADR-026 R-criteria: reality-contact preconditions =======================
# Amendment 2026-09-17 (R2 redefined 2026-09-23, #2317). v1.1 needs R1–R4 on AT
# LEAST ONE domain, "with every other domain explicitly reported NOT
# INSTRUMENTED rather than silently counted". The per-domain rows below are
# inputs to ANCHOR; print_scorecard does not tally them (see the header).
#
# Weather first (the ADR's recommended first domain), then cli/__init__.py's
# VALID_DOMAINS, then `options`: the Family-A sleeves M1–M3 measure
# (scripts/generate_decision_look.py scores rows with domain == "options"). It is
# not a ledger domain, but it is the domain those M-rows are bound to, so its R
# status has to be on the card.
R_DOMAINS=(weather nfl crypto economics mlb nhl equities futures options)

# Per-(criterion, domain) status + detail, kept in plain variables (no
# associative arrays) and recorded in domain order by emit_r_rows.
r_put() { printf -v "RSTAT_${1}_${2}" '%s' "$3"; printf -v "RDETAIL_${1}_${2}" '%s' "$4"; }
r_get() { local v="RSTAT_${1}_${2}"; printf '%s' "${!v:-}"; }
r_detail() { local v="RDETAIL_${1}_${2}"; printf '%s' "${!v:-}"; }

# --- R1: independent determination of record (coverage + staleness) -----------
# The ADR names a `sibyl doctor` probe; none exists (no doctor probe reads
# venue_determination, checked 2026-09-24). The instrument that measures
# coverage is ADR-031's scripts/check_determination_agreement.py, run here on
# gmk, read-only, for every domain. R1 reads ONLY the report's row count,
# state_counts and capture age — never its verdict, which also judges agreement
# (R2's business).
#
# Uncovered = settled rows with NO usable determination: the four missing:*
# states plus inherited_but_unverifiable. unreadable_verdict,
# captures_contradict and our_outcome_is_null HAVE a determination; they are
# R2's to judge, never R1's. The five names are identical in gmk's deployed copy
# (ae456b1ca) and on main.
#
# Threshold: 100% of the settled rows in the window (operator decision
# 2026-09-24; the ADR states none). Below it — or with no settled rows at all —
# the domain is NOT INSTRUMENTED (ADR-026 R1). A fully covered domain whose
# newest usable capture is stale or of unmeasurable age FAILs: the instrument
# exists, but the capture path cannot be shown alive.
R1_UNCOVERED_STATES='["missing:no_capture","missing:fetch_error","missing:unverifiable_attachment","missing:venue_reported_no_verdict","inherited_but_unverifiable"]'
# Every row state the agreement check can emit — its _FAILING_STATES plus the two
# passing ones (agree, inherited_from_venue); a test pins this equal to the
# check's own constants. The uncovered names above are read with `// 0` (the
# check's Counter omits zero states), so a state it RENAMED would silently count
# as covered: a key outside this vocabulary is an unknown shape and FAILs, and
# the counts must sum to expected_rows (#2327 round 1).
R1_KNOWN_STATES='["agree","mismatch","missing:no_capture","missing:fetch_error","missing:unverifiable_attachment","missing:venue_reported_no_verdict","unreadable_verdict","captures_contradict","our_outcome_is_null","inherited_from_venue","inherited_but_unverifiable","inherited_but_disagrees"]'
R1_WINDOW_HOURS=720            # R2's window: the 30 days before the look
R1_MAX_CAPTURE_AGE_HOURS=48    # the agreement script's own freshness limit
R1_THRESHOLD_NOTE="threshold 100% of settled rows — ADR-026 R1, operator decision 2026-09-24"

# The probe runs remotely as `bash -s`, one compact JSON line per domain. The
# report goes out through fd 3 so the script's human-readable rendering (fd 1)
# can be discarded without a temp file; stdin is /dev/null so the child can
# never read the rest of this script off bash's stdin. The first positional
# argument is a label only (a test stub keys on it).
r1_probe_script() {
    cat <<'PROBE'
shift
repo=$1 hours=$2
shift 2
set -a; . /etc/sibyl/env 2>/dev/null; set +a
cd "$repo" || exit 0
for d in "$@"; do
    PGOPTIONS='-c default_transaction_read_only=on' .venv/bin/python \
        scripts/check_determination_agreement.py --domain "$d" --since-hours "$hours" \
        --json /dev/fd/3 3>&1 </dev/null >/dev/null 2>&1 \
    | .venv/bin/python -c '
import json, sys
domain = sys.argv[1]
try:
    report = json.load(sys.stdin)
except ValueError as exc:
    print(json.dumps({"domain": domain, "error": "no JSON report (%s)" % exc}))
    raise SystemExit(0)
keep = ("expected_rows", "state_counts", "capture_age_hours", "capture_age_unmeasurable")
print(json.dumps(dict({k: report.get(k) for k in keep}, domain=domain)))
' "$d"
done
PROBE
}

# Classify one domain's probe line (compact JSON, or empty) into R1.
r1_classify() {
    local d="$1" line="$2" err fields expected uncovered age stale total unknown covered
    if [ -z "$line" ]; then
        r_put R1 "$d" FAIL "determination-coverage probe returned no result for $d (it answered for other domains)"
        return
    fi
    err=$(printf '%s' "$line" | jq -r '.error // empty' 2>/dev/null)
    if [ -n "$err" ]; then
        r_put R1 "$d" FAIL "check_determination_agreement.py wrote no report for $d: $err"
        return
    fi
    # The unknown-key list goes LAST: tab is IFS whitespace, so an empty field
    # anywhere but the end would shift every field after it.
    fields=$(printf '%s' "$line" | jq -r --argjson s "$R1_UNCOVERED_STATES" \
        --argjson known "$R1_KNOWN_STATES" --argjson lim "$R1_MAX_CAPTURE_AGE_HOURS" '
        if (.expected_rows | type) != "number" or (.state_counts | type) != "object"
           or ([.state_counts[] | select(type != "number" or . < 0 or . != floor)] | length) > 0
        then "bad"
        else [ .expected_rows,
               ([ $s[] as $k | (.state_counts[$k] // 0) ] | add),
               (if .capture_age_unmeasurable == true or (.capture_age_hours | type) != "number"
                then "unmeasurable"
                elif .capture_age_hours < 0 then "negative"
                else (.capture_age_hours * 10 | round / 10 | tostring) end),
               (if (.capture_age_hours | type) == "number" and .capture_age_hours > $lim
                then "stale" else "fresh" end),
               ([.state_counts[]] | add // 0),
               ([.state_counts | keys[] | select(. as $k | $known | index($k) | not)] | join(","))
             ] | @tsv end' 2>/dev/null)
    IFS=$'\t' read -r expected uncovered age stale total unknown <<<"$fields"
    if ! [[ "$expected" =~ ^[0-9]+$ && "$uncovered" =~ ^[0-9]+$ && "$total" =~ ^[0-9]+$ ]]; then
        r_put R1 "$d" FAIL "unparseable determination-coverage report for $d — a reachable instrument answering in an unknown shape is a broken gate input"
        return
    fi
    if [ -n "$unknown" ]; then
        r_put R1 "$d" FAIL "unknown shape: state_counts key(s) outside the agreement check's state vocabulary: $unknown — a renamed state would otherwise count as covered"
        return
    fi
    if [ "$total" -ne "$expected" ]; then
        r_put R1 "$d" FAIL "state_counts do not reconcile: they sum to $total, but $expected settled rows were checked — the report is not the shape R1 assumes"
        return
    fi
    covered=$((expected - uncovered))
    if [ "$expected" -eq 0 ]; then
        r_put R1 "$d" "NOT INSTRUMENTED" "0 settled non-backtest rows in the ${R1_WINDOW_HOURS}h window — no determination coverage to measure ($R1_THRESHOLD_NOTE)"
    elif [ "$uncovered" -gt 0 ]; then
        r_put R1 "$d" "NOT INSTRUMENTED" "below coverage: $covered/$expected settled rows (${R1_WINDOW_HOURS}h window) carry a usable venue determination ($R1_THRESHOLD_NOTE)"
    elif [ "$age" = unmeasurable ]; then
        r_put R1 "$d" FAIL "coverage $expected/$expected, but the newest usable capture's age is unmeasurable — the capture path cannot be shown alive"
    elif [ "$age" = negative ]; then
        r_put R1 "$d" FAIL "coverage $expected/$expected, but the newest usable capture is dated in the future (negative age: clock skew) — its age is unmeasurable, not fresh"
    elif [ "$stale" = stale ]; then
        r_put R1 "$d" FAIL "coverage $expected/$expected, but the newest usable capture is ${age}h old (limit ${R1_MAX_CAPTURE_AGE_HOURS}h) — the capture path may be dead"
    else
        r_put R1 "$d" PASS "$expected/$expected settled rows (${R1_WINDOW_HOURS}h window, quarantined included) carry a usable venue determination ($R1_THRESHOLD_NOTE); newest usable capture ${age}h old (≤${R1_MAX_CAPTURE_AGE_HOURS}h)"
    fi
}

check_r1() {
    local d out line
    if [ "$USE_REMOTE" = 0 ]; then
        for d in "${R_DOMAINS[@]}"; do
            r_put R1 "$d" SKIP "determination-coverage probe skipped (--no-remote)"
        done
        return
    fi
    out=$(r1_probe_script \
        | run_remote "bash -s -- r1-coverage $REMOTE_REPO $R1_WINDOW_HOURS ${R_DOMAINS[*]}")
    if [ -z "$out" ]; then
        for d in "${R_DOMAINS[@]}"; do
            r_put R1 "$d" SKIP "$REMOTE_HOST determination-coverage probe produced no output (ssh/env/venv?)"
        done
        return
    fi
    for d in "${R_DOMAINS[@]}"; do
        line=$(printf '%s\n' "$out" \
            | jq -c -R --arg d "$d" 'fromjson? | select(type == "object" and .domain == $d)' 2>/dev/null \
            | tail -1)
        r1_classify "$d" "$line"
    done
}

# --- R2: settled-outcome provenance (weather) ---------------------------------
# Runs docs/adr/026-r2-weather.sql EXACTLY as committed: HEAD's blob is piped
# to psql byte for byte. The client flags added to the file's own run line
# change only the output format: -X (no psqlrc), -q (no command tags), --csv.
# Every result set is then read by COLUMN NAME, never by position or by
# settle_reason literal, so a new inherited settle reason (#2326) cannot
# silently change what is counted.
#
# Pass rules, verbatim from the amendment: R2 passes only if R2a and R2b pass
# over at least 60 fully settled events spread across at least 7 settle dates,
# and R2c passes or is not applicable. A smaller population is INSUFFICIENT —
# never PASS; it prints FAIL, as M4 prints INSUFFICIENT_N. R2d gates the
# domain's scalar metrics, not R2: it gets its own row (R2d/weather) and is
# never an input to ANCHOR.
R2_SQL="docs/adr/026-r2-weather.sql"
# ONE definition of the R2 psql command (RSI PR-3b): the weekly weather round runs the
# same committed SQL through this same command on gmk (sibyl.research.weather_r2), so
# the scorecard's R2/weather and the promotion gate's G6 read one instrument, never a
# second copy. The file is one line; command substitution drops its newline. A missing
# file leaves R2_PSQL empty, which check_r2 refuses.
R2_PSQL="$(cat scripts/r2_weather_psql.cmd 2>/dev/null || true)"
R2_MIN_EVENTS=60
R2_MIN_DATES=7
R2D_MIN_EVENTS=60

# CSV → key=value lines. A result set is identified by its column names
# (fully_settled_events → floor, inherited_rows → R2a, our_yes → R2b,
# derived_rows → R2c, events_with_venue_scalar → R2d); a data row must carry
# its section's label in column `c`. R2b is folded here into event totals.
r2_parse_csv() {
    awk -F, '
        { sub(/\r$/, "") }
        $0 == "look_utc,window_start_utc" { if ((getline line) > 0) { split(line, a, ","); print "look=" a[1] } ; next }
        $1 == "c" {
            sec = ""; split("", idx); ncol = NF
            for (i = 1; i <= NF; i++) { idx[$i] = i; name[i] = $i }
            if ("fully_settled_events" in idx) sec = "floor"
            else if ("inherited_rows" in idx) sec = "R2a"
            else if ("our_yes" in idx) sec = "R2b"
            else if ("derived_rows" in idx) sec = "R2c"
            else if ("events_with_venue_scalar" in idx) sec = "R2d"
            if (sec != "") {
                hdr[sec]++
                if (sec == "R2b" && !(("our_yes" in idx) && ("venue_yes" in idx) && ("events" in idx))) r2b_bad = 1
            }
            next
        }
        sec != "" && $1 == sec {
            rows[sec]++
            if (sec == "R2b") {
                our = $(idx["our_yes"]); ven = $(idx["venue_yes"]); n = $(idx["events"])
                if (our !~ /^[0-9]+$/ || ven !~ /^[0-9]+$/ || n !~ /^[0-9]+$/) { r2b_bad = 1; next }
                our += 0; ven += 0; n += 0
                ev += n
                if (our > 1) over += n
                if (ven >= 1 && our == 0) none += n
                if (our > 1 || (ven >= 1 && our != 1)) bad += n
            } else {
                for (i = 2; i <= ncol; i++) print sec "_" name[i] "=" $i
            }
            next
        }
        END {
            for (s in hdr) print "hdr_" s "=" hdr[s]
            for (s in rows) print "rows_" s "=" rows[s]
            print "R2b_events=" ev + 0
            print "R2b_fail_events=" bad + 0
            print "R2b_over_events=" over + 0
            print "R2b_no_yes_events=" none + 0
            print "R2b_bad=" r2b_bad + 0
        }'
}

r2v() { local v="R2V_$1"; printf '%s' "${!v:-}"; }

# Judge the parsed R2 variables (R2V_*) into R2/weather and R2d/weather.
r2_classify() {
    local src="$1" k missing="" fails="" notes="" part
    local ev dates look status
    for k in hdr_floor hdr_R2a hdr_R2b hdr_R2c hdr_R2d rows_floor rows_R2a rows_R2c rows_R2d \
             floor_fully_settled_events floor_settle_dates \
             R2a_inherited_rows R2a_unverifiable R2a_contradicted R2a_unreadable R2a_null_outcome R2a_copy_mismatch \
             R2b_events R2b_fail_events R2b_over_events R2b_no_yes_events \
             R2c_derived_rows R2c_no_usable_capture R2c_contradicted R2c_unreadable R2c_null_outcome R2c_mismatched \
             R2d_events_with_venue_scalar R2d_equal_at_whole_units R2d_no_realized_value R2d_ambiguous; do
        [[ "$(r2v "$k")" =~ ^[0-9]+$ ]] || missing="$missing $k"
    done
    for k in hdr_floor hdr_R2a hdr_R2b hdr_R2c hdr_R2d rows_floor rows_R2a rows_R2c rows_R2d; do
        [ "$(r2v "$k")" = 1 ] || missing="$missing $k(≠1)"
    done
    [ "$(r2v R2b_bad)" = 0 ] || missing="$missing R2b-columns"
    if [ -n "$missing" ]; then
        r_put R2 weather FAIL "R2 output unparseable ($src) — missing/ambiguous:$missing. A reachable instrument answering in an unknown shape is a broken gate input"
        r_put R2d weather VOID "scalar metrics (CRPS) VOID: R2d unmeasurable — the R2 output did not parse"
        return
    fi
    look=$(r2v look); look="${look%%.*}"

    # R2a — every inherited row backed by a usable capture and equal to it.
    part=""
    for k in unverifiable contradicted unreadable null_outcome copy_mismatch; do
        [ "$(r2v "R2a_$k")" -gt 0 ] && part="$part${part:+, }$(r2v "R2a_$k") $k"
    done
    if [ -n "$part" ]; then
        fails="$fails${fails:+; }R2a FAIL: $part of $(r2v R2a_inherited_rows) inherited rows"
    else
        notes="$notes${notes:+; }R2a pass ($(r2v R2a_inherited_rows) inherited rows, 0 unverifiable/contradicted/unreadable/null/copy-mismatch)"
    fi
    # R2b — at most one YES per fully settled event, exactly one wherever the
    # venue's captures show one. It must have judged exactly the events the
    # floor counted: a mismatch (a correction ran between the statements, or an
    # empty R2b result) is not a pass (#2327 round 1).
    if [ "$(r2v R2b_events)" -ne "$(r2v floor_fully_settled_events)" ]; then
        fails="$fails${fails:+; }R2b and floor populations disagree — re-run (R2b judged $(r2v R2b_events) fully settled events, the floor counted $(r2v floor_fully_settled_events))"
    elif [ "$(r2v R2b_fail_events)" -gt 0 ]; then
        fails="$fails${fails:+; }R2b FAIL: $(r2v R2b_fail_events)/$(r2v R2b_events) fully settled events break the partition ($(r2v R2b_over_events) with >1 YES, $(r2v R2b_no_yes_events) with no YES where the venue shows one)"
    else
        notes="$notes${notes:+; }R2b pass ($(r2v R2b_events) events)"
    fi
    # R2c — derived rows: zero tolerance; "could not compare" fails, it does not
    # leave the population. Not applicable to a population with no derived rows.
    if [ "$(r2v R2c_derived_rows)" -eq 0 ]; then
        notes="$notes${notes:+; }R2c not applicable (0 derived rows)"
    else
        part=""
        for k in mismatched no_usable_capture contradicted unreadable null_outcome; do
            [ "$(r2v "R2c_$k")" -gt 0 ] && part="$part${part:+, }$(r2v "R2c_$k") $k"
        done
        if [ -n "$part" ]; then
            fails="$fails${fails:+; }R2c FAIL: $part of $(r2v R2c_derived_rows) derived rows"
        else
            notes="$notes${notes:+; }R2c pass ($(r2v R2c_derived_rows) derived rows)"
        fi
    fi
    ev=$(r2v floor_fully_settled_events); dates=$(r2v floor_settle_dates)
    if [ "$ev" -ge "$R2_MIN_EVENTS" ] && [ "$dates" -ge "$R2_MIN_DATES" ]; then
        notes="$notes${notes:+; }floor $ev fully settled events on $dates settle dates (≥$R2_MIN_EVENTS on ≥$R2_MIN_DATES)"
        status=PASS
    else
        fails="$fails${fails:+; }INSUFFICIENT: $ev fully settled events on $dates settle dates (need ≥$R2_MIN_EVENTS on ≥$R2_MIN_DATES) — INSUFFICIENT is never PASS"
        status=FAIL
    fi
    [ -n "$fails" ] && status=FAIL
    r_put R2 weather "$status" "${fails}${fails:+; }${notes}; look ${look}Z, $src"

    # R2d — our realized scalar vs the venue's, whole °F, one disagreement
    # fails, ≥60 events and none disagreeing to pass; fewer is UNMEASURED.
    local e eq nr amb dis
    e=$(r2v R2d_events_with_venue_scalar); eq=$(r2v R2d_equal_at_whole_units)
    nr=$(r2v R2d_no_realized_value); amb=$(r2v R2d_ambiguous)
    dis=$((e - eq - nr - amb))   # a floor: an event can be both unrealized and ambiguous
    if [ "$dis" -gt 0 ]; then
        r_put R2d weather VOID "scalar metrics (CRPS) VOID — R2d FAIL: $( [ "$nr" -gt 0 ] || [ "$amb" -gt 0 ] && printf 'at least ')$dis of $e events' realized scalar ≠ the venue's at whole °F ($eq equal, $nr without ours, $amb ambiguous). Gates scalar metrics, not R2"
    elif [ "$e" -ge "$R2D_MIN_EVENTS" ] && [ "$eq" -eq "$e" ]; then
        r_put R2d weather PASS "R2d pass: $eq/$e events equal the venue's scalar at whole °F — scalar metrics not voided by R2d. MANUAL: each scalar metric must name the scalar its code reads (ADR-026 R2d clause 2)"
    else
        r_put R2d weather VOID "scalar metrics (CRPS) VOID — R2d UNMEASURED: $eq of $e events equal and comparable, none disagreeing (pass needs ≥$R2D_MIN_EVENTS; $nr without ours, $amb ambiguous). Gates scalar metrics, not R2"
    fi
}

check_r2() {
    local d blob out rc err k v
    for d in "${R_DOMAINS[@]}"; do
        [ "$d" = weather ] && continue
        r_put R2 "$d" "NOT INSTRUMENTED" "no committed R2 measurement for $d ($R2_SQL is weather-only; R2a–R2d each need one)"
    done
    if [ "$USE_REMOTE" = 0 ]; then
        r_put R2 weather SKIP "R2 query skipped (--no-remote)"
        r_put R2d weather SKIP "R2d query skipped (--no-remote)"
        return
    fi
    if [ -z "$R2_PSQL" ]; then
        r_put R2 weather FAIL "scripts/r2_weather_psql.cmd is missing or empty — no R2 command to run"
        r_put R2d weather VOID "scalar metrics (CRPS) VOID: R2d unmeasurable — no R2 command"
        return
    fi
    if ! blob=$(git rev-parse --short "HEAD:$R2_SQL" 2>/dev/null); then
        r_put R2 weather FAIL "$R2_SQL is not in HEAD — the committed R2 measurement is missing"
        r_put R2d weather VOID "scalar metrics (CRPS) VOID: R2d unmeasurable — $R2_SQL is not in HEAD"
        return
    fi
    out=$(git show "HEAD:$R2_SQL" \
        | ssh -o BatchMode=yes -o ConnectTimeout=5 "$REMOTE_HOST" "$R2_PSQL" 2>&1)
    rc=$?
    if [ "$rc" -eq 255 ]; then
        r_put R2 weather SKIP "$REMOTE_HOST unreachable for the R2 query (ssh rc=255)"
        r_put R2d weather SKIP "$REMOTE_HOST unreachable for the R2d query (ssh rc=255)"
        return
    fi
    if [ "$rc" -ne 0 ]; then
        err=$(printf '%s\n' "$out" | grep -m1 -E 'ERROR|FATAL|psql:|Error' | cut -c1-160)
        r_put R2 weather FAIL "R2 query failed on $REMOTE_HOST (rc=$rc): ${err:-no error text}"
        r_put R2d weather VOID "scalar metrics (CRPS) VOID: R2d unmeasurable — the R2 query failed"
        return
    fi
    while IFS='=' read -r k v; do
        [[ "$k" =~ ^[A-Za-z0-9_]+$ ]] && printf -v "R2V_$k" '%s' "$v"
    done < <(printf '%s\n' "$out" | r2_parse_csv)
    r2_classify "$R2_SQL@$blob"
}

# --- R3 / R4: no instrument exists for any domain (checked 2026-09-24) ---------
# R3 (account reconciliation against the venue's own statement): ADR-031 form
# 1.2 is unbuilt. sibyl-positions-reconcile is NOT one: every reconciler copies
# the broker's numbers into both its local and broker columns, so its drift is
# zero by construction, and it never compares fills, cash or realized P&L.
# R4 (settlement-rule branch fixtures through the scorer): no enumerated branch
# list and no fixtures (docs/superpowers/plans/2026-09-17-reality-contact-gates.md
# §1.5 unchecked). When either instrument lands, wire it here — until then the
# rows cannot read PASS by construction, which is the safe direction.
check_r3_r4() {
    local d
    for d in "${R_DOMAINS[@]}"; do
        r_put R3 "$d" "NOT INSTRUMENTED" "no reconciliation of positions/fills/cash/realized P&L against the venue's own statement exists (ADR-031 form 1.2 unbuilt; sibyl-positions-reconcile mirrors the broker into both sides — not R3)"
        r_put R4 "$d" "NOT INSTRUMENTED" "no settlement-rule branch fixtures driven through the scorer exist (reality-contact plan 2026-09-17 §1.5 unchecked; no enumerated rules_primary branch list)"
    done
}

emit_r_rows() {
    local d c
    for d in "${R_DOMAINS[@]}"; do
        for c in R1 R2 R2d R3 R4; do
            [ -n "$(r_get "$c" "$d")" ] && record "$c/$d" "$(r_get "$c" "$d")" "$(r_detail "$c" "$d")"
        done
    done
}

# --- ANCHOR: at least one domain with R1–R4 all PASS ----------------------------
ANCHORED=()
evaluate_anchor() {
    local d c s blockers all_pass only_skip same first i found
    local could=() groups=() members=() summary=""
    ANCHORED=()
    for d in "${R_DOMAINS[@]}"; do
        blockers=""; all_pass=1; only_skip=1; same=1; first=""
        for c in R1 R2 R3 R4; do
            s=$(r_get "$c" "$d"); s="${s:-UNSET}"
            [ -z "$first" ] && first="$s"
            [ "$s" = "$first" ] || same=0
            [ "$s" = PASS ] && continue
            all_pass=0
            [ "$s" = SKIP ] || only_skip=0
            blockers="$blockers${blockers:+, }$c $s"
        done
        if [ "$all_pass" = 1 ]; then
            ANCHORED+=("$d")
            printf -v "RBLOCK_$d" '%s' ""
            continue
        fi
        [ "$same" = 1 ] && blockers="R1–R4 $first"
        printf -v "RBLOCK_$d" '%s' "$blockers"
        [ "$only_skip" = 1 ] && could+=("$d")
        found=""
        for i in "${!groups[@]}"; do
            [ "${groups[$i]}" = "$blockers" ] && { members[i]="${members[i]}, $d"; found=1; break; }
        done
        [ -z "$found" ] && { groups+=("$blockers"); members+=("$d"); }
    done
    for i in "${!groups[@]}"; do
        summary="$summary${summary:+; }${members[i]}: ${groups[i]}"
    done
    if [ "${#ANCHORED[@]}" -gt 0 ]; then
        record ANCHOR PASS "anchored (R1–R4 PASS): ${ANCHORED[*]}${summary:+ — not anchored: $summary}"
    elif [ "${#could[@]}" -gt 0 ]; then
        record ANCHOR SKIP "no domain verified anchored; unverifiable (only SKIPs block): ${could[*]} — $summary"
    else
        record ANCHOR FAIL "no domain has R1–R4 PASS — $summary (v1.1 needs ≥1 anchored domain; ADR-026 amendment 2026-09-17)"
    fi
}

domain_anchored() {
    local a
    for a in ${ANCHORED[@]+"${ANCHORED[@]}"}; do [ "$a" = "$1" ] && return 0; done
    return 1
}

# --- M-rows as consequences ------------------------------------------------------
# The domain each M-criterion's measurement is about. "No M-criterion may be
# evaluated for a domain until that domain's R-criteria pass" (ADR-026
# amendment 2026-09-17) — a criterion is bound when it reads a domain's data.
#   M1/M2 → options: the Family-A decision look (M1) and its sleeve-return
#     series (M2) — generate_decision_look.py scores `domain == "options"` rows
#     only.
#   M4 → mlb: mlb_20260712's live-secondary check (check_mlb_live_secondary.py
#     defaults to --domain mlb and M4 never overrides it).
#   M5 → the anchored domains, evaluated inside check_m5 (see there).
#   M3, M6, M7 (C8/C10/C11), M8, M9 → none: M3 is four code greps and the rest
#     are release hygiene. None reads a domain's data, so they never go VOID
#     and gate as before (tau's adjudication 2026-09-24).
m_bound_domain() {
    case "$1" in
        M1|M2) printf 'options' ;;
        M4) printf 'mlb' ;;
    esac
}

m_unanchored_reason() {
    local v="RBLOCK_$1"
    printf 'bound to %s, which is not anchored (%s)' "$1" "${!v:-R-criteria not evaluated}"
}

M_VOIDS=()
run_m() {
    local id="$1" fn="$2" dom start i why
    dom=$(m_bound_domain "$id")
    start=${#GATES[@]}
    "$fn"
    [ -z "$dom" ] && return
    domain_anchored "$dom" && return
    why=$(m_unanchored_reason "$dom")
    for ((i = start; i < ${#GATES[@]}; i++)); do
        DETAILS[i]="$why — not counted (ADR-026: void, not fail). Diagnostic only, not a verdict: ${STATUSES[i]} — ${DETAILS[i]}"
        STATUSES[i]=VOID
    done
    M_VOIDS+=("$id VOID: $dom not anchored")
}

section() { GATES+=(""); STATUSES+=(""); DETAILS+=("$1"); }

# --- scorecard ---------------------------------------------------------------
# Prints the table and the verdict; returns the exit code. A section line has
# an empty gate. In --v11, per-domain R rows (a "/" in the gate) are ANCHOR's
# inputs and VOID rows are M-tally entries: neither is counted as FAIL/SKIP.
M_SECTION_START=-1
print_scorecard() {
    local i g s fails=0 skips=0 gw=4 sw=5 rule
    local mp=0 mw=0 mf=0 ms=0 mv=0
    rule="──────────────────────────────────────────────────────────────────────"
    for ((i = 0; i < ${#GATES[@]}; i++)); do
        [ -z "${GATES[i]}" ] && continue
        [ "${#GATES[i]}" -gt "$gw" ] && gw=${#GATES[i]}
        [ "${#STATUSES[i]}" -gt "$sw" ] && sw=${#STATUSES[i]}
    done
    echo
    echo "$TITLE — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "$rule"
    for ((i = 0; i < ${#GATES[@]}; i++)); do
        g="${GATES[i]}"; s="${STATUSES[i]}"
        if [ -z "$g" ]; then
            printf '▸ %s\n' "${DETAILS[i]}"
            continue
        fi
        printf "%-${gw}s %-${sw}s %s\n" "$g" "$s" "${DETAILS[i]}"
        case "$g" in */*) continue ;; esac
        if [ "$M_SECTION_START" -ge 0 ] && [ "$i" -ge "$M_SECTION_START" ]; then
            case "$s" in
                PASS) mp=$((mp + 1)) ;; WARN) mw=$((mw + 1)) ;; FAIL) mf=$((mf + 1)) ;;
                SKIP) ms=$((ms + 1)) ;; VOID) mv=$((mv + 1)) ;;
            esac
        fi
        case "$s" in
            FAIL) fails=$((fails + 1)) ;;
            SKIP) skips=$((skips + 1)) ;;
        esac
    done
    echo "$rule"
    if [ "$V11" = 1 ]; then
        echo "R: anchored domains: ${ANCHORED[*]:-none} — v1.1 needs R1–R4 PASS on ≥1 domain (ADR-026 amendment 2026-09-17)"
        echo "M: $mp PASS · $mw WARN · $mf FAIL · $ms SKIP · $mv VOID (VOID = bound to an unanchored domain: listed, never a FAIL, never a PASS)"
    fi
    if [ "$fails" -gt 0 ] || [ "${#M_VOIDS[@]}" -gt 0 ]; then
        local why="$fails gate(s) FAIL, $skips unverifiable"
        if [ "${#M_VOIDS[@]}" -gt 0 ]; then
            local joined="" v
            for v in "${M_VOIDS[@]}"; do joined="$joined${joined:+; }$v"; done
            why="$why, ${#M_VOIDS[@]} M-criteria VOID ($joined) — v1.1 needs all nine M-criteria to pass"
        fi
        echo "VERDICT: NOT READY — $why"
        if [ "${#M_VOIDS[@]}" -gt 0 ]; then
            echo "REMEDY: M1/M2 are bound to options and M4 to mlb (M1 and M4 are the ROADMAP exit legs); counting them on an anchored domain instead requires an ADR-026 amendment (operator decision)"
        fi
        return 1
    elif [ "$skips" -gt 0 ]; then
        echo "VERDICT: INCOMPLETE — no FAILs, but $skips gate(s) unverifiable"
        return 2
    else
        echo "VERDICT: READY — all verifiable gates green"
        return 0
    fi
}

main() {
    if [ "$V11" = 1 ]; then
        section "R — reality-contact preconditions per domain (ADR-026 amendment 2026-09-17; inputs to ANCHOR, not counted themselves)"
        check_r1; check_r2; check_r3_r4
        emit_r_rows
        evaluate_anchor
        section "M — consequences: an M-row bound to an unanchored domain reads VOID (never FAIL, never PASS)"
        M_SECTION_START=${#GATES[@]}
        run_m M1 check_m1; run_m M2 check_m2; run_m M3 check_m3
        run_m M4 check_m4; run_m M5 check_m5; run_m M6 check_m6
        run_m M7 check_m7; run_m M8 check_m8; run_m M9 check_m9
        TITLE="ADR-026 v1.1 readiness scorecard"
    else
        check_c1; check_c2; check_c3; check_c4; check_c5; check_c6
        check_c7; check_c8; check_c9; check_c10; check_c11; check_c12
        TITLE="ADR-006 v1.0 GA readiness scorecard"
    fi
    print_scorecard
}

# Sourcing the file (tests) defines everything above without running a check.
# `return` succeeds only in a sourced file; comparing BASH_SOURCE with $0 is not
# enough, because `bash -c '. script' script` makes the two equal.
if ! (return 0 2>/dev/null); then
    main
    exit $?
fi
