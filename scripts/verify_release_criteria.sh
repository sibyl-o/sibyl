#!/usr/bin/env bash
# ADR-006 v1.0 GA readiness scorecard — runs all 12 C-criteria verification
# checks (docs/adr/006-v1.0-ga-readiness.md) and prints one PASS/FAIL/WARN/SKIP
# row per gate. Strictly read-only and idempotent: no writes, no temp files.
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
#   SKIP — could not verify (remote unreachable / tooling missing). A SKIP is
#          never treated as a PASS.
#
# Exit codes: 0 = no FAIL and no SKIP · 1 = at least one FAIL · 2 = no FAILs
# but SKIPs prevented a full verdict.
#
# Deliberate deviations from the ADR-006 table (2026-06-09, kept in sync with
# the amended table cells in the ADR):
#   C2 — the 2026-05-14 audit summary has no in-file closure annotations, so
#        the mechanical form is: zero open p0-labeled issues AND zero
#        MISSING/PARTIAL P0 rows in docs/audits/2026-05-14/01-postmortem-action-status.md.
#   C3 — the postmortem has no checkbox ledger; mechanical form is: zero
#        MISSING/PARTIAL P1 rows in the same status doc AND zero open
#        '- [ ] **P1-B' boxes in TODOS.md.
#   C4 — the streak half reads /api/portal/v1_release_clock (c4.days/c4.ready),
#        the endpoint built for exactly this gate, instead of the runbook's
#        defunct /opt/sibyl/state path.
#   C6 — pre-cut: '[Unreleased]' non-empty AND at most one '## [1.0.0]' heading
#        (release.sh's own preconditions — a second heading means the promote
#        step would corrupt the file); post-cut the dated heading satisfies it.
#   C7 — the ADR's original grep ('Status: Accepted') never matched the actual
#        markdown ('**Status:** Accepted'); 'Met' also accepted post-cut.
set -uo pipefail

REMOTE_HOST="gmk"
USE_REMOTE=1
FULL=0
AT_CUT=0
REPO="raold/sibyl"

usage() { awk 'NR<3{next} /^set -uo/{exit} {sub(/^# ?/,""); print}' "$0"; }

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

# Portal endpoints require BOTH auth layers even on localhost
# (ops_dashboard two-layer auth): the Bearer middleware
# (SIBYL_DASHBOARD_TOKEN) and require_role's X-API-Key — ANALYST
# (read-only) suffices for every gate this script reads. Both secrets
# live in /etc/sibyl/env; source it ON the remote and send the headers
# from there, so neither crosses the wire or lands in argv here.
remote_portal_get() {
    run_remote "set -a; . /etc/sibyl/env 2>/dev/null; set +a; \
curl -fsS -m 5 -H \"Authorization: Bearer \$SIBYL_DASHBOARD_TOKEN\" \
-H \"X-API-Key: \$SIBYL_DASHBOARD_ANALYST_KEY\" \"localhost:8271$1\""
}

# GNU (linux) or BSD (mac) date → epoch seconds for YYYY-MM-DD.
epoch_of() {
    date -d "$1" +%s 2>/dev/null || date -j -f "%Y-%m-%d" "$1" +%s 2>/dev/null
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
    local open_p0 stale
    open_p0=$(gh issue list -l p0 --state open --json number --jq length 2>/dev/null || echo "?")
    # Status lives in the 3rd markdown column ($4 with the leading empty
    # field) — match only there, so a notes column mentioning "MISSING"
    # doesn't false-positive an otherwise-LANDED row.
    stale=$(awk -F'|' '$2 ~ /^ *\*{0,2}P0-/ && $4 ~ /MISSING|PARTIAL/' "$ledger" 2>/dev/null | grep -c .)
    if [ "$open_p0" = "?" ]; then
        record C2 SKIP "gh issue query failed (offline?)"
    elif [ "$open_p0" -eq 0 ] && [ "${stale:-0}" -eq 0 ]; then
        record C2 PASS "0 open p0-labeled issues; no MISSING/PARTIAL P0 rows in $ledger"
    else
        record C2 FAIL "open p0 issues=$open_p0; stale P0 ledger rows=$stale ($ledger)"
    fi
}

