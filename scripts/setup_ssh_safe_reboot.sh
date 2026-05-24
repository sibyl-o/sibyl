#!/usr/bin/env bash
# Phase 2b/2c/2d installer — make `sudo reboot` over SSH safe.
#
# Pre-requisites:
#   - Run `scripts/gmk_network_baseline.sh` first and review the output —
#     Phase 2a (NetworkManager vs systemd-networkd) is conditional and
#     this script does NOT touch the network manager itself. It only
#     installs:
#       * tailscaled.service drop-in (Restart=always + wait for network-online)
#       * sshd drop-in (ClientAlive + TCPKeepAlive + explicit ListenAddress)
#       * sibyl-network-postboot.service (the reachability probe)
#
# Idempotent. Re-run after any of the three drop-ins is edited in the repo.
#
# Run on gmk as the sibyl user:
#   cd /home/sibyl/sibyl && bash scripts/setup_ssh_safe_reboot.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

log() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*"; }

# ── 1. tailscaled drop-in ─────────────────────────────────────────────
log "step 1: tailscaled.service drop-in (Restart=always + wait-for-net)"
TS_DROPIN_DIR=/etc/systemd/system/tailscaled.service.d
TS_DROPIN="$TS_DROPIN_DIR/override.conf"
sudo install -d -m 0755 "$TS_DROPIN_DIR"
sudo tee "$TS_DROPIN" > /dev/null <<'EOF'
# sibyl: make tailscaled survive boots reliably
[Unit]
Wants=network-online.target
After=network-online.target

[Service]
Restart=always
RestartSec=5
EOF

# ── 2. sshd drop-in ────────────────────────────────────────────────────
log "step 2: sshd_config.d drop-in (ClientAlive + KeepAlive + explicit bind)"
SSHD_DROPIN=/etc/ssh/sshd_config.d/50-sibyl.conf
sudo tee "$SSHD_DROPIN" > /dev/null <<'EOF'
# sibyl: SSH keepalive + explicit bind so the box stays reachable
# across transient network blips and post-reboot wait-online jitter.
ClientAliveInterval 30
ClientAliveCountMax 4
TCPKeepAlive yes
ListenAddress 0.0.0.0
ListenAddress ::
EOF
log "validating sshd_config..."
sudo sshd -t || { log "ABORT: sshd -t rejected the config — review $SSHD_DROPIN"; exit 1; }

# ── 3. Sync new sibyl-network-postboot.service ────────────────────────
log "step 3: sync new system units (picks up sibyl-network-postboot.service)"
if [ -x "$REPO_ROOT/scripts/sync_system_units.sh" ]; then
    sudo bash "$REPO_ROOT/scripts/sync_system_units.sh"
fi

# ── 4. daemon-reload + enable ─────────────────────────────────────────
log "step 4: reload + restart tailscaled + reload ssh + enable post-boot probe"
sudo systemctl daemon-reload
sudo systemctl restart tailscaled.service
sudo systemctl reload ssh.service
sudo systemctl enable sibyl-network-postboot.service
# Run the probe once on demand so post_boot_sanity.sh has fresh JSON.
sudo systemctl start sibyl-network-postboot.service || true
sleep 2
sudo journalctl -u sibyl-network-postboot.service --since '-1 min' --no-pager | tail -20

# ── 5. Sanity ─────────────────────────────────────────────────────────
log "step 5: sanity"
echo
echo "--- tailscaled ---"
systemctl is-active tailscaled && systemctl is-enabled tailscaled
tailscale status --self 2>/dev/null | head -5 || echo "(tailscale status failed)"
echo
echo "--- sshd ---"
systemctl is-active ssh
sudo sshd -T 2>/dev/null | grep -E "^(clientalive|tcpkeepalive|listenaddress)" | head
echo
echo "--- network_postboot probe output ---"
cat "$REPO_ROOT/data/network_postboot.json" 2>/dev/null | jq . || \
    echo "(no JSON written — check journalctl -u sibyl-network-postboot.service)"

log ""
log "done. To exercise the full SSH-survives-reboot path, schedule a test reboot:"
log "  sudo systemd-run --on-active=20min --unit=sibyl-test-reboot.service /sbin/shutdown -r now 'ssh-survives-reboot test'"
log ""
log "Cancel within the 20-min window with:"
log "  sudo systemctl stop sibyl-test-reboot.timer sibyl-test-reboot.service && sudo shutdown -c"
