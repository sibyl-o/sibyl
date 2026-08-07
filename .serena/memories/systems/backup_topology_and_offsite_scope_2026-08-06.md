# Backup topology + why the offsite leg is scoped differently (2026-08-06)

## The four layers (verified live, not from docs)

| unit / repo | scope | where | cadence |
|---|---|---|---|
| `sibyl-borg-backup` | **everything**, ZERO excludes | BorgWarehouse on TrueNAS `ssh://borgwarehouse@truenas:30407/./2af9c753`, 200 GB quota | daily |
| `sibyl-borg-backup-external` | everything | USB `/mnt/sibyl-external/borg-repo` | daily |
| `sibyl-borg-backup-offsite` | **crown jewels only** | BorgBase 10 GB free tier | daily |
| `sibyl-o/sibyl-db-backups` | **pg_dump only**, age-encrypted release assets | **GitHub** | weekly |

The first two are IN THE BUILDING (TrueNAS is on the LAN as `truenas`). Only the last two
survive a house-level event. **The database therefore has four copies, two off-premises**,
and did even while the BorgBase leg was down.

The genuinely gmk-only artifacts are the **NFL/MLB/NHL production models** — CLAUDE.md
says they "live on gmk only, not in this checkout". That is the sole reason `models/` is
in the crown-jewels scope: lose them and you retrain rather than restore.

Primary utilization: **12.8 / 200 GB (6.4%)**, 15 archives back to 2026-05-24. borg dedups
224 GB original -> ~13 GB stored. Capacity there is a non-issue; do NOT confuse the
primary's headroom with the offsite leg's, which is a different budget entirely.

## The failure and the real fix

The offsite leg died silently **2026-08-01 -> 08-06**, repo pinned at 9.79/10.00 GB.
`borg prune` was working (`failed=0`) and had nothing left to give at 5 archives /
3d-1w-1m; `create` then aborted nightly on quota.

**Root cause was scope, not capacity.** All three borg legs shared ONE `SOURCE_PATHS`
list (data + models + configs + pg_dump). Correct for a 200 GB primary where space is
free; fatal for a 10 GB offsite leg, because `data/` is 17 GB of state the local layers
already hold.

Re-scoping took the SAME quota from **9.79 GB (wedged) -> 0.81 GB** — ~18x headroom, no
provider change, no DR loss. Deleting the 5 pre-fix archives + compact reclaimed ~9.4 GB.

**The durable rule: scope each backup layer by the THREAT it covers, not by cloning
another layer's source list.** A fixed exclusion sized to today's data becomes tomorrow's
capacity failure — the `data/dashboard-audit` exclude added 2026-07-29 was correct then
(9.6 GB) and insufficient by 08-06 (11 GB, plus the rest of `data/` had grown too).

## What stays offsite, and one thing that nearly did not

KEEP: pg_dump (~180 MB), live `models/`, `configs/`, `~/.config/sibyl`, `~/.claude`,
`/etc/sibyl/env.backup-only`, and **`data/lob`**.

`data/lob` (484 MB) is CAPTURED order-book history — unlike the parquet caches it cannot
be re-fetched from any vendor. It was initially excluded; panel review 7/7 caught that
this contradicted the crown-jewels criterion stated in the same paragraph. Restored; cost
0.27 GB against ~9 GB of headroom.

DROPPED (regenerable or re-fetchable, and fully held by the 200 GB primary):
`dashboard-audit` (11 G), `validator_decisions.jsonl` (2.2 G — PG's `alpha_event_ledger`
is the ADR-021 SoT and travels in the dump), `research`, `lessons_vector.lance` (rebuild
from the lessons PG table), `audit`, `equities`, `llm_reports`,
`ledger_price_quarantine_snapshot.jsonl`, `kill_switch_investigations`, `crypto`,
`rag_index`, and `models/_archive` (retired models — 6,483 of 8,725 model files).

## Verify, do not trust `Result=success`

`scripts/verify_offsite_archive.sh` (added #1714) ASSERTS the archive contains the crown
jewels and exits 1 if not — a verifier that prints `0` and exits `0` is itself a silent
failure. It also fails on BLOAT (an excluded path reappearing means the leg is about to
refill its quota). Proven both directions on the live repo: PASS on the newest archive,
`data/lob 0 MISSING` / exit 1 on the archive built while `lob` was still excluded.

Related: `mem:systems/dx_engine_account_isolation_2026-07-29`.
