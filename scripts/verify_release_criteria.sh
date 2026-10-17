#!/usr/bin/env bash
# ADR-006 v1.0 GA readiness scorecard — runs all 12 C-criteria verification
# checks (docs/adr/006-v1.0-ga-readiness.md) and prints one PASS/FAIL/WARN/SKIP
# row per gate. Read-only w.r.t. the working tree and repo content (C11 runs
# `git fetch` to refresh the remote-tracking ref so it can't green-stamp a
# stale main, and C10's `uv run --extra dashboard` may add that extra to the
# project venv); no working-tree writes, no temp files.
#
# --v11 switches to the ADR-026 v1.1 readiness scorecard
# (docs/adr/026-v1.1-readiness.md). Since Amendment 2026-09-26 the v1.1 line
# ships PER ANCHORED DOMAIN: each v1.1.x release is bound to one domain
# (V11_RELEASES; v1.1.1 = weather), and --release picks one (default: the newest).
# In order:
#   1. R1–R4, the reality-contact preconditions, one row per criterion per
#      domain (`R1/weather`, … plus `R2d/weather`). These are INPUTS to the
#      ANCHOR row and are not tallied themselves.
#   2. ANCHOR — PASS when the release's domain has R1–R4 all PASS, and so does
#      every domain an earlier v1.1.x shipped on (anti-rot). Another anchored
#      domain does not satisfy it.
#   3. The nine M-criteria, as CONSEQUENCES. M1–M5 read the release's domain
#      (for weather: M1–M4 from one read-only probe, M5 on the weather entries). "No M-criterion may be evaluated for a domain until that
#      domain's R-criteria pass": while the release's domain is not anchored those
#      rows read VOID, never FAIL, and keep their measurement only as a labelled
#      diagnostic. M7 re-runs the ADR-006 invariant class (C8/C10/C11) unchanged —
#      those rows print under their C-labels. The bindings the amendment released
#      (M1/options, M2/options, M4/mlb) print one uncounted line each.
# Expected RED today: weather is not anchored (R3 and R4 have no instrument), so
# its M-rows read VOID; the first weekly run that can judge (M1–M3) is 2026-10-12.
#
# Usage:
#   scripts/verify_release_criteria.sh [--v11 [--release X.Y.Z]] [--remote HOST | --no-remote] [--full] [--at-cut]
#   just release-check [flags]        # v1.0 scorecard
#   just release-check-v11 [flags]    # v1.1 scorecard
#
# Flags:
#   --v11          run the ADR-026 v1.1 M-criteria instead of the v1.0 C-criteria
#   --release V    (--v11) the v1.1.x release to score (default: the newest in V11_RELEASES)
#   --remote HOST  host for the production-side checks (default: gmk; `local`: this host, no ssh)
#   --no-remote    skip the gmk-dependent halves (C4 streak, C12; v11: R1/R2/R3, M1–M4, M5) → SKIP rows
#   --full         C11 runs the local integration suite instead of the CI proxy
#   --at-cut       C1/M6 strict (version must equal the tag); default WARNs on -dev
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
#          holds the verdict at NOT READY. v1.1.x "ships when, and only when, its
#          bound domain is anchored ... and all nine M-criteria, evaluated on its
#          bound domain, pass" (ADR-026 Amendment 2026-09-26). On `R2d/<domain>`
#          VOID means that domain's scalar metrics (CRPS) are void; it does not
#          gate R2. On an uncounted per-domain M-row (`M5/nfl`, `M1/options`,
#          `M5/weather_crps`) it means listed, not gating.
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
# M1–M4 (weather) pipe HEAD's scripts/check_v111_weather.py into gmk's venv, with
# PGOPTIONS default_transaction_read_only=on. R3 (weather) runs gmk's deployed
# scripts/check_r3.py, env sourced, with PGOPTIONS default_transaction_read_only=on.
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
#        /api/portal/v1_release_clock (c4.streak_measured/days/any_halt_active,
#        typed), the endpoint built for this gate, not the runbook's defunct
#        /opt/sibyl/state path. Only a measured streak is graded, and "measured"
#        means PG-visible trips (c4.streak_basis; the route's docstring lists
#        what it cannot see).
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
RELEASE=""
REPO="sibyl-o/sibyl"
REMOTE_REPO="/home/sibyl/sibyl"
# The env file the production-side probes source (the preflight checks it in local mode).
REMOTE_ENV="/etc/sibyl/env"
# The ops portal the production-side probes ask, as seen from the production host.
REMOTE_PORTAL="localhost:8271"
# Why the production-side rows are skipped: the flag, or the preflight's cause (#1627).
NO_REMOTE_WHY="--no-remote"

# Print the header comment block as help (skip only the shebang; stop at the
# first non-comment line).
usage() { awk 'NR<2{next} /^set -uo/{exit} {sub(/^# ?/,""); print}' "$0"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --v11) V11=1; shift ;;
        --release) RELEASE="${2:?--release needs a version}"; shift 2 ;;
        --remote) REMOTE_HOST="${2:?--remote needs a host}"; shift 2 ;;
        --no-remote) USE_REMOTE=0; shift ;;
        --full) FULL=1; shift ;;
        --at-cut) AT_CUT=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown arg: $1 (see --help)" >&2; exit 64 ;;
    esac
done

cd "$(git rev-parse --show-toplevel)" || exit 1

# How a production-side command runs, named in the rows that report its failure.
if [ "$REMOTE_HOST" = local ]; then REMOTE_VIA="local shell"; else REMOTE_VIA="ssh"; fi

# ADR-026 Amendment 2026-09-26: the v1.1 line ships per anchored domain.
# release:domain:binding-amendment-date, oldest first. ONE table: the ADR's
# binding table is pinned to it by tests/unit/scripts/test_release_criteria_v111.py.
# A later domain is appended here by the amendment that binds it.
V11_RELEASES=("1.1.1:weather:2026-09-26")
RELEASE_DOMAIN=""
RELEASE_AMENDMENT=""
V11_EARLIER_DOMAINS=()
resolve_release() {
    local e r d a found=0 earlier=() known=""
    [ -n "$RELEASE" ] || RELEASE="${V11_RELEASES[${#V11_RELEASES[@]}-1]%%:*}"
    for e in "${V11_RELEASES[@]}"; do
        IFS=: read -r r d a <<<"$e"
        known="$known${known:+, }$r"
        if [ "$r" = "$RELEASE" ]; then
            RELEASE_DOMAIN="$d"; RELEASE_AMENDMENT="$a"; found=1
            break
        fi
        earlier+=("$d")
    done
    if [ "$found" = 0 ]; then
        echo "unknown --release $RELEASE (ADR-026 binds: $known)" >&2
        return 64
    fi
    V11_EARLIER_DOMAINS=(${earlier[@]+"${earlier[@]}"})
}
if [ "$V11" = 1 ]; then
    resolve_release || exit 64
elif [ -n "$RELEASE" ]; then
    echo "--release needs --v11" >&2
    exit 64
fi

GATES=()
STATUSES=()
DETAILS=()
record() { GATES+=("$1"); STATUSES+=("$2"); DETAILS+=("$3"); }

# Every production-side probe goes through here. `--remote local` runs it on THIS host
# with no ssh: the release-gate workflow runs on gmk's own self-hosted runners (user
# sibyl, which reads $REMOTE_ENV), where `ssh gmk` to itself is refused (#1627). It runs
# the command in the clean environment sshd gives a non-interactive command, under the
# account's login shell (`$SHELL -c`, the args joined by spaces as ssh joins them), from
# the account's passwd home. That is verified for gmk's zsh; bash's sshd-only
# ~/.bashrc read is not reproduced. Nothing from the calling job reaches it: not a CI
# token, and not a tracing SHELLOPTS or BASH_ENV, which would print the dashboard
# secrets the probes source into the job log. The passwd line is read from its END
# (shell, then home), so a ':' in gecos cannot shift them; without getent the shell is
# bash and the home $HOME. stdin passes through either way, and stderr is kept: the
# preflight's is the cause every skipped row names.
run_remote() {
    if [ "$REMOTE_HOST" = local ]; then
        local user entry shell="" home=""
        user=$(id -un)
        entry=$(getent passwd "$user" 2>/dev/null)
        if [ -n "$entry" ]; then
            shell=$(printf '%s\n' "$entry" | awk -F: '{print $NF}')
            home=$(printf '%s\n' "$entry" | awk -F: '{print $(NF-1)}')
        fi
        [ -n "$shell" ] || shell=/bin/bash
        [ -n "$home" ] || home=$HOME
        (cd "$home" && env -i HOME="$home" USER="$user" LOGNAME="$user" SHELL="$shell" \
            PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 \
            "$shell" -c "$*")
    else
        ssh -o BatchMode=yes -o ConnectTimeout=5 "$REMOTE_HOST" "$@"
    fi
}

