# Plan — Fix every issue surfaced during the v17 cohort merge + deploy session

## Context

The 2026-05-17→18 v17 cohort delivery (#158 → #163 → #164 → #166 → #168 → #169 → #173 → #174 → #181 → #182) shipped the substrate end-to-end but surfaced **20 distinct issues** along the way. This plan ships fixes for every one of them. No deferrals. No "out of scope."

Surfacing context:
- The cohort substrate is on `main` and the systemd unit is installed on gmk (disabled, waiting for trained models).
- BTC-only training is running because a TOCTOU bug crashed ETH sample-gen at 10:50 UTC.
- A persistent monitor is armed to auto-enable the cohort unit when training emits `n_trained=5`.

The issues group into 9 phases below. Each item has a concrete acceptance criterion. Critical path is Phase A (unblocks v17 ETH training). Phases B–I are mostly parallelizable.

---

## Phase A — Hot-path unblock (critical, ~2 hours total)

### A1. Fix TOCTOU race in `_generate_samples_duckdb`

**Surface**: `src/sibyl/domains/crypto/training/sample_generation.py` (lines 64–69 + 79).

**Root cause**: `all_prices` populated once at script start via `store.load(asset, interval)`. DuckDB's `engine.generate_labels_batch` calls `read_parquet(path)` later — re-reads the live parquet file. `sibyl-ingest-crypto-intraday.timer` (every 1h45m) appends rows between the initial cache and the DuckDB query. For multi-hour multi-asset training, later assets see `idx` exceeding the cached `prices` length → `IndexError`.

**Reproduction**: 2026-05-18 11:54 UTC training, BTC sample-gen 3 hours, ETH crashed on first DuckDB row.

**Fix shape** (~10 LOC): replace upfront cache loop with per-asset re-load right before DuckDB query.

```python
for asset in assets:
    df = store.load(asset, interval)
    if df.empty:
        logger.warning("No data for %s, skipping", asset)
        continue
    prices = df.sort_values("timestamp").reset_index(drop=True)
    all_prices[asset] = prices  # cross-asset features still need this
    ...
    if query_engine is not None:
        all_rows.extend(_generate_samples_duckdb(extractor, query_engine, asset, prices, ...))
```

**Acceptance**:
- New unit test simulating parquet growing between `store.load` and DuckDB query; no IndexError.
- Integration: BTC+ETH cohort training completes sample-gen for both assets.

**Rollback**: revert. Production trainers worked for years with cached pattern.

### A2. Resume ETH cohort training

Once A1 lands + pulled on gmk:
```bash
ssh gmk
tmux kill-session -t v17-cohort-train 2>/dev/null
tmux new-session -d -s v17-cohort-train \
  'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/train_crypto_v17_cohort.py --overwrite --json 2>&1 | tee /home/sibyl/sibyl/logs/v17_cohort_train_$(date -u +%Y%m%d_%H%M%SZ)_full.log'
```

**Acceptance**: 5 architectures all show `n_trained` in JSON summary; registry has 5 `crypto_<arch>_v17` entries; persistent monitor auto-enables `sibyl-paper-crypto-v17-cohort.service`.

---

## Phase B — Autopilot lifecycle (systemic 3-gap, ~1 day total)

### B3. Crypto retrain commit-back

**Surface**: `scripts/retrain_crypto_on_freshness.sh` — add Stage 4 mirroring `retrain_equities_taskflow.sh:297-340`.

**Root cause**: Equities retrains commit registry + new model dir via `sibyl-bot@gmk.local` (commits like `d9a763b1`). Crypto retrains write to disk only — hence 78 untracked `models/crypto_2026*` dirs + permanently-modified `models/registry.json` on gmk.

**Fix shape** (~40 LOC): after training succeeds, `git add models/registry.json "$NEW_MODEL_DIR"`, signed commit as `sibyl-bot@gmk.local`, push with retry on rejection.

**Acceptance**:
- Manual one-shot of `sibyl-crypto-on-freshness` → new dir appears on main via sibyl-bot commit within 5 min.
- `git status` on gmk shows clean working tree after retrain.

**Rollback**: revert. Pre-fix: dirs accumulate untracked, harmless.

### B4. Implement `models/CLEANUP_POLICY.md`

**Surface**: new `scripts/cleanup_models.py` + new `deploy/systemd-user/sibyl-cleanup-models.{service,timer}` (daily 04:00 UTC).

**Root cause**: Policy doc exists with detailed retention rules; no code implements them. Only "cleanup" timer is `runner-work-cleanup` (CI runners, not models). Result: 78 untracked + 48 deprecated never archived.

**Policy** (verbatim from CLEANUP_POLICY.md):
| Status | Retention |
|---|---|
| `production` / `shadow_production` | Permanent |
| `candidate` | Keep until decision (<30d typical) |
| `experimental` | **Keep last 5 per domain** by training date; archive older |
| `deprecated` | **Archive after 90 days** to `models/_archive/`, retain registry entry |
| `failed` | **Delete after 30 days**, retain registry entry with reason |

**Fix shape** (~150 LOC + 30 LOC systemd):
```python
def main():
    registry = ModelRegistry()
    for domain in {"crypto", "equities", "mlb", "nfl", "nhl", "weather", "economics", "futures"}:
        _archive_aged_deprecated(registry, domain)
        _delete_aged_failed(registry, domain)
        _trim_experimental_to_last_n(registry, domain, n=5)
```

**Acceptance**: dry-run mode emits JSON summary; live run leaves max 5 experimental per domain; gmk `models/` dir count drops from 85+ to ~50; git diff after run shows registry deletions for trimmed experimental + archived deprecated.

**Rollback**: archive moves are reversible (mv back from `_archive/`).

### B5. `.gitignore` for autopilot intermediates

**Surface**: `.gitignore`.

**Nuance**: 2 timestamped crypto dirs ARE intentionally committed in main (`crypto_20260504_1200`, `crypto_20260504_1900`). Blanket ignore would mask future intentional commits.

**Fix shape** — additive negation:
```gitignore
# Autopilot retrain intermediates — only commit-back from
# retrain_crypto_on_freshness.sh / retrain_equities_taskflow.sh
# should bypass this.
models/crypto_2026[0-9]*_[0-9]*/
models/equities_v9_2026[0-9]*/
!models/crypto_20260504_1200/
!models/crypto_20260504_1900/
```

**Acceptance**: `git status` on gmk shows zero untracked `models/crypto_*` after next cycle; the 2 negation-listed dirs still in `git ls-files`.

---

## Phase C — IPC + systemd minor cleanup (~30 min total)

### C6. Add `instrument` to OCaml schema_versions

**Surface**: `ocaml/lib/ipc/schema_versions.ml`.

**Root cause**: Python's `EXPECTED_VERSIONS` has `"instrument": 1`; OCaml's `current : registry` lacks the field. Every Python reader logs: `IPC schema missing for instrument (Python expects v1). OCaml's schema_versions.ml may be out of date.` Seen in `sibyl-paper-futures.service` startup at 14:03:29 EDT 2026-05-18.

**Fix shape** (~3 lines OCaml):
```ocaml
type registry = { ... ; instrument : int ; ... ; written_at : string } [@@deriving yojson]
let current : registry = { ... ; instrument = 1 ; ... }
```

Plus a test that `Schema_versions.write` emits the new field.

**Acceptance**: `/tmp/sibyl-dx/schema_versions.json` includes `"instrument": 1` after OCaml restart; no more "IPC schema missing for instrument" warnings.

### C7. Suppress `StartLimitIntervalSec` warning in paper-* units

**Surface**: `deploy/systemd-user/sibyl-paper-futures.service` line 14 + 5 sibling paper-* units.

**Symptom**: `Unknown key 'StartLimitIntervalSec' in section [Service], ignoring.`

**Root cause**: `StartLimitIntervalSec` is `[Unit]`-section-only on this systemd version. Misplaced in `[Service]` across all paper-* units (templated together).

**Fix**: move `StartLimitIntervalSec=600` + `StartLimitBurst=5` from `[Service]` to `[Unit]`.

**Acceptance**: `systemctl --user daemon-reload` produces no "Unknown key" warning for any paper-* unit; restart logic still throttles correctly.

---

## Phase D — stash@{0} resolution (~30 min)

### D8. Extract economics retrain artifacts from stash

**Discovery**: stash@{0} has 5 redundant + 2 unique files:
- ✅ identical to main: `ocaml/lib/trading/live_surface.ml`, `ocaml/bin/main.ml`, `ocaml/lib/ipc/bridge.ml`
- ⚠️ unique: `models/economics_bayesian_v3/bayesian/posterior.json`
- ⚠️ unique: `models/economics_bayesian_v3/bayesian/regime_switching_distributional` (binary, ~3 MB)
- ⚠️ unique: 6 crypto autopilot registry entries — will regenerate via B3, no need to salvage

**Action** (on gmk):
```bash
git checkout stash@{0} -- \
  models/economics_bayesian_v3/bayesian/posterior.json \
  models/economics_bayesian_v3/bayesian/regime_switching_distributional
git add models/economics_bayesian_v3/bayesian/
git commit -m "Economics Bayesian v3 retrain artifacts (2026-05-17 PM session)
Co-Authored-By: sibyl-bot <sibyl-bot@gmk.local>"
git push origin main
```

### D9. Drop stash@{0}

After D8 confirms artifacts on main:
```bash
ssh gmk 'cd /home/sibyl/sibyl && git stash drop stash@{0}'
```

**Acceptance**: stash list no longer has `pre-v17-pull-2026-05-17`; main has economics retrain artifacts.

**Rollback**: recoverable via `git fsck --unreachable` within 90d reflog window.

---

## Phase E — Cohort substrate Phase 3c enhancements (~1.5 days)

### E10. Full feature parity for cohort daemon

**Surface**: `src/sibyl/domains/crypto/cohort_shadow_daemon.py` (`_extract_features`).

**Root cause**: Phase 3b daemon passes only `(prices, metadata, as_of)` to `CryptoFeatureExtractor.extract()`. 20+ optional kwargs (funding_rates, implied_vol, macro, fear_greed, options_chain, exchange_flow_data, onchain_data, social_sentiment, mev_signals, etc.) default to None. Production trains v17 with these inputs; cohort inference sees a subset.

**Fix shape** (~60 LOC): thread the production trainer's supplementary-data loaders into the daemon's `_extract_features`. Accessors are 1-line wrappers over `CryptoDataStore.load_*` + `[df.timestamp <= as_of]` filter.

**Acceptance**: daemon's `feature_names` match the trainer's; per-cycle feature_dict has ~170+ keys (within 10% of production).

### E11. Baseline cross-comparison

**Surface**: `scripts/seed_crypto_v17_cohort.py` (add baseline) + `configs/paper_crypto_v17_cohort.toml` (declare baseline predictor).

**Root cause**: Current cohort registers only the 5 v17 architectures. Can't answer "does any cohort member beat production?" That's the question that matters for graduation.

**Fix shape** (~25 LOC): add 6th `ChallengerSpec` for `crypto_v16b_baseline` with `model_id_filter="crypto_v16b"`. Production paper trader already tags signals with `crypto_v16b` in metadata; existing decision rows auto-populate baseline.

**Acceptance**: `Tournament.compute_leaderboard("crypto")` returns 6 entries including baseline; after 30 settlements operators can directly compare.

### E12. Per-architecture Platt/Beta calibration

**Surface**: `src/sibyl/domains/crypto/cohort_training.py` (`train_and_register`) — append calibration step.

**Root cause**: DL models output uncalibrated probabilities standalone. Production absorbs miscalibration via stacker's calibration layer. Cohort runs standalone → miscalibration → bad Brier even when ranking is good. Plan §Risks #1.

**Fix shape** (~50 LOC):
```python
# After model.save(target_dir):
calibrator = _fit_platt(model, val_set)
calibrator.save(target_dir / "platt.json")
# SingleExpertPredictor.predict reads platt.json on load and applies after predict_single.
```

Reuse `sibyl.learning.beta_calibration.BetaCalibrator`.

**Acceptance**: each `models/crypto_<arch>_v17/<subdir>/platt.json` exists after training; predictor returns calibrated probs in [0,1]; Brier improves vs uncalibrated baseline on a regression test.

**Rollback**: remove platt.json; predictor falls back to raw prob.

---

## Phase F — CI flake hardening (~2 hours)

### F13. NFL single-class fold flake

**Surface**: `src/sibyl/domains/nfl/trainer.py` + `tests/unit/domains/nfl/test_trainer.py`.

**Recurrence**: hit 2× in this session (PR #171, PR #182), both unrelated to NFL. Symptom: `RuntimeError: win_prob: y_train has 1 unique classes`.

**Root cause**: small synthetic datasets occasionally yield single-class temporal-split folds.

**Fix shape** (~15 LOC): seed deterministic balanced fixture; assert both classes survive temporal split before fit.

**Acceptance**: run `pytest tests/unit/domains/nfl/test_trainer.py -k win_prob` 50× with varying seeds; 0 failures.

### F14. OCaml opam concurrent-build /tmp pressure

**Surface**: `.github/workflows/test.yml` (OCaml job).

**Recurrence**: PRs #171, #173 hit `OpamSolution.Fetch_fail "No space left on device"` when 5+ PRs ran OCaml jobs concurrently against gmk runner pool's 2.7 GB `/tmp`.

**Fix**: set `OPAMTMP=/home/sibyl/opam-tmp-$RUNNER_NAME` on home partition (790 GB).

**Acceptance**: inject 5 PRs touching OCaml back-to-back; all green without disk-space errors.

---

## Phase G — Governance + repo hygiene (~1 day, mostly operator)

### G15. Branch protection: signed commits + required CI checks on main

**Surface**: GitHub repo settings.

**Discovery**: PR #170 merged WITH `typecheck` CI job failing. Local verification showed main was OK (broken code dropped in squash), but the precedent is unsafe.

**Action** (operator):
- GitHub Pro ($4/mo) for rulesets.
- Rule on `main`:
  - Require PR review (1 approver).
  - Require status checks: lint, typecheck, all test shards, ocaml, secret-scan, integration, config-validate, workflow-lint, GitGuardian.
  - Require signed commits.
  - Force-push protection.

**Acceptance**: an unsigned commit cannot squash-merge; a red required check shows "Merge blocked".

### G16. Write-collaborator audit

**Surface**: GitHub settings.

**Discovery**: 2 collaborators (`jtyree`, `jixo434`) have write access. Audit whether actively contributing; downgrade if not.

**Action**:
```bash
gh api repos/raold/sibyl/collaborators | jq '.[] | {login, permissions}'
# Per non-active: gh api -X PUT repos/raold/sibyl/collaborators/<user> -f permission=read
```

### G17. Enable auto-merge on the repo

**Discovery**: `gh pr merge --auto` returned `GraphQL: Auto merge is not allowed for this repository`. Manual merge required for every PR.

**Action** (1 click): Settings → Pull Requests → "Allow auto-merge".

**Acceptance**: `gh pr merge <num> --squash --auto` queues + merges when CI green.

---

## Phase H — Documentation drift (~1 hour)

### H18. v17 cohort training timing correction

**Surface**: `docs/runbooks/v17_cohort_deploy.md` Step 3.

**Discovery**: Runbook said ~7.5h. Reality: BTC sample-gen alone is 3 hours on gmk CPU. With 5 architectures, total is 12-15 hours per asset pair.

**Fix**: update "Expected timing" table with measured times. Add prominent tmux + nohup recommendation.

### H19. CLEANUP_POLICY.md implementation status note

**Surface**: `models/CLEANUP_POLICY.md` header.

**Discovery**: Policy reads as if enforced but isn't.

**Fix**: until B4 ships, add `Status: drafted (not yet enforced)`. After B4 ships, flip to `Status: enforced via scripts/cleanup_models.py + sibyl-cleanup-models.timer`.

### H20. Add 4 new issues to TODOS.md

**Surface**: `TODOS.md`.

**Fix**: append "Open — Session 2026-05-18 (post-v17-merge audit)" section listing TOCTOU + commit-back gap + cleanup non-enforcement + IPC instrument drift with PR/file refs from this plan.

---

## Phase I — Operator follow-ups (calendar-driven)

### I21. Auto-enable cohort unit on training completion ✅ (in flight)

Persistent monitor `bslhehpql` watches BTC-only training log; runs `systemctl --user enable --now sibyl-paper-crypto-v17-cohort` when JSON `n_trained=5` summary appears.

**ETA**: 16-20 hours from 17:47 UTC training restart.

### I22. 4-week consecutive-lead streak watch

Weekly tournament rounds; watch for any cohort member with `consecutive_lead_rounds >= 4 AND mean_ic >= 0.77 AND deflated_sharpe >= 0.6`. Auto-promote fires when all 3 gates pass.

**ETA**: ~Q3 2026.

### I23. `/promote_from_shadow` workflow

Per ADR-004 §7, requires 100+ settlement events + clean 4-week paper soak + manual reconciliation.

**ETA**: earliest Q4 2026.

---

## Sequencing + parallel-session clumping

```
┌─ Session α (CRITICAL PATH) ─────────────────────────────────┐
│  A1. TOCTOU fix in sample_generation.py                     │
│  A2. Resume ETH cohort training on gmk                      │
└─────────────────────────────────────────────────────────────┘

After A1 merges, four parallel sessions:

┌─ Session β · Autopilot lifecycle (B3 + B4 + B5) ─────────────┐
│  ~1 day. B3 first (validates commit-back), then B4 + B5.     │
└──────────────────────────────────────────────────────────────┘

┌─ Session γ · IPC + systemd hygiene (C6 + C7) ────────────────┐
│  ~30 min. Cherry-pick if Mac OCaml toolchain unavailable.    │
└──────────────────────────────────────────────────────────────┘

┌─ Session δ · stash@{0} resolution (D8 + D9) ─────────────────┐
│  gmk only — operator-driven via ssh. ~30 min.                │
└──────────────────────────────────────────────────────────────┘

┌─ Session ε · Cohort Phase 3c (E10 + E11 + E12) ──────────────┐
│  E11 first (smallest, unblocks "does cohort beat prod?"),    │
│  then E10 + E12 in parallel. ~1.5 days.                      │
└──────────────────────────────────────────────────────────────┘

┌─ Session ζ · CI hardening (F13 + F14) ───────────────────────┐
│  Independent. ~2 hours.                                      │
└──────────────────────────────────────────────────────────────┘

After code lands, governance (G15-G17) + docs (H18-H20) close the
loop. Operator items I21-I23 are calendar.
```

### Conflict-risk matrix

| Pair | Shared file | Mitigation |
|---|---|---|
| β ↔ ε | `models/registry.json` | β writes via append; ε reads via `ModelRegistry.get`. Merge clean as long as both rebase after the other lands. |
| β internal | `.gitignore` | B3 doesn't touch gitignore; B5 does. Sequential within β. |
| γ ↔ ε | none — disjoint surfaces. | |
| Operator items | n/a (GitHub UI / gmk shell) | side-channel. |

---

## Verification gate (end-to-end)

1. `pytest tests/unit/` clean across all domains.
2. `pytest -m integration tests/integration/test_v17_cohort_end_to_end.py` passes after E10+E12.
3. On gmk:
   - `git status` clean (B3 + B5 + D8 closed accumulation).
   - 5 v17 cohort models registered (experimental).
   - `sibyl-paper-crypto-v17-cohort.service` active.
   - `sibyl-paper-futures.service` active.
   - `sibyl-cleanup-models.timer` scheduled.
   - `/tmp/sibyl-dx/schema_versions.json` includes `"instrument": 1`.
   - No "IPC schema missing" or "Unknown key" warnings in any unit's journal.
4. Tournament leaderboard differentiates 5 cohort members + production baseline.
5. CI on next 10 unrelated PRs: zero NFL single-class flakes, zero OCaml /tmp errors.

---

## Sizing rollup

| Phase | Effort | Owner-day |
|---|---|---|
| A — Hot-path | S | 2 hours |
| B — Autopilot lifecycle | M-L | 1 day |
| C — IPC + systemd | XS | 30 min |
| D — stash resolution | XS | 30 min |
| E — Cohort Phase 3c | M-L | 1.5 days |
| F — CI hardening | S | 2 hours |
| G — Governance | XS each (operator) | spread across week |
| H — Docs | S | 1 hour |
| I — Operator follow-ups | n/a (calendar) | weeks-to-months |
| **Total code work** | **M-L** | **~4 days serial, ~2 days w/ 5 parallel sessions** |

---

## Critical files (cross-reference)

| File | Touched by |
|---|---|
| `src/sibyl/domains/crypto/training/sample_generation.py` | A1 |
| `scripts/retrain_crypto_on_freshness.sh` | B3 |
| `scripts/cleanup_models.py` (new) | B4 |
| `deploy/systemd-user/sibyl-cleanup-models.{service,timer}` (new) | B4 |
| `.gitignore` | B5 |
| `ocaml/lib/ipc/schema_versions.ml` | C6 |
| `deploy/systemd-user/sibyl-paper-*.service` (6 units) | C7 |
| `src/sibyl/domains/crypto/cohort_shadow_daemon.py` | E10 |
| `scripts/seed_crypto_v17_cohort.py` | E11 |
| `src/sibyl/domains/crypto/cohort_training.py` | E12 |
| `src/sibyl/domains/crypto/single_expert_predictor.py` | E12 |
| `tests/unit/domains/nfl/test_trainer.py` | F13 |
| `.github/workflows/test.yml` | F14 |
| `docs/runbooks/v17_cohort_deploy.md` | H18 |
| `models/CLEANUP_POLICY.md` | H19 |
| `TODOS.md` | H20 |
| GitHub repo settings | G15, G16, G17 |
| gmk shell | D8, D9, I21-I23 |
