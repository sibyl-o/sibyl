#!/usr/bin/env bash
# Phase L.26 — install Grafana + Loki + Promtail from Grafana Labs' apt
# repo, deploy the staged Sibyl configs, and wire systemd units.
#
# Why this is a script + not run inline:
#   The Debian default ``loki`` package is the C++ design-patterns
#   library (libloki) — totally unrelated to Grafana Loki. Grafana
#   Labs publish their own apt repo. Adding a third-party repo +
#   GPG key + 3 packages takes 5-10 min and reasonably wants the
#   operator to be present (sudo prompts, free disk check, etc.).
#
# Idempotent — safe to re-run. Validates each step before mutating
# system state. Prints next-step instructions at the end.
#
# Run as the sibyl user (uses ``sudo -n`` for the apt + systemctl bits;
# pre-warm sudo with ``sudo -v`` if the cache is cold).

set -euo pipefail

red='\033[0;31m'
yellow='\033[0;33m'
green='\033[0;32m'
nc='\033[0m'

log() { printf "${green}[install]${nc} %s\n" "$*"; }
warn() { printf "${yellow}[install]${nc} %s\n" "$*" >&2; }
err() { printf "${red}[install]${nc} %s\n" "$*" >&2; exit 1; }

# ── 1. Sanity ──
[[ "$(id -u)" -eq 0 ]] && err "do not run as root; run as sibyl"
command -v sudo >/dev/null || err "sudo required"
command -v curl >/dev/null || err "curl required"
sudo -n true 2>/dev/null || err "sudo cache cold; run 'sudo -v' first"

repo_root=$(git -C "$(dirname "$0")/.." rev-parse --show-toplevel)
log "repo root: $repo_root"

# ── 2. Add Grafana Labs apt repo (idempotent) ──
keyring=/usr/share/keyrings/grafana.gpg
if [[ ! -f "$keyring" ]]; then
  log "adding Grafana Labs apt key"
  curl -fsSL https://apt.grafana.com/gpg.key \
    | sudo -n gpg --dearmor -o "$keyring"
fi
list_file=/etc/apt/sources.list.d/grafana.list
if [[ ! -f "$list_file" ]]; then
  log "adding Grafana Labs apt repo to $list_file"
  echo "deb [signed-by=${keyring}] https://apt.grafana.com stable main" \
    | sudo -n tee "$list_file" > /dev/null
fi

# ── 3. apt update + install ──
log "apt-get update + install grafana, loki, promtail"
sudo -n apt-get update -qq
sudo -n apt-get install -y grafana loki promtail

# ── 4. Promtail config — copy staged file into place ──
src_promtail="$repo_root/deploy/observability/promtail/sibyl-cicd.yml"
dst_promtail=/etc/promtail/sibyl-cicd.yml
if [[ ! -f "$src_promtail" ]]; then
  err "missing $src_promtail (staged config)"
fi
log "copying promtail config → $dst_promtail"
sudo -n install -m 0644 -o root -g root "$src_promtail" "$dst_promtail"

# Promtail's positions file (so it doesn't re-tail from the start every
# restart). The directory must be writable by promtail.
sudo -n mkdir -p /var/lib/promtail
sudo -n chown promtail:promtail /var/lib/promtail || true

# ── 5. Loki — keep the default config; override systemd ExecStart only
#     if we ship a custom one later. Loki listens on 127.0.0.1:3100 by
#     default — exactly what the Promtail config + Grafana datasource
#     expects.

# ── 6. Grafana — bind to 127.0.0.1:3000, allow embedding from
#     sibyl.oldham.io (so the dashboard's iframe works), pre-provision
#     the sibyl-cicd dashboard.
grafana_ini=/etc/grafana/grafana.ini
if [[ -f "$grafana_ini" ]]; then
  if ! sudo -n grep -q '^allow_embedding = true' "$grafana_ini"; then
    log "patching grafana.ini for iframe embedding"
    sudo -n sed -i 's/^;allow_embedding = false/allow_embedding = true/' "$grafana_ini"
    sudo -n sed -i 's/^;cookie_samesite = lax/cookie_samesite = none/' "$grafana_ini"
    # Also enable anonymous read-only access since the portal proxy
    # already handles auth — the Grafana UI doesn't need its own login.
    # Comment out / remove if you want Grafana's login wall too.
    sudo -n sed -i 's/^;\[auth.anonymous\]/[auth.anonymous]/' "$grafana_ini"
    sudo -n sed -i 's/^;enabled = false/enabled = true/' "$grafana_ini"
  fi
fi

# Provision the sibyl-cicd dashboard.
prov_dir=/etc/grafana/provisioning/dashboards
sudo -n mkdir -p "$prov_dir" /var/lib/grafana/dashboards
sudo -n install -m 0644 -o root -g grafana \
  "$repo_root/deploy/observability/grafana/dashboards/sibyl-cicd.json" \
  /var/lib/grafana/dashboards/sibyl-cicd.json
cat <<EOF | sudo -n tee "$prov_dir/sibyl.yaml" > /dev/null
apiVersion: 1
providers:
  - name: 'Sibyl'
    folder: 'Sibyl'
    type: file
    options:
      path: /var/lib/grafana/dashboards
EOF

# ── 7. Enable + start services ──
log "enabling + starting grafana-server, loki, promtail"
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now grafana-server loki

# Promtail — point it at the Sibyl-CICD config rather than the default.
# The packaged unit reads /etc/promtail/config.yml; override via drop-in.
override_dir=/etc/systemd/system/promtail.service.d
sudo -n mkdir -p "$override_dir"
cat <<EOF | sudo -n tee "$override_dir/sibyl-cicd.conf" > /dev/null
[Service]
ExecStart=
ExecStart=/usr/bin/promtail -config.file=/etc/promtail/sibyl-cicd.yml
EOF
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now promtail

# ── 8. Smoke ──
log "smoke checks"
sleep 3
sudo -n systemctl is-active grafana-server >/dev/null && log "  grafana-server: active" || warn "  grafana-server NOT active"
sudo -n systemctl is-active loki >/dev/null && log "  loki: active" || warn "  loki: NOT active"
sudo -n systemctl is-active promtail >/dev/null && log "  promtail: active" || warn "  promtail NOT active"

# Loki ready check
if curl -fsS http://127.0.0.1:3100/ready >/dev/null 2>&1; then
  log "  loki /ready: 200"
else
  warn "  loki /ready: not yet responsive — give it ~10s + recheck"
fi

# Grafana health check
if curl -fsS http://127.0.0.1:3000/api/health >/dev/null 2>&1; then
  log "  grafana /api/health: 200"
else
  warn "  grafana /api/health: not yet responsive — give it ~10s + recheck"
fi

cat <<'NOTE'

[install] DONE. Next steps:

1. In Grafana UI (http://127.0.0.1:3000, admin/admin first time):
   - Add Loki datasource pointing at http://127.0.0.1:3100
   - The sibyl-cicd dashboard should auto-appear under Sibyl folder
   - For workflow-runs panels, install grafana-github-datasource plugin:
       sudo grafana-cli plugins install grafana-github-datasource
       sudo systemctl restart grafana-server

2. Restore the optional Grafana iframe section on the /cicd page:
   - Edit static/portal/pages/cicd.html
   - Re-add the <div class="grid cols-12"> block + bootEmbeds() call
     (search git log for L.14 for the exact section that was removed)

3. Verify Promtail is shipping logs to Loki:
       curl 'http://127.0.0.1:3100/loki/api/v1/query?query={job="gh-runner"}' \
         | jq '.data.result | length'

   Should return >0 within a minute of the next runner activity.
NOTE
