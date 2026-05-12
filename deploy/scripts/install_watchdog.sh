#!/usr/bin/env bash
# Wire systemd to the hardware watchdog on gmk.
#
# What this does:
#   1. Drops /etc/systemd/system.conf.d/50-sibyl-watchdog.conf with:
#        RuntimeWatchdogSec=30s     — kernel pings the hardware every 15s
#        RebootWatchdogSec=10min    — give shutdown 10 min before force
#   2. systemctl daemon-reexec to pick up the new config.
#
# Why:
#   /dev/watchdog0 exists on the NucBox K11 (Intel iTCO timer) but
#   nothing was using it. If userspace freezes (OOM cascade locks the
#   system, kernel deadlock, runaway disk IO), the box hangs until
#   manual power-cycle. With this config, the kernel auto-reboots in
#   <=30s of pings stopping.
#
# Trade-off:
#   On the very rare false positive (transient kernel stall under heavy
#   GPU work), the box reboots when a wait might have recovered. The
#   30s timeout is permissive; tighten to 15s only if observed.
#
# Idempotent. Safe to re-run.
#
# Verify after install:
#   systemctl show | grep -i watchdog                   # 30s + 10min
#   cat /sys/class/watchdog/watchdog0/state             # active
#   journalctl -k -b | grep -i watchdog | head -5       # iTCO armed

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

if [[ ! -e /dev/watchdog0 ]]; then
    echo "ERROR: /dev/watchdog0 not present — hardware watchdog unavailable" >&2
    echo "Check that the iTCO_wdt module is loaded: lsmod | grep -i wdt" >&2
    exit 2
fi

install -d -m 0755 /etc/systemd/system.conf.d
install -m 0644 /dev/stdin /etc/systemd/system.conf.d/50-sibyl-watchdog.conf <<'EOF'
[Manager]
# Sibyl: auto-reboot if userspace stops pinging the hardware watchdog.
#
# The kernel pings /dev/watchdog0 every RuntimeWatchdogSec/2 seconds.
# If a kernel panic / deadlock / OOM cascade prevents that ping, the
# hardware (Intel iTCO timer) hard-reboots the box after the timeout.
#
# RebootWatchdogSec is the GRACEFUL-shutdown deadline: if `shutdown -h`
# stalls for 10 min (e.g. a hung NFS unmount), the watchdog forces it.
RuntimeWatchdogSec=30s
RebootWatchdogSec=10min
EOF

systemctl daemon-reexec

echo "installed: /etc/systemd/system.conf.d/50-sibyl-watchdog.conf"
echo ""
echo "Watchdog config (RuntimeWatchdog should be 30s):"
systemctl show | grep -iE "^(RuntimeWatchdog|RebootWatchdog)" | head -3
echo ""
echo "Hardware watchdog device:"
ls -la /sys/class/watchdog/watchdog0/ 2>/dev/null | head -5 || echo "(/sys/class/watchdog/watchdog0 not yet populated until next boot)"
echo ""
echo "NOTE: full activation requires a reboot. After reboot:"
echo "  cat /sys/class/watchdog/watchdog0/state  # expect: active"
