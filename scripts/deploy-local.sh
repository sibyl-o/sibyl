#!/usr/bin/env bash
# Local deploy (the REAL gmk deploy path): smoke-test, migrate, sync env,
# restart paper-trading services.
#
# Usage:
#   ./scripts/deploy-local.sh            # crypto + dashboard (default)
#   ./scripts/deploy-local.sh --full     # + cascade-restart ALL sibyl-* user
#                                          units so they don't run stale code
#                                          (DEP-6 version-skew fix)
# Env:
#   SIBYL_DEPLOY_REQUIRE_CI=1  — fail if HEAD's CI/Test aren't green
#                                (default: advisory warn only)
#   SIBYL_DEPLOY_SKIP_MIGRATE=1 — skip the alembic upgrade step
#   SIBYL_DEPLOY_SKIP_OCAML=1   — skip the OCaml `dune build` step
#   SIBYL_DEPLOY_ALLOW_UNVERIFIED=1 — proceed when NOTHING proved it is running
#                                this build (current=0). Fails loudly by default.
#   SIBYL_DEPLOY_FINITE_UNITS="a.service b.service" — units that legitimately
#                                run to completion and exit. Only a DECLARED
#                                unit may end `inactive` and still pass; for
#                                every other unit an exit is a deploy failure,
#                                because nothing systemd reports distinguishes
#                                a worker that finished from a daemon that died.
#
# Concurrency: holds a non-blocking flock on /tmp/sibyl-deploy-local.lock
# so two parallel sessions can't race through "smoke → migrate → restart".
set -euo pipefail

# Convergence is the DEFAULT (2026-07-31). It used to be opt-in behind --full,
# which meant the default deploy restarted nothing that mattered and still
# printed "Deploy complete."
#
# The soak argument cuts the other way from how it was originally read: a
# restart is a VISIBLE perturbation — timestamped, logged, excludable, even
# pre-registerable. A MISSED restart is invisible: the soak silently measures
# build N-1 while the operator attributes it to N. You can pre-register around
# restarts; you cannot pre-register around unknown staleness. Asymmetric risk,
# so stillness is what you opt into, not correctness.
#
# --full is kept as an accepted no-op so existing runbooks/muscle memory (and
# the post-merge hook's guidance) do not start hard-exiting 64.
DEFER_RESTART=0
for arg in "$@"; do
    case "$arg" in
        --full) : ;;  # now the default; accepted for back-compat
        --defer-restart) DEFER_RESTART=1 ;;
        *) echo "unknown arg: $arg" >&2; exit 64 ;;
    esac
done

# ── Concurrency guard ─────────────────────────────────────────────────
LOCK_FILE="${SIBYL_DEPLOY_LOCK:-/tmp/sibyl-deploy-local.lock}"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    other_pid=$(cat "${LOCK_FILE}.pid" 2>/dev/null || echo "?")
    echo "FAIL: another deploy-local.sh is in progress (pid=$other_pid, lock=$LOCK_FILE)" >&2
    echo "      re-run after it exits, or remove the lock file if stale." >&2
    exit 75  # EX_TEMPFAIL — operator can re-run
fi
echo "$$" > "${LOCK_FILE}.pid"
trap 'rm -f "${LOCK_FILE}.pid"' EXIT

