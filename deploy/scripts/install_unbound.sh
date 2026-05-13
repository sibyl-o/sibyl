#!/usr/bin/env bash
# Install unbound as a local DNS resolver on gmk.
#
# What this does:
#   1. apt-installs unbound.
#   2. Drops /etc/unbound/unbound.conf.d/sibyl.conf:
#       - Listens on 127.0.0.1:53
#       - Caches min 5 min, max 24h
#       - Serves expired records up to 24h (so stale answers beat NXDOMAIN
#         when upstream is unreachable mid-cycle)
#       - Forwards to 1.1.1.1 and 8.8.8.8 (Tailscale-tolerant; can be
#         swapped for a Pi-hole or AdGuard later)
#   3. Points systemd-resolved at 127.0.0.1 via
#       /etc/systemd/resolved.conf.d/sibyl.conf
#       with FallbackDNS still 1.1.1.1 / 8.8.8.8 in case unbound is down.
#   4. Restarts unbound + systemd-resolved.
#
# Why:
#   The 2026-05-11 cold-boot at 04:02 hit "Temporary failure in name
#   resolution" because systemd-resolved had no warm cache after the
#   apt-daily-upgrade reboot. unbound persists its cache across restarts
#   and serves expired records, so the paper-MLB / paper-weather
#   scanners see <100 ms DNS resolution even immediately post-boot.
#
# Idempotent.
#
# Usage:
#   sudo bash deploy/scripts/install_unbound.sh
#
# Verify after install:
#   systemctl is-active unbound systemd-resolved
#   dig kalshi.com @127.0.0.1 +time=2     # first hit: ~30 ms; cached: <5 ms
#   resolvectl status                      # should show 127.0.0.1 as DNS

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

# ── 1. Install ──────────────────────────────────────────────────────
DEBIAN_FRONTEND=noninteractive apt-get install -y unbound >/dev/null

# ── 2. unbound config ──────────────────────────────────────────────
install -d -m 0755 /etc/unbound/unbound.conf.d
install -m 0644 /dev/stdin /etc/unbound/unbound.conf.d/sibyl.conf <<'EOF'
server:
    # Only bind localhost — Tailscale-only box has no public DNS need.
    interface: 127.0.0.1
    port: 53

    # IPv6 disabled — gmk's IPv6 path is asymmetric and prior sessions
    # documented external timeouts (see NODE_OPTIONS=--dns-result-order=
    # ipv4first in claude-routines/07-research-audit.sh).
    do-ip6: no

    # Cache tuning:
    # - cache-min-ttl 300: never honor TTLs shorter than 5 min, so
    #   chatty hostnames (Kalshi, Polygon, etc.) don't thrash the cache.
    # - cache-max-ttl 86400: cap at 24h regardless of upstream answer.
    # - prefetch yes: re-fetch records BEFORE TTL expires (hides
    #   upstream latency from clients).
    # - serve-expired yes / serve-expired-ttl 86400: if upstream is
    #   unreachable, keep serving the last-known-good answer for up to
    #   24h. This is the killer feature — paper traders see DNS work
    #   even if Cloudflare is down.
    cache-min-ttl: 300
    cache-max-ttl: 86400
    prefetch: yes
    serve-expired: yes
    serve-expired-ttl: 86400

    # Logging — minimal; turn up with verbosity: 2 if debugging.
    verbosity: 1
    log-queries: no

forward-zone:
    name: "."
    # Cloudflare primary, Google secondary. Both support DoT; unbound
    # default is plain UDP/TCP which is fine for a Tailscale-only box.
    forward-addr: 1.1.1.1
    forward-addr: 8.8.8.8
EOF

# ── 3. Point systemd-resolved at unbound, with upstream fallback ───
install -d -m 0755 /etc/systemd/resolved.conf.d
install -m 0644 /dev/stdin /etc/systemd/resolved.conf.d/sibyl.conf <<'EOF'
[Resolve]
# Primary: local unbound (caches across restarts, serves-expired).
DNS=127.0.0.1
# If unbound is somehow down (rare with Restart=always on the unit),
# systemd-resolved falls back to upstream directly. Defense in depth.
FallbackDNS=1.1.1.1 8.8.8.8
# Disable resolved's own stub listener on 127.0.0.53 to avoid a port
# collision with unbound on 127.0.0.1:53. Glibc reads /etc/resolv.conf
# which systemd-resolved manages — applications still hit 127.0.0.1
# via that file's nameserver line.
DNSStubListener=no
EOF

# ── 4. Restart in the right order: unbound first, resolved second ──
systemctl restart unbound
systemctl restart systemd-resolved

# ── 5. Sanity check ────────────────────────────────────────────────
echo "unbound status:"
systemctl is-active unbound
echo ""
echo "systemd-resolved status:"
systemctl is-active systemd-resolved
echo ""
echo "Test query (kalshi.com via 127.0.0.1):"
dig +short kalshi.com @127.0.0.1 +time=3 2>&1 | head -3 || true
echo ""
echo "resolvectl status (should show 127.0.0.1 as DNS):"
resolvectl status 2>&1 | grep -E "DNS Servers|Fallback" | head -5
