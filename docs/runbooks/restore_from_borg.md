# Restore from Borg Backup

This runbook covers everything you need to recover Sibyl data and the
PostgreSQL `sibyl` database from a `borgbackup` repository created by
`scripts/borg_backup.sh` (item 5).

## Threat Model & Encryption

The borg repo uses `--encryption=repokey`: the encryption key is stored
inside the repository itself, sealed by a passphrase. **The passphrase
is the only thing standing between an attacker who steals the disk and
the cleartext archives.**

- Passphrase lives in `/etc/sibyl/borg.env` on the box, file mode `0600`,
  owned by `root` (or by the user running the timer).
- `BORG_PASSPHRASE` is exported by the script before each `borg`
  invocation. It is **never** logged. The script issues `set +x` around
  any operation that touches it.
- **There is no recovery if the passphrase is lost.** Store a copy in a
  password manager (1Password, Bitwarden, KeePass) and a paper copy in a
  fireproof location.

## Backup targets

| Target | Repo | Timer | Restore-drill timer |
|---|---|---|---|
| **TrueNAS** (primary) | from `/etc/sibyl/borg.env` `BORG_REPO=` | `sibyl-borg-backup.timer` (03:30) | `sibyl-borg-restore-drill.timer` (2nd Sun) |
| **External USB** | `/mnt/sibyl-external/borg-repo` | `sibyl-borg-backup-external.timer` (04:30) | `sibyl-borg-restore-drill-external.timer` (3rd Sun) |

Both repos share `BORG_PASSPHRASE` from `/etc/sibyl/env` so a single
passphrase recovers either.

> **Env split (P1-5):** these repos carry secrets as
> `/etc/sibyl/env.backup-only` (the 0600 root:root mirror), never the
> runtime `/etc/sibyl/env`. After restoring it, recreate the runtime copy:
> `sudo install -m 0640 -o root -g sibyl /etc/sibyl/env.backup-only /etc/sibyl/env`
> — a restore that skips this boots a system where every
> `EnvironmentFile=` unit fails (the 2026-05-13 outage class).

## Daily Operating Verification

Verify both timers are running and the most recent backup succeeded:

```bash
systemctl status sibyl-borg-backup.timer sibyl-borg-backup-external.timer
systemctl list-timers sibyl-borg-backup.timer sibyl-borg-backup-external.timer
journalctl -u sibyl-borg-backup.service -u sibyl-borg-backup-external.service \
    --since "24 hours ago" | tail -50
tail -n 5 /var/log/sibyl-borg-backup.jsonl
```

External-drive layer is mount-conditional; skips cleanly with the drive
unplugged. Plug back in → next 04:30 fire writes the missed snapshot.

## Enumerate Archives

```bash
# Source the env so BORG_REPO + BORG_PASSPHRASE are exported.
set -a; . /etc/sibyl/borg.env; set +a

borg list "$BORG_REPO"
# sibyl-2026-04-23T03:30:42  Wed, 2026-04-23 03:30:42  [hash]
# sibyl-2026-04-22T03:30:11  Tue, 2026-04-22 03:30:11  [hash]
# ...

# Inspect a single archive's contents.
borg list "$BORG_REPO::sibyl-2026-04-23T03:30:42" | head
borg info "$BORG_REPO::sibyl-2026-04-23T03:30:42"
```

## Preview a Restore (dry-run)

Always dry-run first to confirm what will land where.

```bash
cd /tmp/restore-test
borg extract --dry-run --list \
    "$BORG_REPO::sibyl-2026-04-23T03:30:42" \
    home/sibyl/sibyl/models
```

## Restore — Per Data Class

Borg writes paths relative to `cwd`. Always extract to a staging dir
first; never overwrite live paths in place.

### Restore just the trained models

```bash
mkdir -p /tmp/restore-models && cd /tmp/restore-models

borg extract --list \
    "$BORG_REPO::sibyl-2026-04-23T03:30:42" \
    home/sibyl/sibyl/models

# Inspect, then promote (rsync preserves perms; --delete only if you're
# sure the archive is a strict superset).
rsync -av home/sibyl/sibyl/models/ /home/sibyl/sibyl/models/
```

### Restore just the data dir

```bash
mkdir -p /tmp/restore-data && cd /tmp/restore-data

borg extract --list \
    "$BORG_REPO::sibyl-2026-04-23T03:30:42" \
    home/sibyl/sibyl/data

rsync -av home/sibyl/sibyl/data/ /home/sibyl/sibyl/data/
```

### Restore just the configs / Claude settings

```bash
mkdir -p /tmp/restore-cfg && cd /tmp/restore-cfg
borg extract --list \
    "$BORG_REPO::sibyl-2026-04-23T03:30:42" \
    home/sibyl/sibyl/configs \
    home/sibyl/.config/sibyl \
    home/sibyl/.claude
```

### Restore just the PG dump

```bash
mkdir -p /tmp/restore-pg && cd /tmp/restore-pg
borg extract --list \
    "$BORG_REPO::sibyl-2026-04-23T03:30:42" \
    tmp/sibyl-pg-dump-2026-04-23T03:30:42.dump

# Copy out somewhere stable for the restore step.
cp tmp/sibyl-pg-dump-*.dump /tmp/restored-pg-dump.dump
```

