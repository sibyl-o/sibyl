#!/usr/bin/env bash
# Restart Sibyl user daemons that are running stale code after a `git pull`.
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
# Usage:
#   restart_stale_daemons.sh [--since <sha>] [--all] [--dry-run]
#     --since <sha>  only act if `git diff <sha> HEAD` changed daemon code
#                    (default: ORIG_HEAD if present). No code change ⇒ no-op.
#     --all          ignore the diff gate; restart regardless.
#     --dry-run      print what would restart, change nothing.
#
# Env: SIBYL_RESTART_STAGGER_S (default 2) — seconds between restarts.
set -uo pipefail

DRY_RUN=0
FORCE=0
SINCE=""
STAGGER="${SIBYL_RESTART_STAGGER_S:-2}"
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --all | --force) FORCE=1 ;;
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
        # DEPS SAFETY: a pyproject.toml / uv.lock change means the daemons' venv
        # is stale — restarting WITHOUT `uv sync` first just reloads the OLD deps
        # (e.g. a security bump that silently never takes effect; observed
        # 2026-06-04 when an idna CVE bump needed a manual uv sync after the
        # hook had already restarted). The hook only restarts; defer to
        # deploy-local.sh, which runs `uv sync` before restarting.
        if printf '%s\n' "$changed" | grep -qE '^(pyproject\.toml|uv\.lock)$'; then
            log "deps changed (pyproject/uv.lock) — NOT auto-restarting (venv would be stale)."
            log "  run ./scripts/deploy-local.sh (uv sync → restart) instead."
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

# 3. Running persistent sibyl-* daemons. Oneshot units re-exec on their own
#    (timer-driven), so they are skipped — only long-running daemons hold stale
#    code in memory.
mapfile -t units < <(
    systemctl --user list-units --type=service --state=running --no-legend 2>/dev/null |
        awk '{print $1}' | grep -E '^sibyl-.*\.service$' | sort
)
if [ "${#units[@]}" -eq 0 ]; then
    log "no running sibyl daemons found"
    exit 0
fi

# Watchdog suppression: log the deploy timestamp so
# scripts/sibyl_alert_process_watchdog.sh can subtract expected bounces
# (±120s window) from its flap count. Skip on dry-run so an exploratory
# pass doesn't poison real-flap detection.
if [ "$DRY_RUN" -ne 1 ]; then
    mkdir -p /home/sibyl/sibyl/data/deploy
    date +%s >> /home/sibyl/sibyl/data/deploy/restart-events.log
fi

restarted=()
skipped=()
for u in "${units[@]}"; do
    typ="$(systemctl --user show "$u" -p Type --value 2>/dev/null)"
    if [ "$typ" = "oneshot" ]; then
        skipped+=("$u(oneshot)")
        continue
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
        restarted+=("$u(dry)")
        continue
    fi
    if systemctl --user restart "$u" 2>/dev/null; then
        restarted+=("$u")
    else
        skipped+=("$u(FAILED)")
    fi
    sleep "$STAGGER"
done

log "restarted ${#restarted[@]}: ${restarted[*]:-none}"
[ "${#skipped[@]}" -gt 0 ] && log "skipped ${#skipped[@]}: ${skipped[*]}"
exit 0
