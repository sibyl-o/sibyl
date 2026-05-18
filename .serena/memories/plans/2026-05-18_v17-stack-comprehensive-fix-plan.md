# Plan — Fix every issue surfaced during the v17 cohort merge + deploy session

## Context

The 2026-05-17→18 v17 cohort delivery (#158 → #163 → #164 → #166 → #168 → #169 → #173 → #174 → #181 → #182) shipped the substrate end-to-end but surfaced **20 distinct issues** along the way. This plan ships fixes for every one of them. No deferrals. No "out of scope."

Surfacing context:
- The cohort substrate is on `main` and the systemd unit is installed on gmk (disabled, waiting for trained models).
- BTC-only training is running because a TOCTOU bug crashed ETH sample-gen at 10:50 UTC.
- Five parallel-session worktrees still exist on Mac (not mine).
- A persistent monitor is armed to auto-enable the cohort unit when training emits `n_trained=5`.

The issues group into 9 phases below. Each item has a concrete acceptance criterion. Critical path is Phase A (unblocks v17 ETH training). Phases B–I are mostly parallelizable.

---

## Phase A — Hot-path unblock (critical, ~2 hours total)

### A1. Fix TOCTOU race in `_generate_samples_duckdb`

**Surface**: `src/sibyl/domains/crypto/training/sample_generation.py` (lines 64–69 + 79).

**Root cause**: `all_prices` is populated once at script start via `store.load(asset, interval)`. DuckDB's `engine.generate_labels_batch` calls `read_parquet(path)` later — re-reads the live parquet file. `sibyl-ingest-crypto-intraday.timer` (every 1h45m) appends rows between the initial cache and the DuckDB query. For multi-hour multi-asset training, later assets see `idx` values exceeding the cached `prices` length → `IndexError: single positional indexer is out-of-bounds`.

**Reproduction**: 2026-05-18 11:54 UTC training run, BTC sample-gen took 3 hours, ETH sample-gen crashed immediately on first DuckDB row (idx=54496+ vs `len(prices)=54496`).

**Fix shape** (~10 LOC):

```python
# In generate_samples, replace the upfront cache loop with per-asset
# re-load right before the DuckDB query:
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
- New unit test in `tests/unit/domains/crypto/training/test_sample_generation_toctou.py` that simulates a parquet growing between `store.load` and the DuckDB query, asserts no `IndexError`.
- Integration smoke: rerun `scripts/train_crypto_v17_cohort.py` (BTC+ETH) on gmk, both assets complete sample-gen.

**Rollback**: revert the patch. Production trainers worked for years with the cached pattern — no risk of regression on single-asset training.

### A2. Resume ETH cohort training

Once A1 lands + pulled on gmk:

```bash
ssh gmk
tmux kill-session -t v17-cohort-train 2>/dev/null
tmux new-session -d -s v17-cohort-train \
  'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/train_crypto_v17_cohort.py --overwrite --json 2>&1 | tee /home/sibyl/sibyl/logs/v17_cohort_train_$(date -u +%Y%m%d_%H%M%SZ)_full.log'
```

The `--overwrite` re-runs BTC training too (was uncommitted state from current run, idempotent at the registry level).

**Acceptance**: 5 architectures all show `n_trained` in the JSON summary; registry has 5 `crypto_<arch>_v17` entries; persistent monitor auto-enables `sibyl-paper-crypto-v17-cohort.service`.

---

## Phase B — Autopilot lifecycle (systemic 3-gap, ~1 day total)

### B3. Crypto retrain commit-back

**Surface**: `scripts/retrain_crypto_on_freshness.sh` — add a Stage 4 mirroring `retrain_equities_taskflow.sh:297-340`.

**Root cause**: Equities retrains commit registry + new model dir via `sibyl-bot@gmk.local` (see `d9a763b1 "Auto-retrained equities_v9_..."`). Crypto retrains write to disk only — hence 78 untracked `models/crypto_2026*` directories and a permanently-modified `models/registry.json` on gmk.

**Fix shape** (~40 LOC):

```bash
# Stage 4 in retrain_crypto_on_freshness.sh:
git add models/registry.json "$NEW_MODEL_DIR"
git commit -m "Auto-retrained ${MODEL_ID}; status=experimental
Co-Authored-By: sibyl-bot <sibyl-bot@gmk.local>"
git push origin main || { log "push rejected (concurrent commits?), retrying"; git pull --rebase && git push; }
```

Open question on commit identity: equities uses `sibyl-bot@gmk.local`. Crypto should match. If gmk's git config isn't already set to that identity for these commits, set it explicitly in the script:
```bash
GIT_AUTHOR_NAME="sibyl-bot" GIT_AUTHOR_EMAIL="sibyl-bot@gmk.local" \
GIT_COMMITTER_NAME="sibyl-bot" GIT_COMMITTER_EMAIL="sibyl-bot@gmk.local" \
git commit ...
```

**Acceptance**:
- Manual one-shot: `sudo systemctl --user start sibyl-crypto-on-freshness` → new dir appears on main within 5 min via a `sibyl-bot` commit.
- `git status` on gmk shows clean working tree after retrain (no perpetual registry.json modified state).

**Rollback**: revert the patch. Workflow returns to pre-fix: dirs accumulate untracked, harmless.

### B4. Implement `models/CLEANUP_POLICY.md`

**Surface**: new `scripts/cleanup_models.py` + new `deploy/systemd-user/sibyl-cleanup-models.{service,timer}` (daily at 04:00 UTC).

**Root cause**: `models/CLEANUP_POLICY.md` defines the retention rules in detail but no code implements them. The only "cleanup" timer is `runner-work-cleanup` (CI runners), not models. Result: 78 untracked dirs + 48 deprecated registry entries that should have been archived.

**Policy** (verbatim from CLEANUP_POLICY.md):
| Status | Retention |
|---|---|
| `production` | Permanent |
| `shadow_production` | Permanent until promoted or rejected |
| `candidate` | Keep until decision (<30d typical) |
| `experimental` | **Keep last 5 per domain** by training date; archive older |
| `deprecated` | **Archive after 90 days** to `models/_archive/`, retain registry entry |
| `failed` | **Delete after 30 days**, retain registry entry with reason |

**Fix shape** (~150 LOC + 30 LOC systemd):

```python
# scripts/cleanup_models.py
def main():
    registry = ModelRegistry()
    for domain in {"crypto", "equities", "mlb", "nfl", "nhl", "weather", "economics", "futures"}:
        _archive_aged_deprecated(registry, domain)
        _delete_aged_failed(registry, domain)
        _trim_experimental_to_last_n(registry, domain, n=5)
    # Save registry + git commit if anything changed
```

- Archive = move directory `models/<id>/` → `models/_archive/<id>/`; keep registry entry but mark `path` accordingly.
- Trim experimental = delete dir + delete registry entry (entry has no production value beyond the rolling window).

**Acceptance**:
- Dry-run mode emits a JSON summary of would-be actions per domain.
- Live run leaves max 5 experimental per domain.
- After one cron cycle, gmk's `models/` dir count drops from 85+ to ~50.
- `git diff` after run shows registry deletions for trimmed experimental + archived deprecated.

**Rollback**: `git revert` the systemd unit. Archive moves are reversible (mv back from `_archive/`).

### B5. `.gitignore` for autopilot intermediates

**Surface**: `.gitignore`.

**Nuance**: 2 timestamped crypto dirs ARE intentionally committed in main (`crypto_20260504_1200`, `crypto_20260504_1900`) — they were promoted to tournament relevance. A blanket `models/crypto_20*` ignore would mask future intentional commits.

**Fix shape** — additive negation pattern:

```gitignore
# Autopilot retrain intermediates — only commit-back from
# retrain_crypto_on_freshness.sh / retrain_equities_taskflow.sh
# should bypass this. The two already-committed timestamped dirs
# (crypto_20260504_{1200,1900}) stay tracked via explicit negation.
models/crypto_2026[0-9]*_[0-9]*/
models/equities_v9_2026[0-9]*/
!models/crypto_20260504_1200/
!models/crypto_20260504_1900/
```

**Acceptance**:
- `git status` on gmk shows zero untracked `models/crypto_*` dirs (or `equities_v9_*`) after the next cycle.
- The 2 negation-listed dirs are still in `git ls-files`.

**Rollback**: revert. Restores pre-fix accumulation.

---

## Phase C — IPC + systemd minor cleanup (~30 min total)

### C6. Add `instrument` to OCaml schema_versions

**Surface**: `ocaml/lib/ipc/schema_versions.ml`.

**Root cause**: Python's `EXPECTED_VERSIONS` has `"instrument": 1` but OCaml's `Schema_versions.current : registry` lacks the field. Result: every Python reader logs:
```
IPC schema missing for instrument (Python expects v1). OCaml's schema_versions.ml may be out of date.
```
Seen in `sibyl-paper-futures.service` startup logs at 14:03:29 EDT 2026-05-18.

**Fix shape** (~3 lines OCaml):

```ocaml
type registry =
  { ...
  ; instrument : int           (** canonical instrument_id encoder version *)
  ; ...
  ; written_at : string
  } [@@deriving yojson]

let current : registry =
  { ...
  ; instrument = 1
  ; ...
  }
```

Plus a quick test that `Schema_versions.write` emits the new field.

**Acceptance**:
- `/tmp/sibyl-dx/schema_versions.json` on gmk includes `"instrument": 1` after OCaml restart.
- No more "IPC schema missing for instrument" warnings in any Python reader's logs.

**Rollback**: revert. Pre-fix warning was cosmetic.

### C7. Suppress `StartLimitIntervalSec` warning in futures unit

**Surface**: `deploy/systemd-user/sibyl-paper-futures.service` line 14.

**Symptom**: gmk systemd logs:
```
sibyl-paper-futures.service:14: Unknown key 'StartLimitIntervalSec' in section [Service], ignoring.
```

**Root cause**: `StartLimitIntervalSec` is `[Unit]`-section-only on this systemd version. It's misplaced in `[Service]`.

**Fix**: move the `StartLimitIntervalSec=600` + `StartLimitBurst=5` lines from `[Service]` to `[Unit]`. Also audit the other 5 paper-* unit files for the same misplacement (they were templated together).

**Acceptance**:
- `systemctl --user daemon-reload` produces no "Unknown key" warning for any paper-* unit.
- Restart logic still throttles correctly under induced failure (verify by `systemctl --user start` a unit with intentionally bad ExecStart).

**Rollback**: revert. Pre-fix was cosmetic + actually disabled the throttle, but the unit hadn't restart-stormed enough to matter.

---

## Phase D — stash@{0} resolution (~30 min)

### D8. Extract economics retrain artifacts from stash

**Surface**: gmk only.

**Discovery**: stash@{0} has 5 files redundant with main + 2 files with unique work:
- ✅ identical to main: `ocaml/lib/trading/live_surface.ml`, `ocaml/bin/main.ml`, `ocaml/lib/ipc/bridge.ml`
- ⚠️ unique to stash: `models/economics_bayesian_v3/bayesian/posterior.json` (Bayesian retrain posterior)
- ⚠️ unique to stash: `models/economics_bayesian_v3/bayesian/regime_switching_distributional` (binary, ~3 MB)
- ⚠️ unique to stash: 6 crypto autopilot registry entries (`crypto_20260516_1700/2300`, `crypto_20260517_0500/1200/1900`, `crypto_20260518_0100`)

**Action**:

```bash
ssh gmk
cd /home/sibyl/sibyl
# Extract only the economics retrain artifacts (drop the OCaml redundant bits)
git checkout stash@{0} -- \
  models/economics_bayesian_v3/bayesian/posterior.json \
  models/economics_bayesian_v3/bayesian/regime_switching_distributional
git add models/economics_bayesian_v3/bayesian/posterior.json \
  models/economics_bayesian_v3/bayesian/regime_switching_distributional
git commit -m "Economics Bayesian v3 retrain artifacts (2026-05-17 PM session)

Posterior + regime_switching_distributional from the 4-chain MCMC run
that completed during the parallel cleanup session. Stashed at pull
time on 2026-05-17; restoring now after B3 closes the commit-back gap
for the broader autopilot path.

Co-Authored-By: sibyl-bot <sibyl-bot@gmk.local>"
git push origin main
```

The 6 crypto registry entries in stash@{0} will be regenerated by autopilot once B3 (commit-back) lands — no need to manually salvage.

### D9. Drop stash@{0}

After D8 confirms the economics artifacts are on main:

```bash
ssh gmk 'cd /home/sibyl/sibyl && git stash drop stash@{0}'
```

**Acceptance**:
- `git stash list` on gmk no longer shows the `pre-v17-pull-2026-05-17` entry.
- Main has the economics retrain artifacts in next pull cycle.

**Rollback**: stashes are recoverable from `git fsck --unreachable` within reflog window (90 days default). Worst case, redo the retrain.

---

## Phase E — Cohort substrate Phase 3c enhancements (~1.5 days)

### E10. Full feature parity for cohort daemon

**Surface**: `src/sibyl/domains/crypto/cohort_shadow_daemon.py` (`_extract_features`).

**Root cause**: Phase 3b's daemon passes only `(prices, metadata, as_of)` to `CryptoFeatureExtractor.extract()`. The 20+ optional kwargs (funding_rates, implied_vol, macro, fear_greed, options_chain, exchange_flow_data, onchain_data, social_sentiment, mev_signals, etc.) default to None. Production trains v17 architectures with these inputs; cohort inference sees a subset. Plan §Risks #3 calls this out.

**Fix shape** (~60 LOC):

Thread the same supplementary-data loaders the production trainer uses into the daemon's `_extract_features`:

```python
def _extract_features(self, contract_id: str, as_of: datetime) -> dict[str, float] | None:
    metadata = self._parser.parse(contract_id)
    if metadata is None: return None
    asset = (metadata.extra or {}).get("asset") or "BTC"
    prices = self._prices_for_metadata(asset)
    if prices.empty: return None

    # NEW: pull supplementary data once per cycle, time-slice per call
    return self._extractor.extract(
        prices=prices,
        metadata=metadata,
        as_of=as_of,
        funding_rates=self._funding_for(asset, as_of),
        open_interest=self._oi_for(asset, as_of),
        implied_vol=self._iv_for(asset, as_of),
        macro=self._macro_slice(as_of),
        fear_greed=self._fear_greed_slice(as_of),
        options_chain=self._options_for(asset, as_of),
        onchain_data=self._onchain_for(asset, as_of) if asset == "BTC" else None,
        # ... etc
    )
```

The supplementary data accessors are 1-line wrappers over `CryptoDataStore.load_*` + a `[df.timestamp <= as_of]` filter.

**Acceptance**:
- After Phase A2's full-cohort training completes, the daemon's `feature_names` match the trainer's — verifiable via a new sub-test in `test_cohort_shadow_daemon.py`.
- A cycle's feature_dict has roughly the same key count as production's (within 10% of 170+ features).

**Rollback**: revert. Pre-fix's degraded features still functional, just lower Brier scores.

### E11. Baseline cross-comparison (register crypto_v16b as cohort baseline)

**Surface**: `scripts/seed_crypto_v17_cohort.py` (add baseline) + `configs/paper_crypto_v17_cohort.toml` (declare baseline predictor).

**Root cause**: Current cohort registers only the 5 v17 architectures. Operators can compare TFT vs Mamba but can't tell "does any cohort member beat production?" That's the question that matters for graduation.

**Fix shape** (~25 LOC):

Add a 6th `ChallengerSpec` for `crypto_v16b_baseline` with `model_id_filter="crypto_v16b"`. The production paper trader already tags its signals with `crypto_v16b` in metadata (PR #158's substrate). So the existing decision rows in `validator_decisions.jsonl` automatically populate the baseline's score.

**Acceptance**:
- After seeding, `Tournament.compute_leaderboard("crypto")` returns 6 entries including `crypto_v16b_baseline`.
- After 30 settlements, `mean_ic` for `crypto_v16b_baseline` is non-None and operators can directly compare.

**Rollback**: deactivate the baseline challenger via `tournament.deactivate_challenger("crypto_v16b_baseline")`. Idempotent.

### E12. Per-architecture Platt/Beta calibration after training

**Surface**: `src/sibyl/domains/crypto/cohort_training.py` (`train_and_register`) — append a calibration step.

**Root cause**: DL models output uncalibrated probabilities standalone. Production absorbs miscalibration via the stacker's calibration layer. Cohort members run standalone, so miscalibration → bad Brier scores even when ranking is good. Plan §Risks #1 names Platt/Beta as the mitigation.

**Fix shape** (~50 LOC per architecture; the calibrator itself is shared):

```python
# After model.save(target_dir):
calibrator = _fit_platt(model, val_set)  # 1-param sigmoid fit
calibrator.save(target_dir / "platt.json")
# SingleExpertPredictor.predict reads platt.json on load and applies after predict_single.
```

`sibyl.learning.beta_calibration.BetaCalibrator` already exists for the production path — reuse it.

**Acceptance**:
- After Phase A2's full training, each `models/crypto_<arch>_v17/<subdir>/platt.json` exists.
- `SingleExpertPredictor.predict()` returns calibrated probs in [0,1] verifiable via a regression test against held-out outcomes (Brier improves vs uncalibrated baseline).

**Rollback**: Remove platt.json from each model dir; predictor falls back to raw prob.

---

## Phase F — CI flake hardening (~2 hours)

### F13. NFL single-class fold flake

**Surface**: `src/sibyl/domains/nfl/trainer.py` (split logic) + `tests/unit/domains/nfl/test_trainer.py`.

**Recurrence**: This flake hit twice in one session — PR #171 (IV inversion) AND PR #182 (futures validation). Both unrelated to NFL code. Symptom:

```
RuntimeError: win_prob: y_train has 1 unique classes — XGBClassifier requires >=2.
Check the upstream split (temporal carve-out + early-stopping carve-out can both produce
single-class folds on small datasets).
```

**Root cause**: small test datasets occasionally produce a temporal-split fold where every row has the same `win` label. The current "retry with non-stratified" fallback exists but the test fixture isn't deterministic enough to avoid this entirely.

**Fix shape** (~15 LOC):

In the relevant test, seed the synthetic data with a known balanced class distribution + verify both classes survive the temporal split:

```python
@pytest.fixture
def balanced_nfl_samples(seed=42):
    rng = np.random.default_rng(seed)
    # Construct samples such that any temporal split of size > min_fold
    # has at least 1 row per class.
    ...
    assert (samples["win"] == 0).sum() >= 5
    assert (samples["win"] == 1).sum() >= 5
    return samples
```

**Acceptance**:
- Run `pytest tests/unit/domains/nfl/test_trainer.py -k win_prob` 50 times in a loop with different seeds; 0 failures.
- CI for the next 10 PRs touching unrelated code doesn't see this flake.

**Rollback**: revert. Pre-fix had occasional retries that did succeed eventually.

### F14. OCaml opam concurrent-build /tmp pressure

**Surface**: `.github/workflows/test.yml` (OCaml job).

**Recurrence**: Multiple PRs in this session (#171, #173) hit `OpamSolution.Fetch_fail "No space left on device"` when 5+ PRs ran OCaml jobs concurrently against the same gmk runner pool's `/tmp` (2.7 GB partition).

**Fix shape**: either
- (a) make the OCaml job use a per-runner `$OPAMTMP=/home/sibyl/opam-tmp-$RUNNER_NAME` to spread the I/O across home partition (790 GB)
- (b) serialize OCaml jobs via `concurrency:` group at the workflow level
- (c) skip OCaml job on PRs that don't touch `ocaml/`

(a) is the right fix — the home partition has 50× the headroom and concurrent OCaml jobs are fine if they don't share `/tmp`.

**Acceptance**:
- Inject 5 PRs touching OCaml back-to-back; all CI runs green without disk-space errors.

**Rollback**: revert env override. Pre-fix's race condition returns.

---

## Phase G — Governance + repo hygiene (~1 day, mostly operator decisions)

### G15. Branch protection: required signed commits + required CI checks on `main`

**Surface**: GitHub repo settings (operator action; requires GitHub Pro $4/mo per earlier session's TODOS C8 line).

**Discovery**: During this session, PR #170 was merged WITH the `typecheck` CI job failing. We verified locally that main is fine (the broken code didn't survive the squash), but the precedent — that any PR can merge bypass CI — is unsafe.

**Action** (operator):
- Subscribe to GitHub Pro ($4/mo).
- Configure ruleset on `main`:
  - Require pull request reviews (1 approver).
  - Require status checks to pass: `lint`, `typecheck`, `test (domains)`, `test (trading-ml)`, `test (infra)`, `ocaml`, `secret-scan`, `integration`, `config-validate`, `workflow-lint`, `GitGuardian Security Checks`.
  - Require signed commits (already self-enforced via Yubikey workflow but make it gate-enforced).
  - Force-push protection.

**Acceptance**:
- An unsigned commit pushed to a PR branch can no longer merge via squash.
- A PR with a red required check shows "Merge blocked" instead of "Merge pull request" on GitHub UI.

**Rollback**: disable the ruleset. Pre-fix workflow returns.

### G16. Write-collaborator audit

**Surface**: GitHub settings.

**Discovery from earlier TODOS line**: 2 collaborators (`jtyree`, `jixo434`) have write access and can push directly to `main` without PR. Audit whether they're actively contributing; downgrade to `triage`/`read` if not.

**Action** (operator):

```bash
gh api repos/raold/sibyl/collaborators | jq '.[] | {login, permissions}'
# Then per-collaborator: gh api -X PUT repos/raold/sibyl/collaborators/<user> -f permission=read
```

**Acceptance**: only the actively-contributing writers retain write access.

### G17. Enable auto-merge on the repo

**Surface**: GitHub repo settings.

**Discovery**: During this session, `gh pr merge --auto` returned `GraphQL: Auto merge is not allowed for this repository`. Without auto-merge, every PR needs manual `gh pr merge` after CI goes green — wastes operator attention on PRs that pass cleanly.

**Action** (operator, 1 click):
- Repo settings → Pull Requests → check "Allow auto-merge".

**Acceptance**: `gh pr merge <num> --squash --auto` returns success and merges as soon as required checks pass.

---

## Phase H — Documentation drift (~1 hour)

### H18. v17 cohort training timing correction

**Surface**: `docs/runbooks/v17_cohort_deploy.md` Step 3.

**Discovery**: Runbook originally said ~7.5h wall-clock for the full cohort. Reality from this session: BTC sample-gen alone took **3 hours** on gmk CPU (single-core DuckDB workload). With 5 architectures × 30-150min each, total is **8-15 hours** post-sample-gen. The original estimate was based on the synthetic 200-row dataset from Phase 4's integration test, not the real 489K-sample BTC dataset.

**Fix**: update the runbook's "Expected timing" table to reflect real measured times:

| Phase | gmk CPU |
|---|---|
| Sample-gen per asset | ~3 hours |
| TFT (lookback=30) | ~90 min |
| Mamba | ~120 min |
| iTransformer | ~70 min |
| KAN (CPU) | ~45 min |
| WaveNet | ~150 min |
| **Cohort total** | **~12-15 hours** for 2 assets |

Add a tmux + nohup recommendation prominently.

**Acceptance**: runbook reflects measured times; future operators don't budget 7.5h for what takes 15h.

### H19. CLEANUP_POLICY.md implementation status note

**Surface**: `models/CLEANUP_POLICY.md` header.

**Discovery**: Policy doc reads as if enforced but actually isn't.

**Fix**: until B4 ships, add a `Status: drafted (not yet enforced)` header. After B4 ships, flip to `Status: enforced via scripts/cleanup_models.py + sibyl-cleanup-models.timer`.

**Acceptance**: operators reading the doc know what to expect.

### H20. Add the 4 newly-found issues to TODOS.md

**Surface**: `TODOS.md`.

**Discovery**: This session's investigation found 4 systemic issues that aren't yet in TODOS:
- TOCTOU bug
- Crypto retrain commit-back gap
- CLEANUP_POLICY non-enforcement
- IPC `instrument` schema drift

**Fix**: append a new "Open — Session 2026-05-18 (post-v17-merge audit)" section to TODOS.md listing each with the PR/file references from this plan.

**Acceptance**: TODOS.md has the new section; future sessions don't re-discover these.

---

## Phase I — Operator follow-ups (some in flight, some calendar-time)

### I21. Auto-enable cohort unit on training completion ✅ (in flight)

The persistent monitor `bslhehpql` watches the BTC-only training log; when it sees the `n_trained=5` JSON summary line, it runs `systemctl --user enable --now sibyl-paper-crypto-v17-cohort` on gmk. No manual action needed unless this session ends before training completes — in which case the operator runs the enable command from the runbook Step 4.

**Acceptance** (target: ~16-20 hours from 17:47 UTC training restart):
- Service shows `active (running)` per `systemctl --user status sibyl-paper-crypto-v17-cohort`.
- First cycle log line in journal shows `cohort cycle 1: contracts=N ...`.

### I22. 4-week consecutive-lead streak watch

After the cohort starts emitting decisions (Phase I21) + settlements accumulate:

- Weekly: run `scripts/tournament_round.py --domain crypto` + `scripts/tournament_rank.py --domain crypto`.
- Watch `compute_leaderboard()` output for any cohort member with `consecutive_lead_rounds >= 4` and `mean_ic >= 0.77` and `deflated_sharpe >= 0.6`.
- Auto-promote fires when all 3 gates pass (per `Tournament.is_auto_promotable`).

**ETA**: ~Q3 2026 given current paper-crypto settlement volume (~5-20/day).

### I23. `/promote_from_shadow` workflow

When a cohort member reaches `shadow_production`, then accumulates 100+ settlement events + clean 4-week paper soak per ADR-004 §7:

- Operator reviews leaderboard + drift + Brier-skill consistency in the dashboard.
- `/promote_from_shadow <model_id>` via chat-ops portal triggers live routing.

**ETA**: earliest Q4 2026.

---

## Sequencing + parallel-session clumping

Five sessions can run in parallel after Phase A lands. Phase A is single-track because A2 depends on A1.

```
┌─ Session α (CRITICAL PATH) ─────────────────────────────────┐
│  A1. TOCTOU fix in sample_generation.py                     │
│  A2. Resume ETH cohort training on gmk                      │
│  (blocks: nothing else needs Phase A done, but A1 should    │
│   ship before the cohort training finishes wasting GPU on   │
│   BTC-only when BTC+ETH would be available)                 │
└─────────────────────────────────────────────────────────────┘

After A1 merges, four parallel sessions:

┌─ Session β · Autopilot lifecycle (B3 + B4 + B5) ─────────────┐
│  Surface: scripts/retrain_crypto_on_freshness.sh,            │
│           scripts/cleanup_models.py (new),                   │
│           deploy/systemd-user/sibyl-cleanup-models.*,        │
│           .gitignore                                         │
│  Order: B3 first (validates the commit-back loop), then     │
│         B4 + B5 in parallel. ~1 day.                         │
└──────────────────────────────────────────────────────────────┘

┌─ Session γ · IPC + systemd hygiene (C6 + C7) ────────────────┐
│  Surface: ocaml/lib/ipc/schema_versions.ml,                  │
│           deploy/systemd-user/sibyl-paper-*.service          │
│  ~30 min. Cherry-pick if Mac OCaml toolchain unavailable.    │
└──────────────────────────────────────────────────────────────┘

┌─ Session δ · stash@{0} resolution (D8 + D9) ─────────────────┐
│  Surface: gmk only — no Mac changes.                         │
│  Operator-driven via ssh gmk. ~30 min.                       │
└──────────────────────────────────────────────────────────────┘

┌─ Session ε · Cohort Phase 3c (E10 + E11 + E12) ──────────────┐
│  Surface: src/sibyl/domains/crypto/cohort_shadow_daemon.py,  │
│           src/sibyl/domains/crypto/cohort_training.py,       │
│           scripts/seed_crypto_v17_cohort.py,                 │
│           configs/paper_crypto_v17_cohort.toml               │
│  Order: E11 (baseline) ships first because it's the          │
│         smallest and unblocks operator's "does cohort beat   │
│         production?" question. E10 + E12 in parallel after.  │
│  ~1.5 days.                                                  │
└──────────────────────────────────────────────────────────────┘

┌─ Session ζ · CI hardening (F13 + F14) ───────────────────────┐
│  Surface: .github/workflows/test.yml + the NFL test fixture. │
│  Independent of every other session. ~2 hours.               │
└──────────────────────────────────────────────────────────────┘

After all code sessions land, governance (G15-G17) and docs
(H18-H20) close the loop. Operator items I21-I23 are calendar-
driven, not work.
```

### Conflict-risk matrix

| Pair | Shared file | Mitigation |
|---|---|---|
| β ↔ ε | `models/registry.json` | β's commit-back writes via append; ε reads via `ModelRegistry.get`. Different access patterns; merge clean as long as both rebase after the other lands. |
| β ↔ B4 (within session β) | `.gitignore` | B3 doesn't touch gitignore; B5 does. Sequential within β. |
| γ ↔ ε | `cohort_shadow_daemon.py` warning suppression vs feature parity | γ doesn't touch the daemon; only systemd files + OCaml. Disjoint. |
| Operator items (G15-G17, I21-I23) | n/a (GitHub UI / gmk shell) | side-channel. |

---

## Verification gate (end-to-end after all phases land)

1. `pytest tests/unit/` clean across all domains.
2. `pytest -m integration tests/integration/test_v17_cohort_end_to_end.py` passes after E10+E12 (real torch).
3. On gmk:
   - `git status` clean (B3 + B5 + D8 closed accumulation).
   - 5 v17 cohort models registered (`production:false experimental:true`).
   - `sibyl-paper-crypto-v17-cohort.service` active.
   - `sibyl-paper-futures.service` active.
   - `sibyl-cleanup-models.timer` scheduled (next-fire shown in `systemctl --user list-timers`).
   - `/tmp/sibyl-dx/schema_versions.json` includes `"instrument": 1`.
   - No "IPC schema missing" or "Unknown key" warnings in any unit's journal.
4. Tournament leaderboard differentiates 5 cohort members + production baseline.
5. CI on the next 10 PRs touching unrelated code: zero NFL single-class flakes, zero OCaml /tmp errors.

---

## Sizing rollup

| Phase | Effort | Owner-day estimate |
|---|---|---|
| A — Hot-path | S | 2 hours |
| B — Autopilot lifecycle | M-L | 1 day |
| C — IPC + systemd minor | XS | 30 min |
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
| `src/sibyl/domains/crypto/single_expert_predictor.py` | E12 (calibrator load) |
| `tests/unit/domains/nfl/test_trainer.py` (deterministic fixture) | F13 |
| `.github/workflows/test.yml` | F14 |
| `docs/runbooks/v17_cohort_deploy.md` | H18 |
| `models/CLEANUP_POLICY.md` | H19 (header) |
| `TODOS.md` | H20 |
| GitHub repo settings | G15, G16, G17 |
| gmk shell | D8, D9, I21-I23 |
