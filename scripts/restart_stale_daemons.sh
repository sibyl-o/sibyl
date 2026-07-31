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
        if printf '%s\n' "$changed" | grep -qE '^migrations/'; then
            log "migrations changed — NOT auto-restarting (would risk un-migrated schema)."
            log "  run ./scripts/deploy-local.sh (smoke → alembic upgrade heads → restart) instead."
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
        if [ -n "$changed" ] && ! printf '%s\n' "$changed" |
            grep -qE '^(src/sibyl/|scripts/|configs/|pyproject\.toml|uv\.lock)'; then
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

list_persistent_units() { sibyl_list_persistent_units "$@"; }

# 3. Enumerate persistent daemons up front, in BOTH scopes.
mapfile -t user_units < <(list_persistent_units --user)

SYSTEM_SCOPE="${SIBYL_RESTART_SYSTEM_SCOPE:-1}"
[ "$NO_SYSTEM" -eq 1 ] && SYSTEM_SCOPE=0
sys_units=()
[ "$SYSTEM_SCOPE" = "1" ] && mapfile -t sys_units < <(list_persistent_units)

if [ "${#user_units[@]}" -eq 0 ] && [ "${#sys_units[@]}" -eq 0 ]; then
    log "no running persistent sibyl daemons found (user or system)"
    exit 0
fi

log_deploy_event

restarted=()
skipped=()

# 4. USER scope (the original behavior — no root needed).
for u in "${user_units[@]}"; do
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
exit 0
