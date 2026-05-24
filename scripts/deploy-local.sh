#!/usr/bin/env bash
# Local deploy: run smoke tests, sync env, restart active paper trading services.
# Usage: ./scripts/deploy-local.sh
#
# Concurrency: holds a non-blocking flock on /tmp/sibyl-deploy-local.lock
# so two parallel sessions can't race through "smoke-test → daemon-reload
# → restart" and pile up dashboard bounces. The 2026-05-24 process-watchdog
# alert (3 dashboard restarts in 4 minutes, then a 4th from a fresh
# session) was the trigger to add this.
set -euo pipefail

# ── Concurrency guard ─────────────────────────────────────────────────
# Acquire the lock on FD 200 before doing anything destructive. `flock -n`
# means "exit immediately if another deploy is in flight" rather than
# queueing — queueing would let cascades through after a delay. If the
# operator genuinely wants to retry after a previous run finishes, they
# can re-run; explicit is better than implicit.
LOCK_FILE="${SIBYL_DEPLOY_LOCK:-/tmp/sibyl-deploy-local.lock}"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    other_pid=$(cat "${LOCK_FILE}.pid" 2>/dev/null || echo "?")
    echo "FAIL: another deploy-local.sh is in progress (pid=$other_pid, lock=$LOCK_FILE)" >&2
    echo "      re-run after it exits, or remove the lock file if stale." >&2
    exit 75  # EX_TEMPFAIL — operator can re-run
fi
echo "$$" > "${LOCK_FILE}.pid"
# Clean up the pidfile on exit; the flock releases naturally when FD 200
# closes (i.e. process exit). The lock file itself is harmless to leave.
trap 'rm -f "${LOCK_FILE}.pid"' EXIT

log() { echo "==> $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

cd /home/sibyl/sibyl

# Step 1: Smoke tests
log "Running smoke tests..."
uv run pytest tests/unit/markets/ tests/unit/config/ -q || fail "Smoke tests failed"

# Step 2: Sync environment
log "Syncing Python environment..."
uv sync --extra dashboard

# Step 3: Restart active paper trading services
SERVICES=(sibyl-paper-crypto)

for svc in "${SERVICES[@]}"; do
    if systemctl is-enabled "$svc.service" &>/dev/null; then
        log "Restarting $svc..."
        sudo systemctl restart "$svc.service"
        sleep 2
        if systemctl is-active "$svc.service" &>/dev/null; then
            log "$svc: active"
        else
            log "$svc: WARNING — not active after restart"
            journalctl -u "$svc" --no-pager -n 10
        fi
    else
        log "$svc: not enabled, skipping"
    fi
done

# Step 4: Restart dashboard (user service)
log "Restarting dashboard..."
systemctl --user restart sibyl-dashboard.service
sleep 2
if systemctl --user is-active sibyl-dashboard.service &>/dev/null; then
    log "Dashboard: active"
else
    log "Dashboard: WARNING — not active after restart"
fi

log "Deploy complete."
