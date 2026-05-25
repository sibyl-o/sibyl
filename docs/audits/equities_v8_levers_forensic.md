# Equities v8 Alpha Lever Validation — Forensic Result (2026-05-02)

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
| `residualize_target` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| `rank_normalize` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| `use_meta_features` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |

### Decisions captured

For each row above:

- **NEUTRAL**: leave defaults alone; document the harmless lever.
- **ADDITIVE**: open a follow-up PR registering the model as a v9
  candidate with status=`shadow_production`, then 4-week soak per
  ADR-005 §"Autonomous promotion" before any live routing.
- **DEGRADES**: open a follow-up PR pinning the lever to `False` in
  `EquitiesTrainerConfig.v8_alpha_preset()` with a comment pointing
  at this section.

### Cross-references

- Stacked-levers result (above): the original 2026-05-02 forensic that
  motivated this one-at-a-time pass.
- Substrate PR: #380 (lands `train_equities_v8_lever_ablation.py`).
- Tracking: TODOS #44 (PR-2.E3).
