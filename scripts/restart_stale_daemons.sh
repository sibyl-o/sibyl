#!/usr/bin/env bash
# Restart Sibyl daemons (user AND system scope) running stale code after a `git pull`.
#
# WHY: the persistent daemons (sibyl-dispatch-listener, sibyl-dashboard, every
# sibyl-paper-* trader, the options/spot/ibkr services, ...) import the sibyl
# package ONCE at startup, so a `git pull` alone leaves them on stale code until
# restarted. The retired 2-min oneshot dispatch timer re-exec'd the venv each
# fire and never needed this; the event-driven listener and every other
# long-running daemon do. This was a silent footgun — code shipped, daemons
# kept running the old module.
#
# SOAK-SAFE (verified): restarting a paper trader does NOT affect ADR-004 soak
# progress. Soak is measured from durable state, not process uptime —
#   - soak clock   = wall-clock since the model's registered_at (model registry)
#   - settlements  = count from Postgres since soak_start
#   - positions/PnL= persisted to PG (migration 003), reloaded on startup
# (see src/sibyl/monitoring/paper_soak.py). A restart costs only a brief trading
# gap, reconciled cleanly from PG on startup (post-#668 there are no
# false-positive reconciliation halts, so the guardrail-clean streak holds).
#
# Restarts are STAGGERED so 28 daemons don't reconnect to PG at once. Usually
# invoked (backgrounded) by the post-merge git hook installed via
# scripts/install_post_merge_hook.sh; safe to run by hand.
#
# SYSTEM SCOPE (added 2026-06-27, gmk audit): the post-merge hook runs as user
# `sibyl` and historically restarted only --user units, so SYSTEM-scope sibyl-*
# daemons (sibyl-equities-paper, sibyl-options-*, sibyl-tournament@*,
# sibyl-paper-vrp, ...) silently kept running pre-pull code for weeks (the audit
# found ~10 of them 25 days / 498 commits stale). This script now also refreshes
# system scope, BEST-EFFORT: it needs root, so it probes passwordless `sudo -n`
# and, when that isn't available, prints the exact manual command instead of
# hanging the detached hook on a password prompt. To automate, grant a narrow
# NOPASSWD rule (visudo):
#   sibyl ALL=(root) NOPASSWD: /usr/bin/systemctl restart sibyl-*, /usr/bin/systemctl daemon-reload
#
# Usage:
#   restart_stale_daemons.sh [--since <sha>] [--all] [--dry-run] [--no-system]
#     --since <sha>  only act if `git diff <sha> HEAD` changed daemon code
#                    (default: ORIG_HEAD if present). No code change ⇒ no-op.
#     --all          ignore the diff gate; restart regardless.
#     --dry-run      print what would restart, change nothing.
#     --no-system    only restart user-scope units (skip the system-scope pass).
#
# Env: SIBYL_RESTART_STAGGER_S (default 2) — seconds between restarts.
#      SIBYL_RESTART_SYSTEM_SCOPE (default 1) — set 0 to skip system scope.
set -uo pipefail

DRY_RUN=0
FORCE=0
SINCE=""
NO_SYSTEM=0
STAGGER="${SIBYL_RESTART_STAGGER_S:-2}"
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --all | --force) FORCE=1 ;;
        --no-system) NO_SYSTEM=1 ;;
        --since) SINCE="${2:-}"; shift ;;
        *) ;;
    esac
    shift
done

log() { printf '[restart-daemons] %s\n' "$*"; }

# The paths that make a pull unsafe to auto-restart (the diff gate below).
# - A migration REVISION: only one changes the schema.
# - Under ocaml/, FAIL-CLOSED: any changed path defers unless it is on this deny-list
#   of known non-build files. An allow-list of build inputs misses the next one (an
#   included dune.inc, a data file a rule embeds), and a miss restarts daemons onto a
#   stale binary; the deny-list's worst case is a deferred restart. docs/ counts only
#   by a non-build extension, and test/*.py and the docs are safe only while no dune
#   rule names a .py, a .md or docs/: a test reads every tracked dune file for one.
MIGRATION_REVISION='^migrations/versions/.+\.py$'
OCAML_NON_BUILD='^ocaml/(.+\.md|docs/.+\.(md|png|svg|jpg|txt)|\.gitignore|test/.+\.py)$'

