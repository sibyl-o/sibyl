# Equities v8 Alpha Lever Validation — Forensic Result (2026-05-02)

> ⚠ **2026-09-01 (ADR-028 / VS-10):** ALL numbers in this document are on the per-ticker-phase basis ADR-028 (2026-08-04) invalidated; the +21.6% / +13.9% meta-feature lifts and the 0.158 shadow table are NOT supported conclusions. The 2026-05-31 shadow it promoted is label VOID (2026-09-01; artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`). Corrected-basis retest: the pre-registration linked there.

## Summary

The v8 alpha levers (`residualize_target`, `rank_normalize`, `use_meta_features`)
were retrained against the v7 baseline on 2026-05-02 and **degraded all three
primary metrics by 8–24%**. The multi-metric retrain gate shipped earlier the
same day correctly classifies this candidate as `auto_reject`.

**Recommendation: keep `rank_normalize=False` and `use_meta_features=False` as
defaults in `EquitiesTrainerConfig.v8_alpha_preset()`** until either (a) a more
targeted lever combination produces lift, or (b) a different alpha-engineering
approach (e.g. AlphaOrthogonalizer per OpenAI's expert-panel recommendation)
demonstrates lift. **Do not promote this candidate.**

## Retrain command

```bash
sibyl train equities --preset v8 --rank-normalize --use-meta-features \
  --output models/equities_v8_levers_2026-05-02
```

Triggered: 2026-05-02T17:14Z on gmk (PID 3151939). Completed clean.

## Metrics

| Metric | v7 baseline | v8 levers | Δ | Δ% | Gate verdict |
|---|---|---|---|---|---|
| `rank_ic` | 0.1391 | 0.1094 | −0.0297 | **−21%** | auto_reject (ratio 0.787 < 0.95) |
| `rank_ic_ir` | 1.0559 | 0.8037 | −0.2522 | **−24%** | would fail IR gate (ratio 0.761 < 0.95) |
| `hit_rate` | 0.8986 | 0.8311 | −0.0675 | **−8%** | would fail hit gate (ratio 0.925 < 0.95) |
| `monotonicity` | 0.700 | 0.700 | 0 | 0% | ok |
| `pbo` | n/a | 0.000 | n/a | n/a | passed |

All three primary metrics degraded. PBO is clean (no overfit to backtest), so
the degradation is structural — the levers are meaningfully changing the
training signal in a way that hurts out-of-sample performance, not just
shrinking effective sample size.

## Why the levers hurt rather than helped

Hypothesized mechanism (cannot be confirmed without ablation):

1. **`residualize_target=True`** — strips factor exposure from the *target*
   (forward returns). This makes the training signal pure idiosyncratic alpha,
   which is theoretically cleaner but in practice removes the strong, easy-to-
   learn signal that comes from sector/factor momentum. v7's alpha apparently
   benefits from that factor signal.
2. **`rank_normalize=True`** — replaces each feature with its cross-sectional
   rank percentile. Compresses dynamic range. For a LightGBM ranker this loses
   information about feature *magnitude* — the ranker cares about ordering, but
   feature magnitudes carry signal-strength information that the model's tree
   splits exploit.
3. **`use_meta_features=True`** — adds z-score / trend / rolling-cov derivatives
   of the top-N features. These are largely redundant with the base features
   for a tree-based ranker (XGBoost / LightGBM already compute splits on the
   feature distribution). Net effect: more noise in the top-K importance
   selection, less in primary signal.

Each lever individually plausibly helps; combined and stacked on the same
v7-tuned hyperparameters, they hurt. The right ablation is one-at-a-time.

## Action

1. **No code change to `v8_alpha_preset()` defaults** — the False defaults stay.
2. **Model registered as `experimental`** in `models/registry.json`. Do not
   advance to `shadow_production`.
3. **Remove from auto-promotion candidacy** — the existing multi-metric gate
   in `scripts/retrain_equities_taskflow.sh` already handles this (IC ratio
   0.787 → auto_reject).
4. **Future v8 lever experiments** should test ONE lever at a time against v7,
   not all three simultaneously. Suggested order (cheapest first):
   - `--rank-normalize` alone
   - `--use-meta-features` alone
   - `--residualize-target` alone
   The combined experiment (this one) sets the upper-bound expectation of what
   *not* to do.

## Cross-references

- Gate logic: `scripts/retrain_equities_taskflow.sh` (multi-metric, shipped
  2026-05-02).
- Gate tests: `tests/unit/scripts/test_equities_gate.py` (8 tests).
- Cloud-side validator: `trig_01KEfLNnJx6wupJwp76D7nFu` fires 2026-05-12T10:00Z
  to report this formally as a GitHub issue and pin the recommendation in
  `automation,equities-v8` label.
- Per-expert framing: Gemini predicted v8 levers would give the "fastest IC
  win" (now empirically falsified); OpenAI predicted AlphaOrthogonalizer +
  CostAwareRebalancer would give bigger Sharpe lift via decorrelation. The
  prep agent (`trig_01TmZMXmbTVZRhp66emCgzzF`, fires 2026-05-06T10:00Z)
  publishes the implementation blueprint for the OpenAI path.

---

## PR-2.E3 — one-at-a-time ablation results (TEMPLATE)

This section is filled in by the operator after running the three
ablations on gmk. The ablation script (`scripts/train_equities_v8_lever_ablation.py`,
shipped in PR #380 substrate) is invoked once per lever:

```bash
ssh gmk
cd /home/sibyl/sibyl && git pull
for lever in residualize_target rank_normalize use_meta_features; do
  .venv/bin/python scripts/train_equities_v8_lever_ablation.py --lever $lever \
    --model-id-suffix "$(date -u +%Y%m%d)" \
    | tee /tmp/v8_lever_${lever}_$(date -u +%Y%m%d).log
done
```

Each run writes:
- `data/equities_v8_lever_ablation_<lever>.json` — comparison row vs v7
- `models/equities_v8_<lever>_<date>/` — model directory
- `models/registry.json` entry with status=`experimental`

### Per-lever verdict table

Fill in after each run completes. v7 baseline (frozen):
`rank_ic=0.1391, rank_ic_ir=1.0559, hit_rate=0.8986`.

Classification thresholds:
- **NEUTRAL** (|Δrank_ic| < 1%): safe to enable but default False
- **ADDITIVE** (Δrank_ic > +2%): promote as v9 candidate
- **DEGRADES** (Δrank_ic < −2%): permanently disable in `v8_alpha_preset()`

| Lever | Date | rank_ic | Δ | Δ% | rank_ic_ir | hit_rate | Verdict |
|---|---|---|---|---|---|---|---|
| `residualize_target` | 2026-05-25 | 0.1445 | +0.0054 | **+3.9%** | 0.9009 (−14.7%) | 0.8041 (−10.5%) | borderline — IC up, IR + hit down |
| `rank_normalize` | 2026-05-25 | 0.1307 | −0.0084 | **−6.1%** | 0.6814 (−35.5%) | 0.7027 (−21.8%) | **DEGRADES** — all 3 metrics down |
| `use_meta_features` | 2026-05-25 | 0.1691 | +0.0300 | **+21.6%** | 0.908 (−14.0%) | 0.8176 (−9.0%) | IC-additive — large lift, IR trade |

### Reading the verdicts

The classification thresholds keyed on `rank_ic` alone give:

- `use_meta_features` → ADDITIVE (+21.6% IC) — largest lift any v8 variant has produced
- `residualize_target` → ADDITIVE (+3.9% IC) — borderline
- `rank_normalize` → DEGRADES across all three metrics — open-and-shut

But **every lever degrades `rank_ic_ir` and `hit_rate`**, even the two that lift `rank_ic`. The IC gain comes with substantially noisier IC (IR drops 14–35%) and lower hit rate (9–22% fewer correct calls).

This is the headline tension: a higher IC mean is not strictly better when the variance scales faster. v7's IR=1.06 says it converts IC into return reliably; the v8-lever variants drop into IR=0.68–0.91 territory, where a positive IC stops paying out reliably.

### Decisions captured

1. **`rank_normalize=False` permanently** — degrades all 3 metrics, IR drop of −35.5% is catastrophic. Open follow-up PR pinning the default to False in `EquitiesTrainerConfig.v8_alpha_preset()` with a comment pointing here.
2. **`residualize_target` — DO NOT auto-promote.** +3.9% IC lift is smaller than the IR cost (−14.7%). Per `docs/scoping/2026-05-22_multi-week-substrate.md` §E3, ADDITIVE requires Δrank_ic > +2% AND no material degradation elsewhere — the IR side fails that gate.
3. **`use_meta_features` — candidate for v9 shadow** with caveat. +21.6% IC is the largest lift to date. But IR drops 14% and hit rate drops 9%, so the signal is directionally promising but operationally noisier. **Recommendation:** register `equities_v9_metafeats_2026-05-25` as `shadow_production`, run the 4-week ADR-005 soak. **Do not auto-promote to live until soak confirms IR recovers** — could be a sample-size artifact or a real penalty from meta-feature noise.

### Follow-up PRs (sequenced)

| # | Title | When |
|---|---|---|
| F1 | Pin `rank_normalize=False` default in `v8_alpha_preset()`, cite this section | Immediate |
| F2 | Register `equities_v9_metafeats_2026-05-25` as `shadow_production` | After operator review |
| F3 | 4-week soak verdict on F2 | ~2026-06-22 |
| F4 | If F3 passes 6-metric gate: promote `equities_v9_metafeats` to canonical | Conditional on F3 |

### Raw artifacts

- `data/equities_v8_lever_ablation_residualize_target.json`
- `data/equities_v8_lever_ablation_rank_normalize.json`
- `data/equities_v8_lever_ablation_use_meta_features.json`
- gmk model dirs: `models/equities_v8_{residualize_target,rank_normalize,use_meta_features}_2026-05-25/`

### Cross-references

- Stacked-levers result (above): the original 2026-05-02 forensic that motivated this one-at-a-time pass.
- Substrate PR: #380 (lands `train_equities_v8_lever_ablation.py`).
- Tracking: TODOS #44 (PR-2.E3).

## v9 meta-features promoted to shadow (2026-05-31)

> ⚠ 2026-09-01: retired-basis metrics; artifact lost — label VOID (2026-09-01; artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`)