## PostgreSQL Restore

The dump is a custom-format `pg_dump -Fc` taken from the `sibyl-db-1`
Docker container. Restore back into the same container:

```bash
# Sanity check: container running?
docker ps --filter name=sibyl-db-1

# OPTION A — non-destructive (load into a separate DB, sanity test, swap).
docker exec sibyl-db-1 createdb -U sibyl sibyl_restore
docker exec -i sibyl-db-1 pg_restore -U sibyl -d sibyl_restore \
    < /tmp/restored-pg-dump.dump
# Test queries against sibyl_restore, then rename:
#   docker exec sibyl-db-1 psql -U sibyl postgres -c \
#     "ALTER DATABASE sibyl RENAME TO sibyl_old;
#      ALTER DATABASE sibyl_restore RENAME TO sibyl;"

# OPTION B — destructive in-place. Only do this if Option A was tested
# and you have a fresh dump in hand.
docker exec -i sibyl-db-1 pg_restore -U sibyl -d sibyl \
    --clean --if-exists \
    < /tmp/restored-pg-dump.dump
```

After the restore, run migrations to be sure schema is at head:

```bash
cd /home/sibyl/sibyl
uv run alembic current
uv run alembic upgrade head
```

## Total Disaster Recovery (GMK disk failed)

You replaced the SSD or you're on a brand-new box. Treat the borg repo
as the source of truth.

1. **Bootstrap the new box** — install Debian 13, get networking up,
   create the `sibyl` user.
2. **Install prerequisites:**
   ```bash
   sudo apt-get install -y borgbackup git docker.io rsync
   sudo usermod -aG docker sibyl
   ```
3. **Restore the borg repo itself** from offsite/USB/etc. The repo is
   a directory tree — `rsync` it into place at the same path
   (`/home/sibyl/backups/borg-repo`).
4. **Recreate `/etc/sibyl/borg.env`** with the saved passphrase
   (`chmod 0600`).
5. **Mount the most recent archive** for offline inspection:
   ```bash
   set -a; . /etc/sibyl/borg.env; set +a
   LATEST=$(borg list --last 1 --short "$BORG_REPO")
   mkdir -p /mnt/sibyl-restore
   borg mount "$BORG_REPO::$LATEST" /mnt/sibyl-restore
   ls /mnt/sibyl-restore
   ```
6. **Rsync into place:**
   ```bash
   rsync -av /mnt/sibyl-restore/home/sibyl/sibyl/    /home/sibyl/sibyl/
   rsync -av /mnt/sibyl-restore/home/sibyl/.config/  /home/sibyl/.config/
   rsync -av /mnt/sibyl-restore/home/sibyl/.claude/  /home/sibyl/.claude/
   ```
7. **Bring up postgres + restore the dump** (see PG section above).
8. **Re-enable the systemd units:**
   ```bash
   sudo systemctl enable --now sibyl-borg-backup.timer
   # ...the other sibyl-* units, per deploy/README.md
   ```
9. **Smoke test:** run a dry-run backup to prove the new box can write
   to the repo:
   ```bash
   bash /home/sibyl/sibyl/scripts/borg_backup.sh --dry-run
   ```
10. **Unmount the recovery mount:** `borg umount /mnt/sibyl-restore`.

## Offsite Migration (future, not yet configured)

The repo lives on the GMK's local disk today, which means a fire/theft
takes the backup with it. To enable an offsite mirror later:

```bash
# On the offsite box (one-time):
adduser --system --shell /bin/bash backup
sudo -u backup mkdir -p /srv/sibyl-borg

# On the GMK (one-time):
ssh-keygen -t ed25519 -f /root/.ssh/borg_offsite
ssh-copy-id -i /root/.ssh/borg_offsite.pub backup@offsite.example.com
borg init --encryption=repokey \
    ssh://backup@offsite.example.com:22/srv/sibyl-borg

# Then in /etc/sibyl/borg.env switch (or add a second var):
#   BORG_REPO_OFFSITE=ssh://backup@offsite.example.com:22/srv/sibyl-borg
# and add a sibling unit sibyl-borg-backup-offsite.{service,timer}
# that runs the script with BORG_REPO=$BORG_REPO_OFFSITE.
```

Plan: schedule the offsite mirror weekly (Sunday 04:30) once a target
host is procured. Until then, the GMK-only repo is single-point-of-failure.

## Common Mistakes

- **Restoring to the live path** — always extract to `/tmp/restore-*`
  first, then `rsync` after inspection.
- **Forgetting to source the env** — most `borg` errors that look like
  "repository does not exist" or "passphrase wrong" are actually
  `BORG_REPO` / `BORG_PASSPHRASE` not set in the current shell.
- **Restoring an old PG dump on top of a newer schema** — run `alembic
  upgrade head` after a restore to bring the schema forward.
- **Letting the soft cap warning slide** — if the JSONL log keeps
  emitting WARN lines, tighten retention (drop monthly from 6 to 4 or
  drop weekly from 4 to 2). Don't just raise `BACKUP_SIZE_WARN_GB`.