# Every path in $changed matching the ERE $1. It reads ALL of its input: a
# `printf | grep -q` stops at the first match, and under pipefail a list larger than
# the pipe buffer then dies of SIGPIPE (141), so the test reads FALSE. Measured
# 2026-10-06 with 6,000 paths and the revision first: no deferral, 5 runs of 5. Every
# gate here would fail OPEN on exactly the large pulls it exists for.
changed_matching() { printf '%s\n' "$changed" | grep -E "$1" || true; }

# A deferral must be a TRACKED STATE, not a memory. This script runs DETACHED
# from a git hook, so its stdout usually goes nowhere a human will ever read —
# an early `exit 0` that leaves no artifact makes "why is this box stale?"
# unanswerable an hour later. Every non-trivial early exit drops a marker.
defer_marker() {
    [ "${DRY_RUN:-0}" -eq 1 ] && return 0
    mkdir -p data/deploy 2>/dev/null || return 0
    printf '{"reason": "%s", "detail": "%s", "at": "%s"}\n' \
        "$1" "${2:-}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        > data/deploy/pending-restart.json 2>/dev/null || true
    return 0
}

cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)" || exit 0

# 1. Gate: did the pull actually change code the daemons import? A docs/tests
#    only pull restarts nothing. --all bypasses the gate.
if [ "$FORCE" -eq 0 ]; then
    if [ -z "$SINCE" ] && git rev-parse --verify -q ORIG_HEAD >/dev/null 2>&1; then
        SINCE="$(git rev-parse ORIG_HEAD)"
    fi
    if [ -n "$SINCE" ]; then
        changed="$(git diff --name-only "$SINCE" HEAD 2>/dev/null || true)"
        # SCHEMA SAFETY: if the pull brought new/changed migrations, the DB may
        # not be migrated yet — restarting daemons onto code that expects the
        # new schema crash-loops them. Defer to ./scripts/deploy-local.sh, which
        # runs `alembic upgrade heads` BEFORE restarting. Don't auto-restart.
        # Only a REVISION changes the schema: a .py under migrations/versions/ (any
        # depth, so a nested revision directory still defers). README.md, env.py,
        # alembic.ini and script.py.mako do not; matching all of migrations/ let a
        # docs-only merge defer every restart (2026-10-06).
        if [ -n "$(changed_matching "$MIGRATION_REVISION")" ]; then
            log "migrations changed — NOT auto-restarting (would risk un-migrated schema)."
            log "  run ./scripts/deploy-local.sh (smoke → alembic upgrade heads → restart) instead."
            defer_marker "migrations_changed" "$SINCE..HEAD"
            exit 0
        fi
        # CONFIG SAFETY: a config change is a BEHAVIOUR change, and this repo
        # pre-registers those. Nine live paper books read their config straight
        # out of the checkout (configs/*.toml in their ExecStart), so a pull that
        # touched configs/ has already staged new parameters for them — and this
        # script would then make those parameters live, fleet-wide, with no
        # per-file review and no operator decision.
        #
        # That matters more here than elsewhere: the autonomous dev loop pushes to
        # main, so the author of a config change is not necessarily a human. An
        # unregistered parameter change reaching a live book by way of an
        # unrelated pull is the pre-registration contract broken by accident.
        #
        # The file still lands. It just does not become live silently — which is
        # the whole distinction between a source of truth and a deploy.
        # Deferral is now PER UNIT, not fleet-wide. The first version exited 0
        # here, which withheld the CODE restart from every daemon on the box over
        # a config file none of them read: measured on this repo, 62 of 890
        # commits in 90 days touched configs/, and 50 of those ALSO touched src/.
        # So ~50 code deploys would have been silently skipped — the exact
        # staleness this script exists to prevent, reported as exit 0 success.
        #
        # The protection is real but narrow: a book that reads its config at
        # STARTUP keeps the old parameters while it is not restarted. That is
        # worth preserving for the affected book, and worth nothing to the rest.
        CHANGED_CONFIGS="$(printf '%s\n' "$changed" | grep -E '^configs/.*\.toml$' || true)"
        if [ -n "$CHANGED_CONFIGS" ]; then
            log "configs/ changed — those units are deferred, the REST still restart:"
            printf '%s\n' "$CHANGED_CONFIGS" | while read -r c; do [ -n "$c" ] && log "    $c"; done
            log "  review, then restart the deferred unit(s) deliberately:"
            log "    git diff $SINCE..HEAD -- configs/"
            defer_marker "configs_changed" "$SINCE..HEAD"
        fi
        # OCAML SAFETY: the dx engines exec a COMPILED binary, and nothing here
        # rebuilds it — only deploy-local.sh runs `dune build`. Restarting after
        # an ocaml/ change re-execs the SAME stale binary, so the restart looks
        # like convergence and achieves nothing. Worse than the no-op it
        # resembles: the daemon now reports the new sha (build.env is rewritten
        # below) while running the old binary, which is a confidently wrong
        # provenance record rather than a missing one.
        #
        # Same resolution as migrations: this path cannot do the work safely
        # (dune build needs opam and can fail), so it defers rather than
        # pretending.
        # FAIL-CLOSED (OCAML_NON_BUILD above): every changed ocaml/ path defers except
        # a known non-build file. That keeps ocaml/configs/*.toml in, the live configs
        # the dx-deribit units pass as `-config` (top-level configs/ has its own gate
        # above; this is the only guard on these), and lets a README, the design docs
        # or a test's Python reference script restart normally (2026-10-06, the
        # migrations/ defect's twin).
        ocaml_build="$(changed_matching '^ocaml/' | grep -vE "$OCAML_NON_BUILD" || true)"
        if [ -n "$ocaml_build" ]; then
            log "ocaml/ changed — NOT auto-restarting (the binary is not rebuilt here)."
            log "  run ./scripts/deploy-local.sh (dune build → restart) instead."
            defer_marker "ocaml_changed" "$SINCE..HEAD"
            exit 0
        fi
        # DEPS SAFETY: restarting against a venv that was never synced just
        # reloads the OLD deps (e.g. a security bump that silently never takes
        # effect; observed 2026-06-04 when an idna CVE bump needed a manual uv
        # sync after the hook had already restarted).
        #
        # DERIVED, not windowed (2026-07-31). This used to grep the
        # `git diff ORIG_HEAD..HEAD` file list for pyproject/uv.lock. That gate
        # is windowed, and the window MOVES: the next pull advances ORIG_HEAD,
        # the uv.lock change falls out of the window, and the pull after that
        # cheerfully restarts every daemon against a venv that was never synced
        # — leaving no durable trace at all, because this early `exit 0` never
        # reaches log_deploy_event(). Strictly worse than the bug it prevents.
        #
        # Derived instead: the venv carries the hash of the uv.lock it was
        # synced from (written by deploy-local.sh Step 2.4). A sync is owed iff
        # that key is missing or differs — so a successful sync clears this BY
        # CONSTRUCTION, and it stays correct however many pulls go by.
        want_lock_sha=""
        if [ -f uv.lock ]; then
            want_lock_sha="$( { sha256sum uv.lock 2>/dev/null || shasum -a 256 uv.lock 2>/dev/null; } | awk '{print $1}')"
        fi
        have_lock_sha="$(cat .venv/.sibyl-uv-lock-sha256 2>/dev/null || true)"
        if [ -n "$want_lock_sha" ] && [ "$want_lock_sha" != "$have_lock_sha" ]; then
            log "venv synced from a different uv.lock — NOT auto-restarting (venv would be stale)."
            log "  run ./scripts/deploy-local.sh (uv sync → restart) instead."
            # A deferral must be a TRACKED STATE, not a memory: the old early
            # exits left nothing behind, so "why is this box stale?" was
            # unanswerable an hour later.
            mkdir -p data/deploy 2>/dev/null || true
            printf '{"reason": "venv_lock_mismatch", "want": "%s", "have": "%s", "at": "%s"}\n' \
                "$want_lock_sha" "$have_lock_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
                > data/deploy/pending-restart.json 2>/dev/null || true
            exit 0
        fi
        # `deploy/systemd-user/` counts as daemon-relevant. It was missing, so a
        # pull that changed ONLY a unit file — an added EnvironmentFile=, a
        # changed ExecStart, a new drop-in — was classified "docs/tests only"
        # and restarted nothing, leaving systemd on the old definition with no
        # trace. Unit files are the daemons' code as much as src/ is.
        if [ -n "$changed" ] && [ -z "$(changed_matching \
            '^(src/sibyl/|scripts/|configs/|deploy/systemd-user/|pyproject\.toml|uv\.lock)')" ]; then
            log "no daemon-relevant code changed (docs/tests only) — nothing to restart"
            exit 0
        fi
    fi
