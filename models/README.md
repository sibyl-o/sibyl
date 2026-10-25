# Model Registry

Local model artifacts for Sibyl's prediction models — **53 directories on disk** (52 model-version dirs + the `put_write_backtest/` results dir. (`crypto_v18_nucbox/` was archived to `models/_archive/` on 2026-06-04 and is no longer on disk here; v18 remains flag-gated OFF pending the RV-overlay soak.)) across 7 domains. The registry catalog is **PostgreSQL-backed (ADR-011 cutover)**; `registry.json` is gitignored and is *not* the source of truth — regenerate it on demand with `sibyl model export-json`. PG retains `deprecated` entries even after their artifact directories are archived, so the registry's entry count is larger than the on-disk dir count.

**Retention policy:** see [`CLEANUP_POLICY.md`](CLEANUP_POLICY.md) for the per-status taxonomy and the `_archive/` convention (`_archive/` is gitignored per-box cold storage as of 2026-06-04).

> **How to read this file.** *Status* (production / shadow / candidate / experimental / deprecated) is owned by the PG registry; the canonical production/shadow set below is taken from that registry via `sibyl model list` (`CLAUDE.md` no longer lists it). *Metrics* (IC, AUC, features, …) are read directly from each model dir's committed JSON artifacts (`metrics.json` / `metadata.json`). A dev-box checkout has an empty local registry, so trust the artifact files for numbers and PG (`sibyl model list` on gmk) for live status.

## Production Roster — one per domain

