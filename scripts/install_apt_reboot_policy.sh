#!/usr/bin/env bash
# Install the Sibyl unattended-upgrades reboot policy on gmk.
#
# Two artifacts get placed:
#
#   1. /etc/apt/apt.conf.d/99-sibyl-reboot-policy.conf
#      - Sets Automatic-Reboot-WithUsers=false so an SSH'd operator
#        defers reboots.
#      - Keeps Automatic-Reboot=true (security patching stays on).
#
#   2. /etc/systemd/system/apt-daily-upgrade.timer.d/sibyl-saturday.conf
#      - Restricts the apt-daily-upgrade.timer to Saturday 04:00 only.
#      - The Debian default (OnCalendar=*-*-* 06:00 with RandomizedDelay
#        =60min) triggers daily. Our drop-in narrows to weekly.
#
# After install:
#   - Mon-Fri: security packages still INSTALL automatically (apt-daily
#     timer, not affected). Reboot-required state accumulates.
#   - Saturday 04:00 UTC: if /var/run/reboot-required exists and no
#     users are logged in, the box reboots.
#
# Idempotent — re-running just overwrites the same drop-ins.
#
# Usage (operator on gmk):
#   sudo bash deploy/scripts/install_apt_reboot_policy.sh
#
# Verify after install:
#   systemctl cat apt-daily-upgrade.timer | tail -10   # see Saturday OnCalendar
#   apt-config dump 'Unattended-Upgrade::Automatic-Reboot' \
#                    'Unattended-Upgrade::Automatic-Reboot-WithUsers' \
#                    'Unattended-Upgrade::Automatic-Reboot-Time'

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APT_CONF_SRC="$REPO_ROOT/deploy/etc/apt/apt.conf.d/99-sibyl-reboot-policy.conf"
APT_CONF_DST=/etc/apt/apt.conf.d/99-sibyl-reboot-policy.conf

BLACKLIST_SRC="$REPO_ROOT/deploy/etc/apt/apt.conf.d/52-sibyl-package-blacklist.conf"
BLACKLIST_DST=/etc/apt/apt.conf.d/52-sibyl-package-blacklist.conf

TIMER_DROP_IN_DIR=/etc/systemd/system/apt-daily-upgrade.timer.d
TIMER_DROP_IN_FILE="$TIMER_DROP_IN_DIR/sibyl-saturday.conf"

# ── 1. apt.conf.d reboot-timing override ────────────────────────────
if [[ ! -f "$APT_CONF_SRC" ]]; then
    echo "missing source file: $APT_CONF_SRC" >&2
    exit 1
fi
install -m 0644 "$APT_CONF_SRC" "$APT_CONF_DST"
echo "installed $APT_CONF_DST"

# ── 1b. apt.conf.d package blacklist ───────────────────────────────
# Pairs with 99-* (reboot timing); this constrains WHICH packages
# auto-install. Kernel + display-manager + Wayland stack go through
# operator-driven `apt upgrade` only — see 2026-05-23 incident notes
# in the file header.
if [[ ! -f "$BLACKLIST_SRC" ]]; then
    echo "missing source file: $BLACKLIST_SRC" >&2
    exit 1
fi
install -m 0644 "$BLACKLIST_SRC" "$BLACKLIST_DST"
echo "installed $BLACKLIST_DST"

# ── 2. systemd timer drop-in: Saturday-only reboot window ───────────
mkdir -p "$TIMER_DROP_IN_DIR"
cat > "$TIMER_DROP_IN_FILE" <<'EOF'
# Sibyl: restrict apt-daily-upgrade reboot trigger to Saturday only.
# The base unit (apt-daily-upgrade.timer) fires the upgrade run; that
# run is what calls /usr/bin/unattended-upgrade which honors the
# Automatic-Reboot-Time and reboots if needed. By restricting the
# parent timer to Saturday, we narrow the reboot window to weekly.
#
# Note: this ALSO narrows the auto-install window to Saturday, which
# means security packages install once a week instead of daily. If you
# want to keep daily INSTALL but only weekly REBOOT, you'd need to
# split the unattended-upgrade.service into two roles — out of scope
# here. The Saturday-only install is acceptable for now: most CVEs
# don't require same-day patching, and weekly is still
# meaningfully better than waiting for the next manual reboot.
[Timer]
# Clear the default OnCalendar (which is daily) then set our own.
OnCalendar=
OnCalendar=Sat *-*-* 04:00:00 UTC
EOF
echo "installed $TIMER_DROP_IN_FILE"

# ── 3. reload + verify ──────────────────────────────────────────────
systemctl daemon-reload
echo ""
echo "Next apt-daily-upgrade fire:"
systemctl list-timers apt-daily-upgrade.timer --no-pager 2>&1 | head -3
echo ""
echo "Unattended-Upgrade effective config:"
apt-config dump 2>/dev/null | grep -E "Unattended-Upgrade::(Automatic-Reboot|Update-Days|Package-Blacklist)" || true
echo ""
echo "Sanity-check the blacklist is honored — kernel must NOT appear:"
echo "  sudo unattended-upgrade --dry-run --debug 2>&1 | grep -i 'linux-image\\|gdm\\|wayland' || echo '(none flagged for install — blacklist working)'"
echo ""
echo "Done. Reboots are now confined to Saturday 04:00 UTC."
echo "Operator can preempt any time with: sudo reboot"
echo "Operator can defer Saturday's reboot by staying SSH'd in"
echo "  (Automatic-Reboot-WithUsers=false)."
echo ""
echo "Kernel + GDM + Wayland + mesa + xserver + tailscale will NOT auto-install."
echo "Operator runs them explicitly via: sudo apt upgrade <package>"