fi

# 2. user-scope systemd reachable? (only on the daemon host, e.g. gmk; a no-op
#    on the Mac dev box or a non-interactive shell without a user bus).
if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
    log "no reachable user systemd here (not the daemon host) — nothing to do"
    exit 0
fi

# Watchdog suppression: log the deploy timestamp so
# scripts/sibyl_alert_process_watchdog.sh can subtract expected bounces
# (±120s window) from its flap count. No-op on dry-run so an exploratory pass
# doesn't poison real-flap detection. Called ONCE per real deploy.
log_deploy_event() {
    [ "$DRY_RUN" -eq 1 ] && return 0
    : "${HOME:=/home/sibyl}"
    local d=/home/sibyl/sibyl/data/deploy
    # Only append if the dir is creatable (no-op off the daemon host); chain so a
    # failed mkdir doesn't leak a redirect-open error before 2>/dev/null applies.
    mkdir -p "$d" 2>/dev/null && date +%s >> "$d/restart-events.log" 2>/dev/null
    return 0
}

# Target discovery is SHARED with deploy-local.sh (2026-07-31). This file used
# to carry its own copy whose awk was the bare `{print $1}` form — it never
# received the glyph-agnostic hardening deploy-local.sh got, so a `●` on a
# failed unit's line shifted the name out of $1. Two near-identical discovery
# functions drifting apart is the same defect class as an auditor that probes a
# different projection than the actuator; there is now one function.
# shellcheck source=scripts/lib/systemd_targets.sh
. "$(git rev-parse --show-toplevel 2>/dev/null || echo .)/scripts/lib/systemd_targets.sh"
# Shared build-provenance writer — the SAME function deploy-local.sh uses, so
# the two convergence paths cannot stamp differently.
# shellcheck source=scripts/lib/build_stamp.sh
. "$(git rev-parse --show-toplevel 2>/dev/null || echo .)/scripts/lib/build_stamp.sh"