| Domain | Model | Key metric | Secondary | Features | Validation |
|--------|-------|-----------|-----------|:--------:|------------|
| Crypto | **crypto_v16b** | Acc **84.49%** | AUC 0.934 · Brier 0.110 · PBO 0.863 | 53 (of 104) | 2026 (n_val 4,780) |
| Equities | **equities_v7** | Rank IC **0.0474** | IR 1.331 · 252d LambdaRank (ADR-028 2026-08-04 rebaseline; retired 0.139/1.056/hit-0.899 preserved in `metadata.json` `invalidated_metrics_pre_2026_08_04`; challenger gate bar **0.0563 / IR 1.88** — deliberately harder than the artifact number) | 97 (of 497) | 50 periods × ~431 names (n_test=21,530) |
| NFL | **nfl_lf4_20260711** ⚠️ | Win acc **63.60%** | AUC 0.678 · Brier 0.225 · spread/total MAE 10.24/11.40 | 88 | 2025 (n_val 272) |
| MLB | — *(no production model)* | — | `mlb_20260712` REVOKED 2026-08-08 after FAILING its pre-registered ADR-025 look-1 verdict at n=100/100 (Δ+0.0139 excess vs market, bar +0.01, AND Brier 0.2592 > the 0.25 ceiling — both legs); PG `deprecated`; `get_production("mlb")` → None; `/etc/sibyl/paper-mlb.toml` pinned to the artifact path (#1765 audit restores `@production` on successor promotion) | — | — |
| NHL | **nhl_honest_20260711** ⚠️ | Win acc **57.33%** *(PG registry; artifact gmk-only)* | AUC 0.617 · Brier 0.242 · ADR-025 §4 honest rebaseline, registered at **version 0** (a real identity); + NHLFuturesModel ships inside the plugin, not a separate registry entry | 56 | — |
| Weather | **weather_v2** | Acc **92.99%** | AUC 0.967 · Brier 0.066 (bias-corrected GFS-Ensemble) | 34 (of 58) | val_fraction 0.2 |
| Economics | **economics_bayesian_v3** | Rhat **1.003** | ESS 2,317 · 0 divergences · 6,000 draws | 15 (+ per-indicator CPI/GDP/PAYROLLS) | MCMC |

> ⚠️ **MLB has NO production model since 2026-08-08:** `mlb_20260712` (gmk-only, never in this checkout) was revoked on its failed pre-registered ADR-025 look-1 verdict (post-mortem #1764). The `mlb_v1`/`mlb_v2`/`mlb_v3` dirs committed here are historical challengers — none of them production **The vacancy was silently refilled once:** the 08-09 weekly retrain registered `mlb_20260809` straight to `production` one second after registration — no gate, no live record, nothing serving it — and it sat unnoticed for 24 days until it was found and demoted on 2026-09-02. A vacancy can be filled at REGISTRATION time, so checking promotions alone does not see it.
>
> ⚠️ **`game_outcome_v2` is DO-NOT-DEPLOY** (recorded 2026-10-25). This checkout's `models/` has no copy: the frozen v2 is bundled in the package at `src/sibyl/domains/nfl/models/game_outcome_v2/`, byte-identical to nfl-analytics' frozen v2 (5 of 5 files), and it is `NFLPredictionModel`'s default `model_dir`. On gmk, `models/game_outcome_v2/` (gitignored) is where the weekly `sibyl-train.service` writes (`sibyl train nfl --output /home/sibyl/sibyl/models/game_outcome_v2`): by design a retrained model, registered under the same model_id `game_outcome_v2` and keeping any status the row had. What gmk holds there now and its registry row are [UNVERIFIED] (TODOS NFL-TRAIN-1 has the hash check). `deploy/config.prod.toml`'s disabled `[domains.nfl]` names a third directory, `/opt/sibyl/shared/models/game_outcome_v2`, which `deploy/bootstrap.sh` only creates; what gmk holds there is unverified. The figures below are the frozen v2's. On 2025 it went 139-145-1 against the spread (48.9%), with a home-margin MAE of 11.05 against 9.67 for the closing line, 57.0% winners against 65.8% for the favorite, and log-loss 0.687 against 0.607. Its largest inputs are market lines, and it was early-stopped on its own validation season. The hashes and reasons are in that directory's `DO_NOT_DEPLOY.md`. Its registry status on gmk was not read for this note. Separately, every NFL ATS, edge or Kelly figure `NFLBacktester` computed before 2026-10-25 used the sportsbook spread sign and is invalid (`src/sibyl/domains/nfl/spread_convention.py`); the autopilot's walk-forward discarded them, and `sibyl backtest nfl`, which prints them, had never run.
>
> ⚠️ **The NFL (`nfl_lf4_20260711`) and NHL (`nhl_honest_20260711`) production models live on gmk only** — not checked into this repo. The most recent NFL artifacts actually committed here (`models/nfl_v3`, `models/nfl_v4`) are both `deprecated` in the live PG registry, promoted out by `nfl_lf4_20260711` on 2026-07-11 (ADR-024's "LF-v4" leakage-rebaselined replacement); likewise `nhl_v1`/`nhl_v2` here are superseded by `nhl_honest_20260711` (ADR-025 §4 honest rebaseline, registered at version 0). Trust `SELECT * FROM model_registry WHERE domain IN ('nfl','nhl')` on gmk, not this checkout's `models/` listing, for current status.

### Shadow & Candidates

The autonomous learning loop (ADR-005) auto-promotes experimental → candidate → shadow without operator action; only **shadow → live capital** requires `/promote_from_shadow` sign-off.

**Equities: none.** As of gmk `sibyl model list` 2026-10-03T17:47Z (881 rows: 6 `production`, 4 `shadow_production`, 531 `experimental`, 337 `deprecated`, 3 `failed`; no `candidate` or `paper_active`), `equities_v8_use_meta_features_2026-05-31` (the VOID-label shadow: registered IC 0.158 / IR 1.221 on the retired ADR-028 basis, artifact unrecoverable), `equities_v9_20260428` and `equities_v9_20260510_fmpfix` are all `deprecated`, and the registry holds no `candidate` row in any domain. The corrected-basis question stays with `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` (a paired retrain, never a promotion). Live `shadow_production` rows are non-equities: `crypto_20260704_1900` (acc 0.8545 · AUC 0.9445 · Brier 0.1057, 65 features) and `deep_hedger_{spy,btc,eth}` (ADR-012; no weights ship until `hedger_gate.py` passes).

**Weather: the pre-registered challenger family.** The 12 `weather_blend_<hash>` rows (`experimental`, tag `weather_logit_blend_v1`, `src/sibyl/research/weather_predictor.py`) are the θ family gated against `weather_v2`. They are the family's multiple-testing record, so the keep-5 experimental trim never touches them (`PROTECTED_FAMILY_TAGS` in `scripts/cleanup_models.py` and `scripts/model_cleanup_audit.py`; [`CLEANUP_POLICY.md`](CLEANUP_POLICY.md)). `weather_v2` itself is frozen through look-1 (#2467): `configs/autopilot.toml` sets `retrain_frozen_until = 2026-11-30` for weather, so the weekly `sibyl autopilot retrain --all` records `frozen` and never runs the weather trainer. The date does not resume training: from 2026-11-30 the retrain records `freeze_expired` with a WARNING and still does not train, until both keys are removed.

The full promotion gate (IC, IR, hit, corr-vs-v7, DSR, PBO) is required before any candidate/shadow can route live capital. v7 stays frozen as the comparison baseline.

## Version Lineage

### Crypto — XGBoost directional/outcome classifiers (BTC/ETH)

```mermaid
graph LR
    v1["v1\n73 ft · 0.529 AUC\n(directional baseline)"]:::dep --> v2["v2\n38 ft · 0.883"]:::dep
    v2 --> v3["v3\n51 ft · 0.885"]:::dep --> v5["v5\n33 ft · 0.892"]:::dep --> v6["v6\n36 ft · 0.893"]:::dep
    v6 --> v7["v7\n44 ft · 0.890\nPBO 0.857"]:::dep --> v9["v9\n51 ft\n+CUSUM"]:::dep --> v10["v10\n32 ft\n118→32 Boruta"]:::dep
    v10 --> v11["v11\n31 ft · 0.963*\n(small n_val)"]:::exp
    v10 --> v12["v12\n6 DL experts"]:::exp
    v10 --> v13["v13\n60 ft · stacker"]:::exp
    v11 --> v15["v15\noutcome target\n+on-chain/TVL"]:::exp
    v15 --> v16["v16\n64 ft · PBO 0.924\n(overfit)"]:::exp
    v16 --> v16b["v16b\n53 ft · 0.934\nPBO 0.863"]:::prod
    v15 --> v17["v17\n65 ft · 90d decay"]:::exp

    classDef prod fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef exp fill:#92400e,stroke:#78350f,color:#fde68a
    classDef dep fill:#374151,stroke:#4b5563,color:#9ca3af
```

| Version | Target | Feat (sel/orig) | Val yr | Acc | AUC | Brier | PBO | Status | What changed |
|---------|--------|:---------------:|:------:|:----:|:----:|:-----:|:----:|--------|--------------|
| v1 | directional | 73 / 194 | 2025 | 69.2% | 0.529 | 0.231 | — | dep | OHLCV + microstructure + macro baseline |
| v2 | directional | 38 | 2025 | 79.6% | 0.883 | 0.144 | — | dep | + derivatives / IV / funding |
| v3 | directional | 51 | 2025 | 79.9% | 0.885 | 0.143 | — | dep | + VRP regime, contrarian, smart-money |
| v5 | directional | 33 / 53 | 2025 | 80.8% | 0.892 | 0.134 | — | dep | tuned (depth 5, gamma 0.5) + pruned |
| v6 | directional | 36 / 56 | 2025 | 80.8% | 0.893 | 0.133 | — | dep | + IBS, return-skew, SMA cross |
| v7 | directional | 44 / 80 | 2025 | 76.7% | 0.890 | 0.159 | 0.857 | dep | + Fear&Greed, Deribit IV term; first multi-seed ensemble + stackers |
| v9 | directional | 51 / 93 | 2025 | 77.5% | 0.878 | 0.152 | 0.800 | dep | + entropy + CUSUM break-detection |
| v10 | directional | 32 / 118 | 2025 | 77.0% | 0.883 | 0.154 | 0.867 | dep | aggressive Boruta (118 → 32) |
| v11 | directional | 31 / 129 | 2026* | 87.5% | 0.963 | 0.106 | 0.838 | exp | + LLM signals, iTransformer, HMM passthrough · *small n_val 3,980* |
| v12 | directional | 32 / 129 | 2025 | 76.2% | 0.879 | 0.156 | 0.810 | exp | full 6-NN DL-expert cohort (TFT/PatchTST/Mamba/iTransformer/ChronosLite/RegimeMoE) |
| v13 | directional | 60 / 129 | 2025 | 76.4% | 0.883 | 0.156 | — | exp | wider feature set + 5-key Dirichlet stacker |
| v15 | outcome | 73 / 198 | 2025 | 74.1% | 0.845 | 0.177 | — | exp | target → **outcome**; + on-chain / stablecoin-TVL |
| v15b | edge_residual | 39 / 101 | 2025 | 78.3% | 0.889 | 0.156 | 0.000 | exp | regressor variant (RMSE 0.396) + pretrained encoder |
| v16 | outcome | 64 / 104 | 2026* | 88.0% | 0.948 | 0.098 | 0.924 | exp | + fed_funds_rate · **PBO 0.924 = overfit**, small n_val |
| **v16b** | outcome | **53 / 104** | **2026** | **84.49%** | **0.934** | **0.110** | **0.863** | **PROD** | trimmed v16 (53 ft, lower PBO); 180-day decay |
| v17 | outcome | 65 / 204 | 2025 | 73.3% | 0.874 | 0.181 | — | exp | broad 204-panel, 90-day decay, large n_val 33,980 |
| 20260504_1200 / _1900 | outcome | 61 / 209 | 2026 | 84.8% | 0.969 | 0.099 | — | exp | timestamped cohort snapshots (identical pair) + funding features |

> **Validation caveat:** the 2026-val dirs (v11, v16, v16b, the 0504 snapshots) use small 2026 holdout slices (n_val ≈ 4–6.7K) while the 2025-val dirs use ~33K. AUC is **not** apples-to-apples across the val-year switch, which is why v16b (PBO 0.863, 53 ft) was promoted over the higher-accuracy-but-PBO-0.924 v16.

### Equities — LightGBM/XGBoost LambdaRank cross-sectional ranker

```
  v1 (126d rank, neg IC) ─ v3/v4 (binary outperformance, near-chance)
                            │
  v5a ─ v5b ─ v6 ─ v7  ◀── 252d LambdaRank line: this is where the edge lives
   │     (rebaselined IC 0.0474, FROZEN PRODUCTION — ADR-028)
   ├─ v7a_short / v7_5d / v7_63d   (short horizons: no edge)
   ├─ v8 / v8b / v8c / v8d         (alpha-lever ablations — pre-ADR-028, INVALIDATED)
   ├─ v8h                          (v7 + 5 DL experts, ADR-005; no metrics yet)
   └─ v9_20260428 / v9_…_fmpfix    (candidates, auto-promoted on IC-ratio ≥ 1.05)
```

> ⚠️ **ADR-028 (2026-08-04):** every equities IC/IR/Hit below was measured on the per-ticker-phase basis and is INVALIDATED for comparison — provenance only. v7's corrected shared-calendar numbers: IC 0.0474 / IR 1.331; promotion gate bar 0.0563 / IR 1.88.

| Version | Target | Feat | IC | IR | Hit | Status | Notes |
|---------|--------|:----:|:---:|:---:|:---:|--------|-------|
| v1 | rank_126d | 46 | −0.045 | −0.26 | 0.588 | exp | first ranker, did not generalize |
| v3 | outperf_30d | 131 | — (AUC 0.467) | — | — | exp | binary classifier, near-chance |
| v4 | outperf_90d | 63 | — (AUC 0.494) | — | — | exp | binary classifier, near-chance |
| v5a | rank_252d | 102 | 0.110 | 0.847 | 0.872 | exp | first 252d LambdaRank |
| v5b | rank_252d | 97 | 0.139 | 1.056 | 0.899 | exp | first to reach the (since-retired) 0.139 |
| v6 | rank_252d | 97 | 0.139 | 1.056 | 0.899 | exp | re-train on 496-panel, identical metrics |
| **v7** | rank_252d | **97** | **0.139** | **1.056** | **0.899** | **PROD** | **FROZEN** canonical (497-panel → 97 Boruta) |
| v7a_short | rank_21d | 24 | 0.053 | 0.300 | 0.587 | exp | 21d horizon, modest |
| v7_5d | rank_5d | 42 | 0.001 | 0.004 | 0.534 | exp | no edge at 5d |
| v7_63d | rank_63d | 32 | −0.001 | −0.005 | 0.476 | exp | no edge at 63d |
| v8 | rank_126d | 49 | −0.001 | −0.006 | 0.559 | exp | all 3 alpha levers ON → degrades (PBO 0.0) |
| v8b | rank_252d | 102 | 0.110 | 0.847 | 0.872 | exp | levers-OFF control (= v5a) |
| v8c | rank_252d | 102 | 0.112 | 1.106 | 0.892 | exp | residualize-only; **was shadow, DEMOTED** |
| v8d | rank_252d | 102 | 0.104 | 0.881 | 0.757 | exp | residualize + rank_normalize (worse) |
| v8h | — | 97 | (v7 clone) | — | — | exp | v7 + 5 DL experts (EquitiesDLStacker); no metrics until DL retrain timer runs |
| v9 | rank_21d | 32 | 0.018 | 0.123 | 0.560 | exp | 21d horizon, weak |
| v9_20260428 | rank_252d | 99 | 0.151 | 0.878 | 0.792 | **candidate** | auto-promoted (IC-ratio ≥ 1.05) |
| v9_…_fmpfix | rank_252d | 78 | 0.207 | 1.44 | 0.987 | **candidate** | post-FMP-fix, 542-panel → 78; hit 0.987 suspicious |
| v8_levers_2026-05-02 | (forensic) | — | 0.109 | 0.804 | 0.831 | auto_reject | 3-lever forensic stub; `gate_reason: IC-ratio 0.787 < 0.95`. See `docs/audits/equities_v8_levers_forensic.md` |

> **Key insight (updated):** the **252d cross-sectional rank** horizon is where the equity edge lives (rebaselined IC 0.0474, IR 1.331 — ADR-028; the challenger promotion bar is 0.0563 / IR 1.88, deliberately harder than the deployed artifact's own number). Short horizons (5d/21d/63d) and binary outperformance targets remain near-random — the EMH only "wins everywhere" for the pre-v5 short-horizon/binary formulations. The v7 feature importance is **flat** (no feature > 3%) and dominated by fundamental quality + Gu-Kelly-Xiu (`gkx_*`) features, confirming the gkx-alpha serving bug is fixed.
>
> **Alpha-lever finding — PRE-ADR-028, INVALIDATED:** the 2026-05 result that `residualize_target` + `rank_normalize` + `use_meta_features` stacked together **degrade** vs v7 (v8: IC −0.001) was measured on the per-ticker-phase basis ADR-028 retired; no corrected-basis conclusion exists. Defaults stay `False` as a pending-retest policy, not a supported finding. The one-lever paired retest is pre-registered at `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`. The historical grid is in `equities_v8_ablation.json` (v8b–v8g), provenance only.

### NFL · MLB · NHL · Weather · Economics

```
NFL:   v3 (dep, 418 ft) ── v4 (dep, 92 ft, pruned) ── lf4_20260711 (PROD, 88 ft, gmk-only, promoted 2026-07-11)
MLB:   v1 (53 ft) ── v2 (80 ft, best local) ── v3 (exp, 79 ft, regressed) ── 20260712 (gmk-only, REVOKED 2026-08-08 — no current production)
NHL:   v1 (dep, 54 ft) ── v2 (exp, 54 ft, + 2026 season) ── honest_20260711 (PROD, gmk-only, version 0)
Weather: v2 (PROD, 34 ft)
Economics: bayesian_v1 (dep) ── bayesian_v2 (dep) ── bayesian_v3 (PROD)
```

| Domain · Version | Feat | Primary metric | Secondary | Status |
|------------------|:----:|----------------|-----------|--------|
| nfl_v3 | 418 | Win acc 61.76% / AUC 0.661 | Brier 0.229 · spread/total MAE 10.49/10.89 · trained 2020–2025 | dep |
| nfl_v4 | 92 | Win acc 62.50% / AUC 0.677 | Brier 0.225 · 326 ft pruned; promoted 2026-06-21, later superseded | dep |
| **nfl_lf4_20260711** | 88 | Win acc 63.60% / AUC 0.678 | Brier 0.225 · spread/total MAE 10.24/11.40 · trained 2021–2025 (ADR-024 LF-v4 rebaseline); **gmk-only, not in this checkout** | **PROD** |
| mlb_v1 | 53 | Win acc 53.09% / AUC 0.532 | spread/total MAE 3.58/3.57 · trained 2023–2025 | exp ⚠️ |
| mlb_v2 | 80 | Win acc 56.12% / AUC 0.564 | spread/total MAE 3.53/3.52 · best local variant | dep |
| mlb_v3 | 79 | Win acc 51.24% / AUC 0.523 | 4-season train (2022–2025); regressed | exp |
| nhl_v1 | 54 | Win acc 59.85% / AUC 0.630 | spread/total MAE 2.14/1.91 · + NHLFuturesModel | dep |
| nhl_v2 | 54 | Win acc 57.05% / AUC 0.616 | + 2026 season; lower win acc, higher Brier | exp |
| **weather_v2** | 34 | Acc 92.99% / AUC 0.967 | Brier 0.066 · bias-corrected GFS-Ensemble + XGBoost | **PROD** |
| economics_bayesian_v1 | 17 | Rhat 1.003 / ESS 1,438 | point-estimate 2-regime HMM, 4,000 draws | dep |
| economics_bayesian_v2 | 15 | Rhat 1.008 / ESS 720 | distributional, constant-sigma, 4,000 draws | dep |
| **economics_bayesian_v3** | 15 | Rhat 1.003 / ESS 2,317 | distributional, 6,000 draws + per-indicator CPI/GDP/PAYROLLS sub-posteriors | **PROD** |

### Bayesian posteriors (R/Stan — retained permanently)

These encode irreproducible Stan/brms posterior draws and are kept forever per CLEANUP_POLICY.md / ADR-002. They act as priors blended into the domain XGBoost models, not standalone scorers. (The economics models above *are* themselves Bayesian — these are the additional per-domain priors.)

| Dir | Engine | Draws | Fixed effects | Diagnostics |
|-----|--------|:-----:|---------------|-------------|
| nfl_bayesian_v1 | brms hierarchical | 12,000 | spread_diff, rest_days, injury_load (+ team RE) | Rhat 1.002 · loo_elpd −1359.8 |
| mlb_bayesian_v1 | cmdstanr hierarchical | 8,000 | 8 feature diffs (starter ERA/WHIP/KBB, OPS, bullpen, …) (+ team/starter RE) | Rhat 1.003 · ESS 1,685 · 0 div |
| nhl_bayesian_v1 | brms hierarchical | 4,000 | 24 ft (+ team/goalie RE) | Rhat 1.008 · ESS 875 · 0 div |
| weather_bayesian_v1 | brms bias-correction | 12,000 | forecast_temp (+ city/season/city:season RE, 15 cities) | Rhat 1.001 · loo_elpd −2103.4 |
| equities_bayesian_v1 | Stan regime-switch | 4,000 | 12 macro ft (VIX, yields, credit-spread) → risk_on/risk_off | Rhat 1.008 · ESS 815 · 0 div |

## Feature Importance (production models)

### crypto_v16b — top 12 (by XGBoost gain)

```
  moneyness               ████████████████████████████  27.0%
  norm_distance           ████████████████              15.4%
  fed_funds_rate          ███                            2.6%
  yield_10y               ██                             1.9%
  stablecoin_tvl_ratio    ██                             1.9%
  ret_14d                 ██                             1.7%
  month_cos               ██                             1.7%
  micro_trade_imbalance   ██                             1.7%
  donchian_position       ██                             1.7%
  vol_of_vol              ██                             1.6%
  return_skewness         ██                             1.6%
  norm_momentum           ██                             1.6%
```

Contract structure (`moneyness` + `norm_distance`) carries ~42% of gain; the rest is a flat spread of macro (Fed funds, 10y yield, stablecoin TVL), momentum, calendar, and microstructure.

### equities_v7 — top 12 (flat distribution, no feature > 3%)

```
  gross_margin_stability  ███  2.6%      gkx_coskewness        ██  2.0%
  gkx_skewness            ███  2.4%      sr_gross_margin       ██  2.0%
  roic_stability          ██   2.2%      gkx_vol_of_vol        ██  2.0%
  gkx_max_drawdown        ██   2.2%      gkx_max_daily_return  ██  1.8%
  gross_margin            ██   2.1%      capital_turnover_trend██  1.8%
```

Dominated by **fundamental quality** (gross-margin / ROIC stability) and **Gu-Kelly-Xiu (`gkx_*`)** higher-moment features — exactly the cross-sectional signal a 252d LambdaRank should learn.

### nfl_v3 — top features (flat 418-feature distribution)

```
  consensus_spread             ████  3.5%
  opening_consensus            ██    2.3%
  home_off_rush_yds_per_game   ██    2.2%
  away_off_first_down_rate     ██    1.7%
  opp_adj_rush_efficiency      ██    1.7%
```

No single feature dominates — reflecting the multivariate nature of NFL outcomes. nfl_v4 prunes to 92 features for marginally higher accuracy (62.5% vs 61.8%).

## Model Lifecycle

```mermaid
stateDiagram-v2
    [*] --> experimental : sibyl train
    experimental --> candidate : auto-promote (metric gate, ADR-005)
    candidate --> shadow_production : paper soak passes
    shadow_production --> production : /promote_from_shadow (operator sign-off)
    production --> deprecated : superseded
    experimental --> deprecated : underperformed / archived (keep last 5/domain)
    candidate --> experimental : gate rejects
    experimental --> failed : training crashed

    note right of production
        1 production model per domain.
        Promotion auto-demotes the
        incumbent. paper→shadow is
        autonomous; shadow→live
        capital needs operator approval.
    end note
```

| Status | Meaning | Retention |
|--------|---------|-----------|
| `production` | Routing live/paper orders | Permanent (no archive without ADR) |
| `shadow_production` | Parallel soak vs prod | Permanent until promoted/rejected |
| `candidate` | Auto-promoted on metric gate; awaiting 6-metric review | Until decision (<30 days) |
| `experimental` | Active research | Keep last 5/domain by date; archive older |
| `deprecated` | Superseded | Archive dir after 90 days (registry entry kept) |
| `failed` | Crashed / catastrophic | Delete dir after 30 days (entry kept) |

## Directory Structure

Each model version is a directory of JSON artifacts. Layout varies by model type (single-head XGBoost vs multi-head sports vs Bayesian posterior):

```
models/
├── CLEANUP_POLICY.md            ← retention contract (enforced via cleanup_models.py)
├── registry.json                ← gitignored; PG is the catalog SoT (ADR-011)
│
├── crypto_v16b/                 ← PRODUCTION crypto (53 ft)
│   ├── model.json               ← XGBoost dump          ├── platt.json / beta_cal.json
│   ├── features.json            ← ordered feature list   ├── venn_abers.json
│   ├── metrics.json             ← acc/AUC/Brier/PBO      ├── hmm_regime.json
│   ├── model_config.json        ← target_mode, filters   ├── conformal.json
│   └── feature_importance.json                           └── psi_reference.npz
│
├── nfl_v4/  mlb_v2/  nhl_v1/    ← multi-head sports models (nfl_v4 now deprecated — see note above)
│   ├── win_prob_model.json  spread_model.json  total_model.json
│   ├── feature_names.json   metadata.json
│   └── beta_cal.json / venn_abers.json
│
├── weather_v2/                  ← xgb_model.json + bias_corrections.json + precip_params.json
├── equities_v7/                 ← model.json + feature_names.json + metadata.json (LambdaRank)
├── *_bayesian_v*/bayesian/      ← posterior.json (+ per_indicator/ for economics_v3)
│
├── crypto_v1 … v17,             ← experimental/deprecated crypto (DL-expert subdirs in v11–v13)
│   crypto_20260504_{1200,1900}/    timestamped cohort snapshots
├── equities_v1 … v9_*,          ← rankers, horizon sweeps, alpha-lever ablations
│   equities_v8_levers_2026-05-02/  forensic stub
├── nfl_v3/  mlb_v1,v3/  nhl_v2/  ← experimental/deprecated challengers
│
├── ppo_tuner_v9.zip             ← PPO RL execution-agent tuner checkpoint (SB3)
├── equities_v8_ablation.json    ← v8 alpha-lever ablation grid (v8b–v8g)
└── put_write_backtest/          ← cash-secured put-write backtest results (NOT a registered model)
```

### Production runtime augmentation (not in the model dir)

Production models are enriched at load time by the model factory:

```
  On-disk artifact              Runtime augmentation
  ──────────────────            ─────────────────────────────────
  model.json (XGBoost)     +    5-seed ensemble (seeds 42–46)
  platt.json               +    BetaCalibrator (Kull 2017) + Venn-ABERS intervals
  hmm_regime.json          +    HMM regime passthrough
  conformal.json           +    conformal prediction intervals
                           ·    DirichletStacker is built but DISABLED in crypto prod
                                (ADR-005: re-enable gated on ≥5 diverse DL experts)
```

## crypto_v16b config & training

`model_config.json` knobs (hyperparameters live inside `model.json`):

| Knob | Value |
|------|-------|
| `target_mode` | `outcome` (Kalshi bracket settlement, not raw direction) |
| `nan_filter` | `true` (drop sparse-coverage features) |
| `use_regressor` / `use_consensus` / `use_permutation` | `false` |
| Feature selection | Boruta 104 → 53 |
| Decay half-life | 180 days |
| Training | n_train 155,200 · n_val 4,780 (2026) · best_iteration 199 |

## CLI Access

```bash
sibyl model list                                    # List all registered models (PG/JSON)
sibyl model show equities_v7                         # Full details + metrics + lineage
sibyl model compare crypto_v16 crypto_v16b           # Side-by-side metric comparison
sibyl model feature-count crypto_v16b                # Feature count + names (or diff two models)
sibyl model promote equities_v9_20260428 --to-status candidate   # Promote (auto-demotes incumbent on --to-status production)
sibyl model tag equities_v8h --add dl_expert         # Free-form tags (e.g. ADR-005 dl_expert gate)
sibyl model scan --models-dir models                 # Discover & register unregistered dirs
sibyl model export-json                              # Regenerate gitignored registry.json from PG (ADR-011)
```

## Training New Models

`sibyl train <domain>` is the unified entry point (`domain` ∈ nfl, crypto, mlb, nhl, weather, equities, economics):

```bash
sibyl train crypto    --data-dir data/crypto --val-window-days 90   # rolling val (overrides --val-season)
sibyl train crypto    --tune --mlflow --experiment my-exp           # hyperparam search + tracking
sibyl train equities  --val-season 2025                             # 252d LambdaRank ranker
sibyl train nfl       --seasons 2020,2021,2022,2023,2024 --val-season 2025
sibyl train mlb       --seasons 2023,2024,2025 --val-season 2025
sibyl train nhl       --seasons 2023,2024,2025 --val-season 2025
sibyl train weather   --data-dir data/weather
```
