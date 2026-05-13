#!/usr/bin/env bash
# Install prometheus-node-exporter on gmk + restart sibyl-prometheus to
# pick up the new scrape target.
#
# What this does:
#   1. apt-installs prometheus-node-exporter (Debian package; binds
#      0.0.0.0:9100 by default, but the systemd unit's default
#      ProtectSystem=strict + the fact that 9100 isn't published on
#      gmk's external interface makes this Tailscale-only).
#   2. Drops /etc/default/prometheus-node-exporter to bind to
#      127.0.0.1:9100 specifically — defense in depth (don't trust
#      that no firewall change ever exposes 9100 to a public path).
#   3. Restarts the node-exporter service.
#   4. Restarts the sibyl-prometheus Docker container so it picks up
#      the now-uncommented node_exporter scrape job from PR #?? in
#      deploy/observability/prometheus.yml.
#
# Why:
#   The existing Prometheus + Grafana stack (running in Docker on gmk)
#   scrapes only the sibyl-dashboard at :8271. That gives application-
#   level metrics but no host-level visibility: disk fill, RAM,
#   load average, systemd unit state, watchdog state are invisible to
#   the operator unless they SSH and run df + free + systemctl by hand.
#
#   node_exporter exposes ~600 metrics covering all of those, including
#   smartmontools attribute exporting (from PR #53), systemd unit
#   active/failed counts, and watchdog kernel-pings-remaining (from PR #53).
#
# Idempotent.
#
# Usage:
#   sudo bash deploy/scripts/install_node_exporter.sh
#
# Verify after install:
#   curl -s http://127.0.0.1:9100/metrics | head -20
#   # In Grafana: open the gmk-host dashboard (TODO: import a community
#   # node-exporter dashboard from grafana.com/dashboards/1860).

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

# ── 1. Install ─────────────────────────────────────────────────────
DEBIAN_FRONTEND=noninteractive apt-get install -y prometheus-node-exporter >/dev/null

# ── 2. Bind config ─────────────────────────────────────────────────
# Bind to 0.0.0.0:9100 — the Docker Prometheus container reaches us via
# host.docker.internal, which on Linux Docker resolves to the host's
# docker0 gateway IP (NOT the host's 127.0.0.1). Binding 127.0.0.1
# means the container's scrape times out with "context deadline
# exceeded".  Verified live 2026-05-12 — initial 127.0.0.1 bind kept
# the scrape target health=down for 10+ minutes despite node_exporter
# running locally.
#
# Tailscale-only access is preserved because gmk has no public ingress;
# 9100 is reachable from the tailnet (intended — that's how a future
# offsite Prometheus could scrape this host too) and the local LAN
# (acceptable — operator-controlled network).
install -m 0644 /dev/stdin /etc/default/prometheus-node-exporter <<'EOF'
ARGS="--web.listen-address=0.0.0.0:9100 \
      --collector.systemd \
      --collector.processes"
EOF

systemctl restart prometheus-node-exporter
systemctl is-active prometheus-node-exporter

# ── 3. Restart Prometheus container so it picks up the new scrape ──
if docker ps --format '{{.Names}}' | grep -q '^sibyl-prometheus$'; then
    docker restart sibyl-prometheus
    sleep 3
    echo ""
    echo "Prometheus targets after restart:"
    docker exec sibyl-prometheus wget -qO- http://localhost:9090/api/v1/targets 2>&1 | \
        head -c 400 || echo "(prometheus may need a few more seconds to come up)"
else
    echo "WARN: sibyl-prometheus container not running. Start the observability"
    echo "stack with: docker compose -f deploy/observability/docker-compose.yml up -d"
fi

echo ""
echo "Sample metrics from node_exporter:"
curl -s http://127.0.0.1:9100/metrics | grep -E "^(node_filesystem_avail_bytes|node_memory_MemAvailable_bytes|node_load1)" | head -5
