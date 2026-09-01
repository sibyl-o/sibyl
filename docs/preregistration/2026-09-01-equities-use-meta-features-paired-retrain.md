# Pre-registration — Equities `use_meta_features` paired retrain (VS-10)

**Filed:** 2026-09-01, in the PR that (a) voids the dangling
`equities_v8_use_meta_features_2026-05-31` shadow label in every document that cited
it, (b) adds the per-period-IC sidecars and the `random_state` knob the trainer needs
to make a paired design computable, and (c) commits the decision module
(`src/sibyl/domains/equities/paired_lever_trial.py`) and the driver
(`scripts/run_equities_paired_retrain.py`) — i.e. provably **before any arm of this
trial has been trained**. No corrected-basis measurement of the `use_meta_features`
lever exists anywhere as of this filing (§2 lists every number that does).

**Status:** LOCKED at the merge of the PR that introduced this file (the squash commit
on `main` is the lock stamp; `git log --follow` on this path is the audit trail).
After the lock, §§1–7 change **only** via dated, forward-only amendments appended in
§8. The treatment arm MUST NOT be launched before the lock.

**Authority / lineage:** ADR-028 (2026-08-04, PR #1644 — the shared-calendar
rebaseline and the gate bar 0.0563 / IR 1.88); the equities model version policy in
`CLAUDE.md`; TODOS VS-10; the 2026-09-01 strategy panel (F11, 6/7 legs first-ranked
this work, with the instruction "pre-specify kill/proceed thresholds BEFORE
recomputing … if it clears, write the promotion pre-reg — do not promote"). The A8
lesson (`docs/preregistration/2026-08-30-a8-path-forward.md`) governs identification:
thresholds are filed at a pinned SHA before the data can argue back, and every
number the author had seen when setting them is disclosed in §2.

---

## §0 The finding this document replaces the plan with

The task as posed was "re-score the v8 shadow on the ADR-028 basis". **That cannot be
done.** On 2026-09-01 the registry row `equities_v8_use_meta_features_2026-05-31`
(status `shadow_production`, registered IC 0.158 / IR 1.221 / PBO 0.0) was found to be
a **dangling label**:

| fact | evidence |
|---|---|
| Metrics are on the RETIRED per-ticker-phase basis | `n_periods=148` (the broken basis's signature; corrected-basis runs score 50), trained 2026-05-31, two months before ADR-028 |
| The row was never a one-variable change from v7's recipe | trained by `scripts/train_equities_v8_lever_ablation.py` off `EquitiesTrainerConfig.v8_alpha_preset` → `sample_weight_halflife_days=365` (recipe: 90), `compute_pbo=True` (recipe: False) |
| Its PBO=0.0 is vacuous | `pbo_n_splits=0` — the pre-#1635 CPCV returned 0.0 on zero scored splits |
| **The artifact no longer exists** | absent from gmk `models/`, `models/_archive/`, every other checkout, and every surviving borg archive (the 2026-05-31 08:33 archive predates the 15:20 training; the next survivor, 2026-06-30, lists every equities dir and lacks it; June dailies are pruned under 7/4/6 retention). Lost between 2026-05-31 15:20Z and 2026-06-02 (a tracked comparison JSON was reverted 15:50Z 06-02 in the same working tree); `cleanup_models.py` is ruled out (status was `shadow_production` throughout, the registry path was never re-pointed) |
| It never accrued live evidence | `model_performance_series`: 0 rows for this model; `sibyl-autopilot-shadow-ic-log` fails `Opening …/model.json failed: No such file or directory` on every rebalance while exiting 0 (success is keyed on the incumbent's writes); the autopilot canary has written `hold — Cannot compare — missing ic for shadow` daily since 2026-06-29 (94 audit rows) |
| It was never pre-registered | `promotion_trial_registry` holds 0 equities rows (migration 044 postdates the manual 05-31 promotion by four weeks); `live_confirmation` would return `NO_PRE_REGISTRATION` forever |

**Operator actions this document depends on (in this order):**

1. Apply the archived verdict: `uv run python scripts/backfill_research_verdicts.py --apply`
   on gmk writes the `INSUFFICIENT / revocation / artifact_missing_unscoreable` row for
   the model (idempotent; `source=backfill:manual`).
2. Void the label — with `grep SIBYL_REGISTRY_BACKEND /etc/sibyl/env` asserted `pg`
   first (the 2026-08-08 MLB revocation first hit the JSON mirror by mistake):
   `sibyl model promote equities_v8_use_meta_features_2026-05-31 --to-status deprecated`
   then `sibyl model export-json`. Verify `get_shadow_production("equities")` is None;
   the canary then reports `no_shadow` and shadow-ic-log `no_shadow_model` instead of
   the daily phantom hold.
3. **Never** seed a synthetic artifact or ledger row to make the 0.158 "re-scorable".

The only admissible answer to the question that remains — *does `use_meta_features`
add skill over the v7 recipe on the honest basis?* — is the paired retrain below.

## §1 Hypothesis and what is being pre-registered

**H1:** on shared-calendar cross-sections (`SAMPLING_BASIS = shared_calendar_cross_section`),
the v7 recipe with `use_meta_features=True` ranks the 252-day forward label better
than the identical recipe without it, by a margin that exceeds the recipe's own
training-process noise.

Pre-registered here: the two arms and their exact configs (§3), the pinned panel and
run protocol (§3, §6), the primary statistic and the four decision branches with
pinned thresholds (§4), the validity preconditions (§4), the null simulated once (§4),
what each branch licenses (§7), and what this design cannot establish (§5).

## §2 Frozen prior evidence — every number known when §4 was written

Disclosed so a reader can judge identification. The thresholds in §4 are on the
**paired** statistic, which none of these numbers reveal; the absolute bar is ADR-028's,
not this document's.

| item | value | basis / provenance |
|---|---|---|
| v7 deployed artifact, re-scored | rank IC **0.0474** / IR 1.331 / 50 periods × 431 names | ADR-028, 2026-08-04 (`/tmp/rescore_v7.py`, now committed as `scripts/rescore_equities_artifact.py`) — REPORTING only |
| **Gate bar** (v7 recipe retrained, corrected basis) | rank IC **0.0563** / IR 1.88 / hit 0.98 / 113 of 546 features / 13 trees | gmk `/home/sibyl/ab_sharedcal/model_out`, trained 2026-08-02T22:50Z on the IEX store with the pre-merge shared-calendar trainer (metadata carries no `basis` key; the bar is hand-stamped in `models/equities_v7/metadata.json`) |
| Weekly retrains of the SAME recipe, corrected basis, IEX store | 08-08 **−0.0503**; 08-15 **−0.0173** (IR −0.47, 3 trees); 08-22 **+0.0256** (IR 0.69, 16 trees); 08-29 **+0.0144** (IR 0.28, 2 trees) | `models/equities_v9_2026MMDD/metadata.json` on gmk, all `n_periods 50`, all REJECT vs the bar; Boruta sets differ run-to-run (Jaccard 0.87–0.92 vs the gate-bar set); each is also a different data end-date |
| Same recipe on the SIP re-ingest | −0.0438 (IR −1.51) | `models/equities_v9_20260802` — the ADR-028 "inversion" run; store pinned back to IEX since |
| Across-draw scatter of the recipe | sd ≈ **0.030** (gate bar + 08-15/22/29) to **0.041** (adding 08-08); mean ≈ +0.006 to +0.020 | seed was pinned at 42 for all of them → this scatter is store drift + Boruta reselection + early stopping, NOT seed noise |
| The retired shadow row | 0.158 / IR 1.221 / PBO 0.0 (0 splits) / 147 features / 148 periods | per-ticker-phase basis; non-recipe config; artifact lost (§0) |
| Plausible band for a good 252d ranker on ~440 US names | 0.02–0.06; 0.12–0.14 "guilty on sight" | ADR-028's panel |
| Live-gate thresholds a PROCEED would inherit | `live_min_n 12`, `live_superiority_n 26`, `epsilon 0.01`, `margin 0.005` (rank-IC units), 63d + 252d buckets | `configs/autopilot.toml [domains.equities]`, `shadow_ic_logger.py` |

**What the author did NOT know:** any paired per-date ΔIC between the two recipes
(no artifact has ever persisted a per-period series — this PR adds it), any
multi-seed scatter under a fixed store, or how many meta columns survive NaN pruning
and Boruta under the recipe (inferred below, never observed).

## §3 Design

### 3.1 Arms (exact)

Both arms are built by `scripts/run_equities_paired_retrain.py::build_arm_config`
from `EquitiesTrainerConfig` dataclass defaults plus exactly:

| field | baseline | treatment | why |
|---|---|---|---|
| `mode` | `cross_sectional` | same | the weekly / gate-bar recipe (`sibyl train equities --ranker lambdarank --horizon 252 --boruta`) departs from defaults on exactly these four fields |
| `target_horizon_days` | 252 | same | |
| `model_type` | `lambdarank` | same | |
| `use_boruta` | True | same | |
| `use_meta_features` | False | **True** | THE lever. `meta_feature_top_n` stays at the default 30 |
| `data_end_date` | pinned (§3.2) | same | pins calendar, split boundaries and test dates |
| `data_dir` | frozen copy (§3.2) | same | the store cannot move between arms |
| `random_state` | seed k | seed k | paired by seed (§3.3) |

Everything else is a default — in particular `sample_weight_halflife_days=90`,
`compute_pbo=False`, `residualize_target=False`, `rank_normalize=False`, `nan_threshold
0.5`, `n_estimators 500`, `early_stopping_rounds 50`, the v7 `xgb_params`. The driver
never uses `v8_alpha_preset` or `--preset v8` (both silently set halflife 365 /
compute_pbo True — the 2026-05-31 defect) and never calls `_auto_register_model`
(arms are measurements, not registry candidates; PG rows would be archived by
`cleanup_models` within ~24 h). `tests/unit/scripts/test_run_equities_paired_retrain.py`
pins the baseline config to the gate-bar artifact's recorded fields and pins that the
treatment differs from it in exactly `{output_dir, use_meta_features}`.

The treatment as it actually executes: `_add_meta_features` computes, for the 30
highest-**raw-variance** training columns (scale-dependent, chosen on the train split
only — no test/val leak), three derived columns each — `_zscore` (252-**sample**
rolling z), `_trend` (percent change vs 63 samples back, not a slope), `_instability`
(252-sample rolling std) — with windows counted in sampled rows (one per 5 trading
days), then NaN-prunes and re-runs Boruta over base ∪ meta. Under the recipe's ~51
train rows per ticker the `_trend` family is expected to be ~100 % NaN in train and
pruned; the effective treatment is therefore **z-score + instability of the 30
highest-variance features, re-selected by Boruta**. Because Boruta re-selects over the
enlarged pool, treatment ≠ baseline + meta; this is the deployable recipe variant,
which is the question being asked (§5-c).

### 3.2 The pinned panel

* **Store:** a frozen copy of `data/equities` taken on the launch day after the 06:00 ET
  ingest has finished (~07:20 ET), placed under the run root and passed as
  `--data-dir`. `SIBYL_EQUITY_PRICE_FEED=iex` (the production basis; the SIP store is
  unfit per the 2026-08-06 closeout). The driver's `manifest.json` records file count,
  the max-date histogram and a content hash of `(file, max_date, rows)`.
* **`data_end_date`:** the latest calendar date on which ≥ 90 % of price files in the
  frozen copy carry a bar (the store is heterogeneous — on 2026-09-01, 400/455 files
  ended 08-28 and 40 ended 08-31). The value is chosen by that rule from the frozen
  copy, recorded in `manifest.json`, and identical on every arm-seed. (With a
  252-trading-day label the last labelled row is ~1 year earlier, so the scored test
  window is roughly `[data_end − 2y, data_end − 1y]`.)
* **Code:** one git SHA for all six trains (recorded in `manifest.json`).
* Known residual: `inject_adopted_features` reads the FeatureStore's adopted equities
  features from PG; both arms run on the same day, which holds that set fixed in
  practice but not by construction (§5-f).

### 3.3 Seeds and order

`seeds = (42, 7, 101)`, K = 3 per arm, the k-th baseline seed paired with the k-th
treatment seed (`random_state` reaches LGBMRanker, the XGB estimators and
`BorutaSHAPSelector`; Boruta's shuffle stream still diverges when the treatment has
extra columns — §5-g). **Order is enforced by the driver:** all three baseline seeds
train first; `aa_report.json` (within-baseline pairwise ΔIC, the A/A null) is read;
only then is `--arms treatment` launched. `--arms treatment` refuses to run if any
baseline seed is missing.

Budget at the observed median (~38 min/train): ≈ 4 h for six trains; worst observed
pace (2 h 57 m on 08-15, at the weekly unit's 8 G MemoryMax) ≈ 18 h. Run under
`MemoryMax=16G` (host: 58 GB).

### 3.4 What is recorded per arm-seed

The trainer now persists `rank_ic_per_period.json` (period keys, per-date IC, per-date
cohort size, basis, `best_iteration`, `random_state`) and `test_predictions.parquet`
(ticker, date, pred, actual) beside the usual artifacts, and stamps `random_state` +
`best_iteration` into `metadata.json`. The driver writes `arm_manifest.json`
(config, timings, metrics) per arm-seed and `manifest.json` per run.

## §4 Decision rule — pinned values

Implemented verbatim in `paired_lever_trial.TrialThresholds` (`PINNED`) and pinned by
`tests/unit/domains/equities/test_paired_lever_trial.py`. Every statistic is rounded to
**4 decimals before comparison**.

**Statistics** (over the 50 shared-calendar test dates, per seed-pair k):

* `Δ_k = mean_t [ IC_t(treatment_k) − IC_t(baseline_k) ]` — paired per-date, unfloored.
* **`D = mean_k Δ_k`** — the primary statistic.
* `D_AA_max = max_{i<j} | mean_t [ IC_t(baseline_i) − IC_t(baseline_j) ] |` — the A/A
  null instrument: the largest no-effect difference on this exact panel and recipe.
* `S_T = mean_k rank_ic(treatment_k)`, `S_B = mean_k rank_ic(baseline_k)`.
* Reported, never gated: IR, hit rate, monotonicity, `best_iteration`, n features,
  n meta-features kept, per-seed Δ_k, per-date cohort sizes.

**Validity preconditions** (any failure ⇒ `INVALID`: no verdict, diagnose, re-run only
under a §8 amendment): every arm-seed has `basis = shared_calendar_cross_section` and
`n_periods = 50`; the scored date sets are identical across all six runs; per-date
cohort sizes differ on ≤ 5 of 50 dates within any seed-pair; no arm-seed has
`rank_ic > 0.1000` (ADR-028: a leak/defect signal, not a success); every treatment seed
kept ≥ 1 meta-feature column after Boruta; the seed sets are exactly `(42, 7, 101)`.

**Branches:**

| branch | rule (all conditions) |
|---|---|
| **KILL** | `D ≤ −0.0200` AND every `Δ_k < 0` AND `−D > D_AA_max` |
| **PROCEED** | `D ≥ +0.0200` AND every `Δ_k > 0` AND `D > D_AA_max` AND `S_T ≥ 0.0563` |
| **HOLD** | otherwise — pre-declared as the **modal** outcome |

The absolute bar is the strict ADR-028 gate bar **0.0563** (not the 0.95-ratio 0.0535
that `equities_gate.decide` applies to weekly candidates); IR 1.88 is reported, not
gated (no code gate applies an IR criterion either). KILL and PROCEED carry the same
evidentiary bar, mirrored: sign-consistency across seeds plus exceeding the A/A spread.

**The null, simulated once** (`paired_lever_trial.simulate_branches`; model: each
arm-seed's rank IC = μ_arm + ε, ε ~ N(0, sd_draw) i.i.d., K = 3; 40 000 draws; the
per-date structure collapses to its mean, which is exactly what `decide` compares).
`sd_draw` is the recipe's observed across-draw scatter (§2):

| sd_draw | μ_B | true Δ | P(KILL) | P(PROCEED) | P(PROCEED w/o S_T bar) | P(HOLD) |
|---|---|---|---|---|---|---|
| 0.030 | 0.006 | 0.00 | 0.043 | 0.001 | 0.044 | 0.956 |
| 0.030 | 0.020 | 0.00 | 0.043 | 0.006 | 0.044 | 0.951 |
| 0.041 | 0.020 | 0.00 | 0.045 | 0.016 | 0.046 | 0.940 |
| 0.030 | 0.020 | −0.04 | 0.341 | 0.000 | 0.001 | 0.659 |
| 0.030 | 0.020 | −0.08 | 0.771 | 0.000 | 0.000 | 0.229 |
| 0.030 | 0.020 | +0.02 | 0.008 | 0.069 | 0.151 | 0.923 |
| 0.030 | 0.020 | +0.04 | 0.001 | 0.279 | 0.343 | 0.720 |
| 0.030 | 0.020 | +0.06 | 0.000 | 0.559 | 0.576 | 0.441 |
| 0.030 | 0.020 | +0.08 | 0.000 | 0.768 | 0.770 | 0.232 |
| 0.041 | 0.020 | +0.06 | 0.001 | 0.372 | 0.388 | 0.627 |

Read: under no effect, each screen fires ≈ 4–5 % of the time and HOLD ≈ 94–96 %. A
true Δ of +0.02 — larger than the live gate's superiority margin (0.005) by 4× — is
detected as PROCEED only ~7 % of the time; the design reaches 50 % power at |Δ| ≈ 0.05–
0.06 (sd 0.03) or ≈ 0.07–0.08 (sd 0.041). **This is a screen for a gross effect in
either direction, not a measurement of a small one** — and that is the honest scope of
a 12-month test window whose 252-day labels overlap 247/252 between adjacent samples
(repo `effective_n_folds(50, 5, 252) ≈ 1.97`).

## §5 What this trial CANNOT establish (write-up must repeat these)

- **(a) Identification.** The baseline draws in §2 and the retired 0.158 were known
  when §4 was written. The thresholds are on the paired ΔIC (never observed) and the
  absolute bar is ADR-028's; still, this is a disclosure, not a proof of innocence.
- **(b) Power.** MDE ≈ 0.05–0.08 at K = 3. HOLD is the expected outcome even for a real
  Δ of ±0.02. A HOLD is "not distinguishable from noise at this design", not "no effect".
- **(c) The contrast is recipe-vs-recipe, not base + meta.** Boruta re-selects over the
  enlarged pool, so the treatment's base-feature set differs from the baseline's. A
  cleaner contrast (treatment restricted to the baseline's `feature_names.json` via
  `feature_allowlist_file`) is a different, non-deployable question; it may be added
  only by a §8 amendment as a secondary, reporting-only pair.
- **(d) Early stopping.** On the corrected basis the recipe stops at 2–16 trees; a
  ΔIC can be a `best_iteration` artifact. `best_iteration` is recorded per arm-seed and
  MUST be reported next to D; a fixed-iteration sensitivity pair is not pre-registered
  here (it changes the recipe) and may only be added by amendment.
- **(e) Dependence.** n_eff ≈ 2; no conventional significance, no i.i.d. or short-block
  bootstrap is reported; IR 1.88 over 50 correlated periods is ~t 2.3–2.6, not 13.
- **(f) Store drift.** The new baseline is a fresh draw on a store that has grown since
  08-02 (not a replication of 0.0563); a frozen copy fixes it WITHIN the trial only.
  The PG-injected adopted-feature set is held fixed by same-day execution, not by
  construction.
- **(g) Thread nondeterminism.** LightGBM `deterministic`/`num_threads` are unset and
  XGB runs `n_jobs=-1`; two same-seed runs may not be bit-identical. `D_AA_max` measures
  the combined seed + thread + Boruta floor; it is the null instrument, not a nuisance.
- **(h) Live skill.** Nothing here is out-of-sample in calendar time; only the live
  paired series (`shadow_ic_logger` → `live_confirmation`) can speak to that, and its
  clocks are long: first 63-day non-inferiority read ≈ 5–6 months after a shadow
  artifact's `trained_at`; 63-day superiority (n = 26) ≈ 9 months; the authoritative
  252-day bucket reaches n = 26 ≈ 18 months.

## §6 Launch protocol (gmk)

Weekday, after the 06:00 ET ingest finishes (~07:20) and before 23:30 ET; never Saturday
12:00–13:00 (weekly retrain) or Sunday 03:00–04:00 (DL-expert retrain — every trainer
run overwrites `data/equities/training_panel.parquet`). All paths under `/home/sibyl`
(gmk wipes `/tmp` on reboot; journald retains ~5 days). `--setenv` is never combined
with `--property=EnvironmentFile=` (EnvironmentFile silently wins); overrides are
exported inside the `bash -c` body after sourcing.

```bash
# 0. freeze the store + pick the end date (record both in the run log)
OUT=/home/sibyl/ab_meta_$(date -u +%Y%m%d); mkdir -p "$OUT"
cp -a /home/sibyl/sibyl/data/equities "$OUT/data_equities_frozen"
# END = latest date on which >=90% of price files carry a bar (see §3.2); compute from
# the frozen copy, e.g. with the driver's snapshot: python -c "..." → record.

# 1. baseline arms (A/A null first)
systemd-run --user --unit=sibyl-vs10-baseline --working-directory=/home/sibyl/sibyl \
  --setenv=PYTHONUNBUFFERED=1 --property=MemoryMax=16G \
  --description='VS-10 paired retrain: baseline arms' \
  bash -c "set -a; . /etc/sibyl/env; set +a; export SIBYL_REGISTRY_BACKEND=json; \
    /home/sibyl/sibyl/.venv/bin/python scripts/run_equities_paired_retrain.py \
      --out-root $OUT --data-end-date $END --data-dir $OUT/data_equities_frozen \
      --arms baseline 2>&1 | tee $OUT/baseline.log"

# 2. READ $OUT/aa_report.json (D_AA pairs, best_iteration, n features). Then, and only then:
systemd-run --user --unit=sibyl-vs10-treatment --working-directory=/home/sibyl/sibyl \
  --setenv=PYTHONUNBUFFERED=1 --property=MemoryMax=16G \
  --description='VS-10 paired retrain: treatment arms' \
  bash -c "set -a; . /etc/sibyl/env; set +a; export SIBYL_REGISTRY_BACKEND=json; \
    /home/sibyl/sibyl/.venv/bin/python scripts/run_equities_paired_retrain.py \
      --out-root $OUT --data-end-date $END --data-dir $OUT/data_equities_frozen \
      --arms treatment 2>&1 | tee $OUT/treatment.log"
# exit 0 = verdict written (KILL/HOLD/PROCEED); 2 = INVALID; 1 = a train raised.
```

`$OUT/verdict.json` is the artifact of record; copy it into the repo under
`docs/adjudications/vs10/` with the run's `manifest.json`.

## §7 What each branch licenses — and nothing more

| branch | recorded as | consequence |
|---|---|---|
| **INVALID** | no verdict row | diagnose the precondition; any re-run needs a §8 amendment stating what changed |
| **KILL** | `research_verdicts` FAIL, stage `paired_trial`, reason `use_meta_features_hurts_corrected_basis`, bar = §4 | the lever is closed on the corrected basis; `use_meta_features` default stays False as a supported conclusion (not merely a policy); `_add_meta_features` becomes a candidate for removal |
| **HOLD** | `research_verdicts` INSUFFICIENT, stage `paired_trial`, reason `use_meta_features_within_noise` | default stays False as a pending-retest policy; no further retrain of this lever without an amendment that changes the design (more seeds, a fixed-iteration pair, the allowlist contrast) |
| **PROCEED** | `research_verdicts` PASS, stage `paired_trial`, reason `use_meta_features_screen_cleared` | write a **promotion pre-registration** (a new document: which treatment artifact — pre-declared here as the seed with the median Δ_k — becomes `shadow_production`, the frozen incumbent `equities_v7` id+version, metric, `live_min_n 12` / `superiority_n 26` / `epsilon 0.01` / `margin 0.005`), insert the `promotion_trial_registry` row (a manual `sibyl model promote --to-status shadow_production` never pre-registers), and repair `sibyl-autopilot-shadow-ic-log` so a shadow that writes 0 points with score errors exits 2 — **never promote, never touch `live_gate_mode`, never re-resolve the incumbent** |

Every branch is also recorded in `docs/SESSION_LOG.md`, `WORKLOG.md` (week of the run)
and TODOS VS-10.

## §8 Amendments (forward-only, dated, panel-reviewed PRs; §§1–7 are never edited)

*(none)*

---

### Appendix — citations quarantined by the filing PR

`CLAUDE.md` (shadow bullet + Stats), `README.md` Stats row, `models/README.md`,
`models/CLEANUP_POLICY.md`, `docs/SESSION_LOG.md` header, `docs/ROADMAP.md`,
`src/sibyl/domains/equities/README.md`, `challenger_trainer.py` docstring,
`.serena/project.yml`, `.serena/memories/core/project_overview.md`,
`docs/audits/equities_v8_levers_forensic.md` (banner + the merge-conflict markers
committed since 2026-05-31 resolved), `docs/llms_index.json` + regenerated
`docs/llms.txt`, ADR-002 / ADR-026 status notes, the obsolete
`docs/runbooks/equities_v9_metafeats_soak.md`, the 2026-06-15 roadmap spec,
`festina/__init__.py` weight comment, two paper-config comments,
`docs/festina/weight-tuning-methodology.md`, `docs/runbooks/candidate-backtest-ci.md`.
Grep anchor: `label VOID`. Deliberately NOT touched: the LOCKED
`docs/preregistration/2026-08-07-rsi-kernel-v1.1.md` (mentions the id as a
then-current shadow), dated audits/changelogs (provenance), and the live
`src/sibyl/research/tournament.py` 0.139 baseline + `equities_revalidate.py` 0.08 HALT
(separate ADR-028 follow-ups, TODOS VS-14 / VS-15).
