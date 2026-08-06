# Disaster-Recovery Scorecard

> Living answer to: **"gmk dies right now — what survives, and how do I rebuild?"**
> First established by the 2026-07-12 DR audit (WS1 of the panel-sequenced plan;
> PR #1321). Re-verify after any backup-machinery change and at each drill.
> Companion runbooks: `restore-from-backup.md`, `db-backup-restore.md`.

## Scorecard (as of 2026-07-13 — 10/10)

| # | Question | Status | Evidence |
|---|---|---|---|
| 1 | Are backups running? | **PROVEN** | `sibyl-borg-backup` (TrueNAS, daily 03:30) + `-external` (USB, daily 04:33) + user `sibyl-db-backup` — all enabled, succeeded 2026-07-12 |
| 2 | Do archives contain what Aug-19 needs? | **PROVEN** | latest archive carries `data/validator_outcomes.jsonl`, sleeve NAV/returns files, `models/`, `/etc/sibyl/` (spot-checked via `borg list`) |
| 3 | Is the TrueNAS repo restorable end-to-end? | **PROVEN** | fixed drill 2026-07-12 16:44: restore + sentinels returned real data (73 tables / 1,251 sibyl_events / 11,254 lessons) |
| 4 | Is the external USB repo restorable end-to-end? | **PROVEN** | fixed drill 2026-07-12 16:46: same sentinels, same counts — first successful external drill ever |
| 5 | Are the drills trustworthy (no false-pass)? | **PROVEN** | PR #1321 closed 4 false-pass vectors (initdb race, connection-as-noise, swallowed sentinel errors, default-passed trap). Pre-fix drills had NEVER verified the DB |
| 6 | Are backed-up secrets current? | **PROVEN** | `env.backup-only` refresh now `ExecStartPre=+` in both backup units; verified live (Jun-9-stale → current, CONTENT-IDENTICAL) |
| 7 | Are both repos encrypted at rest? | **PROVEN** | repokey (BLAKE2b) on TrueNAS + external — a stolen USB drive exposes nothing without the passphrase |
| 8 | Can secrets be recovered from scratch? | **PROVEN (operator-confirmed 2026-07-13)** | Operator confirmed the borg passphrase + age key are stored in Bitwarden (off-box, independent trust domain). With repokey mode the passphrase is the single critical secret — everything else rides encrypted inside the repos. See checklist below |
| 9 | Does a house-level event (fire/theft/surge) leave a copy? | **PROVEN** | Remote borg repo at borgbase, repokey-BLAKE2b (host untrusted). Seeded AND drill-passed same day (2026-07-12): archive `sibyl-2026-07-12T21:46:58` (12.97 GB → 6.75 GB deduplicated) downloaded + decrypted in full (`borg check --verify-data`), restored into throwaway PG, sentinels returned real data (73 tables / 1,266 sibyl_events / 11,286 lessons). Timers live: daily 05:30 backup + 4th-Sunday drill. Activation surfaced a 3-layer BORG_RSH clobber — see "Offsite gap" postscript |
| 10 | Code + docs survive? | **PROVEN** | GitHub is the code SoT (private repo); runtime state is gitignored by design and covered by #1-#6 |

**RPO** (max data loss): ≤24h for DB/models/data (daily backups); ≤1 day for secrets (mirror refreshes every backup).
**RTO** (rebuild time, estimated — not yet drilled as a full bare-metal rebuild): hours — restore protocol in `restore-from-backup.md`; the drill proves the DB-restore leg monthly.

## Secrets-recovery checklist (operator-confirmed items)

The box can burn; recovery requires these to exist OFF the box. Confirmed by
the operator 2026-07-13 (custody = **Bitwarden**):

- [x] **Borg passphrase** (`/etc/sibyl/borg.env` contents) — in Bitwarden. Without it, ALL THREE repos (TrueNAS + external + borgbase) are unreadable — the single most important item. (Cannot live in any borg repo: circular — you'd need it to decrypt the backup that holds it.)
- [x] **age identity key** (`~/.age/key.txt` / Secure Enclave counterpart, per `~/.config/zsh/secrets.zsh.age` scheme) — in Bitwarden.
- [x] **GitHub access** — account recovery works without the box (2FA recovery codes).
- [x] **borgbase account access** (login/2FA) — needed to register a fresh SSH deploy key after a bare-metal rebuild before you can pull the offsite repo. In Bitwarden.
- [x] **TrueNAS credentials** — reachable/rebuildable without gmk. In Bitwarden.
- [x] `/etc/sibyl/env` **reconstruction path** — restored from `env.backup-only` inside any archive (#6), so no separate custody needed once the borg passphrase is safe.

## Offsite gap (the one open decision)

All three copies share one building. Options (operator to choose):
1. **Remote borg repo** (borgbase / rsync.net / any ssh host) — third `sibyl-borg-backup-offsite` unit, same script, `BORG_REPO` override; encrypted client-side so the host is untrusted. ~minutes/day of upload after the first seed.
2. **Rotated off-premise drive** — a second USB drive swapped weekly and stored elsewhere; zero new services, but discipline-dependent (RPO = rotation cadence).
3. **Accept the risk** until v3 (live capital) forces the pre-condition — record the acceptance here.

**DECISION (2026-07-12): option 1 — remote borg repo.** (GitHub LFS was considered and
rejected: no cross-version dedup — ~400MB+/day of permanent new storage vs borg's
~10GB steady-state — plaintext objects server-side vs borg's client-side repokey
encryption, and 2GiB single-file caps.) Wiring is deployed INERT; to activate:

1. **Operator:** create a borg-speaking account (borgbase.com free 10GB tier fits the
   whole deduped repo today; rsync.net borg tier ~$2/mo). Register gmk's deploy key
   (`sudo cat /root/.ssh/id_ed25519_borg_offsite.pub`) and create one repository.
2. **Operator (or session, given the URL):** write the one-line config + init:
   ```bash
   echo 'BORG_REPO=ssh://<user>@<host>/<repo-path>' | sudo tee /etc/sibyl/borg-offsite.env
   # Quota-capped free tier (10 GB): also exclude the regenerable bulk so the
   # working set fits — data/dashboard-audit alone is ~9.6 GB of hourly visual-
   # audit artifacts. Append to the SAME file (a re-seed MUST restore this line):
   echo 'SIBYL_BORG_EXCLUDES=/home/sibyl/sibyl/data/dashboard-audit' | sudo tee -a /etc/sibyl/borg-offsite.env
   sudo chmod 640 /etc/sibyl/borg-offsite.env
   # init with the SAME passphrase custody as the other repos:
   sudo bash -c 'set -a; . /etc/sibyl/borg.env; . /etc/sibyl/borg-offsite.env; set +a
     BORG_RSH="ssh -i /root/.ssh/id_ed25519_borg_offsite -oStrictHostKeyChecking=accept-new -oUserKnownHostsFile=/home/sibyl/backups/borg-offsite-known_hosts" \
     borg init --encryption=repokey-blake2 "$BORG_REPO"'
   sudo systemctl enable --now sibyl-borg-backup-offsite.timer sibyl-borg-restore-drill-offsite.timer
   sudo systemctl start sibyl-borg-backup-offsite.service   # first seed (~10GB, hours)
   ```
   Then flip item 9 to PROVEN after the first offsite drill passes (4th Sunday).

**ACTIVATED + PROVEN (2026-07-12):** borgbase repo `ssh://io1io3o3@io1io3o3.repo.borgbase.com/./repo`
(Repository ID `923dbda434e06d…`), first seed verified, both timers enabled, and the
first offsite restore drill PASSED the same day (manual fire; the timed one recurs
4th Sundays). Getting the seed to run surfaced a **3-layer BORG_RSH clobber** worth
knowing about:
1. `Environment=BORG_RSH=ssh -i …` with unquoted spaces is SPLIT by systemd into
   multiple assignments ("Invalid environment assignment, ignoring") — quote it, or
   better, don't put it there at all (see 2).
2. `EnvironmentFile=` **overrides** `Environment=` on this systemd, so `borg.env`'s own
   `BORG_RSH` (the TrueNAS deploy key) silently won anyway. Among multiple
   `EnvironmentFile=`s the LATER file wins → `BORG_RSH` lives in `borg-offsite.env`
   (quoted, so it is also bash-`source`-able for manual ops).
3. `borg_backup.sh`/`borg_restore_drill.sh` re-source `/etc/sibyl/borg.env` at runtime
   and originally preserved only `BORG_REPO` — the scripts now capture/restore a
   pre-set `BORG_RSH` the same way (`_BORG_RSH_PRESET`/`PRE_BORG_RSH`).
Every out-of-script ssh probe passed while the unit failed "Host key verification
failed" — the diagnostic that finally discriminated was an `ExecStartPre` echo of
`$BORG_RSH` inside the unit's own environment.

**Offsite create-teardown recovery (OPS #2407, 2026-07-25):** over the flaky home
upload, `borg create` can COMMIT the archive — it prints its `--stats` block
(`Repository:` / `Archive name:` / `Archive fingerprint:`) — and THEN exit `>=2`
when the final repository commit or the SSH channel drops. The archive is safely
in the repo, so `borg_backup.sh` now (for `ssh://` repos only) checks
`borg list` for the archive and, if it committed, logs a `WARN` and continues to
prune/compact instead of aborting — aborting would both cry wolf AND skip
prune/compact, letting this quota-capped repo grow unreclaimed toward its cap. A
recovered run exits 0 and stamps `"create_recovered":true` into
`/var/log/sibyl-borg-backup.jsonl`. A genuine failure (nothing written; a dropped
connection also lists no archive) still aborts loud. **Confirmation retry (OPS
#2668, 2026-08-06):** that `borg list` check runs over the same flaky link that
just dropped create, so a single unretried list can itself fail and false-negate
a genuinely committed archive (the 2026-08-04 trip aborted "borg create failed"
with a full `--stats` block in the journal). The check now retries a bounded
number of times when the list FAILS to reach the repo
(`SIBYL_BORG_CONFIRM_ATTEMPTS`/`SIBYL_BORG_CONFIRM_SLEEP`, default 3 × 5s); a
reachable repo whose manifest lacks the archive is still an immediate "not
committed", and exhausting the retries still aborts loud — the retry only
rescues a link that recovers, never fabricates success. **Operator:** a one-off
`create_recovered:true` is a benign WAN blip; recurring ones mean a chronically
flaky link OR the borgbase free tier nearing its 10 GB cap — check
`borg info "$BORG_REPO"` and tighten offsite retention if so.

**Offsite quota-full deadlock (OPS #2441/#2485, resolved 2026-07-29):** the free
tier hard-caps the repo at 10 GB. Two compounding fixes keep it under the cap:
(1) `SIBYL_BORG_EXCLUDES` (in `borg-offsite.env`) drops the regenerable
`data/dashboard-audit` (~9.6 GB) from the offsite archive; (2) the unit sets
`BORG_KEEP_DAILY=3/WEEKLY=1/MONTHLY=1` (vs the roomy 7/4/6 default) — critical
because `borg prune` frees NOTHING when keep-daily ≥ the archive count (~7
archives), so the default retention wedges the repo at its cap and `create`
aborts exit 2 nightly ("storage quota (10.00 GB) exceeded"). Prune-first ordering
then self-heals each run once retention actually drops archives. **Operator:** the
retention lives in the version-controlled `sibyl-borg-backup-offsite.service`, so a
`git pull` alone does NOT apply it — `sudo cp` the unit + `daemon-reload` alongside
the script pull. If it STILL breaches after both land, the excluded working set
itself exceeds 10 GB → widen `SIBYL_BORG_EXCLUDES` or raise the BorgBase plan.

## Drill cadence & how to re-verify

```bash
# monthly (2nd Sunday) automatic; manual re-run:
sudo systemctl start sibyl-borg-restore-drill.service          # TrueNAS repo
sudo systemctl start sibyl-borg-restore-drill-external.service # USB repo
sudo systemctl start sibyl-borg-restore-drill-offsite.service  # borgbase repo (4th Sunday; ~6.75GB download)
# NOTE the glob — a bare `-u sibyl-borg-restore-drill` matches ONLY the TrueNAS unit
journalctl -u 'sibyl-borg-restore-drill*' --since "-30 min" | grep -E "PASSED|FAILED"
# a PASS is only trustworthy on the post-#1321 script (sentinels print real counts)
```

History note: every drill "PASS" before 2026-07-12 was a false pass (see #1321) —
treat pre-fix lessons rows `backup_drill_passed` before that date as void.
