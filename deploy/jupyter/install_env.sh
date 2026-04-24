#!/usr/bin/env bash
# install_env.sh -- install the Sibyl research environment into TLJH.
#
# Run this AFTER tljh_bootstrap.sh has completed and the admin user has
# logged in at least once. Idempotent: re-running updates packages via
# conda env update.
#
# What it does:
#   1. Uses TLJH's bundled conda (/opt/tljh/user) to install research_env.yml
#      into the shared user environment so all spawned notebook servers
#      inherit the packages.
#   2. Installs Sibyl in editable mode from /home/sibyl/sibyl so `import
#      sibyl` works inside notebooks and tracks the deployed checkout.
#   3. Registers jupyter-ai with the local Ollama instance so the chat
#      sidebar in JupyterLab can talk to :11434.
#
# Usage:
#   sudo bash deploy/jupyter/install_env.sh

set -euo pipefail

TLJH_USER_ENV="/opt/tljh/user"
TLJH_CONDA="${TLJH_USER_ENV}/bin/conda"
TLJH_PIP="${TLJH_USER_ENV}/bin/pip"
SIBYL_CHECKOUT="/home/sibyl/sibyl"
ENV_YAML_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_YAML="${ENV_YAML_DIR}/research_env.yml"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: install_env.sh must run as root (use sudo)." >&2
  exit 1
fi

if [[ ! -x "${TLJH_CONDA}" ]]; then
  echo "ERROR: TLJH conda not found at ${TLJH_CONDA}." >&2
  echo "Run deploy/jupyter/tljh_bootstrap.sh first." >&2
  exit 1
fi

if [[ ! -f "${ENV_YAML}" ]]; then
  echo "ERROR: ${ENV_YAML} not found." >&2
  exit 1
fi

echo "Installing research packages into TLJH user env (${TLJH_USER_ENV})..."
# TLJH's `tljh-config add-package` only handles single pip packages; for
# a full conda env spec we use `conda env update` against the existing
# user env. --prune is intentionally omitted so TLJH's own jupyterhub/
# notebook/lab packages aren't torn out.
"${TLJH_CONDA}" env update \
  --prefix "${TLJH_USER_ENV}" \
  --file "${ENV_YAML}"

echo ""
echo "Installing Sibyl (editable) from ${SIBYL_CHECKOUT}..."
if [[ -d "${SIBYL_CHECKOUT}" && -f "${SIBYL_CHECKOUT}/pyproject.toml" ]]; then
  "${TLJH_PIP}" install --no-deps -e "${SIBYL_CHECKOUT}"
else
  echo "WARNING: ${SIBYL_CHECKOUT} not found or has no pyproject.toml." >&2
  echo "Skipping editable install; clone the repo to ${SIBYL_CHECKOUT} and re-run." >&2
fi

echo ""
echo "Configuring jupyter-ai for local Ollama (http://localhost:11434)..."
# jupyter-ai picks up the Ollama base URL from env; we bake it into the
# hub-wide environment so every spawned server sees it. TLJH has a
# dedicated helper for this.
if command -v tljh-config >/dev/null 2>&1; then
  tljh-config set user_environment.extra_user_env.OLLAMA_HOST "http://localhost:11434"
  tljh-config reload hub || true
else
  echo "NOTE: tljh-config not on PATH; set OLLAMA_HOST=http://localhost:11434 in /etc/environment manually." >&2
fi

echo ""
echo "Restarting JupyterHub so new packages are picked up..."
systemctl restart jupyterhub.service

echo ""
echo "Done. Verify with:"
echo "  sudo -u ${SUDO_USER:-sibyl} ${TLJH_USER_ENV}/bin/python -c 'import sibyl, polars, duckdb, lightgbm; print(sibyl.__file__)'"
echo "  systemctl status jupyterhub.service"
