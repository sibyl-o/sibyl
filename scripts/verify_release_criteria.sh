#!/usr/bin/env bash
# ADR-006 v1.0 GA readiness scorecard — runs all 12 C-criteria verification
# checks (docs/adr/006-v1.0-ga-readiness.md) and prints one PASS/FAIL/WARN/SKIP
# row per gate. Read-only w.r.t. the working tree and repo content (C11 runs
# `git fetch` to refresh the remote-tracking ref so it can't green-stamp a
# stale main); no working-tree writes, no temp files.
#
# Usage:
#   scripts/verify_release_criteria.sh [--remote HOST | --no-remote] [--full] [--at-cut]
#   just release-check [flags]
#
# Flags:
#   --remote HOST  host for the production-side checks (default: gmk)
#   --no-remote    skip the gmk-dependent halves (C4 streak, C12) → SKIP rows
#   --full         C11 runs the local integration suite instead of the CI proxy
#   --at-cut       C1 strict (version must equal the tag); default WARNs on -dev
#
# Statuses:
#   PASS — criterion verified green (a documented waiver counts: C8)
#   FAIL — criterion verified red; the cut is blocked
#   WARN — non-blocking caveat (e.g. C1's -dev version before the cut)
#   SKIP — could not verify (remote unreachable / tooling missing / evidence
#          file moved). A SKIP is NEVER treated as a PASS — every unverifiable
#          state resolves to SKIP, never to a vacuous green.
#
# Exit codes: 0 = no FAIL and no SKIP · 1 = at least one FAIL · 2 = no FAILs
# but SKIPs prevented a full verdict.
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
REPO="raold/sibyl"

# Print the header comment block as help (skip only the shebang; stop at the
# first non-comment line).
usage() { awk 'NR<2{next} /^set -uo/{exit} {sub(/^# ?/,""); print}' "$0"; }

while [ $# -gt 0 ]; do
    case "$1" in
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
# wire or lands in argv here.
remote_portal_get() {
    remote_with_env "curl -fsS -m 5 \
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
check_c10() {
    if ! command -v uv >/dev/null 2>&1; then
        record C10 SKIP "uv not available to run the drift check"
        return
    fi
    if uv run python scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard >/dev/null 2>&1; then
        record C10 PASS "no drift between declared OpenAPI spec and live FastAPI app"
    else
        record C10 FAIL "portal API drift (run scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard)"
    fi
}

# --- C11: integration tests pass ---------------------------------------------
check_c11() {
    local sha rc fresh
    if [ "$FULL" = 1 ]; then
        if uv run pytest tests/integration/ -m integration -q; then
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

check_c1; check_c2; check_c3; check_c4; check_c5; check_c6
check_c7; check_c8; check_c9; check_c10; check_c11; check_c12

# --- scorecard ---------------------------------------------------------------
echo
echo "ADR-006 v1.0 GA readiness scorecard — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "──────────────────────────────────────────────────────────────────────"
fails=0
skips=0
i=0
while [ "$i" -lt "${#GATES[@]}" ]; do
    printf '%-4s %-5s %s\n' "${GATES[$i]}" "${STATUSES[$i]}" "${DETAILS[$i]}"
    case "${STATUSES[$i]}" in
        FAIL) fails=$((fails + 1)) ;;
        SKIP) skips=$((skips + 1)) ;;
    esac
    i=$((i + 1))
done
echo "──────────────────────────────────────────────────────────────────────"
if [ "$fails" -gt 0 ]; then
    echo "VERDICT: NOT READY — $fails gate(s) FAIL, $skips unverifiable"
    exit 1
elif [ "$skips" -gt 0 ]; then
    echo "VERDICT: INCOMPLETE — no FAILs, but $skips gate(s) unverifiable"
    exit 2
else
    echo "VERDICT: READY — all verifiable gates green"
    exit 0
fi
