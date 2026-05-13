#!/usr/bin/env bash
# Install etckeeper on gmk for /etc git history.
#
# What this does:
#   1. apt-installs etckeeper (pulls in git as dep, which is already there).
#   2. Runs ``etckeeper init`` if /etc/.git doesn't exist yet.
#   3. Makes the initial commit.
#
# Why:
#   /etc on gmk holds every Sibyl-relevant config — systemd units, smartd
#   config, the apt reboot policy (PR #48), unbound (skipped on this
#   host but present in some forms), oomd config (PR #53). When a typo
#   at 3am breaks things, etckeeper lets the operator ``cd /etc &&
#   sudo etckeeper vcs log`` and revert. Subsequent apt-get install /
#   remove auto-commit /etc changes via etckeeper hooks.
#
# Idempotent.
#
# Usage:
#   sudo bash deploy/scripts/install_etckeeper.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

DEBIAN_FRONTEND=noninteractive apt-get install -y etckeeper >/dev/null

if [[ ! -d /etc/.git ]]; then
    cd /etc
    etckeeper init
    etckeeper commit "initial sibyl baseline (post-Tier-0-to-3 resilience)"
    echo "initialized /etc git repo + initial commit"
else
    echo "/etc/.git already present — nothing to do"
fi

# Verify
echo ""
echo "etckeeper status:"
etckeeper vcs log --oneline | head -3