Trained `equities_v8_use_meta_features_2026-05-31` (the `use_meta_features` lever ALONE, the other two off) on gmk and promoted `experimental → shadow_production`. It clears the 6-metric gate decisively vs v7:

| Metric | v9-metafeats | v7 | ratio (need) |
|---|---|---|---|
| Rank IC | 0.1584 | 0.1391 | 1.138 (≥0.95) ✅ |
| IC IR | 1.221 | 1.056 | 1.156 (≥0.95) ✅ |
| Hit | 97.3% | 89.9% | 1.083 (≥0.95) ✅ |
| PBO | 0.000 | — | <0.10 ✅ |
| Monotonicity | 1.00 | 0.70 | ✅ |

This empirically confirms the one-at-a-time forensic: `use_meta_features` alone is **additive** (+13.9% IC) — the opposite of the bundled v8c (−20%), which stacked it with the two degrading levers (`residualize_target`, `rank_normalize`). 147 features after Boruta-SHAP; 148 eval periods. Now in a 4-week shadow soak against v7; shadow→production still requires operator `/promote_from_shadow` + the full gate over the soak window (single-point gate pass ≠ promotion). Registry backed up to `models/registry.json.bak-v9mf-*`.

---

## v8c demotion (2026-05-31)

`equities_v8c` demoted `shadow_production → experimental` on gmk via
`ModelRegistry.promote("equities_v8c", "experimental")`. Evidence (three independent, all agree):

1. **Soak verdict** — `data/validation/equities_v8c_decisions.jsonl` recorded `RECOMMENDED_DEMOTE` for 3 consecutive days (2026-05-29/30/31): "rolling 14d Rank IC below 0.08 for 2 consecutive weeks (W21=0.0000, W22=0.0000)".
2. **6-metric gate** — Rank IC 0.1115 vs v7 0.1391 = IC ratio 0.801, below the ≥0.95 floor → gate REJECT (structural, per the stacked-levers result above).
3. **Forensic** — v8c's bundled levers degrade the training signal; the IC loss is structural, not noise.

v8c never routed to live (shadow only), so demotion has no live-capital impact. Reversible via re-promote. Registry backed up to `models/registry.json.bak-*` before the change. The standing v9 path is `use_meta_features` alone (the one additive lever) — tracked as `equities_v9_metafeats` (training run, this session).