# Ask the host once, before any probe. If it cannot be reached, every production-side
# row is SKIP naming this cause (NO_REMOTE_WHY), never FAIL, and no probe runs.
remote_preflight() {
    [ "$USE_REMOTE" = 1 ] || return 0
    local err rc
    if [ "$REMOTE_HOST" = local ]; then
        if ! { [ -f "$REMOTE_ENV" ] && [ -r "$REMOTE_ENV" ]; }; then
            err="$REMOTE_ENV is not readable by $(id -un), or is not a regular file"
        elif [ ! -d "$REMOTE_REPO" ]; then
            err="$REMOTE_REPO is not a directory"
        else
            # Exercise the real path: a login shell or home that cannot run fails
            # here, once, instead of failing every probe (rc 126/127) later.
            err=$(run_remote true 2>&1 >/dev/null </dev/null)
            rc=$?
            [ "$rc" = 0 ] && return 0
            err=$(printf '%s' "$err" | tr '\n' ' ' | cut -c1-200)
            err="the local shell cannot run (rc $rc: ${err:-no error text})"
        fi
        NO_REMOTE_WHY="local mode: $err"
    else
        err=$(run_remote true 2>&1 >/dev/null </dev/null)
        rc=$?
        [ "$rc" = 0 ] && return 0
        err=$(printf '%s' "$err" | tr '\n' ' ' | cut -c1-200)
        NO_REMOTE_WHY="$REMOTE_HOST unreachable (ssh rc $rc: ${err:-no error text})"
    fi
    USE_REMOTE=0
}

# Run a remote command with $REMOTE_ENV sourced (DB creds, registry
# backend, dashboard tokens): the file the preflight checks is the file sourced.
# One helper so the env-load preamble can't drift between the portal probes and
# the CLI probes. `set +x` right after sourcing: an env file that turns tracing on
# must not trace the commands that use its secrets.
remote_with_env() {
    run_remote "set -a; . $(printf '%q' "$REMOTE_ENV") 2>/dev/null; set +a; set +x; $1"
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
-H \"X-API-Key: \$SIBYL_DASHBOARD_ANALYST_KEY\" \"$REMOTE_PORTAL$1\""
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
    local p1c clock days active measured reason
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
        record C4 SKIP "issue half PASS (0 P1-C); halt-streak half skipped ($NO_REMOTE_WHY)"
        return
    fi
    clock=$(remote_portal_get /api/portal/v1_release_clock)
    if [ -z "$clock" ]; then
        record C4 SKIP "issue half PASS (0 P1-C); $REMOTE_HOST v1_release_clock unreachable ($REMOTE_VIA/curl/auth)"
        return
    fi
    # Typed reads: a JSON string "true" or "7" is not the boolean or the integer.
    days=$(printf '%s' "$clock" | jq -r '.c4.days | if type == "number" and . == floor and . >= 0 then tostring else "null" end' 2>/dev/null)
    active=$(printf '%s' "$clock" | jq -r '.c4.any_halt_active | if type == "boolean" then tostring else "null" end' 2>/dev/null)
    measured=$(printf '%s' "$clock" | jq -r '.c4.streak_measured == true' 2>/dev/null)
    reason=$(printf '%s' "$clock" | jq -r '.c4.reason // "no reason given"' 2>/dev/null)
    # An active halt first. Then ONLY a measured streak is graded: the route measures it
    # from an operator's c4_reset_at anchor with no kill_switch event in PG since (a book
    # checkpoint carries no trip time). An unmeasured streak — or a body without
    # streak_measured, e.g. the pre-TM1 route's free 7 of 7 — is a named SKIP, never a
    # PASS (v1.0 shipped; the clock is historical).
    if [ "$active" = "true" ]; then
        record C4 FAIL "0 P1-C issues but a halt is ACTIVE on $REMOTE_HOST (streak reset)"
    elif [ "$active" = "false" ] && [ "$measured" = "true" ] && [[ "$days" =~ ^[0-9]+$ ]]; then
        if [ "$days" -ge 7 ]; then
            record C4 PASS "0 P1-C issues; halt clean streak ${days}/7 days (measured, PG-visible trips), no active halt"
        else
            record C4 FAIL "0 P1-C issues; halt clean streak ${days}/7 days (measured, PG-visible trips) — not yet 7"
        fi
    elif [ "$measured" != "true" ] && { [ "$active" = "false" ] || [ "$active" = "null" ]; }; then
        record C4 SKIP "issue half PASS (0 P1-C); halt-streak half not measured: $reason"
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
    # Keep the check's LAST output line (stdout and stderr): it names WHY. Discarding it
    # left the nightly board's C11 at SKIP in 67 of 68 posted tables with no cause to
    # read (v1.1.1 scan, 2026-10-03), while the same check passed under the operator's gh.
    local out last
    out=$(scripts/ci_green_check.sh "$sha" "$REPO" 2>&1)
    rc=$?
    last=$(printf '%s\n' "$out" | awk 'NF { line = $0 } END { print line }' | cut -c1-200)
    case "$rc" in
        0) record C11 PASS "CI gating workflows green for main tip ${sha:0:8} (integration job included; --full for a local run)" ;;
        1) record C11 FAIL "a gating workflow is red for main tip ${sha:0:8}: ${last:-no output}" ;;
        *) record C11 SKIP "CI state unverifiable for main tip ${sha:0:8}: ${last:-no output from ci_green_check (rc=$rc)}" ;;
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
        record C12 SKIP "production-evidence checks skipped ($NO_REMOTE_WHY)"
        return
    fi
    local halts halts_body shadow
    halts_body=$(remote_portal_get /api/portal/halts/active)
    if [ -z "$halts_body" ]; then
        record C12 SKIP "$REMOTE_HOST halts/active unreachable ($REMOTE_VIA/curl/auth)"
        return
    fi
    halts=$(printf '%s' "$halts_body" | jq -r '.count' 2>/dev/null)
    if [ -z "$halts" ] || [ "$halts" = "null" ]; then
        # The route answered but could not read the halts (INC: it fails closed, count null).
        record C12 SKIP "$REMOTE_HOST halts unreadable (count null)"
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
# Same status vocabulary + exit codes as the C-criteria. Since Amendment
# 2026-09-26 the v1.1 line ships per anchored domain (V11_RELEASES): M1–M5 read
# the release's domain, and v1.1.1 is weather. RED today is the honest state:
# weather is not anchored (R3/R4), so its M-rows read VOID; and the first
# weekly run that can judge (M1–M3) is Mon 2026-10-12.

