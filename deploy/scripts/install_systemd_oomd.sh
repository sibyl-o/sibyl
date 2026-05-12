#!/usr/bin/env bash
# Install + configure systemd-oomd on gmk.
#
# What this does:
#   1. apt-installs systemd-oomd.
#   2. Drops a Sibyl-tuned config at /etc/systemd/oomd.conf.d/50-sibyl.conf.
#   3. Enables + starts systemd-oomd.service.
#   4. Tags all paper-* user services with ManagedOOMMemoryPressure=kill
#      so that under memory pressure, paper traders die FIRST (they
#      restart cleanly per PR #48's Restart=always; their state is
#      checkpointed every cycle).
#
# Why:
#   The box has 58 GB RAM but DL-expert training can spike. When the
#   kernel OOM-kills, it picks the largest process — which is often
#   Postgres or the dashboard, not a paper trader. systemd-oomd is
#   PSI-aware (Pressure Stall Information) and kills processes BEFORE
#   the kernel does, with a configurable priority order.
#
# Why "kill on memory pressure" only for paper-*:
#   - Postgres killed mid-cycle = data corruption risk.
#   - IB Gateway killed mid-fill = orphan orders.
#   - Paper traders killed = checkpoint + restart, no broker state lost.
#
# Idempotent.
#
# Usage:
#   sudo bash deploy/scripts/install_systemd_oomd.sh
#
# Verify after install:
#   systemctl is-active systemd-oomd
#   for s in sibyl-paper-{mlb,crypto,economics,weather,nhl,equities}; do
#     systemctl --user show "$s" -p ManagedOOMMemoryPressure
#   done
#   # All should report ManagedOOMMemoryPressure=kill
#
#   journalctl -u systemd-oomd -n 20 --no-pager      # boot log

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

# ── 1. Install ──────────────────────────────────────────────────────
DEBIAN_FRONTEND=noninteractive apt-get install -y systemd-oomd >/dev/null

# ── 2. Sibyl-tuned config ──────────────────────────────────────────
install -d -m 0755 /etc/systemd/oomd.conf.d
install -m 0644 /dev/stdin /etc/systemd/oomd.conf.d/50-sibyl.conf <<'EOF'
[OOM]
# Sibyl tuning. Defaults are aggressive enough for a single-user box.
#
# SwapUsedLimit:   trigger OOM kill when swap exceeds this fraction.
#                  Set high (80%) because gmk has 58G RAM — swap should
#                  rarely be touched. If it IS getting hit, that's a
#                  signal the box is genuinely under memory pressure.
SwapUsedLimit=80%
#
# DefaultMemoryPressureLimit: kill candidates when PSI memory.full
#                             average crosses this for the duration
#                             below. 60% is "memory is severely
#                             stressed for 20 consecutive seconds";
#                             real cascades hit 95%+ in seconds.
DefaultMemoryPressureLimit=60%
DefaultMemoryPressureDurationSec=20s
EOF

# ── 3. Enable + start ──────────────────────────────────────────────
systemctl enable --now systemd-oomd

# ── 4. Tag paper services for the user-scope manager ───────────────
# Note: this script runs as root via sudo, but the paper services are
# user-scope (systemd --user under uid sibyl). We need to flip into the
# sibyl user context to apply user-scope property changes.
PAPER_SERVICES=(
    sibyl-paper-mlb
    sibyl-paper-crypto
    sibyl-paper-economics
    sibyl-paper-weather
    sibyl-paper-nhl
    sibyl-paper-equities
)

SIBYL_UID=$(id -u sibyl)
for svc in "${PAPER_SERVICES[@]}"; do
    # ``is-active`` returns 0 for active/activating units; the previous
    # iteration of this script used ``is-loaded`` which is not a real
    # systemctl subcommand, so every service silently skipped on first
    # deploy (2026-05-12). Switched to ``is-active`` because we only
    # want to tag services that are actually running.
    if sudo -u sibyl XDG_RUNTIME_DIR=/run/user/$SIBYL_UID \
         systemctl --user is-active "$svc" >/dev/null 2>&1; then
        sudo -u sibyl XDG_RUNTIME_DIR=/run/user/$SIBYL_UID \
            systemctl --user set-property "$svc" ManagedOOMMemoryPressure=kill 2>&1 || true
        echo "tagged: $svc"
    else
        echo "skip: $svc (not active)"
    fi
done

echo ""
echo "systemd-oomd status:"
systemctl is-active systemd-oomd
echo ""
echo "Active OOM monitoring (top 3 cgroups by pressure):"
systemd-oomd-monitor 2>/dev/null | head -8 || true
