# Restore-from-backup runbook

The Tier 4 nightly backup (PR #58) writes encrypted borg archives of
gmk to `truenas:/mnt/atlas/backups/gmk`. This runbook covers two
scenarios:

1. **Quarterly drill** (REQUIRED — untested backups aren't backups)
2. **Real-incident recovery** — gmk SSD dead, replacement box ready

## Prerequisites

- `borg` installed (`apt install -y borgbackup`)
- The `BORG_PASSPHRASE` from `/etc/sibyl/env` on the original gmk
  (store this in Bitwarden / a paper safe; losing it = losing every
  backup forever)
- SSH access to TrueNAS with a key authorized for `borg serve` on
  `/mnt/atlas/backups/gmk`
- ~50 GB free on `/home` (Postgres restore + model artifacts)

## 1. Quarterly drill (no destructive ops)

Goal: confirm the last archive is extractable and the pg dump replays
into a throwaway database. Run on gmk itself or any machine with
network access to TrueNAS via Tailscale.

```bash
export BORG_RSH='ssh -i /home/sibyl/.ssh/borg_backup'
export BORG_REPO='truenas:/mnt/atlas/backups/gmk'
export BORG_PASSPHRASE='<the secret from Bitwarden>'

# 1a. Sanity-check the repo
borg info                            # archive count, dedup ratio
borg list                            # archive names by date

# 1b. Pick the LAST archive and verify integrity
LAST=$(borg list --short --last 1)
borg check --verify-data ::"$LAST"

# 1c. Extract to /tmp (cheap)
mkdir -p /tmp/restore-drill
cd /tmp/restore-drill
borg extract ::"$LAST"
ls -la home/sibyl/backups/          # should see pg-<ts>.dump

# 1d. Replay pg_dump into a throwaway DB in Docker
docker run -d --name pg-drill -e POSTGRES_PASSWORD=drill \
    -p 5444:5432 timescale/timescaledb:latest-pg17
sleep 5
docker exec -i pg-drill createdb -U postgres sibyl_drill
docker exec -i pg-drill pg_restore -U postgres -d sibyl_drill --no-owner \
    --clean --if-exists < home/sibyl/backups/pg-*.dump 2>&1 | tail -20

# 1e. Spot-check a few tables
docker exec pg-drill psql -U postgres -d sibyl_drill -c \
    "SELECT count(*) FROM sibyl_events WHERE channel='settlement'"
docker exec pg-drill psql -U postgres -d sibyl_drill -c \
    "SELECT domain, count(*) FROM lessons GROUP BY 1"

# 1f. Cleanup
docker rm -f pg-drill
rm -rf /tmp/restore-drill
```

**Frequency**: once per quarter. Add to operator calendar. If any
step fails, file a follow-up before next backup window.

## 2. Real-incident recovery (gmk SSD dead)

Goal: bring a replacement box up to the state of the last successful
nightly. Assume: TrueNAS still has the archives; you have the
`BORG_PASSPHRASE`; the replacement box has Debian 13 + sibyl repo
cloned at `/home/sibyl/sibyl` + Tailscale joined.

```bash
# 2a. Install deps
sudo apt install -y borgbackup postgresql-17 docker-ce
sudo systemctl enable --now docker

# 2b. Generate a NEW borg SSH key on the replacement box; paste pubkey
#     into truenas:~/.ssh/authorized_keys with the same borg-serve
#     restriction the original gmk used. (See install_sibyl_backup.sh
#     for the exact authorized_keys line.)
sudo -u sibyl ssh-keygen -t ed25519 -N '' -f /home/sibyl/.ssh/borg_backup \
    -C 'sibyl-gmk-borg-replacement'
sudo cat /home/sibyl/.ssh/borg_backup.pub  # paste into TrueNAS

# 2c. Restore /etc/sibyl/env FIRST so BORG_PASSPHRASE + DB creds
#     are available for everything that follows.
export BORG_RSH='ssh -i /home/sibyl/.ssh/borg_backup'
export BORG_REPO='truenas:/mnt/atlas/backups/gmk'
export BORG_PASSPHRASE='<from Bitwarden>'

LAST=$(borg list --short --last 1)
mkdir -p /tmp/sibyl-restore
cd /tmp/sibyl-restore
borg extract ::"$LAST"

sudo cp -a etc/sibyl /etc/

# ⚠ Env split (P1-5): the archive contains ONLY /etc/sibyl/env.backup-only
# (0600 root:root) — the runtime /etc/sibyl/env is excluded from backups.
# A blind `cp -a etc/sibyl /etc/` therefore restores a system with NO
# runtime env file → every EnvironmentFile= unit fails (the exact
# 2026-05-13 102-unit failure mode). Recreate the runtime copy:
sudo install -m 0640 -o root -g sibyl /etc/sibyl/env.backup-only /etc/sibyl/env

# (Re-source for the current shell)
set -a; . /etc/sibyl/env; set +a

# 2d. Restore Postgres
docker compose -f /home/sibyl/sibyl/docker-compose.yml up -d db
sleep 10
docker exec sibyl-db-1 createdb -U sibyl sibyl
docker exec -i sibyl-db-1 pg_restore -U sibyl -d sibyl --no-owner \
    --clean --if-exists < home/sibyl/backups/pg-*.dump

# 2e. Restore model artifacts + data
sudo cp -a home/sibyl/sibyl/models /home/sibyl/sibyl/
sudo cp -a home/sibyl/sibyl/data /home/sibyl/sibyl/
sudo chown -R sibyl:sibyl /home/sibyl/sibyl/

# 2f. Restore systemd units
sudo cp -a etc/systemd/system/. /etc/systemd/system/
sudo systemctl daemon-reload

# 2g. Re-run the resilience installers (smartd, watchdog, oomd,
#     etckeeper, backup) — see docs/runbooks/gmk-resilience.md
cd /home/sibyl/sibyl
sudo bash deploy/scripts/install_smartd.sh
sudo bash deploy/scripts/install_watchdog.sh
sudo bash deploy/scripts/install_systemd_oomd.sh
sudo bash deploy/scripts/install_etckeeper.sh
sudo bash deploy/scripts/install_apt_reboot_policy.sh
sudo bash deploy/scripts/install_sibyl_backup.sh    # re-init borg if needed

# 2h. Start paper services
systemctl --user daemon-reload
for s in sibyl-paper-{mlb,crypto,economics,weather,nhl,equities}; do
    systemctl --user enable --now "$s"
done

# 2i. Smoke-check
systemctl --user list-units 'sibyl-paper-*' --state=active
docker exec sibyl-db-1 psql -U sibyl -d sibyl -c \
    "SELECT count(*) FROM sibyl_events"
```

**Recovery RTO target**: <2 hours from green-field replacement box to
paper traders cycling. The longest step is the pg_restore (~10 min on
the current ~100 MB DB).

## Failure-mode catalog

| What's broken | Restore what | From which archive |
|---|---|---|
| Postgres corruption mid-day | Just the pg dump | Latest archive's `home/sibyl/backups/pg-<ts>.dump` |
| Accidental `rm models/equities_v7/` | Just one model dir | `borg extract --pattern '+home/sibyl/sibyl/models/equities_v7'` |
| `/etc/sibyl/env` typo, locked out | The env mirror, then recreate runtime | `borg extract --pattern '+etc/sibyl/env.backup-only'` then `sudo install -m 0640 -o root -g sibyl etc/sibyl/env.backup-only /etc/sibyl/env` |
| Disk corrupted, /etc dead | /etc + systemd units + everything else | Latest archive, do steps 2c-2f |
| Gmk SSD dead, new box | Full restore | Latest archive, steps 2a-2i |

## Verifying the timer is healthy

```bash
ssh gmk '
systemctl is-active sibyl-backup.timer            # active
systemctl list-timers sibyl-backup.timer          # next fire time
journalctl -u sibyl-backup --since "24 hours ago" | tail -20
# In the dashboard, look for the latest lesson with
# kind=routine_outcome source=gmk:sibyl-backup
'
```

## Out of scope here

- Point-in-time recovery (PITR) via WAL archiving — current pg_dump
  cadence is 24h. PITR would lower RPO to ~minutes but requires the
  more invasive `pgbackrest` setup. Revisit if/when paper → live
  capital ever flows.
- Off-tailnet offsite backup — if TrueNAS itself goes (theft, fire),
  the data is gone with it. ZFS on TrueNAS is redundant within the
  box but not across boxes. Revisit if disaster scope expands.