# --- M1–M3 (weather): one read-only probe on gmk --------------------------------
# scripts/check_v111_weather.py reads the newest family_run record (one per
# weekly bar-v3 run, stage weekly_run) under the PINNED bar digest, and the
# registry's family, then classifies M1, M2 and M3 and prints ONE JSON line.
# HEAD's blob is piped into gmk's venv, as R2 pipes its SQL, so the classifier
# that runs is the committed one, never a stale copy on gmk; its tests pin the
# bar digest, the M2 floor (10 paired events, ADR relaxation (e), tau's corrected
# ruling 2026-09-27) and the M1 rules. The probe
# turns any read failure into SKIP, never FAIL (#2378). The probe runs once and
# feeds all three rows.
V111_PROBE="scripts/check_v111_weather.py"
V111_JSON=""
V111_ERR=""
V111_RAN=0
v111_probe() {
    [ "$V111_RAN" = 1 ] && return
    V111_RAN=1
    local out
    if [ "$USE_REMOTE" = 0 ]; then
        V111_ERR="v1.1.1 weather probe skipped ($NO_REMOTE_WHY)"
        return
    fi
    if ! git rev-parse -q --verify "HEAD:$V111_PROBE" >/dev/null 2>&1; then
        V111_ERR="$V111_PROBE is not in HEAD — no committed probe to run"
        return
    fi
    # PIPESTATUS inside the substitution: a failed `git show` or a non-zero ssh is a
    # failed probe, whatever the pipe happened to print (tau's F18).
    out=$(git show "HEAD:$V111_PROBE" \
        | remote_with_env "cd $REMOTE_REPO && PGOPTIONS='-c default_transaction_read_only=on' .venv/bin/python - v111-weather"
        printf '\n__V111_RC__ %s %s\n' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}")
    local rcs
    rcs=$(printf '%s\n' "$out" | sed -n 's/^__V111_RC__ //p' | tail -1)
    out=$(printf '%s\n' "$out" | grep -v '^__V111_RC__ ')
    if [ "${rcs#* }" = 255 ]; then
        # ssh's own failure: the host was not reached (on the self-hosted runner, the
        # sibyl user's key was never authorized for self-ssh, #1627). SKIP, naming it.
        V111_ERR="$REMOTE_HOST unreachable ($REMOTE_VIA rc 255) — the v1.1.1 weather probe did not run"
        return
    fi
    if [ "$rcs" != "0 0" ]; then
        V111_ERR="the v1.1.1 weather probe pipeline failed (git show, $REMOTE_VIA rc: ${rcs:-unknown})"
        return
    fi
    V111_JSON=$(printf '%s\n' "$out" \
        | jq -c -R 'fromjson? | select(type == "object" and has("m1") and has("m2") and has("m3") and has("m4"))' 2>/dev/null \
        | tail -1)
    [ -n "$V111_JSON" ] || V111_ERR="$REMOTE_HOST v1.1.1 weather probe produced no parseable result ($REMOTE_VIA/env/venv?)"
}

# Record one of M1–M4 from the probe. The probe's own SKIP (it could not read)
# stays SKIP; a status outside PASS/FAIL/SKIP is SKIP, its text never shown.
v111_row() {
    local key="$1" id="$2" status detail
    v111_probe
    if [ -n "$V111_ERR" ]; then
        record "$id" SKIP "$V111_ERR"
        return
    fi
    status=$(printf '%s' "$V111_JSON" | jq -r --arg k "$key" '.[$k].status // empty' 2>/dev/null)
    detail=$(printf '%s' "$V111_JSON" | jq -j --arg k "$key" '.[$k].detail // empty' 2>/dev/null | tr '\n\t' '  ')
    case "$status" in
        PASS|FAIL|SKIP) record "$id" "$status" "$detail" ;;
        *) record "$id" SKIP "unrecognised $id status from the v1.1.1 probe (${#status} chars, not shown)" ;;
    esac
}

# --- M1: a pre-registered verdict rendered (exit leg 1) --------------------------
# Rules (tau, 2026-09-26/27; ADR-026 Amendment 2026-09-26, M1), read from the
# record of the NEWEST weekly run (a record older than it is missing: FAIL):
#   (i)   ≥1 family θ judged IN THAT RUN (judged.method maxstat or bonferroni,
#         judged.round_at = the run's as_of);
#   (ii)  no family θ registered and active for ≥2 completed eligible runs has
#         zero scored rounds (a round with an ic). The defect latches across a
#         later retirement; a θ retired, never scored, before completing 2 is
#         "not yet judged";
#   (iii) the record lists every registered family digest (a missing one FAILs,
#         named), and an empty registered family FAILs.
check_m1() { v111_row m1 M1; }

# --- M2: the verdict's inputs accrued --------------------------------------------
# A judged record of THIS run with coverage [K,K], method maxstat, and n_events
# ≥ 10: G2's own per-round floor. The floor is ADR relaxation (e) (tau's
# corrected ruling 2026-09-27: the unit is the event, and 30 would block M2 in
# most weeks).
check_m2() { v111_row m2 M2; }

# --- M3: the multiplicity correction counts every trial --------------------------
# The run's K equals the registry's family trial count (retired included), ≥ 12,
# under the pinned bar, whose paired_gate names the maxstat_bootstrap_t_joint
# spec. For weather this replaces the four greps for the options decision look's
# DSR counter (tau's ruling: M3 → weather's K chain).
check_m3() { v111_row m3 M3; }

# --- M4: a gate-made promotion confirmed forward (exit leg 2) --------------------
# From the same probe: a bar-v3 promotion (outcome PASS, paired_gate.code
# paired_gate_pass, written by auto:tournament), its trial frozen at the flip
# (metric weather_event_brier_look1), and its FIRST archived look-1 record reading
# pass_superiority; then look-1 recomputed from the ledger by S2′'s stateless
# weather_live_comparison must reproduce the archived window and event set. A
# mismatch is DRIFT (FAIL), never a re-decision. ONE confirmed promotion meets it.
check_m4() { v111_row m4 M4; }

# The bindings Amendment 2026-09-26 released for v1.1.1. Their checks (the
# options decision look, its sleeve series, mlb_20260712's live-secondary check)
# no longer run; one uncounted line each keeps the release visible, never a verdict.
V11_RELEASED_BINDINGS=("M1/options" "M2/options" "M4/mlb")
record_released_bindings() {
    local b
    for b in "${V11_RELEASED_BINDINGS[@]}"; do
        record "$b" VOID "released: not bound in v$RELEASE (ADR-026 Amendment 2026-09-26 re-binds M1–M5 to $RELEASE_DOMAIN); not run, not counted"
    done
}

# --- M5: measurement health on the release's domain ------------------------------
# ADR-021 observe-only invariants over model_performance_series vs the ledger,
# folded over the RELEASE's domain (tau's ruling, 2026-09-26) plus, for anti-rot,
# every domain an earlier v1.1.x shipped on (tau, 2026-09-27): per domain, the
# worst of its series[], coverage[] and bracket_coherence[] statuses, and `info`
# for an unscored_ledger_domains[] entry — the fold the report's own .status
# makes (measurement_health.py), restricted to those domains. producer_liveness carries
# no domain and does not gate. M5 is VOID while the release's domain is not
# anchored ("No M-criterion may be evaluated for a domain until that domain's
# R-criteria pass"). A degraded report, no entry for the domain, or a status
# outside pass/info/warn/fail → SKIP: the report cannot attest it. warn is a
# non-blocking WARN; only fail FAILs. Every domain the report names also gets an
# uncounted M5/<domain> row, so a failure elsewhere is listed, never dropped and
# never gating.
#
# A SCALAR-BASIS series (weather: crps) is VOID under Amendment 2026-09-23
# unless BOTH (1) R2d passes for the domain AND (2) the metric names the scalar
# its code reads (SCALAR_BASIS in weather_crps.py). While it is VOID, only its
# SERIES-level checks (cardinality, freshness, maturity) are left out; every
# other check on it, the ledger-level ones included (accounting, cost_accounting,
# stale_open, reemission), folds. The exclusion is a named list, so a check
# added later folds by default. A scalar series with no readable checks[] folds
# whole. The left-out checks print on an uncounted M5/<domain>_<kind> row.
#
# The endpoint takes ~4–5 s to build (measured 2026-09-24T22:37Z). The portal
# helper's 5 s curl limit made M5 a coin-flip SKIP, so it gets 60 s.
M5_TIMEOUT=60
M5_SCALAR_METRIC_KINDS='["crps"]'
M5_SERIES_LEVEL_CHECKS='["cardinality","freshness","maturity"]'
M5_SCALAR_DOMAIN="weather"
M5_SCALAR_BASIS_FILE="src/sibyl/monitoring/weather_crps.py"
M5_SCALAR_BASES=(venue_expiration_value realized_value_venue_rounded)

m5_rank() {
    case "$1" in pass) echo 0 ;; info) echo 1 ;; warn) echo 2 ;; fail) echo 3 ;; *) echo -1 ;; esac
}
m5_status() {
    case "$1" in pass|info) echo PASS ;; warn) echo WARN ;; fail) echo FAIL ;; *) echo SKIP ;; esac
}

# The scalar the metric names (condition (2)), read as text from its module's
# one SCALAR_BASIS line; empty when it names none or names something else.
m5_scalar_basis() {
    local v b
    # HEAD's blob, as the probe is: a dirty working copy never re-folds crps (F19).
    v=$(git show "HEAD:$M5_SCALAR_BASIS_FILE" 2>/dev/null \
        | sed -n -E 's/^SCALAR_BASIS: str \| None = "?([A-Za-z_]+)"?$/\1/p' | head -1)
    for b in "${M5_SCALAR_BASES[@]}"; do
        [ "$v" = "$b" ] && { printf '%s' "$v"; return; }
    done
}