list_persistent_units() { sibyl_list_persistent_units "$@"; }

# 3. Enumerate persistent daemons up front, in BOTH scopes.
#
# Captured in the CURRENT shell, not `mapfile -t x < <(...)`. Process
# substitution discards the callee's exit status, and the lister deliberately
# returns 2 for COULD NOT ASK — so a dbus hiccup or a systemctl failure produced
# an EMPTY array, which fell into the "no running persistent sibyl daemons
# found" branch below and exited 0. A discovery failure reported as "nothing to
# do", on the one path whose entire job is noticing stale daemons.
#
# deploy-local.sh had the identical defect and fixed it; this file kept it,
# because a shared lister only helps if every consumer honours its contract.
user_rc=0; sys_rc=0
user_out="$(list_persistent_units --user)" || user_rc=$?

SYSTEM_SCOPE="${SIBYL_RESTART_SYSTEM_SCOPE:-1}"
[ "$NO_SYSTEM" -eq 1 ] && SYSTEM_SCOPE=0
sys_out=""
if [ "$SYSTEM_SCOPE" = "1" ]; then
    sys_out="$(list_persistent_units)" || sys_rc=$?
fi

if [ "$user_rc" -ne 0 ] || [ "$sys_rc" -ne 0 ]; then
    log "DISCOVERY FAILED (user rc=$user_rc, system rc=$sys_rc) — refusing to report"
    log "  'nothing to restart' for a fleet this script could not enumerate."
    defer_marker "discovery_failed" "user_rc=$user_rc system_rc=$sys_rc"
    exit 1
