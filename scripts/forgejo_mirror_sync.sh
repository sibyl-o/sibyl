#!/usr/bin/env bash
# T2.4 — Mirror the GitHub origin to the local Forgejo mirror.
#
# Idempotent: on first run clones --mirror, on subsequent runs updates in place
# and push --mirrors.
#
# Prereqs (one-time bootstrap — see deploy/README.md):
#   1. Forgejo container running (docker compose -f deploy/docker-compose.forgejo.yml up -d)
#   2. Register admin + generate personal access token via http://127.0.0.1:3000
#   3. Create empty repo at http://127.0.0.1:3000/sibyl-o/sibyl (or set FORGEJO_ORG/REPO)
#   4. Drop credentials in /etc/sibyl/forgejo.env:
#        FORGEJO_URL=http://127.0.0.1:3000
#        FORGEJO_USER=raold
#        FORGEJO_TOKEN=<personal-access-token>
#   (chmod 0600; owner = sibyl)

set -euo pipefail

: "${FORGEJO_URL:=http://127.0.0.1:3000}"
: "${FORGEJO_USER:?FORGEJO_USER not set (see deploy/README.md)}"
: "${FORGEJO_TOKEN:?FORGEJO_TOKEN not set (see deploy/README.md)}"
: "${FORGEJO_ORG:=raold}"
: "${FORGEJO_REPO:=sibyl}"
: "${UPSTREAM_URL:=https://github.com/sibyl-o/sibyl.git}"
: "${MIRROR_DIR:=/home/sibyl/data/forgejo-mirror/sibyl.git}"

# URL with token in-path (stripped from logs below).
FORGEJO_PUSH_URL="http://${FORGEJO_USER}:${FORGEJO_TOKEN}@${FORGEJO_URL#http://}/${FORGEJO_ORG}/${FORGEJO_REPO}.git"

echo "[$(date -Iseconds)] forgejo-mirror-sync: start"
echo "  upstream: ${UPSTREAM_URL}"
echo "  target:   ${FORGEJO_URL}/${FORGEJO_ORG}/${FORGEJO_REPO}.git"
echo "  mirror:   ${MIRROR_DIR}"

mkdir -p "$(dirname "${MIRROR_DIR}")"

if [[ ! -d "${MIRROR_DIR}" ]]; then
    echo "[$(date -Iseconds)] cloning mirror (first run)"
    git clone --mirror "${UPSTREAM_URL}" "${MIRROR_DIR}"
else
    echo "[$(date -Iseconds)] updating mirror"
    git -C "${MIRROR_DIR}" remote update --prune
fi

echo "[$(date -Iseconds)] pushing to forgejo"
# --mirror includes deletes and all refs (branches, tags, notes)
git -C "${MIRROR_DIR}" push --mirror "${FORGEJO_PUSH_URL}"

echo "[$(date -Iseconds)] forgejo-mirror-sync: done"