# Why weather's scalar-basis series is VOID; empty = it is not, and folds whole.
# Weather is the only domain with a scalar metric today; its declaration lives in
# M5_SCALAR_BASIS_FILE.
m5_scalar_void_reason() {
    local r2d why=""
    r2d=$(r_get R2d "$M5_SCALAR_DOMAIN")
    [ "$r2d" = PASS ] || why="R2d/$M5_SCALAR_DOMAIN ${r2d:-not measured}"
    [ -n "$(m5_scalar_basis)" ] || why="$why${why:+; }the metric names no scalar (SCALAR_BASIS, $M5_SCALAR_BASIS_FILE)"
    printf '%s' "$why"
}

check_m5() {
    local raw="" lines kind d s x top="" degraded="" domains=() v cur a found r
    local dom="$RELEASE_DOMAIN" void_why drop=false scalars=()
    local folds=("$dom" ${V11_EARLIER_DOMAINS[@]+"${V11_EARLIER_DOMAINS[@]}"})
    local parts="" missing="" unknown="" worst=-1 wname="" jq_failed=0 fetch_rc=0 fetch_err=""
    void_why=$(m5_scalar_void_reason)
    [ -n "$void_why" ] && drop=true
    # With the domain unanchored M5 is VOID whether or not gmk is reachable (as
    # M1–M4 are under --no-remote): the fetch below only feeds its diagnostic.
    if [ "$USE_REMOTE" = 1 ]; then
        raw=$(remote_portal_get /api/portal/measurement-health "$M5_TIMEOUT")
        fetch_rc=$?
        # A failed fetch is never read, whatever it printed (tau, round 3; #1627):
        # ssh's own 255 is an unreachable host, anything else a failed fetch.
        if [ "$fetch_rc" -ne 0 ]; then
            raw=""
            if [ "$fetch_rc" = 255 ]; then
                fetch_err="$REMOTE_HOST unreachable ($REMOTE_VIA rc 255) — measurement-health was not read"
            else
                fetch_err="$REMOTE_HOST measurement-health fetch failed (rc $fetch_rc)"
            fi
        fi
    fi
    lines=$(printf '%s' "$raw" | jq -r --argjson drop "$drop" --arg sdom "$M5_SCALAR_DOMAIN" \
        --argjson kinds "$M5_SCALAR_METRIC_KINDS" --argjson series_level "$M5_SERIES_LEVEL_CHECKS" '
        def rank: {"pass": 0, "info": 1, "warn": 2, "fail": 3}[.] // -1;
        def worst: (map(select(rank < 0)) | first) // (max_by(rank) // "pass");
        (.report // .) as $r
        | if ($r | type) != "object" or ($r.status | type) != "string" then empty else
            "top\t\($r.status)\t\($r.degraded == true)",
            ( ($r.series // [])[]
              | if $drop and ((.domain // "" | tostring | ascii_downcase) == $sdom)
                   and ((.metric_kind as $k | $kinds | index($k)) != null)
                   and ((.checks | type) == "array")
                then
                  ([.checks[] | select(.name as $n | $series_level | index($n) | not)
                    | (.status // "?")]) as $kept
                  | (if ($kept | length) == 0 then (.status // "?") else ($kept | worst) end)
                    as $folded
                  | "entry\t\(.domain)\t\($folded)",
                    "scalar\t\(.metric_kind)\t\(.status // "?")\t\([.checks[]
                      | select(.name as $n | $series_level | index($n))
                      | "\(.name)=\(.status // "?")"] | join(", "))"
                else "entry\t\(.domain // "?")\t\(.status // "?")" end ),
            ( [($r.coverage // [])[], ($r.bracket_coherence // [])[]][]
              | "entry\t\(.domain // "?")\t\(.status // "?")" ),
            ( ($r.unscored_ledger_domains // [])[] | "entry\t\(.domain // "?")\tinfo" )
          end' 2>/dev/null) || {
        # jq stopped mid-report: its partial output is never read (tau's F17).
        lines=""; top=""; raw=""; jq_failed=1
    }
    while IFS=$'\t' read -r kind d s x; do
        case "$kind" in
            top) top="$d"; degraded="$s" ;;
            scalar) scalars+=("$d"$'\t'"$s"$'\t'"$x") ;;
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
    for a in "${folds[@]}"; do
        v="M5W_$a"; s="${!v:-}"
        if [ -z "$s" ]; then missing="$missing${missing:+, }$a"; continue; fi
        if [ "${s#\?}" != "$s" ]; then unknown="$unknown${unknown:+, }$a=${s#\?}"; continue; fi
        parts="$parts${parts:+, }$a=$s"
        [ "$(m5_rank "$s")" -gt "$worst" ] && { worst=$(m5_rank "$s"); wname="$s"; }
    done
    if ! domain_anchored "$dom"; then
        if [ "$USE_REMOTE" = 0 ]; then
            r="SKIP — measurement-health check skipped ($NO_REMOTE_WHY)"
        elif [ -n "$fetch_err" ]; then
            r="SKIP — $fetch_err"
        elif [ -z "$top" ]; then
            r="SKIP — $REMOTE_HOST measurement-health unreachable/unparseable"
        elif [ -n "$missing$unknown" ]; then
            r="SKIP — no usable measurement-health entry for: $missing$unknown"
        else
            r="$(m5_status "$wname") — $parts"
        fi
        v="RBLOCK_$dom"
        record M5 VOID "bound to $dom, which is not anchored (${!v:-R-criteria not evaluated}) — not counted (ADR-026: void, not fail). Diagnostic only, not a verdict: $r"
        M_VOIDS+=("M5 VOID: $dom not anchored")
    elif [ "$USE_REMOTE" = 0 ]; then
        record M5 SKIP "measurement-health check skipped ($NO_REMOTE_WHY)"
    elif [ -n "$fetch_err" ]; then
        record M5 SKIP "$fetch_err"
    elif [ "$jq_failed" = 1 ]; then
        record M5 SKIP "$REMOTE_HOST measurement-health unreachable/unparseable (jq stopped mid-report; its partial output is not read)"
    elif [ -z "$top" ]; then
        record M5 SKIP "$REMOTE_HOST measurement-health unreachable/unparseable"
    elif [ "$degraded" = true ]; then
        record M5 SKIP "measurement-health report is degraded (a read failed) — it cannot attest ${folds[*]}"
    elif [ -n "$missing" ]; then
        record M5 SKIP "no measurement-health entry for $missing — nothing attests it"
    elif [ -n "$unknown" ]; then
        record M5 SKIP "unrecognised measurement-health status on $unknown"
    else
        case "$wname" in
            fail) record M5 FAIL "$parts — a verdict on a series failing its own accounting is not honest" ;;
            warn) record M5 WARN "$parts (non-blocking; inspect /api/portal/measurement-health)" ;;
            *)    record M5 PASS "$parts (no failing invariant)" ;;
        esac
    fi
    for d in ${domains[@]+"${domains[@]}"}; do
        v="M5W_$d"; s="${!v:-}"; s="${s#\?}"
        found=0; for a in "${folds[@]}"; do [ "$a" = "$d" ] && found=1; done
        if [ "$found" = 0 ]; then
            record "M5/$d" VOID "measured $s — not gating: M5 is bound to ${folds[*]} in v$RELEASE (ADR-026 Amendment 2026-09-26)"
        elif domain_anchored "$d"; then
            record "M5/$d" "$(m5_status "$s")" "measured $s — folded into M5"
        else
            v="RBLOCK_$d"
            record "M5/$d" VOID "measured $s — not gating: $d is not anchored (${!v:-no R-criteria for it})"
        fi
    done
    for x in ${scalars[@]+"${scalars[@]}"}; do
        IFS=$'\t' read -r kind s a <<<"$x"
        kind=$(printf '%s' "$kind" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9_' '_')
        record "M5/${M5_SCALAR_DOMAIN}_$kind" VOID "reported $s; its series-level checks are not folded while $kind is VOID ($void_why; Amendment 2026-09-23): ${a:-none reported}. Every other check on it folds into M5/$M5_SCALAR_DOMAIN"
    done
}

# --- M6: CHANGELOG + version/tag discipline for the release ---------------------
# Mirrors C1+C6 for the v1.1.x cut: pre-cut '[Unreleased]' non-empty and <=1
# '## [X.Y.Z]' heading (release.sh preconditions); post-cut the dated heading.
# Version half follows C1's convention (-dev WARNs pre-cut, strict at --at-cut).
check_m6() {
    local headings dated unrel ver tag cl_ok cl_detail rv="${RELEASE//./\\.}"
    headings=$(grep -c "^## \[$rv\]" CHANGELOG.md)
    dated=$(grep -cE "^## \[$rv\] — 20[0-9]{2}-" CHANGELOG.md)
    unrel=$(awk '/^## \[Unreleased\]/{f=1; next} /^## \[/{f=0} f' CHANGELOG.md \
        | grep -cEv '^[[:space:]]*$|^-+$')
    if [ "${dated:-0}" -ge 1 ]; then
        cl_ok=1; cl_detail="dated [$RELEASE] entry present (post-cut form)"
    elif [ "${headings:-0}" -gt 1 ]; then
        cl_ok=0; cl_detail="$headings '## [$RELEASE]' headings — release.sh promote/extract would corrupt (dedupe first)"
    elif [ "${unrel:-0}" -gt 0 ]; then
        cl_ok=1; cl_detail="[Unreleased] non-empty ($unrel content lines); ≤1 [$RELEASE] heading (release.sh-safe)"
    else
        cl_ok=0; cl_detail="[Unreleased] empty — release.sh refuses to promote it"
    fi
    ver=$(awk -F'"' '/^version = /{print $2; exit}' pyproject.toml)
    tag=$(git describe --tags --abbrev=0 2>/dev/null || echo ""); tag="${tag#v}"
    if [ "$cl_ok" = 0 ]; then
        record M6 FAIL "$cl_detail"
    elif [ "$ver" = "$RELEASE" ] && [ "$tag" = "$RELEASE" ]; then
        record M6 PASS "$cl_detail; pyproject $RELEASE == tag v$RELEASE"
    elif [ "$AT_CUT" = 1 ]; then
        record M6 FAIL "$cl_detail; pyproject $ver vs tag v$tag (strict --at-cut; release.sh bumps to $RELEASE)"
    else
        case "$ver" in
            *-dev) record M6 WARN "$cl_detail; pyproject $ver (satisfied at cut by release.sh, RELEASE.md §6)" ;;
            *)     record M6 FAIL "$cl_detail; pyproject $ver != $RELEASE and not a -dev version" ;;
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

# --- M9: ADR-026 accepted, and the release's binding amendment accepted ---------
# The ADR's own status line, and the "**Amendment status:**" line inside the
# release's binding amendment (V11_RELEASES' date names it). It must read
# Accepted AND quote the operator's words (a double-quoted phrase), since the
# amendment requires the acceptance to be quoted (tau's F20). A bare "Accepted"
# FAILs. The author still writes the line; the quote is what M9 can check.
M9_ADR="docs/adr/026-v1.1-readiness.md"

# True when some quote pair, taken IN ORDER, holds a letter or digit (tau, rounds 4-5):
# " ", a tab, a zero-width space, "—", "" "" and """ quote no words, and the text between
# two pairs is not inside either.
m9_quotes_words() {
    local rest="$1" quoted
    while [[ "$rest" == *\"*\"* ]]; do
        rest="${rest#*\"}"
        quoted="${rest%%\"*}"
        rest="${rest#*\"}"
        [[ "$quoted" == *[[:alnum:]]* ]] && return 0
    done
    return 1
}

check_m9() {
    local st am head="## Amendment $RELEASE_AMENDMENT"
    if ! grep -qE '^\*\*Status:\*\* (Accepted|Met)' "$M9_ADR" 2>/dev/null; then
        record M9 FAIL "ADR-026 status line not Accepted/Met (accept — with the re-deferral table — before the cut)"
        return
    fi
    st=$(grep -m1 -oE '^\*\*Status:\*\* \w+' "$M9_ADR" | awk '{print $2}')
    am=$(awk -v h="$head" 'index($0, h) == 1 {f = 1; next} f && /^## / {exit}
        f && /^\*\*Amendment status:\*\*/ {print; exit}' "$M9_ADR")
    am="${am#"**Amendment status:** "}"
    case "$am" in
        Accepted*)
            if m9_quotes_words "$am"; then
                record M9 PASS "ADR-026 status: $st; Amendment $RELEASE_AMENDMENT (v$RELEASE's binding): ${am:0:120}"
            else
                record M9 FAIL "ADR-026 status: $st, but Amendment $RELEASE_AMENDMENT (v$RELEASE's binding) reads Accepted and quotes no operator words: '${am:0:60}'"
            fi
            ;;
        "") record M9 FAIL "ADR-026 status: $st, but Amendment $RELEASE_AMENDMENT (v$RELEASE's binding) has no '**Amendment status:**' line" ;;
        *) record M9 FAIL "ADR-026 status: $st, but Amendment $RELEASE_AMENDMENT (v$RELEASE's binding) is not accepted: '${am:0:60}' — it flips only when the operator accepts the reviewed text, quoted" ;;
    esac
}

# ==== ADR-026 R-criteria: reality-contact preconditions =======================
# Amendment 2026-09-17 (R2 redefined 2026-09-23, #2317). v1.1 needs R1–R4 on AT
# LEAST ONE domain, "with every other domain explicitly reported NOT
# INSTRUMENTED rather than silently counted". The per-domain rows below are
# inputs to ANCHOR; print_scorecard does not tally them (see the header).
#
# Weather first (v1.1.1's domain), then cli/__init__.py's VALID_DOMAINS, then
# `options`: the Family-A sleeves the pre-amendment M1/M2 measured. It is not a
# ledger domain and Amendment 2026-09-26 released its binding, but its R status
# stays on the card, reported NOT INSTRUMENTED rather than silently dropped.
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
# R2's to judge, never R1's. Those five names are identical in gmk's deployed copy
# (ae456b1ca) and on main; the sixth, venue_under_review (#2394, panel R1 G1), is new
# with this check and arrives on gmk with it. venue_under_review is uncovered
# too: the venue put the market under its outcome review and has not finalized
# since, so no determination of record exists yet, and the row cannot be
# certified (before it, finalized YES -> disputed read agree and counted covered).
# The seventh, venue_review_released_no_verdict (#2394 round 3), is uncovered for the
# same reason: the review was released by a finalized capture with NO result, so no
# determination of record exists after it (until round 3 it read unreadable_verdict
# and counted covered on the pre-review verdict).
#
# Threshold: 100% of the settled rows in the window (operator decision
# 2026-09-24; the ADR states none). Below it — or with no settled rows at all —
# the domain is NOT INSTRUMENTED (ADR-026 R1). A fully covered domain whose
# newest usable capture is stale or of unmeasurable age FAILs: the instrument
# exists, but the capture path cannot be shown alive.
R1_UNCOVERED_STATES='["missing:no_capture","missing:fetch_error","missing:unverifiable_attachment","missing:venue_reported_no_verdict","inherited_but_unverifiable","venue_under_review","venue_review_released_no_verdict"]'
# Every row state the agreement check can emit — its _FAILING_STATES plus the two
# passing ones (agree, inherited_from_venue); a test pins this equal to the
# check's own constants. The uncovered names above are read with `// 0` (the
# check's Counter omits zero states), so a state it RENAMED would silently count
# as covered: a key outside this vocabulary is an unknown shape and FAILs, and
# the counts must sum to expected_rows (#2327 round 1).
R1_KNOWN_STATES='["agree","mismatch","missing:no_capture","missing:fetch_error","missing:unverifiable_attachment","missing:venue_reported_no_verdict","unreadable_verdict","captures_contradict","our_outcome_is_null","inherited_from_venue","inherited_but_unverifiable","inherited_but_disagrees","venue_under_review","venue_review_released_no_verdict"]'
R1_WINDOW_HOURS=720            # R2's window: the 30 days before the look
R1_MAX_CAPTURE_AGE_HOURS=48    # the agreement script's own freshness limit
R1_THRESHOLD_NOTE="threshold 100% of settled rows — ADR-026 R1, operator decision 2026-09-24"

# The probe runs remotely as `bash -s`, one compact JSON line per domain. The
# report goes out through fd 3 so the script's human-readable rendering (fd 1)
# can be discarded without a temp file; stdin is /dev/null so the child can
# never read the rest of this script off bash's stdin. The first positional
# argument is a label only (a test stub keys on it).
r1_probe_script() {
    printf 'env_file=%q\n' "$REMOTE_ENV"  # the file the preflight checks
    cat <<'PROBE'
shift
repo=$1 hours=$2
shift 2
# A signal (HUP/INT/TERM) never leaves stdout empty: an empty probe is SKIP in check_r1,
# and an interrupted gate input is FAIL. Bash runs the trap once the command in flight
# returns; it prints one fixed line for the domain in flight and each one after it,
# removes the temp file and exits 128+signal. If the signal lands after the filter has
# printed the in-flight domain's row, that domain gets this FAIL line too; check_r1
# takes each domain's LAST line, so FAIL wins. Domains are argv (check_r1's own list).
domains=("$@") next=0 errf=
r1_interrupted() {
    [ -n "$errf" ] && rm -f "$errf"
    while [ "$next" -lt "${#domains[@]}" ]; do
        printf '{"domain": "%s", "error": "probe interrupted by signal %s (stderr withheld)"}\n' \
            "${domains[$next]}" "$1"
        next=$((next + 1))
    done
    exit "$2"
}
trap 'r1_interrupted HUP 129' HUP
trap 'r1_interrupted INT 130' INT
trap 'r1_interrupted TERM 143' TERM
set -a; . "$env_file" 2>/dev/null; set +a; set +x
cd "$repo" || exit 0
# A checker that writes no report (missing, empty, or not a JSON object) FAILs naming
# ONLY its exit code and the class of the exception that closes the LAST traceback in
# its stderr: on 2026-10-16 it died on psycopg2.errors.DiskFull and R1 could only say
# "Expecting value". This is an ALLOWLIST by construction: no other stderr byte, and
# never an exception MESSAGE, reaches the detail. The stderr goes to a temp file (each
# domain truncates it, so a domain never reads another's), is read only for the class
# (the last 64 KiB, minus the line that read began inside), and is removed on exit.
# A class is the first unindented line after a "Traceback (most recent call last):"
# line, up to ": " or the end of that line, and is accepted only if it is 1-120 chars
# of [A-Za-z0-9_.] AND contains a "." (Python module-qualifies every non-builtin class,
# psycopg2.errors.* included) or ends in Error, Exception, Warning, Interrupt or Exit,
# or is StopIteration / StopAsyncIteration; otherwise the detail is a fixed string.
# Residual, wider than one shape: whatever closing traceback line IS exception-shaped is
# named, whatever it spells: dotted (hunter2.SECRET), undotted with an exception suffix
# (hunter2SECRETError), or the closing line of a traceback that an exception MESSAGE
# embeds (the last traceback wins). The output alphabet stays [A-Za-z0-9_.], and this
# stderr is our own checker process's, so it needs our checker to raise or print an
# exception whose class name is a secret.
# A report object (rc 0 or the verdict exit) must carry every kept key: the checker
# always writes all four, and a missing one is FAIL, never a PASS on the rest.
errf=$(mktemp "${TMPDIR:-/tmp}/r1probe.XXXXXX" 2>/dev/null) || errf=
trap '[ -n "$errf" ] && rm -f "$errf"' EXIT
for d in "${domains[@]}"; do
    # max_parallel_workers_per_gather=0: belt and braces with the checker's own SET LOCAL
    # (a 2-worker hash join outgrew gmk's 64 MB /dev/shm; 0 and 1 measured passing).
    # The report is captured whole first, so the checker's own exit code is in hand.
    report=$(PGOPTIONS='-c default_transaction_read_only=on -c max_parallel_workers_per_gather=0' .venv/bin/python \
        scripts/check_determination_agreement.py --domain "$d" --since-hours "$hours" \
        --json /dev/fd/3 3>&1 </dev/null >/dev/null 2>"${errf:-/dev/null}")
    rc=$?
    printf '%s' "$report" | .venv/bin/python -c '
import json, re, sys
domain, errf, rc = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    report = json.load(sys.stdin)
except ValueError:
    report = None
if not isinstance(report, dict):
    rc = rc if re.fullmatch(r"[0-9]{1,3}", rc) else "?"
    raw, start = b"", 0
    try:
        with open(errf, "rb") as fh:
            start = max(0, fh.seek(0, 2) - 65536)
            fh.seek(start)
            raw = fh.read(65536)
    except OSError:
        pass
    if start:
        raw = raw.partition(b"\n")[2]
    cls, in_tb = None, False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line == "Traceback (most recent call last):":
            cls, in_tb = None, True
        elif in_tb and not line.startswith((" ", "\t")):
            in_tb = False
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(?:: |$)", line)
            name = m.group(1) if m else ""
            ok = "." in name or name.endswith(("Error", "Exception", "Warning", "Interrupt", "Exit"))
            ok = ok or name in ("StopIteration", "StopAsyncIteration")
            cls = name if ok and re.fullmatch(r"[A-Za-z0-9_.]{1,120}", name) else None
    if cls:
        why = "rc=%s %s (stderr withheld)" % (rc, cls)
    else:
        why = "checker exited rc=%s with no report (stderr withheld)" % rc
    print(json.dumps({"domain": domain, "error": why}))
    raise SystemExit(0)
keep = ("expected_rows", "state_counts", "capture_age_hours", "capture_age_unmeasurable")
missing = [k for k in keep if k not in report]
if missing:
    why = "a report without key(s) %s is no report" % ",".join(missing)
    print(json.dumps({"domain": domain, "error": why}))
    raise SystemExit(0)
print(json.dumps(dict({k: report.get(k) for k in keep}, domain=domain)))
' "$d" "$errf" "$rc"
    next=$((next + 1))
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
            r_put R1 "$d" SKIP "determination-coverage probe skipped ($NO_REMOTE_WHY)"
        done
        return
    fi
    out=$(r1_probe_script \
        | run_remote "bash -s -- r1-coverage $REMOTE_REPO $R1_WINDOW_HOURS ${R_DOMAINS[*]}")
    if [ -z "$out" ]; then
        for d in "${R_DOMAINS[@]}"; do
            r_put R1 "$d" SKIP "$REMOTE_HOST determination-coverage probe produced no output ($REMOTE_VIA/env/venv?)"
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
        r_put R2 weather SKIP "R2 query skipped ($NO_REMOTE_WHY)"
        r_put R2d weather SKIP "R2d query skipped ($NO_REMOTE_WHY)"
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
    out=$(git show "HEAD:$R2_SQL" | run_remote "$R2_PSQL" 2>&1)
    rc=$?
    if [ "$rc" -eq 255 ]; then
        r_put R2 weather SKIP "$REMOTE_HOST unreachable for the R2 query ($REMOTE_VIA rc=255)"
        r_put R2d weather SKIP "$REMOTE_HOST unreachable for the R2d query ($REMOTE_VIA rc=255)"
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

# --- R3: account reconciliation against the venue's own record ------------------
# Weather: scripts/check_r3.py (ADR-026 §"R3 for a domain traded only on paper"): leg (b)
# per settle over the 30-day window, positions on finalized markets, and the all-history
# cash identity, for the two paper weather books; leg (a) is NOT APPLICABLE (no paper
# order reached the venue). Every other domain has no R3 instrument (ADR-031 form 1.2 is
# unbuilt; sibyl-positions-reconcile copies the broker into both sides, so its drift is
# zero by construction and it is not R3).
#
# R1's pattern: gmk's DEPLOYED copy runs, read-only, env sourced, its report on fd 3 and
# one compact JSON line back. Not HEAD's blob (M1–M3's pattern): check_r3 imports the
# reconciliation engine, so the script and the library it grades with must be one
# deploy. The row reads the report's state, never the exit code:
#   PASS → PASS; FAIL → FAIL; INSUFFICIENT → FAIL, named (R2's convention: never PASS);
#   not deployed on the host → NOT INSTRUMENTED; no report or an unknown shape → FAIL
#   (a reachable instrument answering badly is a broken gate input, as in R1);
#   unreachable (rc 255, over ssh or the local shell) or no output → SKIP; --no-remote or
#   a failed preflight → SKIP, naming its cause (NO_REMOTE_WHY).
R3_PROBE="scripts/check_r3.py"
# ADR-026 §R3 (accepted text): leg (a), against the venue's own statement, is a named
# limit the SCORECARD prints by name. Every R3/weather row names it, whatever its status.
R3_LEG_A="leg (a), the venue statement: NOT APPLICABLE for paper books"
r3_put() { r_put R3 weather "$1" "$2; $R3_LEG_A"; }
R3_OTHER_DOMAINS_NOTE="no reconciliation of positions/fills/cash/realized P&L against the venue's own record exists ($R3_PROBE reconciles the paper weather books only; ADR-031 form 1.2 unbuilt; sibyl-positions-reconcile mirrors the broker into both sides — not R3)"

# The probe runs remotely as `bash -s`; the first positional argument is a label only
# (a test stub keys on it). stdin is /dev/null so the child can never read the rest of
# this script off bash's stdin. It sources the env file the preflight checks, and turns
# tracing off right after, as R1's probe does (#1627).
r3_probe_script() {
    printf 'env_file=%q\n' "$REMOTE_ENV"  # the file the preflight checks
    cat <<'PROBE'
shift
repo=$1
set -a; . "$env_file" 2>/dev/null; set +a; set +x
cd "$repo" || exit 0
if [ ! -f scripts/check_r3.py ]; then
    printf '%s\n' '{"error": "not deployed"}'
    exit 0
fi
PGOPTIONS='-c default_transaction_read_only=on' .venv/bin/python scripts/check_r3.py \
    --json /dev/fd/3 3>&1 </dev/null >/dev/null 2>&1 \
| .venv/bin/python -c '
import json, sys
try:
    report = json.load(sys.stdin)
except ValueError as exc:
    print(json.dumps({"error": "no JSON report (%s)" % exc}))
    raise SystemExit(0)
if not isinstance(report, dict):
    print(json.dumps({"error": "the report is not a JSON object (%s)" % type(report).__name__}))
    raise SystemExit(0)
keep = ("check", "look", "state", "floor", "books")  # the row names leg (a) itself
print(json.dumps({k: report.get(k) for k in keep}))
'
PROBE
}

# Classify the probe's line (compact JSON, or empty) into R3/weather.
r3_classify() {
    local line="$1" err fields state books floor mismatch check names incoherent
    if [ -z "$line" ]; then
        r3_put SKIP "$REMOTE_HOST R3 probe produced no output ($REMOTE_VIA/env/venv?)"
        return
    fi
    err=$(printf '%s' "$line" | jq -r '.error // empty' 2>/dev/null)
    if [ "$err" = "not deployed" ]; then
        r3_put "NOT INSTRUMENTED" "$R3_PROBE is not deployed on $REMOTE_HOST — the instrument is in the repo but has not run where the books live"
        return
    fi
    if [ -n "$err" ]; then
        r3_put FAIL "$R3_PROBE wrote no report on $REMOTE_HOST: $err"
        return
    fi
    # No field may be empty: tab is IFS whitespace, so an empty field anywhere but the
    # end would shift every field after it (the book list and the floor never are).
    fields=$(printf '%s' "$line" | jq -r '
        if (.state | type) != "string" or (.books | type) != "array" or (.books | length) == 0
           or ([.books[] | select((.book | type) != "string" or (.state | type) != "string")]
               | length) > 0
        then "bad"
        else [ .state,
               ([.books[] | select(.state != "PASS")] | length),
               ([.books[] | .book + " " + .state
                  + (if (.counts.reconciled | type) == "number"
                     then ": \(.counts.reconciled) reconciled on \(.settle_dates) dates" else "" end)
                  + (if ((.reasons // []) | length) > 0
                     then " (" + ((.reasons // []) | map(tostring) | join("; ")) + ")" else "" end)
                  + (if ((.failing // []) | type) == "array" and ((.failing // []) | length) > 0
                     then " [failing: "
                          + ([(.failing // [])[:10][] | "\(.ticker) \(.class)"] | join(", "))
                          + (if (.failing | length) > 10
                             then ", +\((.failing | length) - 10) more" else "" end) + "]"
                     else "" end)
                ] | join("; ")),
               ("floor \(.floor.settles // "?") on \(.floor.dates // "?")")
             ] | @tsv end' 2>/dev/null)
    if [ -z "$fields" ] || [ "$fields" = bad ]; then
        r3_put FAIL "unparseable R3 report from $REMOTE_HOST — a reachable instrument answering in an unknown shape is a broken gate input"
        return
    fi
    # The population: exactly the two weather books, under R3/weather's own name. A
    # report that graded one book, or another check's, is a broken gate input, never a
    # verdict on R3/weather (OpenAI, Kimi; tau round 2).
    check=$(printf '%s' "$line" | jq -r '.check | tostring' 2>/dev/null)
    if [ "$check" != "R3/weather" ]; then
        r3_put FAIL "the report is not R3/weather's (check: ${check:0:24}) — a broken gate input"
        return
    fi
    # Compared as an ARRAY: a joined string would let one book named "paper-weather,
    # paper-weather-ensemble" pass for both (OpenAI, Kimi; tau round 3).
    if [ "$(printf '%s' "$line" | jq -r '([.books[].book] | sort) == ["paper-weather","paper-weather-ensemble"]' 2>/dev/null)" != true ]; then
        names=$(printf '%s' "$line" | jq -r '[.books[].book | tostring] | sort | join(" | ")' 2>/dev/null)
        r3_put FAIL "the R3 report does not grade exactly paper-weather and paper-weather-ensemble (it grades: ${names:0:120}) — a broken gate input"
        return
    fi
    # Each book must agree with itself, one level down from overall-vs-books: a PASS book
    # with a failing settle, a stranded or an unresolved position, or without numeric
    # reconciled settles and dates at the report's floor, is a report the real instrument
    # cannot emit, so it names a broken or stale deploy (GLM; tau's verify, round 3).
    incoherent=$(printf '%s' "$line" | jq -r '. as $r | [.books[] | select(.state == "PASS" and (
        ((.failing // []) | length) > 0 or ((.stranded // []) | length) > 0
        or ((.unresolved // []) | length) > 0
        or (.counts.reconciled | type) != "number" or (.settle_dates | type) != "number"
        or ($r.floor.settles | type) != "number" or ($r.floor.dates | type) != "number"
        or .counts.reconciled < $r.floor.settles or .settle_dates < $r.floor.dates))
        | .book] | join(", ")' 2>/dev/null)
    if [ -n "$incoherent" ]; then
        r3_put FAIL "the R3 report does not agree with itself: $incoherent reads PASS over a failing settle, a stranded or an unresolved position, or without reconciled settles and dates at the floor — a broken gate input"
        return
    fi
    IFS=$'\t' read -r state mismatch books floor <<<"$fields"
    case "$state" in
        PASS)
            if [ "$mismatch" != 0 ]; then
                r3_put FAIL "the R3 report does not agree with itself: overall PASS over a book that is not PASS ($books)"
            else
                r3_put PASS "$books ($floor; 30-day window)"
            fi ;;
        FAIL) r3_put FAIL "$books" ;;
        INSUFFICIENT) r3_put FAIL "INSUFFICIENT — never PASS: $books ($floor)" ;;
        *) r3_put FAIL "unknown R3 state '${state:0:24}' from $REMOTE_HOST — not a verdict R3 knows" ;;
    esac
}

check_r3() {
    local d out rc line
    for d in "${R_DOMAINS[@]}"; do
        [ "$d" = weather ] && continue
        r_put R3 "$d" "NOT INSTRUMENTED" "$R3_OTHER_DOMAINS_NOTE"
    done
    if [ "$USE_REMOTE" = 0 ]; then
        r3_put SKIP "R3 probe skipped ($NO_REMOTE_WHY)"
        return
    fi
    out=$(r3_probe_script | run_remote "bash -s -- r3-weather $REMOTE_REPO")
    rc=$?
    if [ "$rc" -eq 255 ]; then
        r3_put SKIP "$REMOTE_HOST unreachable for the R3 probe ($REMOTE_VIA rc=255)"
        return
    fi
    # The last JSON VALUE wins (anything the shell printed first is ignored, as in R1),
    # and it must be an object. A host that answered with no JSON at all answered badly.
    line=$(printf '%s\n' "$out" | jq -c -R 'fromjson?' 2>/dev/null | tail -1)
    if [ -z "$line" ] && [ -n "${out//[[:space:]]/}" ]; then
        r3_put FAIL "$REMOTE_HOST answered the R3 probe without a JSON report"
        return
    fi
    if [ -n "$line" ] && [ "$(printf '%s' "$line" | jq -r 'type' 2>/dev/null)" != object ]; then
        r3_put FAIL "the R3 probe's last JSON answer from $REMOTE_HOST is not an object"
        return
    fi
    r3_classify "$line"
}

# --- R4: settlement-rule branch fixtures through the scorer ------------------------
# Weather: DERIVED from the R4 fixture registry, never a hard-coded string (tau's ruling,
# 2026-09-30).
# - The registry is the EXPECTED_XFAILS sets of the R4 files (#2429).
# - scripts/check_r4.py reads HEAD's committed blobs (the row describes a commit, as R2's
#   SQL does) and prints ONE line, "STATE<TAB>detail":
#   - FAIL naming each unhandled branch and its issue while any remain;
#   - PASS at zero;
#   - NOT INSTRUMENTED only if the registry is absent;
#   - FAIL when the registry cannot be read.
# - No remote: R4 is a property of the repository.
# - Anything but exactly one such line with rc 0 is a broken reader, and so a FAIL, never
#   a PASS.
# Every other domain has no R4 fixtures at all.
R4_PROBE="scripts/check_r4.py"
R4_OTHER_DOMAINS_NOTE="no settlement-rule branch fixtures driven through the scorer exist for this domain (the R4 fixtures, $R4_PROBE's registry, cover weather only)"
check_r4() {
    local d out rc state detail
    for d in "${R_DOMAINS[@]}"; do
        [ "$d" = weather ] && continue
        r_put R4 "$d" "NOT INSTRUMENTED" "$R4_OTHER_DOMAINS_NOTE"
    done
    out=$(python3 "$R4_PROBE" --root . --ref HEAD </dev/null 2>/dev/null)
    rc=$?
    state=${out%%$'\t'*}
    detail=${out#*$'\t'}
    if [ "$rc" -ne 0 ] || [ -z "$out" ] || [ "$(printf '%s\n' "$out" | wc -l)" -ne 1 ] \
        || [ "$state" = "$out" ]; then
        out=${out//$'\n'/ | }  # a row detail is one line
        r_put R4 weather FAIL "the R4 registry reader ($R4_PROBE) gave no one-line row (rc=$rc): ${out:0:160}"
        return
    fi
    case "$state" in
        PASS|FAIL|"NOT INSTRUMENTED") r_put R4 weather "$state" "$detail" ;;
        *) r_put R4 weather FAIL "the R4 registry reader ($R4_PROBE) answered an unknown state: ${state:0:40}" ;;
    esac
}

emit_r_rows() {
    local d c
    for d in "${R_DOMAINS[@]}"; do
        for c in R1 R2 R2d R3 R4; do
            [ -n "$(r_get "$c" "$d")" ] && record "$c/$d" "$(r_get "$c" "$d")" "$(r_detail "$c" "$d")"
        done
    done
}

# --- ANCHOR: the release's domain (and every earlier release's) R1–R4 PASS -------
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
    # The rule (Amendment 2026-09-26): the release's domain, and every domain an
    # earlier v1.1.x shipped on, R1–R4 PASS. Any other anchored domain is
    # reported, never counted.
    local need=("$RELEASE_DOMAIN" ${V11_EARLIER_DOMAINS[@]+"${V11_EARLIER_DOMAINS[@]}"})
    local blocked=() unverifiable=() rot="" anchored="${ANCHORED[*]:-none}"
    for d in "${need[@]}"; do
        domain_anchored "$d" && continue
        found=0; for i in ${could[@]+"${could[@]}"}; do [ "$i" = "$d" ] && found=1; done
        if [ "$found" = 1 ]; then unverifiable+=("$d"); else blocked+=("$d"); fi
        [ "$d" != "$RELEASE_DOMAIN" ] && rot="$rot${rot:+, }$d"
    done
    local rule="v$RELEASE needs R1–R4 PASS on $RELEASE_DOMAIN${V11_EARLIER_DOMAINS[*]:+ and on every earlier v1.1.x domain (${V11_EARLIER_DOMAINS[*]})} (ADR-026 Amendment 2026-09-26)"
    if [ "${#blocked[@]}" -eq 0 ] && [ "${#unverifiable[@]}" -eq 0 ]; then
        record ANCHOR PASS "v$RELEASE's domain $RELEASE_DOMAIN is anchored — anchored (R1–R4 PASS): $anchored${summary:+ — not anchored: $summary}"
    elif [ "${#blocked[@]}" -gt 0 ]; then
        record ANCHOR FAIL "$rule — not anchored: $summary${rot:+ — anti-rot: lost its anchoring since an earlier v1.1.x shipped on it: $rot} — anchored (R1–R4 PASS): $anchored"
    else
        record ANCHOR SKIP "$rule — unverifiable (only SKIPs block): ${unverifiable[*]} — $summary"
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
# Amendment 2026-09-26 binds M1–M5 to the release's domain:
#   M1–M3 → the release's domain: the weekly family run and the registry's
#     family (check_v111_weather.py). M3 is the weather K chain now, not code
#     greps, so it is bound too (tau's ruling).
#   M4 → the release's domain (its reader is not built yet).
#   M5 → the release's domain, handled inside check_m5, so its uncounted
#     per-domain rows keep their own labels.
#   M6, M7 (C8/C10/C11), M8, M9 → none: release hygiene reads no domain's
#     data, so they never go VOID and gate as before.
m_bound_domain() {
    case "$1" in
        M1|M2|M3|M4) printf '%s' "$RELEASE_DOMAIN" ;;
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
        echo "R: anchored domains: ${ANCHORED[*]:-none} — v$RELEASE needs R1–R4 PASS on $RELEASE_DOMAIN${V11_EARLIER_DOMAINS[*]:+ and on ${V11_EARLIER_DOMAINS[*]}} (ADR-026 Amendment 2026-09-26)"
        echo "M: $mp PASS · $mw WARN · $mf FAIL · $ms SKIP · $mv VOID (VOID = bound to an unanchored domain: listed, never a FAIL, never a PASS)"
    fi
    if [ "$fails" -gt 0 ] || [ "${#M_VOIDS[@]}" -gt 0 ]; then
        local why="$fails gate(s) FAIL, $skips unverifiable"
        if [ "${#M_VOIDS[@]}" -gt 0 ]; then
            local joined="" v
            for v in "${M_VOIDS[@]}"; do joined="$joined${joined:+; }$v"; done
            why="$why, ${#M_VOIDS[@]} M-criteria VOID ($joined) — v$RELEASE needs all nine M-criteria to pass on $RELEASE_DOMAIN"
        fi
        echo "VERDICT: NOT READY — $why"
        if [ "${#M_VOIDS[@]}" -gt 0 ]; then
            echo "REMEDY: M1–M5 are bound to $RELEASE_DOMAIN for v$RELEASE (ADR-026 Amendment 2026-09-26); they count once $RELEASE_DOMAIN is anchored (R1–R4 PASS). Shipping on another domain is a later v1.1.x, bound by its own amendment"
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
    remote_preflight
    if [ "$V11" = 1 ]; then
        section "R — reality-contact preconditions per domain (ADR-026 amendment 2026-09-17; inputs to ANCHOR, not counted themselves)"
        check_r1; check_r2; check_r3; check_r4
        emit_r_rows
        evaluate_anchor
        section "M — consequences, bound to v$RELEASE's domain ($RELEASE_DOMAIN): VOID while it is not anchored (never FAIL, never PASS)"
        M_SECTION_START=${#GATES[@]}
        run_m M1 check_m1; run_m M2 check_m2; run_m M3 check_m3
        run_m M4 check_m4; run_m M5 check_m5; run_m M6 check_m6
        run_m M7 check_m7; run_m M8 check_m8; run_m M9 check_m9
        record_released_bindings
        TITLE="ADR-026 v$RELEASE ($RELEASE_DOMAIN) readiness scorecard"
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