log() { echo "==> $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

# Overridable so the script is testable at all (the fault-injection suite in
# tests/unit/scripts/ drives the REAL script against a scratch root).
cd "${SIBYL_DEPLOY_ROOT:-/home/sibyl/sibyl}"
DEPLOY_ROOT="$PWD"

# Shared target discovery — the SAME function the postcondition check uses.
# shellcheck source=scripts/lib/systemd_targets.sh
. "$DEPLOY_ROOT/scripts/lib/systemd_targets.sh"
# Shared build-provenance writer — the SAME function the post-merge hook uses.
# shellcheck source=scripts/lib/build_stamp.sh
. "$DEPLOY_ROOT/scripts/lib/build_stamp.sh"

# Step 0: CI-green advisory (DEP-3 — the live path had NO CI gate at all).
# Advisory by default so an operator can still hotfix-deploy; set
# SIBYL_DEPLOY_REQUIRE_CI=1 to make it blocking.
HEAD_SHA="$(git rev-parse HEAD 2>/dev/null || echo "")"
if [ -n "$HEAD_SHA" ] && [ -x scripts/ci_green_check.sh ]; then
    log "Checking CI status for HEAD ($HEAD_SHA)..."
    if bash scripts/ci_green_check.sh "$HEAD_SHA"; then
        log "CI green for HEAD."
    else
        rc=$?
        if [ "$rc" = "1" ]; then
            if [ "${SIBYL_DEPLOY_REQUIRE_CI:-}" = "1" ]; then
                fail "A gating workflow is RED for HEAD. Refusing (SIBYL_DEPLOY_REQUIRE_CI=1)."
            fi
            log "WARNING: a gating workflow is RED for HEAD — deploying anyway (advisory)."
        else
            log "WARNING: CI status unverified for HEAD (rc=$rc) — deploying anyway (advisory)."
        fi
    fi
fi

# Step 1: Sync environment. MUST run BEFORE the smoke test (2026-07-31).
#
# It used to run after, which was a bootstrap deadlock AND a meaningless gate:
#   * deadlock — the smoke test invokes pytest, which only this step installs.
#     A venv lacking dev extras hard-failed at the test and exited (fail => 1)
#     before ever reaching the sync, so the environment could never self-heal;
#     every later deploy failed identically until a human ran `uv sync` by hand.
#     Observed live on gmk 2026-07-31. (A deadlock, not a hang — a reviewer
#     grepping for a hang will find nothing.)
#   * meaningless — the test ran against the PREVIOUS venv: new source against
#     old pins, a configuration that never exists in production. A pass proved
#     nothing about what was about to run and a failure could be spurious.
#
# MUST be `--extra prod` (the deploy.conf source-of-truth set), NOT just
# `dashboard`: a bare `--extra dashboard` is declarative and STRIPS every prod
# extra (torch/xgboost/sqlalchemy/alembic/db/deep/crypto-ml/...), which then
# (a) breaks Step 2.5 `alembic upgrade` — alembic lives in the db extra — and
# (b) crash-loops the paper daemons restarted in Step 3 (they import torch et al).
# `prod` is a superset of `dashboard` (pyproject prod bundles dashboard). `dev`
# adds pytest for the smoke test + alembic-via-`uv run`. Recovered from a live
# break of exactly this on gmk, 2026-06-11.
log "Syncing Python environment (prod + dev)..."
uv sync --extra prod --extra dev

# Step 1.5: Smoke tests — now against the environment that will actually run.
# (paths are existence-checked by scripts/check_smoke_paths.sh)
#
# `.venv/bin/python -m pytest`, NOT `uv run pytest`: `uv run` re-resolves the
# environment from its own flags and can strip the prod extras just installed
# above — the same declarative-strip hazard the comment above litigates. The
# explicit interpreter sidesteps the question rather than betting on it.
log "Running smoke tests..."
.venv/bin/python -m pytest tests/unit/markets/ tests/unit/config/ -q -p no:randomly \
    || fail "Smoke tests failed"

# Step 2.3: Rebuild the OCaml engine — BEFORE migrations/restarts, on purpose.
# OCaml source ships in the same git pulls as Python, but deploy-local.sh only
# ever synced Python deps (`uv sync`) + migrations — the OCaml binary was NEVER
# rebuilt here. So a pull that advanced OCaml left the installed binary stale:
# `sibyl-dx-kernel.service` crash-looped `unknown subcommand serve` because it
# was running a 2026-05-27 build that predated the `serve` subcommand. Rebuild
# in-place so the dx-kernel / IPC consumers run code that matches the checkout.
# Ordering: build FIRST so a `dune build` failure (fail() → exit) leaves the
# system COMPLETELY untouched — no migration applied, no service restarted —
# rather than a still-running service executing old code against a freshly
# migrated schema. The later restart still picks up this fresh binary.
# Gating: a present OCaml project with NO opam on PATH FAILS loudly — such a host
# would otherwise silently ship a stale binary (the exact bug). Only a genuinely
# absent project log-and-skips. SIBYL_DEPLOY_SKIP_OCAML=1 is the deliberate
# escape hatch (mirrors SKIP_MIGRATE). `opam exec --` runs dune inside opam's
# switch without the `eval "$(opam env)"` pitfall (a failed opam env evaluates to
# `eval ""` → rc 0, silently leaving dune un-environmented).
if [ "${SIBYL_DEPLOY_SKIP_OCAML:-}" = "1" ]; then
    log "Skipping OCaml rebuild (SIBYL_DEPLOY_SKIP_OCAML=1)."
elif [ -f ocaml/dune-project ]; then
    command -v opam >/dev/null 2>&1 || fail "OCaml project present but opam not found on PATH; set SIBYL_DEPLOY_SKIP_OCAML=1 to skip intentionally"
    log "Rebuilding OCaml engine (dune build)..."
    (cd ocaml && opam exec -- dune build) || fail "OCaml dune build failed — fix it before restarting (dx-kernel would run a stale binary)"
else
    log "OCaml project absent — skipping OCaml rebuild."
fi

# Step 2.4: Stamp the build identity (2026-07-31). AFTER sync + OCaml rebuild,
# BEFORE any restart — so the value describes what is about to start running.
#
# Two artifacts, one source of truth:
#   build.env        — injected into units via EnvironmentFile=, so systemd
#                      PINS the SHA at exec time. A daemon that is not restarted
#                      keeps reporting its OLD SHA even after the checkout moves
#                      underneath it. That staleness-preserving property is the
#                      whole point, and it is what Step 4 verifies against.
#   build_stamp.json — best-effort fallback for processes with no env injected
#                      (src/sibyl/build.py reads it). It can OVER-CLAIM: a stale
#                      daemon reading a fresh stamp reports the new SHA. That is
#                      why the postcondition check reads /proc/<pid>/environ and
#                      NOT this file.
#
# uv_lock_sha256 is the SAME content key restart_stale_daemons.sh consumes, so a
# successful sync clears that gate by construction. Computed once, here.
log "Stamping build identity..."
mkdir -p data/deploy
UV_LOCK_SHA="$( { sha256sum uv.lock 2>/dev/null || shasum -a 256 uv.lock 2>/dev/null; } | awk '{print $1}')"
# ONE writer, shared with restart_stale_daemons.sh (scripts/lib/build_stamp.sh).
# The post-merge hook used to restart daemons onto new code without touching
# these files, so every process it started reported the PREVIOUS sha for its
# whole lifetime. Two writers of one artifact drift; one function does not.
BUILD_SHA="$(sibyl_write_build_provenance "$DEPLOY_ROOT" "$UV_LOCK_SHA")" \
    || fail "could not write build provenance — refusing to restart daemons that would then report the WRONG build."
# The content key restart_stale_daemons.sh compares against. Written LAST so a
# crash mid-sync never leaves a key claiming a sync that did not finish.
printf '%s\n' "$UV_LOCK_SHA" > .venv/.sibyl-uv-lock-sha256 2>/dev/null || true
log "  build_sha=${BUILD_SHA:0:12} uv_lock=${UV_LOCK_SHA:0:12}"

# Step 2.5: Apply DB migrations (GAP-1 / DEP-5 — new code must not meet old
# schema). `heads` (plural) for the branched migration tree, matching CI.
# alembic.ini lives at migrations/alembic.ini (script_location=.), resolved
# against cwd — so run from migrations/.
if [ "${SIBYL_DEPLOY_SKIP_MIGRATE:-}" = "1" ]; then
    log "Skipping migrations (SIBYL_DEPLOY_SKIP_MIGRATE=1)."
else
    log "Applying DB migrations (alembic upgrade heads)..."
    (cd migrations && uv run --project .. alembic upgrade heads) || fail "alembic upgrade failed — fix the schema before restarting services"
fi

# Step 2.6: Re-assert skip-worktree on the runtime-mutated tournament-state
# seeds (committed seeds the flywheel rewrites in place). The bit is per-clone
# and not committed, so a re-clone / disaster-recovery box loses it and the
# checkout would go perpetually-dirty, blocking the next `git pull`. Idempotent;
# cheap; see scripts/git_skip_worktree_seeds.sh + the .gitignore rationale.
log "Ensuring skip-worktree on runtime-mutated seeds..."
./scripts/git_skip_worktree_seeds.sh || log "  (skip-worktree helper non-fatal warning — continuing)"

# Watchdog suppression: log this deploy's timestamp so
# scripts/sibyl_alert_process_watchdog.sh can subtract expected bounces
# from its flap count within a ±120s window. Real post-deploy flap
# beyond that window still alerts.
mkdir -p data/deploy
date +%s >> data/deploy/restart-events.log

# Step 3: Converge every RUNNING persistent daemon onto the new code.
#
# What was here before, and why it was worse than nothing (2026-07-31):
#   * it probed `systemctl is-enabled` — the WRONG PREDICATE. `is-enabled`
#     answers "does this start at boot", not "is this running now". A
#     disabled-but-running unit is PRECISELY what must be restarted, and it was
#     the branch that logged "not enabled, skipping".
#   * it probed SYSTEM scope while the daemons run in USER scope, so it printed
#     "sibyl-paper-crypto: not enabled, skipping" about a unit that was, at that
#     moment, actively trading.
#   * the user-scope cascade existed only under --full, so the DEFAULT deploy
#     restarted nothing that mattered and still reported success.
#
# Now: one discovery function (scripts/lib/systemd_targets.sh), both scopes,
# `--state=running`, always. Discovery is SHARED with the Step 4 postcondition
# on purpose — a checker that enumerates differently from the actuator verifies
# a different set and reports green regardless.
# daemon-reload FIRST. Unit files ship in the same git pull as the code, and
# `systemctl restart` uses the definition CURRENTLY LOADED IN MEMORY — so an
# edited unit restarts with its OLD definition. Without this, the
# `EnvironmentFile=` line this PR adds is never read, the restarted daemon never
# receives SIBYL_BUILD_SHA, and every unit reads back as unverified: the
# postcondition would have reported success over the entire fleet on its very
# first run — the exact false-success this whole change exists to kill.
# FATAL, not advisory. `sibyl_unit_expects_build_sha` reads the LOADED
# definition, so if the reload fails the loaded definition still lacks
# `EnvironmentFile=`, the predicate correctly answers "not wired", and the unit
# lands in the PASSING `unstamped` bucket while running unverified code. The
# predicate is right; treating its false as a pass is what recreates the
# original incident. A soft reload, a loaded-definition predicate, and an
# unstamped-passes rule cannot be combined — so the reload must hold.
#
# This is also the cleanest place in the script to abort: nothing has been
# restarted yet and pending-restart.json is untouched. No `2>/dev/null` — if it
# fails the operator needs to see why.
# INSTALL the unit definitions before reloading them. `daemon-reload` re-reads
# what is INSTALLED, and on this host the installed units are plain COPIES under
# ~/.config/systemd/user — not symlinks into the checkout (verified 2026-07-31:
# regular files dated Jul 6/Jul 8). So a pull that changes a unit file changes
# only the checkout, reload re-reads the same old copy, and systemd's loaded
# definition never gains the new line.
#
# That is not hypothetical for this change: the `EnvironmentFile=` wiring the
# postcondition depends on ships in exactly these files. Without this step the
# stamped units read back "not wired", nothing can be verified, and the failure
# surfaces three steps downstream from its cause.
#
# --strict, because a swallowed copy failure here is indistinguishable from a
# unit that was never meant to be wired. FATAL, and BEFORE the reload and any
# restart, so a failure leaves the box untouched.
if [ -x "$DEPLOY_ROOT/scripts/sync_user_units.sh" ] || [ -f "$DEPLOY_ROOT/scripts/sync_user_units.sh" ]; then
    log "Installing changed unit definitions..."
    bash "$DEPLOY_ROOT/scripts/sync_user_units.sh" --strict \
        || fail "unit installation FAILED — systemd would keep serving the OLD definitions. Aborting BEFORE any restart."
fi

# System-scope units are NOT auto-installed: writing /etc/systemd/system needs
# root, and a deploy that silently sudo-installs system units is a bigger blast
# radius than this script should own. But drift there must not be SILENT — the
# whole point of the step above. Report it with the exact command to fix it.
if [ -d "$DEPLOY_ROOT/deploy/systemd" ]; then
    sys_drift=()
    for src in "$DEPLOY_ROOT"/deploy/systemd/*.service "$DEPLOY_ROOT"/deploy/systemd/*.timer; do
        [ -e "$src" ] || continue
        installed="/etc/systemd/system/$(basename "$src")"
        # Only flag units that are actually INSTALLED. A repo file with no
        # installed counterpart is not drift, it is simply not deployed here.
        [ -e "$installed" ] || continue
        cmp -s "$src" "$installed" || sys_drift+=("$(basename "$src")")
    done
    if [ "${#sys_drift[@]}" -gt 0 ]; then
        log "WARNING: ${#sys_drift[@]} SYSTEM-scope unit(s) differ from the checkout: ${sys_drift[*]}"
        log "  These are NOT installed by this script. To converge them:"
        log "    sudo cp deploy/systemd/<unit> /etc/systemd/system/ && sudo systemctl daemon-reload"
    fi
fi

log "Reloading systemd unit definitions..."
systemctl --user daemon-reload || fail "user daemon-reload failed — aborting BEFORE any restart"
# System scope is conditional: a host where this deploy user cannot sudo also
# cannot restart system units, so a failure there costs nothing UNLESS system
# units actually exist. Deferred to just after discovery rather than assumed
# either way.
sys_reload_ok=1
sudo -n systemctl daemon-reload || sys_reload_ok=0

# Capture the lister's STATUS, not just its output. `mapfile < <(f)` discards
# f's exit status, so a scope whose query failed looked identical to a scope
# with no running units — and the deploy would certify a fleet it never saw half
# of. Per-scope, because a PARTIAL failure (user fine, system erroring) is the
# realistic one and the total-failure assert below cannot see it.
# Captured in the CURRENT shell, never inside `< <(...)`. Process substitution
# runs its body in a SUBSHELL, so a `fail` (exit 1) there kills only the
# subshell and the deploy sails on — which is the same status-swallowing class
# this fix exists to close, and it is how the first attempt at this fix failed
# its own test.
user_rc=0; sys_rc=0
user_out="$(sibyl_list_persistent_units --user)" || user_rc=$?
sys_out="$(sibyl_list_persistent_units)" || sys_rc=$?
# `-ne 0`, not `-eq 2`. The lister documents 0/2, but a bare call under `set -e`
# can surface systemctl's RAW status instead (measured: rc 1), and `-eq 2` reads
# any other non-zero as success — the same disease one line from its own fix.
# `-ne 0` is the honest predicate for "could not ask" and needs no assumption
# about which non-zero code arrives.
#
# `if/then`, not `[ ... ] && fail`. The bare form does NOT abort here (a false
# `&&` list at top level is exempt from `set -e` — measured), but its safety
# depends on NOT being last in its block, so a later reorder silently arms it.
if [ "$user_rc" -ne 0 ]; then
    fail "unit discovery FAILED for user scope (rc=$user_rc) — refusing to certify a fleet it could not enumerate."
fi
if [ "$sys_rc" -ne 0 ]; then
    fail "unit discovery FAILED for system scope (rc=$sys_rc) — refusing to certify a fleet it could not enumerate."
fi

# `mapfile` on an empty string yields ONE empty element, not zero — so an empty
# scope would masquerade as a one-unit fleet. Guard on emptiness.
user_units=(); sys_units=()
if [ -n "$user_out" ]; then mapfile -t user_units <<< "$user_out"; fi
if [ -n "$sys_out" ]; then mapfile -t sys_units <<< "$sys_out"; fi

# HOLD BACK the engines whose graceful stop would flatten a SHARED broker
# account. Convergence became the default in this same change, which turned a
# nine-engine SIGTERM into the ordinary deploy path — and each of those stops
# closes every us_option position the shared account reports, not the ones that
# engine owns (see sibyl_unit_flattens_on_stop). Restarting them is the one
# thing this script does that can place real orders, so it is the one thing it
# must not do by default.
#
# `2` (could not ask) EXCLUDES. For an actuator the conservative direction is to
# not act: skipping leaves a unit on old code, which the postcondition then
# reports honestly, whereas restarting on a guess can move money. Note this is
# the OPPOSITE resolution from the verifier's, where "could not tell" must be
# fatal — same principle (never let uncertainty pass for safety), applied to a
# component whose safe default is inaction rather than refusal.
excluded_units=()
# Locals carry a _ffu_ prefix so the nameref can never silently bind to one of
# them: a caller passing an array named like a local would have its updates
# swallowed by the shadow — the filter would "work" and hold back nothing
# (round-7 panel; latent, current call sites are user_units/sys_units).
filter_flatten_unsafe() {
    local -a _ffu_keep=() _ffu_scope=("${@:2}")
    local _ffu_u _ffu_frc
    local -n _ffu_arr="$1"
    for _ffu_u in ${_ffu_arr[@]+"${_ffu_arr[@]}"}; do
        _ffu_frc=0; sibyl_unit_flattens_on_stop "$_ffu_u" "${_ffu_scope[@]}" || _ffu_frc=$?
        case "$_ffu_frc" in
            0) excluded_units+=("$_ffu_u") ;;
            2) excluded_units+=("$_ffu_u(safety-unknown)") ;;
            *) _ffu_keep+=("$_ffu_u") ;;
        esac
    done
    _ffu_arr=(${_ffu_keep[@]+"${_ffu_keep[@]}"})
}
filter_flatten_unsafe user_units --user
filter_flatten_unsafe sys_units
if [ "${#excluded_units[@]}" -gt 0 ]; then
    log "HOLDING BACK ${#excluded_units[@]} shared-account engine(s) — a graceful stop would flatten"
    log "  positions belonging to their siblings: ${excluded_units[*]}"
    log "  They stay on their current build. Protect one with KillSignal=SIGKILL"
    log "  (see 95-no-graceful-flatten.conf) to bring it back into convergence."
fi

if [ "$sys_reload_ok" -eq 0 ] && [ "${#sys_units[@]}" -gt 0 ]; then
    fail "system daemon-reload failed but ${#sys_units[@]} system unit(s) are running — \
their loaded definitions would be stale and unverifiable. Aborting BEFORE any restart."
fi
[ "$sys_reload_ok" -eq 0 ] && log "  (system daemon-reload unavailable; no system units to manage)"

if [ "$DEFER_RESTART" = "1" ]; then
    # Deferral is a TRACKED STATE, not a memory. The old gated paths returned
    # early and left no durable trace at all, so "why is this box stale?" was
    # unanswerable an hour later.
    n=$(( ${#user_units[@]} + ${#sys_units[@]} ))
    log "DEPLOY INCOMPLETE: $n unit(s) on previous build (--defer-restart)."
    # `printf '"%s",' "${a[@]}" "${b[@]}"` with BOTH arrays empty still emits one
    # empty conversion — printf applies the format once with no args — so the
    # naive form records a PHANTOM unit: "units": [""]. Guard on the count.
    units_json=""
    if [ "$n" -gt 0 ]; then
        units_json="$(printf '"%s",' "${user_units[@]}" "${sys_units[@]}" | sed 's/,$//')"
    fi
    printf '{"sha": "%s", "deferred_at": "%s", "units": [%s]}\n' \
        "$BUILD_SHA" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$units_json" \
        > data/deploy/pending-restart.json
    log "  recorded at data/deploy/pending-restart.json — run without --defer-restart to converge."
else
    if [ "${#user_units[@]}" -gt 0 ]; then
        log "Restarting ${#user_units[@]} user unit(s): ${user_units[*]}"
        systemctl --user restart "${user_units[@]}" || log "WARNING: a user unit failed to restart"
    fi
    if [ "${#sys_units[@]}" -gt 0 ]; then
        log "Restarting ${#sys_units[@]} system unit(s): ${sys_units[*]}"
        sudo -n systemctl restart "${sys_units[@]}" || log "WARNING: a system unit failed to restart"
    fi
    # `|| true`: under `set -e` a bare `[ ... ] && cmd` that tests FALSE returns
    # non-zero, which kills the script if it is ever the last statement in its
    # block. It is not last today (rm follows), but that makes correctness
    # depend on statement order — one reorder away from a deploy that exits 1
    # having done everything right.
    if [ $(( ${#user_units[@]} + ${#sys_units[@]} )) -gt 0 ]; then sleep 3; fi
    rm -f data/deploy/pending-restart.json
fi

# Step 4: Restart dashboard (user service)
log "Restarting dashboard..."
systemctl --user restart sibyl-dashboard.service
sleep 2
if systemctl --user is-active sibyl-dashboard.service &>/dev/null; then
    log "Dashboard: active"
else
    log "Dashboard: WARNING — not active after restart"
fi

# Step 5: Functional healthcheck (GAP-8) — process-up != trading-correctly.
# Advisory: surface problems without failing the deploy (services are
# already restarted). Set SIBYL_DEPLOY_HEALTH_STRICT=1 to make it blocking.
log "Running post-deploy healthcheck..."
health_rc=0
# 5a: dashboard HTTP health endpoint (just restarted above).
if command -v curl >/dev/null 2>&1; then
    sleep 3
    if curl -fsS --max-time 5 http://127.0.0.1:8271/health >/dev/null 2>&1; then
        log "  dashboard /health: OK"
    else
        log "  dashboard /health: WARNING — not responding 200"
        health_rc=1
    fi
fi
# 5b: paper-trading functional health (data freshness, expert health, etc.).
if [ -f scripts/paper_health_check.py ]; then
    if uv run python scripts/paper_health_check.py --quiet; then
        log "  paper health: OK"
    else
        log "  paper health: WARNING — see output above"
        health_rc=1
    fi
fi
if [ "$health_rc" -ne 0 ] && [ "${SIBYL_DEPLOY_HEALTH_STRICT:-}" = "1" ]; then
    fail "Post-deploy healthcheck failed (SIBYL_DEPLOY_HEALTH_STRICT=1)."
fi

# Step 6: POSTCONDITION (2026-07-31). "Deploy complete" is a claim about the
# box, not about this script's itinerary. On 2026-07-31 both were printed while
# every daemon kept running the previous day's code; the only thing that
# revealed it was reading ActiveEnterTimestamp by hand.
#
# Verify against the SHA each process actually exec'd with, read from
# /proc/<pid>/environ (see sibyl_unit_build_sha). Not a timestamp: the
# post-merge hook can legitimately restart a unit BEFORE this script starts, so
# "restarted after T0" false-FAILS on a unit that is genuinely current.
#
# THREE buckets, and `unverified` must never masquerade as `current` — a check
# that cannot see a failure is not the same as a check that saw none.
if [ "$DEFER_RESTART" = "1" ]; then
    log "Skipping build verification (--defer-restart: units are knowingly stale)."
    log "DEPLOY INCOMPLETE — see data/deploy/pending-restart.json"
    exit 0
fi

# verify_scope <intent-unit>... -- [scope args]
#
# Verifies the UNION of what this deploy INTENDED to converge (the units Step 3
# restarted) and what is observably running NOW. Enumerating only the latter —
# which is what this did through round 4 — defines "the fleet" as "whatever is
# up", which is circular for a postcondition whose whole claim is "what I
# deployed is up". Two real gaps, in opposite directions:
#
#   * restarted-then-died: a unit that crash-loops after its restart leaves
#     `--state=running` and lands in NO bucket. Not stale, not silent, not
#     counted — the deploy certifies a fleet with a hole in it.
#   * missed-then-running: a unit in restart backoff at Step 3 was invisible to
#     discovery, so it was never restarted; if it comes up during the deploy it
#     is running OLD code. Intent-only enumeration would skip it, so the union
#     keeps the observation side too.
#
# Union, not replacement — each side covers the other's blind spot.
verify_scope() {
    local -a intent=() scope=()
    local a sep=0
    for a in "$@"; do
        if [ "$a" = "--" ] && [ "$sep" -eq 0 ]; then sep=1; continue; fi
        if [ "$sep" -eq 0 ]; then intent+=("$a"); else scope+=("$a"); fi
    done
    # The separator is not optional. Without it every argument falls into
    # `intent` and `scope` stays empty, so a `--user` call would silently verify
    # SYSTEM units — an entire sweep aimed at the wrong scope, reported green.
    # Both call sites are correct today; this makes the protocol self-checking
    # rather than trusting the next edit.
    if [ "$sep" -ne 1 ]; then
        fail "internal: verify_scope requires '<intent-unit>... -- <scope args>'"
    fi
    local u got expects st obs_rc result fu is_finite frc
    local -a observed=()
    local obs_out

    # Capture the lister's STATUS here too. Round 3 fixed this at the DISCOVERY
    # call site and left the verifier reading `< <(sibyl_list_persistent_units)`,
    # where process substitution discards it. A partial failure at verify time
    # (user scope fine, system scope erroring) therefore verified half the fleet
    # and reported green — the same defect the shared lister exists to prevent,
    # surviving at the one call site that decides whether to print success.
    obs_rc=0
    obs_out="$(sibyl_list_persistent_units "${scope[@]}")" || obs_rc=$?
    if [ "$obs_rc" -ne 0 ]; then
        fail "unit discovery FAILED during verification (rc=$obs_rc) — refusing to certify a fleet it could not re-enumerate."
    fi
    if [ -n "$obs_out" ]; then mapfile -t observed <<< "$obs_out"; fi

    # Union, order-stable, deduped: observed first, then intent units that have
    # since disappeared.
    local -a targets=("${observed[@]}")
    local i found
    for u in ${intent[@]+"${intent[@]}"}; do
        found=0
        for i in ${observed[@]+"${observed[@]}"}; do
            [ "$i" = "$u" ] && { found=1; break; }
        done
        [ "$found" -eq 0 ] && targets+=("$u")
    done

    for u in ${targets[@]+"${targets[@]}"}; do
        [ -n "$u" ] || continue
        seen=$((seen + 1))

        # In the intent set but no longer enumerable. `is-active`'s OUTPUT, not
        # its status: it exits non-zero for the perfectly ordinary `inactive`,
        # so status alone cannot separate "it is down" from "I could not ask".
        # Empty output is the couldn't-ask case and must never pass.
        found=0
        for i in ${observed[@]+"${observed[@]}"}; do
            [ "$i" = "$u" ] && { found=1; break; }
        done
        if [ "$found" -eq 0 ]; then
            st="$(systemctl "${scope[@]}" is-active "$u" 2>/dev/null || true)"
            case "$st" in
                active)
                    # SNAPSHOT RACE. `observed` was captured before these
                    # per-unit probes ran, and probing 51 units is not
                    # instantaneous — so a unit that was `activating` when the
                    # listing was taken can be `active` by the time we ask about
                    # it. It is running NOW, so verify it now rather than
                    # condemning it for a state it has already left. Falls
                    # through to the sha classification below.
                    : ;;
                activating|deactivating|reloading)
                    # Mid-bounce. Settle-retryable, fatal only if it persists.
                    silent=$((silent + 1)); silent_units+=("$u($st)"); continue ;;
                "")
                    silent=$((silent + 1)); silent_units+=("$u(state-unknown)"); continue ;;
                *)
                    # A CRASH and a CLEAN FINISH both leave `--state=running`
                    # and both answer `inactive`. Only the first is a deploy
                    # failure — but NOTHING SYSTEMD REPORTS SEPARATES THEM for a
                    # non-oneshot unit, and a passing bucket keyed on a predicate
                    # that does not prove membership is this file's whole disease.
                    #
                    # Measured on the live host: a cleanly-stopped unit reports
                    # ActiveState=inactive, Result=success. So does a
                    # Restart=always unit in the window between the stop and
                    # start phases of its own restart. So does a daemon that
                    # exited 0 and is never coming back.
                    #
                    # Every discriminator considered, and why each fails:
                    #   Result  — sticky and success for all three above.
                    #   Type    — simple/notify/forking are used by daemons AND
                    #             finite workers alike; and the lister already
                    #             filters oneshot, so a Type test would make this
                    #             bucket unreachable dead code.
                    #   Restart — `on-failure` does NOT restart after a clean
                    #             exit, so a DEAD on-failure daemon is
                    #             indistinguishable from a completed worker. That
                    #             policy is live here (n=1).
                    #
                    # So the unit must be DECLARED finite. A declaration is
                    # auditable and cannot be forged by a crash; an inference
                    # silently passes the dead daemon this gate exists to catch.
                    # Undeclared -> `down`: fatal, but settle-retryable, so a
                    # mid-bounce daemon heals on re-sweep rather than false-fails.
                    #
                    # This keeps BOTH failure directions closed. The round-5
                    # concern was an un-overridable false-FAIL teaching operators
                    # to disable the gate; SIBYL_DEPLOY_FINITE_UNITS is that
                    # override. The round-6 concern was a silent false-PASS over
                    # a dead daemon, which is strictly worse and is why the
                    # override must be declared rather than guessed.
                    result="$(systemctl "${scope[@]}" show "$u" -p Result --value 2>/dev/null || true)"
                    is_finite=0
                    for fu in ${SIBYL_DEPLOY_FINITE_UNITS:-}; do
                        [ "$fu" = "$u" ] && { is_finite=1; break; }
                    done
                    if [ "$is_finite" -eq 1 ] && [ "$result" = "success" ]; then
                        finished=$((finished + 1)); finished_units+=("$u")
                    else
                        down=$((down + 1)); down_units+=("$u($st/${result:-result-unknown})")
                    fi
                    continue ;;
            esac
        fi
        # `|| true` belts the lib's braces: this assignment inherits the
        # substitution's status, and a non-zero here would `set -e` the deploy
        # mid-verification — after restarts, with no summary printed.
        # Held back by the flatten guard above. It was deliberately NOT
        # restarted, so it is running the previous build BY DESIGN: reporting it
        # `stale` would fail every deploy for doing the safe thing. It is also
        # not evidence — it proves nothing about the build that was just
        # deployed — so it must not reach `current` either. Its own bucket.
        #
        # rc 2 is NOT excluded here. The actuator skips on uncertainty because
        # inaction is its safe default; the verifier cannot, because "I could not
        # tell whether this was held back" is exactly the couldn't-tell-reads-as-
        # fine shape. Fatal, and settle-retryable in case the query was transient.
        frc=0; sibyl_unit_flattens_on_stop "$u" "${scope[@]}" || frc=$?
        case "$frc" in
            0)  excluded=$((excluded + 1)); excluded_names+=("$u"); continue ;;
            2)  silent=$((silent + 1)); silent_units+=("$u(safety-unknown)"); continue ;;
        esac

        got="$(sibyl_unit_build_sha "$u" "${scope[@]}" || true)"
        if [ -n "$got" ] && [ "$got" = "$BUILD_SHA" ]; then
            current=$((current + 1))
            continue
        fi
        if [ -n "$got" ]; then
            stale=$((stale + 1)); stale_units+=("$u(${got:0:8})")
            continue
        fi
        set +e; sibyl_unit_expects_build_sha "$u" "${scope[@]}"; expects=$?; set -e
        case "$expects" in
            0)  # Wired to report and reported NOTHING — a FAILURE, not a shrug.
                silent=$((silent + 1)); silent_units+=("$u") ;;
            1)  # Genuinely not wired — the known coverage gap.
                unstamped=$((unstamped + 1)) ;;
            # Everything else, INCLUDING the documented 2 (could not ask), is
            # unverified. The default arm used to be `*) unstamped`, i.e. an
            # unrecognized status fell into the PASSING bucket — unreachable
            # under the helper's 0/1/2 contract, but a default that fails OPEN
            # is the same disease this file has been chasing for five rounds,
            # waiting for someone to add a third status.
            *)  silent=$((silent + 1)); silent_units+=("$u(query-failed:$expects)") ;;
        esac
    done
}

# SETTLE LOOP. `fail` here is exit 1 AFTER the restarts, so a false positive is
# expensive: it reports a healthy rollout as broken. With 37 units at
# RestartSec 10-30s and only a 3s settle, a unit that crash-loops once sits at
# MainPID=0 when the checker runs — wired, reporting nothing, classified
# `silent`, deploy hard-fails, and the box is perfectly healthy 20s later.
#
# So: re-verify until the losers drain, bounded. `stale` is NOT retried — a
# reported wrong SHA is decisive and waiting cannot change it; only the
# possibly-transient buckets justify another look. A gate that false-fires
# trains the operator to re-run until green, which is how gates get bypassed.
settle_deadline=$(( SECONDS + ${SIBYL_DEPLOY_SETTLE_SECONDS:-75} ))
while :; do
    current=0; stale=0; unstamped=0; silent=0; down=0; finished=0; excluded=0; seen=0
    stale_units=(); silent_units=(); down_units=(); finished_units=(); excluded_names=()
    verify_scope ${user_units[@]+"${user_units[@]}"} -- --user
    verify_scope ${sys_units[@]+"${sys_units[@]}"} --
    if { [ "$silent" -eq 0 ] && [ "$down" -eq 0 ]; } || [ "$SECONDS" -ge "$settle_deadline" ]; then
        break
    fi
    log "  settling: $((silent + down)) unit(s) not yet resolved (silent=$silent down=$down) — re-checking in 5s"
    sleep 5
done

# A lister that silently returns nothing would mean zero restarts, zero
# verifications, and a cheerful "Deploy complete." Process substitution swallows
# its exit status, and the defer branch now gives "zero units" a legitimate
# meaning — so an empty fleet must be asserted, not assumed.
if [ "$seen" -eq 0 ]; then
    fail "unit discovery returned NOTHING — refusing to certify a fleet it never saw."
fi

log "Build verification: current=$current stale=$stale silent=$silent down=$down finished=$finished excluded=$excluded unstamped=$unstamped"
if [ "$excluded" -gt 0 ]; then
    log "  HELD BACK (shared-account flatten risk; still on the previous build): ${excluded_names[*]}"
fi
if [ "$finished" -gt 0 ]; then
    log "  FINISHED (ran to completion during the deploy, Result=success): ${finished_units[*]}"
fi
if [ "$stale" -gt 0 ]; then
    log "  STALE (still on an older build): ${stale_units[*]}"
fi
if [ "$silent" -gt 0 ]; then
    log "  SILENT (wired to report a build, reported none): ${silent_units[*]}"
fi
if [ "$down" -gt 0 ]; then
    log "  DOWN (restarted by this deploy, not running afterwards): ${down_units[*]}"
fi
# BOTH are failures. An earlier revision of this block made the silent bucket
# advisory-only, which recreated the incident precisely: with no daemon-reload,
# EVERY unit read back silent and the deploy printed "Deploy complete." over the
# whole fleet. A check that cannot see a failure must not be spelled the same
# way as a check that saw none.
if [ "$stale" -gt 0 ] || [ "$silent" -gt 0 ] || [ "$down" -gt 0 ]; then
    fail "DEPLOY INCOMPLETE: $stale on a previous build, $silent unverifiable, $down not running (expected ${BUILD_SHA:0:12})."
fi
if [ "$unstamped" -gt 0 ]; then
    # Genuinely out of scope, not a failure: this PR wires EnvironmentFile= into
    # the measurement producers only. These units carry no build identity to
    # check, and that is a KNOWN coverage gap rather than an unknown one.
    log "  NOTE: $unstamped unit(s) carry no build stamp (EnvironmentFile not wired) — coverage gap, not verified."
fi

# THE FLOOR. Everything above bounds what went WRONG; nothing above bounds how
# much was actually PROVEN, and those are different claims. With `unstamped` a
# passing bucket, `current=0 stale=0 silent=0 down=0 unstamped=51` satisfies
# every check here — and that tuple is byte-identical to the live measurement
# taken on gmk while NOTHING was wired. A wiring regression (a botched unit
# template, an EnvironmentFile= line dropped in a refactor) therefore lands the
# fleet in exactly the state the gate reads as perfect health.
#
# So the postcondition must assert a lower bound on its own evidence: at least
# one unit proved it is running THIS build. "I found no problems" and "I proved
# nothing" have to be spelled differently, which is the same principle the
# silent bucket already applies per-unit, applied to the verdict as a whole.
#
# WHAT THIS BOUND DOES AND DOES NOT COVER — stated plainly, because a gate that
# implies more coverage than it has is the failure mode this file exists to
# fight. `current >= 1` is ONLY an anti-vacuous latch. It is not weak in the way
# it first looks — "one lucky unit certifies fifty" is wrong, because any unit
# that is WIRED and not current is already fatal above (old sha -> stale,
# reports nothing -> silent, restarted and gone -> down). So a passing
# `current=1` can only coexist with units that are unwired BY DESIGN, which is
# the logged coverage gap.
#
# The residual it genuinely misses: a PARTIAL unwiring. If ten units were wired
# and a refactor drops the EnvironmentFile= line from nine, this reads
# current=1, unstamped=+9 and passes. Closing that needs an expected-wired set
# derived from the repo (the unit files declaring build.env) rather than from
# the loaded definitions, which is a different source of truth than anything
# here consults. Recorded rather than silently implied.
#
# The bypass is deliberate and named rather than implicit: a box with genuinely
# no stamped units (a fresh clone, a dev machine) needs a way through, but it
# should have to SAY so and leave that in the log.
if [ "$current" -eq 0 ]; then
    if [ "${SIBYL_DEPLOY_ALLOW_UNVERIFIED:-}" = "1" ]; then
        log "  WARNING: verified NOTHING (current=0) — proceeding only because SIBYL_DEPLOY_ALLOW_UNVERIFIED=1."
    else
        held_back_note=""
        if [ "$excluded" -gt 0 ]; then
            # Say WHICH cause, because the two have different fixes and the
            # operator cannot tell them apart from `current=0` alone.
            held_back_note=" NOTE: $excluded stamped unit(s) were HELD BACK by the \
shared-account flatten guard, so the only units carrying a build stamp were never \
restarted — that, not missing wiring, is why nothing could be proved."
        fi
        fail "DEPLOY UNVERIFIED: $seen unit(s) checked, NONE proved they are running ${BUILD_SHA:0:12}. \
Nothing carries a build stamp, so this deploy has no evidence it changed anything.${held_back_note} \
If that is genuinely expected on this host, re-run with SIBYL_DEPLOY_ALLOW_UNVERIFIED=1."
    fi
fi

log "Deploy complete."
