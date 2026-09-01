# Pre-registration — Equities `use_meta_features` paired retrain (VS-10)

**Filed:** 2026-09-01, in the PR that (a) voids the dangling
`equities_v8_use_meta_features_2026-05-31` shadow label in every document that cited
it, (b) adds the per-period-IC sidecars, the `random_state` / `lgbm_deterministic` /
`use_early_stopping` knobs and the provenance lists the trainer needs to make a paired
design computable and auditable, and (c) commits the decision module
(`src/sibyl/domains/equities/paired_lever_trial.py`) and the driver
(`scripts/run_equities_paired_retrain.py`) — i.e. provably **before any arm of this
trial has been trained**. No corrected-basis measurement of the `use_meta_features`
recipe exists anywhere as of this filing (§2 lists every number that does).

**Status:** LOCKED at the merge of the PR that introduced this file (the squash commit
on `main` is the lock stamp; `git log --follow` on this path is the audit trail).
After the lock, §§1–7 change **only** via dated, forward-only amendments appended in
§8. The treatment arm MUST NOT be launched before the lock.

**Attestation (identification):** the §4 values were drafted on 2026-09-01. The only
corrected-basis equities numbers the author had observed were the five weekly
aggregates and the gate-bar run listed in §2, plus the retired 0.158. **No arm-seed of
this trial — including smoke tests of the new driver — has been trained on any store;
seeds 7 and 101 have never been trained on the corrected basis; no paired ΔIC between
the two recipes has ever been computed.** A second panel review (F12, seven legs; raw
legs in `.claude/handoff/2026-09-01/vs10_panel_F12_raw.md`) attacked the first draft of
this document before the lock; its disposition is Appendix B.

