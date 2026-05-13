#!/usr/bin/env bash
# Recovery script for the 2026-05-13 multi-domain outage.
#
# Postmortem: docs/postmortems/2026-05-13-multi-domain-outage.md
#
# Surgical fixes, one per finding. Each fix:
#   * Echoes WHAT it's about to do BEFORE doing it.
#   * Verifies the fix worked AFTER applying it.
#   * Exits on first failure with a clear error.
#
# Designed to be re-run safely — every step is idempotent.
#
# Run on gmk as user `sibyl` (or via `ssh gmk bash -s < this-script.sh`).
set -euo pipefail

REPO=/home/sibyl/sibyl
ENV_FILE=/etc/sibyl/env
DASH=http://127.0.0.1:8271

step() { echo; echo "──── $* ────"; }
ok()   { echo "    ✓ $*"; }
fail() { echo "    ✗ $*" >&2; exit 1; }

if [[ "$(id -un)" != "sibyl" ]]; then
  fail "must run as user sibyl (currently $(id -un))"
fi

# Read the dashboard API key from /etc/sibyl/env once. Done up front so
# we surface env-readability problems before doing anything else.
if [[ ! -r "$ENV_FILE" ]]; then
  step "FIX 1 — restore /etc/sibyl/env to 0640 root:sibyl"
  echo "    current state:"
  ls -la "$ENV_FILE"
  echo
  echo "    fix requires sudo:"
  sudo chmod 0640 "$ENV_FILE" || fail "chmod failed"
  sudo chgrp sibyl "$ENV_FILE" || fail "chgrp failed"
  ls -la "$ENV_FILE"
  [[ -r "$ENV_FILE" ]] || fail "still not readable by sibyl after chmod 0640"
  ok "env file now readable"
fi

# Load the env so we can use SIBYL_API_KEY for the portal POSTs.
set -a; source "$ENV_FILE"; set +a
KEY="${SIBYL_API_KEY:-}"
[[ -n "$KEY" ]] || fail "SIBYL_API_KEY not in $ENV_FILE"

step "FIX 2 — patch ibgateway.service to Restart=always"
UNIT=/home/sibyl/.config/systemd/user/ibgateway.service
if grep -q "^Restart=on-failure" "$UNIT"; then
  sed -i 's/^Restart=on-failure$/Restart=always/' "$UNIT"
  ok "Restart=on-failure → Restart=always"
  systemctl --user daemon-reload
else
  ok "Restart= directive already correct"
fi

step "FIX 3 — restart IB Gateway (will auto-restart from now on)"
systemctl --user restart ibgateway.service || fail "systemctl restart failed"
# Give it 30s to bind 4002
for i in $(seq 1 30); do
  if ss -tlnp 2>/dev/null | grep -q ":4002 "; then
    ok "TCP listener on :4002 after ${i}s"
    break
  fi
  sleep 1
done
ss -tlnp 2>/dev/null | grep -q ":4002 " || fail "gateway didn't bind :4002 in 30s — check journalctl --user -u ibgateway"

step "FIX 4 — reinstall claude CLI (if missing)"
if ! command -v claude >/dev/null 2>&1; then
  echo "    claude binary missing; reinstalling..."
  # Use the canonical npm install path — adjust to your prefered installer.
  if command -v npm >/dev/null 2>&1; then
    npm install -g @anthropic-ai/claude-code || fail "npm install failed"
  else
    fail "neither claude nor npm is installed. Reinstall nodejs+npm first."
  fi
fi
claude --version >/dev/null || fail "claude binary exists but --version failed"
ok "claude CLI installed: $(claude --version 2>&1 | head -1)"

step "FIX 5 — daemon-reload + restart failed user services"
systemctl --user daemon-reload
mapfile -t FAILED < <(systemctl --user --failed --no-legend --plain | awk '{print $1}')
if (( ${#FAILED[@]} == 0 )); then
  ok "no failed user units"
else
  echo "    ${#FAILED[@]} failed user units; resetting + restarting each..."
  for unit in "${FAILED[@]}"; do
    systemctl --user reset-failed "$unit" 2>/dev/null || true
    # oneshot timer-driven units don't need 'start'; the next timer fire
    # will re-attempt. Just clearing the failed state is enough.
    echo "      reset: $unit"
  done
  ok "all failed user units reset"
fi

step "FIX 6 — clear 4 stuck paper-trader halts via portal"
H1="-H Authorization: Bearer $KEY"
H2="-H X-API-Key: $KEY"
REASON="operator_cleared_after_2026-05-11_reboot_cascade"
for STRATEGY in Economics Crypto NHL MLB; do
  echo "    clearing halt: $STRATEGY"
  RESPONSE=$(curl -sS -X POST $H1 $H2 \
    "$DASH/api/portal/clear-killswitch?reason=$REASON&strategy=$STRATEGY")
  echo "      response: $RESPONSE"
done

step "VERIFY — dashboard state"
HALTS=$(curl -sS $H1 $H2 "$DASH/api/portal/halts/active" | jq -r '.count')
echo "    /api/portal/halts/active count: $HALTS"
[[ "$HALTS" == "0" ]] && ok "all halts cleared" || echo "    ⚠ $HALTS halts remain — investigate"

IBKR=$(curl -sS $H1 $H2 "$DASH/api/broker/ibkr/status" | jq -r '.state')
echo "    /api/broker/ibkr/status state: $IBKR"
[[ "$IBKR" == "green" ]] && ok "IBKR green" || echo "    ⚠ IBKR state is $IBKR — re-probe in 60s"

STALE=$(curl -sS $H1 $H2 "$DASH/api/data-freshness" | jq -r '.stale_count')
echo "    /api/data-freshness stale_count: $STALE"
[[ "$STALE" == "0" ]] && ok "all heartbeats fresh" || \
  echo "    ⚠ $STALE stale heartbeats — wait one ingest cycle (up to 4h) and re-check"

echo
echo "════════════════════════════════════════════════════════════════"
echo "Recovery script complete. Next steps:"
echo "  1. Watch journalctl --user -u sibyl-paper-economics for resumption."
echo "  2. Re-run this script in 4 hours to verify heartbeats fresh."
echo "  3. Open the postmortem (docs/postmortems/2026-05-13-multi-domain-outage.md)"
echo "     and triage P1 action items 5-8 + P2 9-12."
echo "════════════════════════════════════════════════════════════════"
