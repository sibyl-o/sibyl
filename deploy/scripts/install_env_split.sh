#!/usr/bin/env bash
# Install the /etc/sibyl/env backup split (postmortem 2026-05-13 action P1-5).
#
# Why two copies
# --------------
# The 2026-05-13 outage started when PR #65 chmod'ed /etc/sibyl/env to
# 0600 root:root so the root-run borg backup could "securely" archive
# it — which broke EnvironmentFile= loading for every user-scope unit
# (102 services down). The durable fix is a SPLIT, not a chmod:
#
#   /etc/sibyl/env              0640 root:sibyl  — the RUNTIME copy every
#                                                  systemd unit loads. Its
#                                                  perms never change again.
#   /etc/sibyl/env.backup-only  0600 root:root   — a root-only mirror that
#                                                  borg archives INSTEAD of
#                                                  the runtime copy.
#
# Staleness is impossible by construction: /usr/local/bin/sibyl-backup
# (see deploy/scripts/install_sibyl_backup.sh) re-copies runtime → backup
# at the start of every backup run ("sync-on-backup"), so the operator
# never has to remember a dual write. This script only needs to run once
# to seed the copy; re-running is a harmless no-op refresh.
#
# Enforcement: scripts/check_env_perms.sh asserts both files' modes every
# 5 minutes via sibyl-env-perms.timer (guards etckeeper perm-normalization,
# a contributing factor in the original outage).
#
# Usage:
#   sudo bash deploy/scripts/install_env_split.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

ENV_FILE=/etc/sibyl/env
BACKUP_COPY=/etc/sibyl/env.backup-only

if [[ ! -f "$ENV_FILE" ]]; then
    echo "$ENV_FILE does not exist — nothing to split. Provision it first" >&2
    echo "(deploy/bootstrap.sh writes it at 0640 root:sibyl)." >&2
    exit 2
fi

# Assert the RUNTIME copy's invariant (0640 root:sibyl) BEFORE seeding the
# mirror, so we never propagate a bad state into the backup chain. Check the
# runtime file DIRECTLY rather than via scripts/check_env_perms.sh: that
# checker also asserts $BACKUP_COPY (and borg.env), so once the mirror exists
# and later drifts — e.g. etckeeper normalizes env.backup-only to 0644, the
# exact drift class this split guards against — delegating would make this
# installer refuse to run the very reseed that fixes it (the re-run wedge).
# Re-running must stay a harmless refresh, as the header promises.
runtime_perms=$(stat -c '%a %U:%G' "$ENV_FILE" 2>/dev/null \
    || stat -f '%Mp%Lp %Su:%Sg' "$ENV_FILE" 2>/dev/null)
runtime_perms="${runtime_perms#0}"  # stat -c may print 0640; compare against 640
if [[ "$runtime_perms" != "640 root:sibyl" ]]; then
    echo "$ENV_FILE is '$runtime_perms', expected '640 root:sibyl' — fix before" >&2
    echo "installing the split (the runtime copy must be loadable by all units):" >&2
    echo "  sudo chown root:sibyl $ENV_FILE && sudo chmod 0640 $ENV_FILE" >&2
    exit 3
fi

install -m 0600 -o root -g root "$ENV_FILE" "$BACKUP_COPY"
echo "seeded $BACKUP_COPY (0600 root:root) from $ENV_FILE"

stat -c '%a %U:%G %n' "$ENV_FILE" "$BACKUP_COPY" 2>/dev/null \
    || stat -f '%Mp%Lp %Su:%Sg %N' "$ENV_FILE" "$BACKUP_COPY"

echo ""
echo "Next: re-run the backup installer so /usr/local/bin/sibyl-backup"
echo "picks up the sync-on-backup + exclude logic:"
echo "  sudo bash deploy/scripts/install_sibyl_backup.sh"
echo "Then verify with a manual run:"
echo "  sudo systemctl start sibyl-backup.service"
