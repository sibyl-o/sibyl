# DB backup & restore — encrypted weekly releases (panel-designed 2026-07-10)

Weekly encrypted `pg_dump` of the gmk prod database, uploaded as **GitHub
Release assets** on the dedicated private repo **`sibyl-o/sibyl-db-backups`**.
Born from the 2026-07-10 incident where a months-old LFS dump in the
nfl-analytics repo recovered 117K rows of paid-API odds data — this makes
that recoverability a standing, one-command capability. The borg repo on
TrueNAS remains the deep-history archive; this is the *gh-ready* layer.

## Design decisions (why, not just what)

| Decision | Rationale |
|---|---|
| Release assets, **never LFS** | LFS bills every pushed version forever; deleting reclaims nothing without history rewrite. `gh release delete` genuinely reclaims. ~10 releases × ~300 MB is a trivial footprint. |
| **One full `-Fc` dump**, no curated per-table twin | A selective per-table dump is exactly the TimescaleDB trap: hypertable parents dump/restore EMPTY (rows live in `_timescaledb_internal` chunks). The full dump captures chunks correctly and is only ~300 MB. Need one table? Restore fully into a side DB and copy out. |
| **age-encrypted, recipient-only on gmk** | gmk holds only the PUBLIC key (`AGE_BACKUP_RECIPIENT` in `/etc/sibyl/env`): it can encrypt but never decrypt. The private key (`~/.age/sibyl-db-backup.key`) lives with the operator (Mac + password manager) — a dead or compromised gmk cannot take the backups with it, and plaintext never leaves the box. |
| Scripts in **this repo**, assets in the **dedicated repo** | Scripts are versioned/reviewed/deployed by normal git pull; the backups repo stays clutter-free and is nuke-and-recreate-able if storage ever needs a hard reset. |
| Retention: 28 days + 6 monthly keepers | Time-based (`scripts/backup_retention.py`, unit-tested) — robust to missed weeks, no fragile "first Sunday" calendar matching. |
| Sun **04:00 UTC** | After the retrain window (mlb 02:00 / nhl 02:30 / nfl 03:00) so the dump carries the freshly-retrained state. |

## Weekly flow (`scripts/backup_db_to_github.sh`, `sibyl-db-backup.timer`)

1. `flock` (overlap-safe) → same-day release exists? no-op.
2. `pg_dump -Fc --no-owner --no-acl` full DB + `pg_dumpall --roles-only`.
3. `age -r $AGE_BACKUP_RECIPIENT` both files; plaintext deleted immediately.
4. `sha256sum` manifest.
5. `gh release create backup-YYYY-MM-DD` on `sibyl-o/sibyl-db-backups` with the
   three assets.
6. Prune per the retention rule (`backup_retention.py` decides, `gh release
   delete --cleanup-tag` executes).
7. Growth guardrail: warns when the plaintext dump nears 1.5 GiB (the asset
   cap is 2 GiB — split or shed re-ingestable tables before then).

Enable on gmk (one-time):

```bash
scripts/sync_user_units.sh
systemctl --user enable --now sibyl-db-backup.timer
systemctl --user start sibyl-db-backup.service   # first backup now
```

## Restore (any box with gh + age + psql/pg_restore)

```bash
# newest backup, into a fresh sibyl_restore DB:
scripts/restore_db_from_github.sh

# a specific day, custom target:
scripts/restore_db_from_github.sh backup-2026-07-13 --target-db sibyl_dr

# the guard: restoring OVER the prod DB_NAME requires --force.
```

The script downloads, checksum-verifies, decrypts (needs the operator key,
default `~/.age/sibyl-db-backup.key`), then runs the TimescaleDB contract:
`CREATE EXTENSION timescaledb` → `timescaledb_pre_restore()` → `pg_restore
--no-owner --no-acl` (single-job — chunk catalogs are ordering-sensitive) →
`timescaledb_post_restore()`. Skipping post_restore leaves orphaned chunks
and broken compression policies.

**Never `pg_restore -t <table>` against a hypertable** — the parent's data
section is empty. Restore fully, then `INSERT INTO ... SELECT` across.

Fresh-box extras: apply the decrypted `roles_*.sql` first (`psql -d postgres
-f`), and pin the TimescaleDB image to the version **stamped in the dump**
(prod's `pg_extension.extversion` at dump time — 2.25.2 as of 2026-07-14).
`timescale/timescaledb:latest-pg16` is a FLOATING tag, not a pin: it has
already drifted minor versions ahead of the never-recreated prod container,
and restoring under a newer extension makes `timescaledb_post_restore()`
abort at its catalog version check (`catalog version mismatch, expected
"<restore-side>" seen "<dump>"`) — leaving `timescaledb.restoring` set and
background workers stopped. On gmk, get the true pin from the live
container (`docker inspect sibyl-db-1 --format '{{.Image}}'` — the drill
script now does exactly this); on a fresh box, install the dump's exact
version first, restore, then step newer via
`ALTER EXTENSION timescaledb UPDATE` after post_restore.

## Restore drill

Quarterly (or after any TimescaleDB/PG upgrade): run the restore script
against a throwaway container and compare `odds_history` /
`alpha_event_ledger` / `model_performance_series` counts with prod. An
untested backup is a hope, not a backup — today's LFS save only worked
because someone could still read the dump.

## Key management

* Public key (encrypt): `AGE_BACKUP_RECIPIENT` in gmk `/etc/sibyl/env` + repo `.env`.
* Private key (decrypt): `~/.age/sibyl-db-backup.key` on the operator Mac,
  **copy it into the password manager / TrueNAS**. Losing it = losing every
  release; it must never live on gmk.
* Rotation: generate a new pair, update `AGE_BACKUP_RECIPIENT`, keep the old
  private key until the last release encrypted with it ages out.