fi

user_units=(); sys_units=()
# `mapfile` on an empty string yields ONE empty element, not zero, which would
# masquerade as a one-unit fleet and then fail to restart "".
if [ -n "$user_out" ]; then mapfile -t user_units <<< "$user_out"; fi
if [ -n "$sys_out" ]; then mapfile -t sys_units <<< "$sys_out"; fi

if [ "${#user_units[@]}" -eq 0 ] && [ "${#sys_units[@]}" -eq 0 ]; then
    log "no running persistent sibyl daemons found (user or system)"
    exit 0
fi

log_deploy_event

# 3b. INSTALL unit definitions, then STAMP the build — both BEFORE any restart.
#
# Neither step existed here, and each produced a distinct silent corruption:
#
#   * unit files: `daemon-reload` re-reads what is INSTALLED, and the installed
#     units are plain copies under ~/.config/systemd/user. A pull that changed a
#     unit file changed only the checkout, so the restart below started daemons
#     from the OLD definition — including, for this change, without the
#     `EnvironmentFile=` that carries the build sha at all.
#
#   * build.env: systemd pins EnvironmentFile= at exec. Restarting daemons onto
#     NEW code while the stamp still held the PREVIOUS sha meant every process
#     started here reported the wrong build for its entire lifetime, into the
#     ledger the 2026-08-19 look reads. A confidently wrong provenance record is
#     worse than an absent one — build_sha() returning None is honest.
#
# Both are FATAL and both precede the restarts, so a failure leaves the box on
# its current build rather than half-converged with a lying stamp.
if [ "$DRY_RUN" -eq 0 ]; then
    if [ -f scripts/sync_user_units.sh ]; then
        if ! bash scripts/sync_user_units.sh --strict; then
            log "unit installation FAILED — NOT restarting (daemons would start from the OLD definitions)."
            defer_marker "unit_sync_failed" "sync_user_units.sh --strict"
            exit 1
        fi
    fi
    # `${have_lock_sha:-}` — it is only assigned inside the diff-gate branch, so
    # `--all` (which skips that branch) would trip `set -u` here.
    if ! new_sha="$(sibyl_write_build_provenance "$PWD" "${have_lock_sha:-}")"; then
        log "could not write build provenance — NOT restarting (daemons would report the WRONG build)."
        defer_marker "build_stamp_failed" ""
        exit 1
    fi
    log "stamped build ${new_sha:0:12} before restart"
fi

restarted=()
skipped=()
deferred=()

# Does this unit's ExecStart name a config that changed in this pull?
#
# Resolved from the unit's OWN ExecStart, never a guessed filename: this repo
# carries twin `paper-mlb.toml`/`paper_mlb.toml` files with opposite semantics
# and only ExecStart says which one a unit actually reads.
unit_reads_changed_config() {
    [ -z "${CHANGED_CONFIGS:-}" ] && return 1
    local unit="$1" scope="$2" execstart cfgs cfg base c
    execstart="$(systemctl $scope show "$unit" -p ExecStart --value 2>/dev/null || true)"
    [ -z "$execstart" ] && return 1
    # EVERY `--config <path>` and `--registry <path>` the ExecStart names (review 2, PR
    # #2705): the book recorders read configs/book_recorder_series.toml via `--registry`,
    # so a gate that saw only `--config` restarted the live weather recorder straight into
    # an edited registry. A unit naming both flags defers on either file.
    cfgs="$(printf '%s' "$execstart" | grep -oE -- '--(config|registry)[= ]+[^ ]+' | sed -E 's/^--(config|registry)[= ]+//' || true)"
    [ -z "$cfgs" ] && return 1
    while read -r cfg; do
        # Strip shell quoting with parameter expansion. A unit that quotes its path
        # yields `configs/autopilot.toml'` — a distinct string from the same file
        # unquoted, which is how the twin audit once reported a file against itself.
        cfg="${cfg%\"}"; cfg="${cfg#\"}"; cfg="${cfg%\'}"; cfg="${cfg#\'}"
        [ -n "$cfg" ] || continue
        base="$(basename "$cfg")"
        # Here-string, NOT a pipe: a piped `while` runs in a subshell, so `return 0`
        # inside it would exit the subshell and the function would report "no match"
        # for every unit — deferring nothing while looking like it worked.
        #
        # Matched on BASENAME, which is deliberately conservative: a repo
        # `configs/paper_mlb.toml` also matches a unit reading
        # `/etc/sibyl/paper_mlb.toml`, a different file. Deferring a unit that did
        # not strictly need it costs one delayed restart; restarting one that did
        # need deferring is the behaviour change this gate exists to prevent.
        while read -r c; do
            [ -n "$c" ] || continue
            [ "$(basename "$c")" = "$base" ] && return 0
        done <<< "$CHANGED_CONFIGS"
    done <<< "$cfgs"
    return 1
}

