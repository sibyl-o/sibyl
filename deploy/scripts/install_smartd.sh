#!/usr/bin/env bash
# Install smartmontools + Sibyl alert hook on gmk.
#
# What this does:
#   1. apt-installs smartmontools (smartctl + smartd daemon).
#   2. Drops an alert script at /usr/local/bin/sibyl-smart-alert that
#      posts SMART warnings to the existing Sibyl dashboard webhook.
#   3. Replaces /etc/smartmontools/smartd.conf with a Sibyl-specific
#      config: monitor /dev/nvme0n1, short self-test daily, long
#      self-test weekly, alert on any reallocated-sectors / spare-block
#      depletion / temperature excursion / unsafe-shutdown spike.
#   4. Enables + starts smartd.
#
# Why:
#   gmk runs on a single Crucial 1TB NVMe (CT1000E100SSD8). Pre-2026-05-12
#   the box had ZERO disk-health monitoring. SSD failure would surface as
#   sudden IO errors with no advance warning; SMART tracks wear indicators
#   (Percentage Used, Available Spare) that predict failure months out.
#
# Idempotent — re-running just overwrites the same files.
#
# Usage:
#   sudo bash deploy/scripts/install_smartd.sh
#
# Verify after install:
#   systemctl is-active smartd                              # active
#   sudo smartctl -a /dev/nvme0n1 | grep -E "Critical|Percentage Used"
#   journalctl -u smartd -n 20 --no-pager                   # boot scan

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

# ── 1. Package install ─────────────────────────────────────────────
DEBIAN_FRONTEND=noninteractive apt-get install -y smartmontools >/dev/null

# ── 2. Alert hook ──────────────────────────────────────────────────
install -m 0755 /dev/stdin /usr/local/bin/sibyl-smart-alert <<'EOF'
#!/usr/bin/env bash
# Posted to the Sibyl dashboard webhook on any SMARTD failure event.
# Reads /etc/sibyl/env for SIBYL_WEBHOOK_URL. Failure is best-effort:
# the alert script must never fail loudly because smartd treats any
# non-zero exit as a configuration error.
SOURCE_ENV=/etc/sibyl/env
[ -f "$SOURCE_ENV" ] && . "$SOURCE_ENV"
MSG="${SMARTD_MESSAGE:-(no SMARTD_MESSAGE set)}"
DEV="${SMARTD_DEVICE:-unknown}"
logger -t sibyl-smart-alert "SMART ALERT on $DEV: $MSG"
curl -fsS -X POST -H "Content-Type: application/json" --max-time 10 \
  -d "{\"text\":\":warning: SMART alert on $(hostname): $MSG (device=$DEV)\"}" \
  "${SIBYL_WEBHOOK_URL:-http://127.0.0.1:8271/webhook/smart}" >/dev/null 2>&1 || true
exit 0
EOF

# ── 3. smartd.conf — single NVMe; daily short + weekly long ────────
# Keep the upstream-shipped conf as `.orig` so the operator can compare.
cp -n /etc/smartmontools/smartd.conf /etc/smartmontools/smartd.conf.orig 2>/dev/null || true

install -m 0644 /dev/stdin /etc/smartmontools/smartd.conf <<'EOF'
# Sibyl: monitor the gmk NVMe. Schedule:
#   - Short self-test: every day at 02:nn (~10 min)
#   - Long self-test:  every Saturday at 03:nn (~30 min on a 1TB NVMe)
#
# Flags:
#   -d nvme : NVMe device type (smartctl handles ATA/SAS/NVMe differently)
#   -a      : all standard attribute checks
#   -o on   : enable automatic offline collection
#   -S on   : autosave attribute values across power cycles
#   -s SCHED: test schedule. Format: T/MM/DD/d/HH where T=type, MM=month
#             (.. = any), DD=day (.. = any), d=weekday (1-7, .. = any),
#             HH=hour. So (S/../.././02|L/../../6/03) means
#             "Short any day at 02:nn" OR "Long every Saturday (6) at 03:nn".
#   -m root -M exec: on failure, invoke the local alert script
#                    (no mail server config needed).
/dev/nvme0n1 -d nvme -a -o on -S on -s (S/../.././02|L/../../6/03) -m root -M exec /usr/local/bin/sibyl-smart-alert
EOF

# ── 4. Enable + start ──────────────────────────────────────────────
# Debian-13 ships the unit as ``smartmontools.service`` with
# ``smartd.service`` only as an alias. Plain ``systemctl enable smartd``
# fails with "Refusing to operate on linked unit file" on Debian; the
# canonical unit name is what works. Use the canonical name first;
# fall back to the alias for distros that use that as primary.
if systemctl list-unit-files smartmontools.service >/dev/null 2>&1; then
    systemctl enable --now smartmontools.service
else
    systemctl enable --now smartd.service
fi

echo "installed: /usr/local/bin/sibyl-smart-alert"
echo "installed: /etc/smartmontools/smartd.conf"
echo "smartmontools status:"
systemctl is-active smartmontools 2>/dev/null || systemctl is-active smartd
echo ""
echo "Initial NVMe health snapshot:"
smartctl -a /dev/nvme0n1 2>&1 | grep -E "Model Number|Critical Warning|Available Spare|Percentage Used|Power On Hours|Unsafe Shutdowns|Media and Data Integrity" || true
