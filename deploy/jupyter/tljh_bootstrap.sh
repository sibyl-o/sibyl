#!/usr/bin/env bash
# tljh_bootstrap.sh -- install The Littlest JupyterHub (TLJH) on the GMK.
#
# Target host: GMK mini-PC (Ubuntu-based), single-user research environment.
# Access is Tailscale-only on port 443 (TLJH auto-provisions Let's Encrypt
# once a hostname is configured; until then, TLJH serves HTTP/HTTPS with a
# self-signed cert).
#
# Idempotent: skips download/run if /opt/tljh/ already exists.
# Must run as root (TLJH's installer requires it to create system users,
# systemd units, and /opt paths).
#
# Usage:
#   sudo bash deploy/jupyter/tljh_bootstrap.sh
#
# The admin user is created as "sibyl" with a password set on first login
# to <tailscale-ip>/hub/ (TLJH first-login flow).

set -euo pipefail

ADMIN_USER="sibyl"
TLJH_DIR="/opt/tljh"
BOOTSTRAP_URL="https://tljh.jupyter.org/bootstrap.py"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: tljh_bootstrap.sh must run as root (use sudo)." >&2
  exit 1
fi

if [[ -d "${TLJH_DIR}" ]]; then
  echo "TLJH already installed at ${TLJH_DIR}. Skipping bootstrap."
  echo "To upgrade in-place, run: sudo /opt/tljh/hub/bin/pip install --upgrade the-littlest-jupyterhub"
  echo "Then: sudo systemctl restart jupyterhub.service"
  exit 0
fi

echo "Installing prerequisites (python3, curl)..."
apt-get update -y
apt-get install -y python3 python3-dev python3-venv curl git

echo "Downloading and running TLJH bootstrap..."
# TLJH's bootstrap.py handles all of:
#   - creating /opt/tljh (hub venv + user-env conda)
#   - installing systemd units (jupyterhub.service, traefik.service)
#   - configuring Traefik as a reverse proxy on :80/:443
#   - creating the admin user and adding them to JupyterHub's admin list
curl -fsSL "${BOOTSTRAP_URL}" \
  | python3 - --admin "${ADMIN_USER}"

echo "Verifying TLJH services..."
systemctl is-active --quiet jupyterhub.service \
  && echo "  jupyterhub.service: active" \
  || echo "  jupyterhub.service: NOT active (check 'journalctl -u jupyterhub')"
systemctl is-active --quiet traefik.service \
  && echo "  traefik.service: active" \
  || echo "  traefik.service: NOT active (check 'journalctl -u traefik')"

echo ""
echo "TLJH installed. Next steps:"
echo "  1. Visit https://<gmk-tailscale-ip>/hub/ (accept self-signed cert warning)"
echo "  2. Log in as '${ADMIN_USER}' and set a password on first login"
echo "  3. Run: sudo bash deploy/jupyter/install_env.sh"