# 4. USER scope (the original behavior — no root needed).
for u in "${user_units[@]}"; do
    if unit_reads_changed_config "$u" "--user"; then
        deferred+=("$u(user,config-changed)"); continue
    fi
    if [ "$DRY_RUN" -eq 1 ]; then restarted+=("$u(user,dry)"); continue; fi
    if systemctl --user restart "$u" 2>/dev/null; then restarted+=("$u(user)")
    else skipped+=("$u(user-FAILED)"); fi
    sleep "$STAGGER"
done

# 5. SYSTEM scope (best-effort, needs root — see header). Fail-soft: if
#    passwordless sudo isn't available in this (detached hook) context, print the
#    exact manual command instead of blocking on a password prompt.
if [ "${#sys_units[@]}" -gt 0 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        for u in "${sys_units[@]}"; do restarted+=("$u(system,dry)"); done
    elif sudo -n systemctl --version >/dev/null 2>&1; then
        for u in "${sys_units[@]}"; do
            if unit_reads_changed_config "$u" ""; then
                deferred+=("$u(system,config-changed)"); continue
            fi
            if sudo -n systemctl restart "$u" 2>/dev/null; then restarted+=("$u(system)")
            else skipped+=("$u(system-FAILED)"); fi
            sleep "$STAGGER"
        done
    else
        log "system-scope: ${#sys_units[@]} persistent sibyl daemon(s) need root, but passwordless sudo is unavailable here — NOT restarted."
        log "  RUN MANUALLY:  sudo systemctl restart ${sys_units[*]}"
        log "  then:          sudo systemctl daemon-reload"
        log "  (or grant the NOPASSWD rule in this script's header to automate it)"
        for u in "${sys_units[@]}"; do skipped+=("$u(system-needs-root)"); done
    fi
fi

log "restarted ${#restarted[@]}: ${restarted[*]:-none}"
[ "${#skipped[@]}" -gt 0 ] && log "skipped ${#skipped[@]}: ${skipped[*]}"
# Deferred units are NAMED, not summed. "3 deferred" tells an operator nothing
# about which book is running old code an hour later; the whole reason this
# script drops markers is that an unexplained early exit is unanswerable later.
if [ "${#deferred[@]}" -gt 0 ]; then
    log "deferred ${#deferred[@]} (config changed — restart deliberately): ${deferred[*]}"
fi

# Clear the deferral marker LAST, only now that the restarts have actually run
# (round-7 panel: clearing it right after the stamp meant a crash mid-restart
# left a half-converged box with NO marker — the marker is the only control
# plane this detached script has). A restart FAILURE above is still visible in
# `skipped`, and the marker describes deferrals, not per-unit failures.
#
# ...unless something is STILL deferred. The config gate no longer exits early,
# so this line is now reachable with deferred work outstanding — clearing the
# marker there would erase the only record that a book is deliberately running
# an old config, which is precisely the "why is this box stale?" question the
# marker exists to answer.
if [ "$DRY_RUN" -eq 0 ] && [ "${#deferred[@]}" -eq 0 ]; then
    rm -f data/deploy/pending-restart.json 2>/dev/null || true
fi
exit 0
