# ADR-011: Model Registry → PostgreSQL + Deploy Topology

**Date:** 2026-06-01 (revised 2026-06-02 — object-store layer dropped, see Context)
**Status:** Accepted (Phase 1 in progress)
**Builds on:** ADR-005 (the autonomous retrain flywheel that produces models on `gmk`),
the model registry (`src/sibyl/models/registry.py`, JSON↔PG backends, migration 003),
`models/CLEANUP_POLICY.md`, and the **existing borg backup** of `gmk`.
**Supersedes:** the implicit "models live in git, read live from the deploy working
tree" decision that was never written down.

## Context

A VCS/CI/deploy audit (2026-06-01) found the developer-side discipline strong but the
deploy substrate structurally broken, with one root cause:

> `models/registry.json` is **git-tracked and read live from the prod working tree**, so
> the autonomous retrain flywheel on `gmk` must **commit to its own `main`** to publish a
> new model.

Verified on `gmk`:

- **`gmk` commits to its own `main`** — `sibyl-bot` "Auto-retrained …" / "cleanup_models …"
  commits, 8 ahead of `origin`, never pushed, rebased forward on every
  `pull --rebase --autostash`. Each is **pure `registry.json` churn**; `origin/main` only
  ever holds PR merges. Prod `main` is a permanent fork.
- **39 dirty files** in the deploy tree; **no clean SHA to roll back to**; a
  `pull --rebase --autostash` is a live race against the trader's registry read.
- The registry runs the **`json` backend** (`SIBYL_REGISTRY_BACKEND` unset → default), so
  `registry.json` *is* the live pointer the flywheel must commit.

**Durability — corrected (2026-06-02).** The original draft of this ADR claimed the
546 MB of model artifacts were "unbacked" and proposed a self-hosted object store (MinIO
on TrueNAS) to fix it. **That premise was wrong.** `gmk` already runs **borg** backups of
`models/` + `data/` + `configs/` to **TrueNAS** (daily, via BorgWarehouse, with
retention) **and a USB second copy**, plus scheduled **restore drills**. Verified: today's
TrueNAS archive holds 2,598 `models/` paths incl. `registry.json`, and a restore drill
**passes** (extract → restore to a scratch DB → sentinel queries). The USB secondary had a
config bug (`borg_backup.sh` re-sourced `borg.env`, clobbering the unit's `BORG_REPO` and
routing the "external" copy to TrueNAS) — **fixed in #603**. So **artifact durability is
already solved by borg**; an object store (MinIO / S3 / git-LFS) would be redundant
infrastructure and is **not** adopted.

`gmk` is genuinely a **state producer** (models are born there on live data + compute the
Mac lacks). The fix is to separate the *registry pointer* off the code branch — not to
relocate the blobs, which can stay on local disk (borg covers durability) and are loaded
by config `model_dir` path, **not** via the registry.

## Decision

Two cleanly separated flows (the object-store layer of the first draft is **dropped**):

```
 Mac (author + AI) ──PR──▶ GitHub (origin) ──clean pull @tag──▶ gmk (trading, read-only code)
                              │                                    │ models: local disk (live read)
                              └─ (optional off-box mirror)         │ registry/lineage: PostgreSQL
 gmk flywheel ── registry writes ──▶ PostgreSQL (no git commits)   └─ durability: borg → TrueNAS + USB
```

1. **Code** flows one-way Mac → GitHub → `gmk`. `gmk`'s checkout is a **read-only
   fast-forward of `origin`** at a **tagged SHA**; working tree pristine by invariant;
   `gmk` never commits code.
2. **Registry / lineage** → **PostgreSQL** (`SIBYL_REGISTRY_BACKEND=pg`; the backend
   already exists). The flywheel writes the registry to PG, not a committed file → the
   `registry.json` commits and the prod-`main` divergence vanish **by construction**.
   `models/registry.json` becomes a **gitignored, PG-exported** convenience file for the
   few direct-file readers — regenerated, never committed.
3. **Model blobs stay on `gmk`'s local disk** — the live read path (loaded by config
   `model_dir`, never via the registry, so latency/availability are unchanged).
   **Durability is the existing borg backup** (TrueNAS + USB, restore-drilled), **not** a
   new object store.

**Deploy** stays `git pull` (correct for one LAN box): pristine-tree gate + default
`SIBYL_DEPLOY_REQUIRE_CI=1` + deploy-to-tag. **Rollback = `checkout <last-good-tag> &&
restart`.** No object store, no containers, no GitOps — all cargo-cult at this scale.

### Phased rollout (safety-staged, paper-first)

- **Phase 1 — registry → PG.** Migration `031` widens the status CHECK to match
  `VALID_STATUSES` (#601); the write-path (`scan_models_dir` / `_auto_register_model`)
  honors the backend (#602); the flywheel scripts stop git-committing `registry.json`;
  `.gitignore` it + a PG-export regenerates it. Then on `gmk` (supervised): apply `031`,
  backfill PG, flip `SIBYL_REGISTRY_BACKEND=pg`, `pg_dump`→TrueNAS. **Prerequisite
  discovered (2026-06-02):** model `tags` (e.g. `dl_expert`) are an operator-managed
  `registry.json` field that is **not** on `ModelEntry`/PG, and nothing in code writes
  them. They must be persisted to PG *before* the flip, or the ADR-005 `dl_expert` gate —
  **currently at its 5/5 threshold** — would silently drop to 0 and re-freeze the deep
  hedger. (Open question: how `tags` are set going forward.)
- **Phase 2 — deploy hardening.** Pristine-tree gate + default CI-green gate + tag deploy;
  optional off-GitHub mirror.
- **Phase 3 — govern `gmk`.** Read-only code checkout; the OpenClaw agent's changes flow
  through a branch/PR like the Mac. (The USB-backup bug is fixed independently in #603.)

The cutover-mapping workflow proved the **live-order path is registry-independent** (model
selection is config-`model_dir`-pinned and never reads the registry), so flipping to PG
cannot route a wrong model into live orders.

## Consequences

**Positive**
- `origin` is the source of truth again: "what is running" = a tagged SHA + a PG registry
  version. The prod-`main` divergence, the file drift, and the `registry.json` commit
  churn are eliminated **by construction**, not by discipline.
- Deterministic one-command rollback; no autostash race on the money path.
- **No new storage system** — durability stays on the existing, restore-drilled borg
  backup. The change is purely "registry pointer → PG"; blobs don't move.
- The autonomous flywheel keeps producing — it just writes PG instead of git commits.

**Negative / watch-items**
- PG becomes load-bearing for the **registry** (not for live model selection, which is
  config-`model_dir`-pinned — verified). It is backed up (`pg_dump`→TrueNAS, under borg),
  and a JSON export keeps the direct-file readers working.
- Model `tags` need a home on `ModelEntry`/PG before the cutover (the dl_expert-gate
  prerequisite above) — a dedicated change, plus the open question of how tags are set
  going forward.
- The cutover touches the registry-**write** path; it ships paper-first, and the
  live-order path was proven registry-independent by the read/write surface map.