**Authority / lineage:** ADR-028 (2026-08-04, PR #1644 — the shared-calendar
rebaseline and the gate bar 0.0563 / IR 1.88, fixed a month before this trial was
designed); the equities model version policy in `CLAUDE.md`; TODOS VS-10; the
2026-09-01 strategy panel (F11, 6/7 legs first-ranked this work: "pre-specify
kill/proceed thresholds BEFORE recomputing … if it clears, write the promotion pre-reg —
do not promote"). The A8 lesson governs identification: rails are filed at a pinned SHA
before the data can argue back, and every number the author had seen is disclosed.

---

## §0 The finding this document replaces the plan with

The task as posed was "re-score the v8 shadow on the ADR-028 basis". **That cannot be
done.** On 2026-09-01 the registry row `equities_v8_use_meta_features_2026-05-31`
(status `shadow_production`, registered IC 0.158 / IR 1.221 / PBO 0.0) was found to be
a **dangling label**:

| fact | evidence |
|---|---|
| Metrics are on the RETIRED per-ticker-phase basis | `n_periods=148` (the broken basis's signature; corrected-basis runs score ~50), trained 2026-05-31, two months before ADR-028 |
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

The only admissible answer to the question that remains — *does the `use_meta_features`
RECIPE add skill over the v7 recipe on the honest basis?* — is the paired retrain below.

## §1 Hypothesis and what is being pre-registered

**H1 (recipe-level):** on shared-calendar cross-sections
(`SAMPLING_BASIS = shared_calendar_cross_section`), the v7 recipe with
`use_meta_features=True` — Boruta re-selecting over the enlarged pool, exactly as it
would deploy — ranks the 252-day forward label better than the identical recipe without
it, by a margin the pipeline's own seed noise cannot produce.

The object under test is the **deployable recipe variant**, not the marginal value of
the meta columns holding the base features fixed (§5-c). Every conclusion this
document licenses is phrased at recipe level ("the reselected meta-enabled recipe
under-/out-performed on this frozen panel"), never as "meta features hurt/help".

Pre-registered here: the two arms and their exact configs (§3.1), the frozen panel and
run protocol (§3.2–3.4), the feasibility gate and the decision rails with pinned values
(§4), the validity preconditions (§4), the toy-model sensitivity (§4), what each branch
licenses (§7), and what this design cannot establish (§5).

## §2 Frozen prior evidence — every number known when §4 was written

Disclosed so a reader can judge identification. The paired statistics in §4 have never
been observed; the absolute bar is ADR-028's standing promotion bar; the rails are
stated with their derivation.

| item | value | basis / provenance |
|---|---|---|
| v7 deployed artifact, re-scored | rank IC **0.0474** / IR 1.331 / 50 periods × 431 names | ADR-028, 2026-08-04 (`/tmp/rescore_v7.py`, now committed as `scripts/rescore_equities_artifact.py`) — REPORTING only |
| **Gate bar** (v7 recipe retrained, corrected basis) | rank IC **0.0563** / IR 1.88 / hit 0.98 / 113 of 546 features / 13 trees | gmk `/home/sibyl/ab_sharedcal/model_out`, trained 2026-08-02T22:50Z on the IEX store with the pre-merge shared-calendar trainer; fixed as THE promotion bar for every equities challenger by ADR-028 (`models/equities_v7/metadata.json:gate_bar_rank_ic`, PR #1644, 2026-08-04). It is also the largest of the five recipe draws below — ADR-028 chose it deliberately ("a bar that is too low promotes worse models just as surely") |
| Weekly retrains of the SAME recipe, corrected basis, IEX store | 08-08 **−0.0503**; 08-15 **−0.0173** (IR −0.47, 3 trees); 08-22 **+0.0256** (IR 0.69, 16 trees); 08-29 **+0.0144** (IR 0.28, 2 trees) | `models/equities_v9_2026MMDD/metadata.json` on gmk, all `n_periods 50`, all REJECT vs the bar; Boruta sets differ run-to-run (Jaccard 0.87–0.92 vs the gate-bar set); each is also a different data end-date |
| Same recipe on the SIP re-ingest | −0.0438 (IR −1.51) | `models/equities_v9_20260802` — the ADR-028 "inversion" run; store pinned back to IEX since |
| Across-draw scatter of the recipe | sd ≈ **0.030** (gate bar + 08-15/22/29) to **0.041** (adding 08-08); mean ≈ +0.006 to +0.020 | seed was pinned at 42 for all of them → this scatter is store drift + Boruta reselection + early stopping across DIFFERENT data, not seed noise; the within-trial seed scatter on ONE frozen store is unknown and is what the feasibility gate measures |
| The retired shadow row | 0.158 / IR 1.221 / PBO 0.0 (0 splits) / 147 features / 148 periods | per-ticker-phase basis; non-recipe config; artifact lost (§0) |
| Plausible band for a good 252d ranker on ~440 US names | 0.02–0.06; 0.12–0.14 "guilty on sight" | ADR-028's panel |
| Live-gate thresholds a PROCEED would inherit | `live_min_n 12`, `live_superiority_n 26`, `epsilon 0.01`, `margin 0.005` (rank-IC units), 63d + 252d buckets | `configs/autopilot.toml [domains.equities]`, `shadow_ic_logger.py` |

**Derivation of the rails, stated plainly:** `±0.0200` is the bottom of ADR-028's
plausible band and roughly half the observed across-draw scatter — chosen as the
smallest recipe-level effect worth acting on, after seeing that scatter. It was NOT
derived from any paired quantity (none existed) and it is the same rail for KILL and
PROCEED. The feasibility gate (§4) is what makes a ±0.02 rail meaningful: it is applied
in units of the rail, so its value follows from the rail, not from the data.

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
| `data_end_date` | derived (§3.2) | same | pins calendar, split boundaries and test dates |
| `data_dir` | frozen copy (§3.2) | same | the store cannot move between arms |
| `random_state` | seed k | seed k | paired by seed (§3.3) |
| `lgbm_deterministic` | **True** (execution pin) | same | LightGBM `deterministic` + `force_row_wise`: a same-seed re-run is not a fresh draw. Production runs unpinned; this is a disclosed execution-detail deviation that changes float summation order, not the model |

Everything else is a default — in particular `sample_weight_halflife_days=90`,
`compute_pbo=False`, `residualize_target=False`, `rank_normalize=False`, `nan_threshold
0.5`, `n_estimators 500`, `early_stopping_rounds 50`, `use_early_stopping True`, the v7
`xgb_params`. The FULL config is a literal (`FROZEN_BASELINE_CONFIG`) the driver
asserts before every train: a dataclass-default drift refuses to run instead of
silently changing the locked trial (the 0.158 shadow was exactly a preset drifting two
fields). The driver never uses `v8_alpha_preset` or `--preset v8` and never calls
`_auto_register_model`. `tests/unit/scripts/test_run_equities_paired_retrain.py` pins
the baseline to the gate-bar artifact's recorded fields, pins that the treatment
differs in exactly `{output_dir, use_meta_features}`, and pins that the frozen literal
covers every dataclass field.

The treatment as it actually executes: `_add_meta_features` computes, for the 30
highest-**raw-variance** training columns (scale-dependent, chosen on the train split
only — no test/val leak), three derived columns each — `_zscore` (252-**sample**
rolling z), `_trend` (percent change vs 63 samples back, not a slope), `_instability`
(252-sample rolling std) — with windows counted in sampled rows (one per 5 trading
days, so ≈5 years and ≈315 trading days respectively). The rolling windows run over the
per-ticker series in chronological order across the concatenated splits and are
backward-looking, so a test row's meta value uses only earlier rows (causal; no
future leak; the exact column names are recorded in `metadata.json:meta_feature_columns`).
Then NaN-pruning and Boruta run over base ∪ meta. Under the recipe's ~51 train rows per
ticker the `_trend` family is expected to be ~100 % NaN in train and pruned; the
effective treatment is therefore **z-score + instability of the 30 highest-variance
features, re-selected by Boruta**. Because Boruta re-selects over the enlarged pool,
treatment ≠ baseline + meta (§5-c); the per-seed Jaccard of the base-feature sets is
reported.

### 3.2 The frozen panel (enforced in code, not by convention)

* **Store:** a frozen copy of `data/equities` taken on the launch day after the 06:00 ET
  ingest has finished (~07:20 ET), placed under the trial root and passed as
  `--data-dir`. The driver REFUSES the live `data/equities` without an explicit flag.
  `manifest.json` records a byte-level sha256 of every price parquet (a same-shape,
  different-prices store cannot pass), the max-date histogram, and the env pins
  (`SIBYL_EQUITY_PRICE_FEED=iex` — the production basis; the SIP store is unfit per
  the 2026-08-06 closeout).
* **`data_end_date`:** DERIVED by the driver from the frozen copy as the latest
  calendar date on which ≥ 90 % of price files carry a bar (`COVERAGE_FRAC = 0.90`; the
  store is heterogeneous — on 2026-09-01, 400/455 files ended 08-28 and 40 ended
  08-31). A value supplied on the command line must MATCH the derived one or the
  driver refuses. 90 % was chosen after seeing that histogram: it is the level that
  excludes the handful of late-listed/late-ingested names without pushing the panel
  back to a stale date; the value is recorded and identical on every arm-seed. (With a
  252-trading-day label the last labelled row is ~1 year earlier, so the scored test
  window is roughly `[data_end − 2y, data_end − 1y]` — §5-h.)
* **Code:** one git SHA for every train, with a dirty-tree flag and a diff hash in the
  manifest (an uncommitted change cannot hide behind HEAD).
* **PG dependency:** `inject_adopted_features` reads the FeatureStore's adopted
  equities features from PG at train time. Each artifact records the injected list in
  `metadata.json:injected_adopted_features`; the trial is INVALID if it differs between
  any two runs. Detected, not frozen (§5-f).
* **Manifest immutability:** `manifest.json` is created with exclusive `open(…, "x")`
  and never overwritten; every later invocation must match its store hash, derived end
  date, seeds and every arm-seed config hash, or it refuses. `--amendment <id>` records
  a deviation (`manifest_amendments.json`) instead of hiding it.

### 3.3 Seeds, attempts, order

`seeds = (42, 7, 101)`, K = 3 per arm, the k-th baseline seed paired with the k-th
treatment seed (`random_state` reaches LGBMRanker, the XGB estimators and
`BorutaSHAPSelector`; Boruta still consumes its RNG stream differently when the
treatment has extra columns — §5-g). Every train appends to `attempts.jsonl`
(timestamps, config hash, manifest id, artifact hashes, outcome). **The FIRST completed
attempt per arm-seed binds**; the driver skips a bound arm-seed and refuses a stale one;
a re-train (including after a crash or OOM) is possible only under `--amendment <id>`,
which is recorded. `--force` does not exist.

**Order is mechanical, not an operator judgment:** the driver trains all three baseline
seeds, writes `aa_report.json`, applies the feasibility gate (§4) and only then trains
the treatment seeds — in ONE invocation. The operator reads `aa_report.json` for
information; nothing they read there can change what runs next.

Budget at the observed median (~38 min/train): ≈ 4 h for six trains; worst observed
pace (2 h 57 m on 08-15, at the weekly unit's 8 G MemoryMax) ≈ 18 h. Run under
`MemoryMax=16G` (host: 58 GB).

### 3.4 What is recorded per arm-seed

The trainer persists `rank_ic_per_period.json` (period keys, per-date IC, per-date
cohort size, basis, `best_iteration`, `random_state`) and `test_predictions.parquet`
(ticker, date, pred, actual) beside the usual artifacts — both tmp-then-rename — and
stamps `random_state`, `best_iteration`, `use_early_stopping`, `lgbm_deterministic`,
`meta_feature_columns` and `injected_adopted_features` into `metadata.json`. The
driver writes `arm_manifest.json` (config, config hash, manifest id, timings, artifact
sha256s) per arm-seed. All four sidecar/metadata files are REQUIRED for scoring; the
per-date TICKER cohorts are read from the predictions parquet.

### 3.5 Reporting-only sensitivity phase (early stopping)

After the primary verdict, `--arms sensitivity` retrains each seed-pair with
`use_early_stopping=False` and `n_estimators` fixed to the LARGER of the pair's
`best_iteration` values (six more trains), and writes `sensitivity_report.json` with
`D_fixed`, per-seed deltas, `S_T_fixed` and the branch the primary rails WOULD have
returned. It never changes `verdict.json`. It exists because on the corrected basis the
recipe stops at 2–16 trees and a ΔIC can be a stopping-time artifact (§5-d); a
primary PROCEED whose sensitivity pair reads HOLD or KILL must be reported with that
disagreement in the promotion pre-registration.

## §4 Decision rule — pinned values

Implemented verbatim in `paired_lever_trial.TrialThresholds` (`PINNED`) and pinned by
`tests/unit/domains/equities/test_paired_lever_trial.py`. Every statistic is rounded to
**4 decimals, round-half-even, BEFORE comparison**; the unrounded value is published
beside it in `verdict.json`.

**Statistics** (over the shared-calendar test dates, per seed-pair k):

* `Δ_k = mean_t [ IC_t(treatment_k) − IC_t(baseline_k) ]` — paired per-date, unfloored.
* **`D = mean_k Δ_k`** — the primary statistic.
* `S_T = mean_k rank_ic(treatment_k)`, `S_B = mean_k rank_ic(baseline_k)`.
* `sd_AA = sd(rank_ic over the baseline seeds, ddof = 1)`;
  **`noise_floor = sd_AA × √(2/K)`** — the null sd of D implied by the pipeline's own
  seed scatter.
* Reported, never gated: `D_AA_max` and every baseline pair, every treatment pair, IR,
  hit rate, monotonicity, `best_iteration` per arm-seed, n features, n meta columns
  kept per treatment seed, per-seed base-feature Jaccard, per-date cohort sizes,
  `REPORTED_GATE_BAR_IR = 1.88`.

**Validity preconditions** (any failure ⇒ `INVALID`: no verdict; the reasons are
recorded in `verdict.json`; re-run only under a §8 amendment that says what changed):

| check | value |
|---|---|
| identity | every artifact's `metadata.random_state` equals its slot seed; `metrics.use_meta_features` is False for baseline / True for treatment; a baseline carries 0 meta columns; seed sets are exactly `(42, 7, 101)` per arm; no duplicate seeds; no run loaded into the wrong arm |
| basis | `metrics.basis` AND the series' `basis` both equal `shared_calendar_cross_section` |
| values | aggregate metrics and every per-date IC finite; `n_periods ∈ [45, 55]`; series length = `n_periods`; no duplicate period keys; `|rank_ic − mean(series)| ≤ 0.0001` |
| pairing | identical scored-date SETS across all six runs; identical per-date TICKER cohorts (from the predictions) across all six runs — zero tolerance; identical `injected_adopted_features` across all six runs |
| leak tripwire | `|rank_ic| ≤ 0.1200` for every run (ADR-028's guilty-on-sight band edge, symmetric: an inverted-label defect is as suspicious as a leak). Tripping it licenses a mandatory leakage audit whose outcome is filed as an amendment; it is never a silent do-over |
| **feasibility** | **`noise_floor ≤ 0.0100`** (half the rail). Applied by the driver after the baseline arms and BEFORE any treatment compute, and re-applied at scoring. A pipeline whose baseline seeds scatter more than that cannot be screened at ±0.02: the trial stops as INVALID and the remedy is an amendment (more seeds, a wider rail, further determinism pins) — never a re-roll |

**Branches** (for a valid trial):

| branch | rule (all conditions) |
|---|---|
| **KILL** | `D ≤ −0.0200` AND every `Δ_k < 0` |
| **PROCEED** | `D ≥ +0.0200` AND every `Δ_k > 0` AND `S_T ≥ 0.0563` |
| **HOLD** | otherwise — pre-declared the **modal** outcome — including the degenerate case in which Boruta kept 0 meta columns in any treatment seed (the treatment is then the baseline recipe under a different selection draw; ΔIC is selection noise, and HOLD is recorded with that reason, not as a verdict on the lever) |

The absolute bar is the strict ADR-028 gate bar **0.0563** (not the 0.95-ratio 0.0535
that `equities_gate.decide` applies to weekly candidates). **The two decisive branches
are deliberately asymmetric:** KILL needs only the paired evidence (closing a
default-OFF lever is cheap and reversible by amendment); PROCEED additionally needs
the treatment to clear the standing promotion bar, because what it licenses is a
shadow trial. On the positive side the bar, not the paired rail, is what guards
against a false PROCEED for a recipe whose mean sits at 0.006–0.02 — a +0.03 lift from
there is a HOLD by design. IR is reported, never gated (no code gate applies an IR
criterion either).

**Toy-model sensitivity, simulated once through the exact classification path**
(`paired_lever_trial.simulate_branches`, `n_sims = 40 000`, `seed = 0`; model: each
arm-seed's aggregate rank IC = μ_arm + ε, `(ε_b, ε_t)` bivariate normal per seed-pair
with sd `sd_draw` and within-pair correlation ρ, i.i.d. across seeds; the per-date
structure collapsed to its mean, which is exactly what `classify` compares; the
feasibility gate and the leak tripwire applied per draw). **This is a sensitivity of a
stylised model, not the Type-I rate of the real procedure**: it omits the 252-day
label overlap (n_eff ≈ 2 — §5-e), common date shocks, Boruta/early-stopping
non-normality, and it takes `sd_draw` as the WITHIN-TRIAL seed scatter, which is
unknown until the baseline arms run (the weekly 0.03–0.04 is an upper bound that
contains store drift). Rates conditional on the trial being valid, ρ = 0 unless noted:

| sd_draw | μ_B | true Δ | P(INVALID noise) | P(INVALID leak) | KILL \| valid | PROCEED \| valid | PROCEED w/o bar \| valid | HOLD \| valid |
|---|---|---|---|---|---|---|---|---|
| 0.005 | 0.020 | 0.00 | 0.003 | 0.000 | 0.000 | 0.000 | 0.000 | 1.000 |
| 0.010 | 0.020 | 0.00 | 0.220 | 0.000 | 0.006 | 0.000 | 0.007 | 0.994 |
| 0.0125 | 0.020 | 0.00 | 0.378 | 0.000 | 0.021 | 0.000 | 0.024 | 0.979 |
| 0.020 | 0.020 | 0.00 | 0.688 | 0.000 | 0.087 | 0.001 | 0.086 | 0.912 |
| 0.030 | 0.020 | 0.00 | 0.848 | 0.000 | 0.138 | 0.014 | 0.143 | 0.849 |
| 0.030 | 0.020 | 0.00 (ρ = 0.5) | 0.848 | 0.000 | 0.090 | 0.007 | 0.088 | 0.903 |
| 0.030 | 0.0563 | 0.00 | 0.848 | 0.007 | 0.144 | 0.121 | 0.135 | 0.735 |
| 0.010 | 0.020 | −0.04 | 0.220 | 0.000 | 0.991 | 0.000 | 0.000 | 0.009 |
| 0.010 | 0.020 | −0.02 | 0.220 | 0.000 | 0.489 | 0.000 | 0.000 | 0.511 |
| 0.010 | 0.020 | +0.02 | 0.220 | 0.000 | 0.000 | 0.002 | 0.491 | 0.998 |
| 0.010 | 0.020 | +0.04 | 0.220 | 0.000 | 0.000 | 0.741 | 0.992 | 0.259 |
| 0.010 | 0.0474 | +0.03 | 0.220 | 0.000 | 0.000 | 0.882 | 0.882 | 0.118 |
| 0.010 | 0.0474 | +0.06 | 0.220 | 0.221 | 0.000 | 1.000 | 1.000 | 0.000 |
| 0.010 | 0.0563 | +0.06 | 0.220 | 0.572 | 0.000 | 1.000 | 1.000 | 0.000 |

Read: (i) the feasibility gate is the design's real control — at the weekly scatter
(0.03) 85 % of trials stop before treatment, at 0.01 22 % do; (ii) conditional on a
FEASIBLE trial with true seed-sd ≤ 0.0125, a false KILL or a false paired PROCEED
fires ≤ 2.4 %; (iii) **a trial that passes the gate despite a true sd of 0.02–0.03 did
so by an unluckily low sample sd, and its conditional false-decisive rates rise to
9–14 %** — the amendment that follows a HOLD must re-examine `sd_AA` against `D_AA_max`
and the treatment-pair scatter before any re-design; (iv) a true recipe effect of
±0.04 is read ~75–99 % of the time when feasible; ±0.02 sits on the rail (≈ 50 %); (v)
on the positive side the leak tripwire caps what can be certified: a treatment mean
near 0.10–0.12 trips it often (22–57 % at μ_T ≈ 0.11) — such a result is not a PROCEED,
it is an audit; (vi) with the recipe at μ_B ≈ 0.02 the absolute bar, not the paired
rail, decides PROCEED (compare the two PROCEED columns at Δ = +0.02/+0.04).

## §5 What this trial CANNOT establish (the write-up must repeat these)

- **(a) Identification.** The baseline draws in §2 and the retired 0.158 were known
  when the rails were set (derivation stated in §2). The paired statistics have never
  been observed; the absolute bar is ADR-028's, fixed on 2026-08-04. This is a
  prospective decision protocol written after related baseline evidence — disclosure,
  not innocence.
- **(b) Power.** At the feasible seed scatter (≤ 0.0125) the design reads a recipe
  effect of ±0.04 reliably, ±0.02 as a coin flip, and nothing smaller. HOLD is the
  expected outcome for a real Δ of ±0.02; a HOLD means "not distinguishable from the
  pipeline's own noise at this design", not "no effect".
- **(c) The contrast is recipe-vs-recipe, not base + meta.** Boruta re-selects over the
  enlarged pool, so the treatment's base-feature set differs from the baseline's
  (per-seed Jaccard is reported). A KILL or PROCEED is a statement about the reselected
  meta-enabled RECIPE on this panel. A cleaner allowlist contrast (treatment restricted to
  the baseline's `feature_names.json`) is a different, non-deployable question; it may be
  added only by a §8 amendment, as reporting-only.
- **(d) Early stopping.** The recipe stops at 2–16 trees; a ΔIC can be a
  `best_iteration` artifact. `best_iteration` is recorded per arm-seed and reported next
  to D; the §3.5 fixed-iteration sensitivity pair is reporting-only and cannot change
  the verdict, but a disagreement between it and the primary must travel with any
  PROCEED.
- **(e) Dependence.** With a 12-month window of 252-day labels on a 5-day step,
  `effective_n_folds(50, 5, 252) ≈ 1.97`: no conventional significance, no i.i.d. or
  short-block bootstrap is reported; IR 1.88 over 50 correlated periods is ≈ t 2.3–2.6,
  not 13.
- **(f) Store drift.** The new baseline is a fresh draw on a store that has grown since
  08-02 (not a replication of 0.0563); a frozen copy fixes it WITHIN the trial only. The
  PG-injected adopted-feature set is detected (INVALID on change), not frozen by
  construction.
- **(g) Residual nondeterminism.** LightGBM is pinned deterministic; Boruta's shadow
  shuffles still consume the RNG differently when the treatment has extra columns, and
  the XGB estimators inside Boruta run multi-threaded. `sd_AA` measures whatever
  remains; it is the feasibility instrument, not a nuisance to be tuned away.
- **(h) Live skill.** Nothing here is out-of-sample in calendar time — the scored window
  is ≈ 1–2 years before `data_end_date` (§3.2). Only the live paired series
  (`shadow_ic_logger` → `live_confirmation`) can speak to it, and its clocks are long:
  first 63-day non-inferiority read ≈ 5–6 months after a shadow artifact's
  `trained_at`; 63-day superiority (n = 26) ≈ 9 months; the authoritative 252-day bucket
  reaches n = 26 ≈ 18 months. A PROCEED is permission to start that clock, nothing more.

## §6 Launch protocol (gmk)

Weekday, after the 06:00 ET ingest finishes (~07:20) and before 23:30 ET; never Saturday
12:00–13:00 (weekly retrain) or Sunday 03:00–04:00 (DL-expert retrain — every trainer
run overwrites `data/equities/training_panel.parquet`). All paths under `/home/sibyl`.
`--setenv` is never combined with `--property=EnvironmentFile=` (EnvironmentFile
silently wins); overrides are exported inside the `bash -c` body after sourcing.

```bash
# 0. freeze the store (the driver derives data_end_date from this copy and records it)
OUT=/home/sibyl/ab_meta_$(date -u +%Y%m%d); mkdir -p "$OUT"
cp -a /home/sibyl/sibyl/data/equities "$OUT/data_equities_frozen"

# 1. the trial — one invocation: baseline arms → feasibility gate → treatment arms → verdict
systemd-run --user --unit=sibyl-vs10-trial --working-directory=/home/sibyl/sibyl \
  --setenv=PYTHONUNBUFFERED=1 --property=MemoryMax=16G \
  --description='VS-10 paired retrain (baseline → gate → treatment)' \
  bash -c "set -a; . /etc/sibyl/env; set +a; export SIBYL_REGISTRY_BACKEND=json; \
    /home/sibyl/sibyl/.venv/bin/python scripts/run_equities_paired_retrain.py \
      --out-root $OUT --data-dir $OUT/data_equities_frozen \
      --arms baseline,treatment 2>&1 | tee $OUT/trial.log"
# exit 0 = verdict written (KILL/HOLD/PROCEED); 2 = INVALID (feasibility, tripwire,
# identity/cohort); 1 = refusal or a train raised; 3 = incomplete.

# 2. reporting-only sensitivity pair (after a verdict exists)
systemd-run --user --unit=sibyl-vs10-sensitivity --working-directory=/home/sibyl/sibyl \
  --setenv=PYTHONUNBUFFERED=1 --property=MemoryMax=16G \
  bash -c "set -a; . /etc/sibyl/env; set +a; export SIBYL_REGISTRY_BACKEND=json; \
    /home/sibyl/sibyl/.venv/bin/python scripts/run_equities_paired_retrain.py \
      --out-root $OUT --data-dir $OUT/data_equities_frozen \
      --arms sensitivity 2>&1 | tee $OUT/sensitivity.log"
```

`$OUT/verdict.json` (with `manifest_id` and every artifact's sha256) is the artifact of
record; copy it, `manifest.json`, `aa_report.json`, `attempts.jsonl` and
`sensitivity_report.json` into the repo under `docs/adjudications/vs10/`.

## §7 What each branch licenses — and nothing more

| branch | recorded as | consequence |
|---|---|---|
| **INVALID** | no verdict row; the reasons + `aa_report.json` filed under `docs/adjudications/vs10/` | a §8 amendment stating what changed before any re-run (feasibility: more seeds / a wider rail / further determinism pins; tripwire: the leakage audit's finding; identity/cohort: the pipeline defect fixed). Every attempt stays on disk and in `attempts.jsonl` |
| **KILL** | `research_verdicts` FAIL, stage `paired_trial`, reason `meta_recipe_underperformed_frozen_panel`, bar = §4 | the meta-enabled recipe is closed **on this frozen panel** as a pre-declared operational policy; `use_meta_features` default stays False; no new calendar evidence is claimed. Reopening needs new independent calendar evidence via amendment |
| **HOLD** | `research_verdicts` INSUFFICIENT, stage `paired_trial`, reason `meta_recipe_within_pipeline_noise` (or `_degenerate_no_meta_kept`) | default stays False as a pending-retest policy; no further retrain of this lever without an amendment that changes the design (more seeds, the allowlist contrast, a fixed-iteration primary) |
| **PROCEED** | `research_verdicts` PASS, stage `paired_trial`, reason `meta_recipe_screen_cleared_frozen_panel` | write a **promotion pre-registration** (a NEW document, template fixed here: the shadow artifact is a **FRESH train of the treatment recipe at seed 42 on the then-current store by the weekly recipe path** — never one of this trial's six artifacts, whose test scores were used to select them; the frozen incumbent `equities_v7` id + version; metric EQUITIES_COMPOSITE; `live_min_n 12` / `superiority_n 26` / `epsilon 0.01` / `margin 0.005`; the 63d bucket interim, the 252d bucket authoritative); insert the `promotion_trial_registry` row (a manual `sibyl model promote --to-status shadow_production` never pre-registers). **Prerequisite, not consequence:** the shadow-ic-log / canary blind spots (TODOS VS-16) must be closed BEFORE the promotion pre-registration is filed — a research verdict does not license a live-system change. **Never promote, never touch `live_gate_mode`, never re-resolve the incumbent.** |

Every branch is also recorded in `docs/SESSION_LOG.md`, `WORKLOG.md` (week of the run)
and TODOS VS-10, together with the §3.5 sensitivity reading.

## §8 Amendments (forward-only, dated, panel-reviewed PRs; §§1–7 are never edited)

*(none)*

---

### Appendix A — citations quarantined by the filing PR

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

### Appendix B — panel F12 disposition (before lock)

Seven external legs reviewed the first draft of this document with its decision code
and the trainer diff (raw legs: `.claude/handoff/2026-09-01/vs10_panel_F12_raw.md`).

Adopted (design changed): the "D must exceed the within-baseline A/A range" guard was
retired — a range of three draws is not commensurate with a mean of three paired
differences, and at K = 3 one noisy seed made both decisive branches unreachable while
a lucky one made the guard vacuous (OpenAI 6, Grok H1, DeepSeek 2, GLM C2, Mistral 2,
Kimi H1) — replaced by the FEASIBILITY gate in units of the rail; the 0.10 ceiling was
outcome-dependent censoring that silently capped positive-side power and was absent
from the simulation (OpenAI 1, Kimi C2) — replaced by the symmetric 0.12 tripwire with
a mandatory audit, and INVALID is now simulated; artifacts were not bound to attempts,
seeds or configs and `--force` opened a re-roll channel (OpenAI 2/5, Grok C2, Kimi C3)
— immutable manifest, attempts log, identity validation, `--force` removed; the store
hash was shape-not-content and the end-date rule lived only in prose (OpenAI 3, Grok
H5, DeepSeek 7, Kimi M1) — byte hashes, derived end date, live store refused; cohort
pairing checked counts not tickers (OpenAI 4) — ticker-set equality from the
predictions, zero tolerance; NaN aggregates fell through to HOLD (GLM C3, Kimi M4) —
finiteness and aggregate/series consistency are INVALID; the simulator did not
implement the decision path and the prose misread its own table (all legs) — one
`classify` path, INVALID counted, ρ parameter, μ_B rows at 0.0474/0.0563, the
asymmetry stated as a choice; the median-Δ shadow artifact was gameable (OpenAI 9,
Grok H7, GLM M9) — PROCEED now licenses a fresh recipe artifact judged by live
confirmation only; zero-meta-kept was an INVALID do-over (OpenAI 8, Kimi M3) — now a
pre-declared HOLD; the KILL/PROCEED registry reason codes over-claimed a
feature-level conclusion (OpenAI 10, Grok H2) — renamed to recipe level, "supported
conclusion" replaced by "operational policy on this frozen panel"; early stopping had
no control beyond reporting (all legs) — the §3.5 reporting-only fixed-iteration pair;
LightGBM determinism was unpinned (Grok M4, Mistral 9) — pinned and disclosed;
"repair shadow-ic-log" was licensed by a research verdict (GLM M8) — now a
prerequisite; `min_seeds` and `gate_bar_rank_ic_ir` sat in the thresholds dataclass
(Grok, GLM M2/M3) — removed / moved to a reporting constant; `n_periods = 50` exactly
risked an INVALID after hours of compute (DeepSeek 15) — a 45–55 band with identical
date sets.

Refuted (artifacts of the abbreviated review payload, verified against source): the
`NameError` on `failed`, the `dict + dict` `TypeError`, and the unclosed
`json.dump(open(…))` handle (Gemini 1–3, Grok C3, DeepSeek 1, GLM H4, Kimi C1) — the
real code defines `failed`, uses `stats.update`, and `with open`; "best_iteration not
in the verdict" (Kimi) — it is in `_descriptives`; "`_period_key` shifts NY-session
dates" (Grok H6) — the panel dates are midnight UTC.

Declined with reasons: replacing the 0.0563 bar with a "blind" constant (Mistral 1,
GLM C1) — the bar is ADR-028's standing promotion bar for every equities challenger,
fixed on 2026-08-04, and the F11 panel's own instruction; its role and its asymmetry
are now stated explicitly and the μ_B sensitivity rows show what it does; increasing K
to 5 (Mistral 2) — with the range guard gone the case for K = 5 is only power, and 10
trains at the worst observed pace is 30 h; an amendment may raise K after the first
feasibility reading.
