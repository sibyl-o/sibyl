#!/usr/bin/env bash
# ADR-006 v1.0 GA readiness scorecard — runs all 12 C-criteria verification
# checks (docs/adr/006-v1.0-ga-readiness.md) and prints one PASS/FAIL/WARN/SKIP
# row per gate. Read-only w.r.t. the working tree and repo content (C11 runs
# `git fetch` to refresh the remote-tracking ref so it can't green-stamp a
# stale main); no working-tree writes, no temp files.
#
# --v11 switches to the ADR-026 v1.1 readiness scorecard (9 M-criteria,
# docs/adr/026-v1.1-readiness.md). M7 re-runs the ADR-006 invariant class
# (C8/C10/C11) unchanged — those rows print under their C-labels. Expected to
# be RED mid-v1.1: M1 cannot pass before the first pre-registered look
# (2026-08-19) by construction, and M4 waits on its n>=100 live window.
# Operator-judgment halves that cannot be mechanized print a "MANUAL:" marker
# in the row detail (e.g. M4's promotion-provenance attestation).
#
# Usage:
#   scripts/verify_release_criteria.sh [--v11] [--remote HOST | --no-remote] [--full] [--at-cut]
#   just release-check [flags]        # v1.0 scorecard
#   just release-check-v11 [flags]    # v1.1 scorecard
#
# Flags:
#   --v11          run the ADR-026 v1.1 M-criteria instead of the v1.0 C-criteria
#   --remote HOST  host for the production-side checks (default: gmk)
#   --no-remote    skip the gmk-dependent halves (C4 streak, C12; v11: M1/M2/M4/M5) → SKIP rows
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
    out=$(remote_with_env "$cmd")
    verdict=$(printf '%s\n' "$out" | sed -n 's/^[[:space:]]*VERDICT: //p' | tail -1)
    case "$verdict" in
        PASS)
            record M4 PASS "live-secondary VERDICT: PASS (baseline=$M4_BASELINE) — exit leg 2 satisfied; $manual" ;;
        FAIL)
            record M4 FAIL "live-secondary VERDICT: FAIL (baseline=$M4_BASELINE) — pre-declared action: revoke; criterion needs the NEXT gate-passing promotion (ADR-025 §4 forward gate; M4_BASELINE=forward)" ;;
        INSUFFICIENT_N|ACCUMULATING)
            record M4 FAIL "pending: VERDICT: $verdict (baseline=$M4_BASELINE) — live window still accruing (runbook §1: expected late Jul–Aug)" ;;
        "")
            record M4 SKIP "$REMOTE_HOST check_mlb_live_secondary produced no VERDICT line (ssh/env/DB?)" ;;
        *)
            record M4 SKIP "unrecognized live-secondary verdict '$verdict' — cannot map to a gate state" ;;
    esac
}

# --- M5: measurement-health invariants not failing -----------------------------
# ADR-021 observe-only invariants (cardinality/re-emission/accounting/freshness/
# stale_open) over model_performance_series vs the ledger. warn is a
# non-blocking WARN row; only a hard 'fail' blocks.
check_m5() {
    if [ "$USE_REMOTE" = 0 ]; then
        record M5 SKIP "measurement-health check skipped (--no-remote)"
        return
    fi
    local status
    status=$(remote_portal_get /api/portal/measurement-health \
        | jq -r '.status // .report.status // empty' 2>/dev/null)
    case "$status" in
        pass|info) record M5 PASS "measurement-health status=$status (no failing invariant)" ;;
        warn)      record M5 WARN "measurement-health status=warn (non-blocking; inspect /api/portal/measurement-health)" ;;
        fail)      record M5 FAIL "measurement-health status=fail — a verdict on a series failing its own accounting is not honest" ;;
        *)         record M5 SKIP "$REMOTE_HOST measurement-health unreachable/unparseable" ;;
    esac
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

if [ "$V11" = 1 ]; then
    check_m1; check_m2; check_m3; check_m4; check_m5; check_m6
    check_m7; check_m8; check_m9
    TITLE="ADR-026 v1.1 readiness scorecard"
else
    check_c1; check_c2; check_c3; check_c4; check_c5; check_c6
    check_c7; check_c8; check_c9; check_c10; check_c11; check_c12
    TITLE="ADR-006 v1.0 GA readiness scorecard"
fi

# --- scorecard ---------------------------------------------------------------
echo
echo "$TITLE — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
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
