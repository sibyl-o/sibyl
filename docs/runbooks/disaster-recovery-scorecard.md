# Disaster-Recovery Scorecard

> Living answer to: **"gmk dies right now — what survives, and how do I rebuild?"**
> First established by the 2026-07-12 DR audit (WS1 of the panel-sequenced plan;
> PR #1321). Re-verify after any backup-machinery change and at each drill.
> Companion runbooks: `restore-from-backup.md`, `db-backup-restore.md`.

## Scorecard (as of 2026-07-12)

| # | Question | Status | Evidence |
|---|---|---|---|
| 1 | Are backups running? | **PROVEN** | `sibyl-borg-backup` (TrueNAS, daily 03:30) + `-external` (USB, daily 04:33) + user `sibyl-db-backup` — all enabled, succeeded 2026-07-12 |
| 2 | Do archives contain what Aug-19 needs? | **PROVEN** | latest archive carries `data/validator_outcomes.jsonl`, sleeve NAV/returns files, `models/`, `/etc/sibyl/` (spot-checked via `borg list`) |
| 3 | Is the TrueNAS repo restorable end-to-end? | **PROVEN** | fixed drill 2026-07-12 16:44: restore + sentinels returned real data (73 tables / 1,251 sibyl_events / 11,254 lessons) |
| 4 | Is the external USB repo restorable end-to-end? | **PROVEN** | fixed drill 2026-07-12 16:46: same sentinels, same counts — first successful external drill ever |
| 5 | Are the drills trustworthy (no false-pass)? | **PROVEN** | PR #1321 closed 4 false-pass vectors (initdb race, connection-as-noise, swallowed sentinel errors, default-passed trap). Pre-fix drills had NEVER verified the DB |
| 6 | Are backed-up secrets current? | **PROVEN** | `env.backup-only` refresh now `ExecStartPre=+` in both backup units; verified live (Jun-9-stale → current, CONTENT-IDENTICAL) |
| 7 | Are both repos encrypted at rest? | **PROVEN** | repokey (BLAKE2b) on TrueNAS + external — a stolen USB drive exposes nothing without the passphrase |
| 8 | Can secrets be recovered from scratch? | **OPERATOR-CONFIRM** | see checklist below — borg passphrase + age key custody live OUTSIDE the box by design |
| 9 | Does a house-level event (fire/theft/surge) leave a copy? | **ACCEPTED-RISK (operator, 2026-07-12)** | gmk + TrueNAS + USB share one building. Operator accepted the risk until v3. NOTE what this means precisely: GitHub (no LFS) holds ALL code/docs/configs — the system is rebuildable — but the PG database (the Aug-19 evidence base), `data/` (incl. `validator_outcomes.jsonl`), and `models/` are gitignored runtime state and exist ONLY in-building. A house-level event loses the measurement campaign, settled history, and trained models, not the software. Revisit trigger: v3 pre-condition, or any live-capital step |
| 10 | Code + docs survive? | **PROVEN** | GitHub is the code SoT (private repo); runtime state is gitignored by design and covered by #1-#6 |

**RPO** (max data loss): ≤24h for DB/models/data (daily backups); ≤1 day for secrets (mirror refreshes every backup).
**RTO** (rebuild time, estimated — not yet drilled as a full bare-metal rebuild): hours — restore protocol in `restore-from-backup.md`; the drill proves the DB-restore leg monthly.

## Secrets-recovery checklist (operator-confirmed items)

The box can burn; recovery requires these to exist OFF the box. Confirm each:

- [ ] **Borg passphrase** (`/etc/sibyl/borg.env` contents) — in the password manager (or printed, off-site). Without it, BOTH repos are unreadable — this is the single most important item.
- [ ] **age identity key** (`~/.age/key.txt` / Secure Enclave counterpart, per `~/.config/zsh/secrets.zsh.age` scheme) — portable copy exists off-box.
- [ ] **GitHub access** — account recovery works without the box (2FA recovery codes).
- [ ] **TrueNAS credentials** — reachable/rebuildable without gmk.
- [ ] `/etc/sibyl/env` **reconstruction path** — restored from `env.backup-only` inside any archive (#6), so no separate custody needed once the borg passphrase is safe.

## Offsite gap (the one open decision)

All three copies share one building. Options (operator to choose):
1. **Remote borg repo** (borgbase / rsync.net / any ssh host) — third `sibyl-borg-backup-offsite` unit, same script, `BORG_REPO` override; encrypted client-side so the host is untrusted. ~minutes/day of upload after the first seed.
2. **Rotated off-premise drive** — a second USB drive swapped weekly and stored elsewhere; zero new services, but discipline-dependent (RPO = rotation cadence).
3. **Accept the risk** until v3 (live capital) forces the pre-condition — record the acceptance here.

**DECISION (2026-07-12): option 3 — risk accepted by the operator.** Basis: code/docs
are safe on GitHub (verified: no LFS in use; nothing binary-critical tracked), so a
house-level event costs the runtime evidence (PG + `data/` + `models/`) but not the
system. Revisit at the v3 pre-condition or any earlier live-capital step; options 1-2
above remain the pre-scoped implementations when that trigger fires.

## Drill cadence & how to re-verify

```bash
# monthly (2nd Sunday) automatic; manual re-run:
sudo systemctl start sibyl-borg-restore-drill.service          # TrueNAS repo
sudo systemctl start sibyl-borg-restore-drill-external.service # USB repo
journalctl -u sibyl-borg-restore-drill --since "-30 min" | grep -E "PASSED|FAILED"
# a PASS is only trustworthy on the post-#1321 script (sentinels print real counts)
```

History note: every drill "PASS" before 2026-07-12 was a false pass (see #1321) —
treat pre-fix lessons rows `backup_drill_passed` before that date as void.