# --- C3: postmortem P1 items closed or explicitly deferred ------------------
check_c3() {
    local ledger="docs/audits/2026-05-14/01-postmortem-action-status.md"
    local stale todos
    stale=$(awk -F'|' '$2 ~ /^ *\*{0,2}P1-/ && $4 ~ /MISSING|PARTIAL/' "$ledger" 2>/dev/null | grep -c .)
    todos=$(grep -cE '^- \[ \] \*\*P1-B' TODOS.md 2>/dev/null)
    if [ "${stale:-0}" -eq 0 ] && [ "${todos:-0}" -eq 0 ]; then
        record C3 PASS "postmortem P1 ledger clean; no open P1-B boxes in TODOS.md"
    else
        record C3 FAIL "MISSING/PARTIAL P1 rows=$stale ($ledger); open P1-B TODOS boxes=$todos"
    fi
}

# --- C4: halt re-trip pattern eliminated ------------------------------------
check_c4() {
    local p1c clock days ready active
    p1c=$(gh api "repos/$REPO/issues?labels=P1-C&state=open" --jq length 2>/dev/null || echo "?")
    if [ "$p1c" = "?" ]; then
        record C4 SKIP "gh P1-C issue query failed"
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
    inc_count=$(gh api "repos/$REPO/issues?state=all&labels=incident-p0,incident-p1&since=${tag_date}T00:00:00Z" \
        --jq length 2>/dev/null || echo "?")
    tag_s=$(epoch_of "$tag_date")
    now_s=$(date +%s)
    days=$(( (now_s - tag_s) / 86400 ))
    detail="soak day $days of 30 (v0.4.0 tagged $tag_date)"
    if [ "$inc_count" = "?" ]; then
        record C5 SKIP "$detail; gh incident-label query failed"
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
    local rel
    if [ -x scripts/release.sh ] && bash -n scripts/release.sh 2>/dev/null; then
        rel=$(gh release list --limit 50 2>/dev/null | grep -c 'v0\.4\.')
        if [ "${rel:-0}" -ge 1 ]; then
            record C9 PASS "release.sh executable + parses; v0.4.x GitHub release exists"
        else
            record C9 FAIL "release.sh OK but no v0.4.x GitHub release found (never exercised)"
        fi
    else
        record C9 FAIL "scripts/release.sh missing, not executable, or fails bash -n"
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
    local sha rc
    if [ "$FULL" = 1 ]; then
        if uv run pytest tests/integration/ -m integration -q; then
            record C11 PASS "local integration suite green (--full)"
        else
            record C11 FAIL "local integration suite failed (--full)"
        fi
        return
    fi
    sha=$(git rev-parse origin/main 2>/dev/null)
    if [ -z "$sha" ]; then
        record C11 SKIP "origin/main unresolvable"
        return
    fi
    scripts/ci_green_check.sh "$sha" "$REPO" >/dev/null 2>&1
    rc=$?
    case "$rc" in
        0) record C11 PASS "CI gating workflows green for origin/main ${sha:0:8} (integration job included; --full for a local run)" ;;
        1) record C11 FAIL "a gating workflow is red for origin/main ${sha:0:8}" ;;
        *) record C11 SKIP "CI state unverifiable for origin/main ${sha:0:8} (run pending or no runs)" ;;
    esac
}

# --- C12: production runs the designed strategies ----------------------------
check_c12() {
    if [ "$USE_REMOTE" = 0 ]; then
        record C12 SKIP "production-evidence checks skipped (--no-remote)"
        return
    fi
    local halts tripped shadow
    halts=$(remote_portal_get /api/portal/halts/active | jq -r '.count' 2>/dev/null)
    if [ -z "$halts" ] || [ "$halts" = "null" ]; then
        record C12 SKIP "$REMOTE_HOST halts/active unreachable (ssh/curl/auth)"
        return
    fi
    tripped=$(remote_portal_get /api/portal/risk-gates | jq -r '[.layers[] | select(.currently_tripped == true)] | length' 2>/dev/null)
    # Env must be sourced (SIBYL_REGISTRY_BACKEND=pg — without it the CLI
    # falls back to the gitignored JSON registry and reports 0 models),
    # and rich truncates the status column ("shadow_produ…") so match the
    # prefix, not the full word.
    shadow=$(run_remote "set -a; . /etc/sibyl/env 2>/dev/null; set +a; \
/home/sibyl/sibyl/.venv/bin/sibyl model list --status shadow_production 2>/dev/null | grep -c shadow_prod")
    if [ "$halts" -eq 0 ] && [ "${tripped:-1}" -eq 0 ] && [ "${shadow:-0}" -ge 1 ]; then
        record C12 PASS "0 active halts; 0 tripped risk layers; ≥1 shadow_production model ($shadow)"
    else
        record C12 FAIL "halts=$halts tripped_layers=${tripped:-?} shadow_models=${shadow:-?} (need 0 / 0 / ≥1)"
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
