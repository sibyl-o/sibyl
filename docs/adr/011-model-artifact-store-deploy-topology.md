# ADR-011: Model Artifact Store + Deploy Topology

**Date:** 2026-06-01
**Status:** Accepted (Phase 1 in progress; Phases 2–4 staged)
**Builds on:** ADR-005 (autonomous multi-domain learning — the retrain flywheel that
produces models on `gmk`), the model registry (`src/sibyl/models/registry.py`, JSON↔PG
backends, migration 003), and `models/CLEANUP_POLICY.md`.
**Supersedes:** the implicit "models live in git, read live from the deploy working
tree" decision that was never written down.

## Context

A VCS/CI/deploy audit (2026-06-01) found that the developer-side discipline is strong
but the **deploy substrate is structurally broken**, and traced every symptom to one
root cause:

> `models/registry.json` and model artifacts are **git-tracked and read live from the
> prod working tree**, so the autonomous retrain flywheel on `gmk` has to **commit to
> its own `main`** to publish a new model.

Verified state on `gmk`:

- **`gmk` commits to its own `main`** — `sibyl-bot` "Auto-retrained …" / "cleanup_models …"
  commits, **8 ahead of `origin` and never pushed**, rebased forward on every
  `pull --rebase --autostash`. Each commit is **pure `registry.json` churn** (~230 lines);
  `origin/main` only ever holds PR-merge commits. Prod `main` is a permanent fork.
- **39 dirty files** in the deploy tree (model dirs, `registry.json.bak-*`, an
  uncommitted `renv.lock`).
- **546 MB across 156 model dirs are gitignored and live only on `gmk`'s disk** — never
  in git, never pushed, **no backup**. 79 are autonomous-flywheel models. The committed
  `registry.json` even points at some of these gitignored artifacts: origin cannot
  reproduce the running model set, by construction.
- The registry runs the **`json` backend** (`SIBYL_REGISTRY_BACKEND` unset → default), so
  `registry.json` *is* the live pointer the flywheel must commit.
- Consequences for a real-money system: **no clean SHA to roll back to**; a
  `pull --rebase --autostash` is a **live race** against the trader's registry read; a
  single disk failure is unrecoverable loss of production model lineage.

`gmk` is genuinely a **state producer** — models are born there on live market data and
compute the Mac does not have (ADR-005). So the generic "prod is a read-only artifact
consumer" model does not fully apply; the fix is to **separate the state flow off the
code branch**, not to pretend `gmk` produces nothing.

Substrate available (a home datacenter): a **TrueNAS Scale 25** box — **ZFS, 100 TB
free, 10 GbE** to `gmk` — on which we self-host **MinIO** (community/AGPL, a first-class
TrueNAS app). 546 MB against 100 TB on ZFS (RAIDZ + snapshots + replication) makes
durability a non-problem.

## Decision

Split the one conflated git branch into **three cleanly separated layers**:

```
 Mac (author + AI) ──PR──▶ GitHub (origin) ──clean pull @tag──▶ gmk (trading, read-only code)
                              │                                    │ live read: local cache
                              └──mirror──▶ TrueNAS (Forgejo/bare)   ▼
                                                                 MinIO  ◀── flywheel: mc cp (no git)
 gmk flywheel ── metadata/lineage ──▶ PostgreSQL (registry)  ZFS: RAIDZ + snapshots + repl
```

1. **Code** flows one-way Mac → GitHub → `gmk`. `gmk`'s checkout is a **read-only
   fast-forward of `origin`** deployed to a **tagged SHA**; the working tree is pristine
   by invariant. `gmk` never commits code.
2. **Registry / lineage** → **PostgreSQL** (`SIBYL_REGISTRY_BACKEND=pg`, the backend
   already exists). The flywheel writes the registry to PG, not to a committed file. The
   `registry.json` commits — and the prod-`main` divergence — disappear by construction.
   `models/registry.json` becomes a **gitignored, PG-exported convenience file** for the
   peripheral readers (audit/digest/CLI), regenerated, never committed.
3. **Model blobs** → **self-hosted MinIO** on the TrueNAS ZFS pool. The flywheel writes
   blobs with `mc cp` (copy semantics — no commit churn, lifecycle-policy pruning that
   matches `CLEANUP_POLICY.md`). **`gmk` keeps a local cache** of the active
   (production + shadow) set as the live read path, so inference never depends on the
   10 GbE link or a TrueNAS reboot. PG points at object keys.

**Deploy** stays `git pull` (correct for one LAN box — not the problem): pristine-tree
gate + default `SIBYL_DEPLOY_REQUIRE_CI=1` + deploy-to-tag. **Rollback = `checkout
<last-good-tag> && restart`.** No containers / GitOps — cargo-cult at this scale.

**Why MinIO over git-LFS:** for a high-frequency, prune-heavy autonomous producer, object
`cp` + lifecycle beats commit-churn + LFS GC, and lineage already lives in PG. Both are
free on the datacenter; the workload shape decides. **Why not AIStor:** the commercial/
licensed product buys nothing we need and adds a license dependency under the trading
state.

### Phased rollout (safety-staged, paper-first)

- **Phase 0 — substrate (operator):** MinIO app + `sibyl-models` bucket on a ZFS dataset
  (snapshots + optional replication); scoped access key → `/etc/sibyl/env` on `gmk`.
  Optional Forgejo/bare remote for the off-GitHub code mirror.
- **Phase 1 — registry → PG (this ADR's first delivery):** migrate `registry.json` → PG,
  flip `SIBYL_REGISTRY_BACKEND=pg`, stop the flywheel committing, reconcile the 8-commit
  divergence, `pg_dump` → TrueNAS nightly. **Needs no MinIO.** Verified safe via a
  registry read/write surface map (the live-order path must be abstraction-mediated).
- **Phase 2 — artifact backend:** S3 artifact backend (write → MinIO, read → local
  cache-on-miss) behind `SIBYL_ARTIFACT_STORE=s3` (default off = no regression); backfill
  the 156 dirs via `mc mirror`; gitignore artifacts; validate on **paper traders** first,
  byte-identical, then production.
- **Phase 3 — deploy hardening:** pristine-tree gate + default CI-green gate + tag deploy;
  wire the off-GitHub mirror.
- **Phase 4 — govern `gmk`:** read-only code checkout; the OpenClaw agent's changes flow
  through a branch/PR like the Mac.

## Consequences

**Positive**
- `origin` becomes the source of truth again: "what is running" = a tagged SHA + a PG
  registry version + object keys, all reproducible and backed up.
- The prod-`main` divergence, the 39-file drift, and the `registry.json` commit churn are
  eliminated **by construction**, not by discipline.
- Deterministic one-command rollback; no autostash race on the money path.
- Production model lineage (PG) and artifacts (ZFS/MinIO) are durable off the single
  trading box.
- The autonomous flywheel (ADR-005) keeps producing — it just writes PG + object keys
  instead of git commits.

**Negative / watch-items**
- New runtime dependency for **new-model fetch** on the MinIO endpoint; mitigated by the
  `gmk` local cache (live reads survive a TrueNAS outage; only *fetching a new model*
  blocks) and the `SIBYL_ARTIFACT_STORE` flag (fall back to local disk).
- PG is now load-bearing for model selection; it must be backed up (`pg_dump` → TrueNAS)
  and its availability matters more. Mitigated by the cache + a JSON export fallback.
- Phase 2 touches the live model-load path; it ships behind a flag, paper-first, and
  must prove byte-identical loads before production.
- Two storage systems to operate (PG + MinIO) instead of one git tree — justified by the
  durability/divergence cure, and both run on already-operated hardware.
