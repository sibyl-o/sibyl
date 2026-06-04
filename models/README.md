# Model Registry

Local model artifacts for Sibyl's prediction models — 57 version directories on disk. The registry is **PostgreSQL-backed (ADR-011 cutover)**; `registry.json` is gitignored and no longer the source of truth (regenerate on demand via `sibyl model export-json`). Tracks full metrics, features, and lineage across 7 domains. **Retention policy:** see [`CLEANUP_POLICY.md`](CLEANUP_POLICY.md) for per-status retention rules and the `_archive/` convention.

## Status at a Glance

```
   6 Production         ██░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   4%
   1 Shadow-Production  █░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   1%   (equities_v8_use_meta_features soak vs v7; v8c demoted)
   6 Candidate          ██░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   4%   (equities v9 candidates auto-promoted on ratio≥1.05 vs v7)
  70 Experimental       ███████████████████░░░░░░░░░░░░░░░░░░  52%
  51 Deprecated         ██████████████░░░░░░░░░░░░░░░░░░░░░░░░  38%
  ─────────────────────────────────────────────────────────────
 134 Total Models       7 domains
```

## Production Models

| | Crypto v16b | NFL v3 | Economics Bayesian v3 | Equities v7 |
|---|---|---|---|---|
| **Status** | Production | Production | Production | Production |
| **Accuracy/IC** | 84.49% | 61.76% | -- | IC=0.139 |
| **AUC/IR** | 0.934 | 0.661 | -- | IR=1.056 |
| **PBO** | 0.863 | -- | -- | -- |
| **Features** | 53 | 418 | 15 (FRED) | 97 (from 497) |

### Production Candidate: Equities v8c (residualized alpha)

| Metric | v7 (prod) | v8c (candidate) | Delta |
|--------|-----------|-----------------|-------|
| IC | 0.139 | 0.112 | -0.027 |
| IC IR | 1.056 | 1.106 | **+4.7%** |
| Hit Rate | 87.2% | 89.2% | **+2.0%** |
| Monotonicity | 0.80 | 0.90 | **+12.5%** |
| PBO | -- | 0.0 | Pass |
| Features | 97 | 102 | +5 |
| **Assets** | BTC, ETH | -- | -- |
| **Training set** | ~160K samples | 1,349 games | 310 weekly rows |
| **Validation** | 2025 | 272 (2025 season) | -- |
| **Sub-models** | 1 (binary classifier) | 3 (win_prob, spread, total) | 2-regime HMM |
| **Calibration** | Platt + Beta + Venn-ABERS | -- | -- |
| **Ensemble** | XGBoost x5 | 5-seed XGB | -- |
| **Stacking** | DirichletStacker (up to 12 experts) | -- | -- |
| **PBO** | 0.838 | -- | -- |
| **MCMC** | -- | -- | Rhat 1.004, ESS 1757, 0 divergences |
| **Description** | +LLM signals, iTransformer, HMM passthrough, Boruta pruning | 3 sub-models, 418 features | Improved MCMC + per-indicator CPI K=1 model |

## Version Evolution

### Crypto Model Lineage

```mermaid
graph LR
    v1["v1\n28 features\n78.4% acc"]:::dep --> v2["v2\n38 features\n79.6% acc"]:::dep
    v2 --> v3["v3\n51 features\n79.9% acc"]:::dep
    v3 --> v4["v4\n53 features\n79.4% acc\n(regressed)"]:::dead
    v3 --> v5["v5\n33 features\n80.8% acc\n(pruned)"]:::dep
    v5 --> v6["v6\n36 features\n80.8% acc"]:::dep
    v6 --> v7["v7\n44 features\n76.7% acc\n(A/B testing)"]:::exp
    v6 --> v8["v8\n50 features\n74.8% acc\n(CUSUM enabled)"]:::exp
    v8 --> v9["v9\n51 features\n77.5% acc"]:::exp
    v9 --> v9r["v9_rmoe\n51 features\n77.5% acc\n(regime-MOE)"]:::dep
    v9 --> v10["v10\n32 features\n77.0% acc\n(Phase 1-6, 118→32)"]:::exp
    v10 --> v11["v11\n31 features\n87.5% acc"]:::prod
    v11 --> v12["v12\n32 features\n76.2% acc\n(all 6 DL artifacts)"]:::exp
    v11 --> v13["v13\n60 features\n76.4% acc\n(7-expert stacker)"]:::exp
    v11 --> v14["v14\n32 features\n84.5% acc\n(edge_residual)"]:::exp

    classDef prod fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef exp fill:#92400e,stroke:#78350f,color:#fde68a
    classDef dep fill:#374151,stroke:#4b5563,color:#9ca3af
    classDef dead fill:#7f1d1d,stroke:#991b1b,color:#fca5a5
```

```
  v1 ──▶ v2 ──▶ v3 ──▶ v4 (dead end: Fear & Greed was noisy)
                  │
                  └──▶ v5 ──▶ v6 ──▶ v7 [DEPRECATED]
                       (pruned)       ──▶ v8 ──▶ v9 ──▶ v9_rmoe [DEPRECATED]
                                                  │    (uniqueness+denoise)
                                                  └──▶ v10 ──▶ v11 [PRODUCTION]
                                                       (118→32)   (129→31, 87.5% acc, 0.963 AUC)
                                                                   ├──▶ v12 [EXPERIMENTAL]
                                                                   ├──▶ v13 [EXPERIMENTAL]
                                                                   └──▶ v14 [EXPERIMENTAL]
```

| Version | Features | Accuracy | AUC | Brier | What Changed |
|---------|:--------:|:--------:|:---:|:-----:|--------------|
| v1 | 28 | 78.43% | 0.872 | 0.152 | OHLCV-only baseline |
| v2 | 38 | 79.64% | 0.883 | 0.144 | + derivatives, IV, macro |
| v3 | 51 | 79.91% | 0.885 | 0.143 | + VRP, calendar, S/R, contrarian |
| v4 | 53 | 79.37% | 0.883 | 0.145 | + Fear & Greed (regressed) |
| v5 | 33 | 80.78% | 0.892 | 0.134 | Tuned + pruned (depth=5, gamma=0.5) |
| **v6** | **36** | **80.78%** | **0.893** | **0.133** | + IBS, skewness, SMA cross |
| v7 | 44 | 76.66% | 0.890 | 0.159 | + on-chain/DeFi/options data, diverse ensemble, PBO=0.857 |
| v8 | 50 | 74.77% | 0.872 | -- | + CUSUM structural break features, PBO=0.762 |
| v9 | 51 | 77.47% | 0.879 | 0.152 | + sample uniqueness + denoise + tune, PBO=0.800 |
| v9_rmoe | 51 | 77.45% | 0.878 | 0.153 | + regime-MOE + regime conformal, PBO=0.829 |
| v10 | 32 | 76.97% | 0.883 | 0.154 | Phase 1-6 features (118 original), aggressive Boruta pruning, PBO=0.867 |
| **v11** | **31** | **87.45%** | **0.963** | **0.106** | +LLM signals, iTransformer, HMM passthrough, momentum fix (129→31 Boruta), PBO=0.838 |
| v12 | 32 | 76.21% | 0.879 | -- | All 6 DL expert artifacts, PBO=0.810 |
| v13 | 60 | 76.39% | 0.883 | -- | 7-expert stacker, less aggressive pruning |
| v14 | 32 | 84.49% | 0.941 | 0.104 | Edge residual mode (XGBRegressor), consensus selection (82→32), PBO=0.000, RMSE=0.323 |

### NFL Model Lineage

```mermaid
graph LR
    v3["v3\n418 features\n61.8% acc"]:::prod
    v4["v4\n92 features\n62.5% acc\n(underperformed)"]:::exp

    classDef prod fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef exp fill:#92400e,stroke:#78350f,color:#fde68a
```

| Version | Features | Win Acc | Win AUC | Brier | Spread MAE | Total MAE | Status |
|---------|:--------:|:-------:|:-------:|:-----:|:----------:|:---------:|--------|
| **v3** | **418** | **61.76%** | **0.661** | **0.229** | **10.49** | **10.89** | Production |
| v4 | 92 | 62.50% | 0.677 | 0.225 | 10.33 | 10.99 | Experimental |

### MLB Model Lineage

| Version | Features | Win Acc | Win AUC | Brier | Status |
|---------|:--------:|:-------:|:-------:|:-----:|--------|
| v1 | 44 | 52.93% | 0.534 | 0.251 | Experimental |
| **v2** | **80** | **56.12%** | **0.564** | **0.246** | **Experimental** |

### NHL Model Lineage

| Version | Features | Win Acc | Win AUC | Brier | Status |
|---------|:--------:|:-------:|:-------:|:-----:|--------|
| **v1** | **54** | **58.82%** | **0.646** | **0.237** | **Experimental** |

### Weather Model Lineage

| Version | Features | Description | Status |
|---------|:--------:|-------------|--------|
| **v2** | **34** | Bias-corrected GFS + XGBoost, 4-season bias, logistic snow gate, PAVA monotonicity, GFS ensemble | Experimental |

### Equities Model Lineage

```
  v0 (placeholder) ──▶ v1 ──▶ v2 ──▶ v3 ──▶ v4 (90d target)
                                       │
                                       └──▶ v5 ──▶ v6 ──▶ v7 (cross-sectional rank)
                                                           ├──▶ v7_5d, v7_63d (horizon variants)
                                                           ├──▶ v7a_short, v7b_aggressive (param variants)
                                                           └──▶ v7_final ──▶ v8_5d, v8_10d, v8_21d
                                                                             └──▶ v9 ──▶ v10a_binary
                                                                                       ──▶ v10b_short
                                                                                       ──▶ v10c_reg
```

| Version | Target | Features | Key Metric | Status |
|---------|--------|:--------:|------------|--------|
| v0 | -- | 108 | -- (placeholder, no artifacts) | Deprecated |
| v1 | outperformance_30d | 40 | AUC 0.490 | Experimental |
| v2 | outperformance_30d | 63 | AUC 0.477 | Experimental |
| v3 | outperformance_30d | 71 | AUC 0.467 | Experimental |
| v4 | outperformance_90d | 63 | AUC 0.494 | Experimental |
| v5 | cross_sectional_rank_21d | 24 | IC -0.018 | Experimental |
| v6 | cross_sectional_rank_21d | 27 | IC -0.002 | Experimental |
| v7 | cross_sectional_rank_21d | 26 | IC -0.054 | Experimental |
| v7_final | cross_sectional_rank_21d | 24 | IC 0.053 | Experimental |
| v7a_short | cross_sectional_rank_21d | 24 | IC 0.053 | Experimental |
| v7b_aggressive | cross_sectional_rank_21d | 24 | IC 0.027 | Experimental |
| v7_5d | cross_sectional_rank_5d | 42 | IC 0.001 | Experimental |
| v7_63d | cross_sectional_rank_63d | 32 | IC -0.001 | Experimental |
| v8_5d | cross_sectional_rank_5d | 46 | IC 0.020 | Experimental |
| v8_10d | cross_sectional_rank_10d | 46 | IC 0.005 | Experimental |
| v8_21d | cross_sectional_rank_21d | 23 | IC 0.026 | Experimental |
| v9 | cross_sectional_rank_21d | 32 | IC 0.018 | Experimental |
| v10a_binary | outperformance_21d | 28 | AUC 0.492 | Experimental |
| v10b_short | outperformance_21d | 22 | AUC 0.508 | Experimental |
| v10c_reg | cross_sectional_rank_21d | 32 | IC 0.005 | Experimental |

> **Key insight**: equities prediction remains near-random across all formulations (AUC ~0.50, IC ~0.00). The v7_final and v8_21d cross-sectional rank models show the most promise (IC 0.053 and 0.026) but are not actionable. The efficient market hypothesis remains a formidable adversary for short-horizon outperformance targets.

### Economics Model Lineage

| Version | Features | Description | Status |
|---------|:--------:|-------------|--------|
| Bayesian v1 | 17 | 2-regime HMM Stan, 4000 draws, Rhat 1.003 | Deprecated |
| Bayesian v2 | 15 | Distributional model, constant sigma, Rhat 1.008 | Deprecated |
| **Bayesian v3** | **15** | Improved MCMC (6000 draws, treedepth=14, adapt_delta=0.97), Rhat 1.004, ESS 1757, per-indicator CPI K=1 model | **Production** |

## Metrics Progression

### Crypto Accuracy & AUC Over Versions

```mermaid
xychart-beta
    title "Crypto Model Metrics by Version"
    x-axis ["v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13", "v14"]
    y-axis "Score" 0.7 --> 1.0
    line "AUC" [0.872, 0.883, 0.885, 0.883, 0.892, 0.893, 0.890, 0.872, 0.879, 0.883, 0.963, 0.879, 0.883, 0.941]
    line "Accuracy" [0.784, 0.796, 0.799, 0.794, 0.808, 0.808, 0.767, 0.748, 0.775, 0.770, 0.875, 0.762, 0.764]
```

### Crypto Brier Score (Lower is Better)

```mermaid
xychart-beta
    title "Crypto Brier Score by Version"
    x-axis ["v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13", "v14"]
    y-axis "Brier" 0.10 --> 0.17
    line "Brier" [0.152, 0.144, 0.143, 0.145, 0.134, 0.133, 0.159, 0.163, 0.152, 0.154, 0.106, 0.155, 0.155, 0.104]
```

### Feature Count vs Accuracy

```mermaid
xychart-beta
    title "Feature Count vs Accuracy (Crypto)"
    x-axis ["v1 (28)", "v2 (38)", "v3 (51)", "v4 (53)", "v5 (33)", "v6 (36)"]
    y-axis "Accuracy" 0.78 --> 0.82
    line "Accuracy" [0.784, 0.796, 0.799, 0.794, 0.808, 0.808]
```

## Feature Importance (Production Models)

### Crypto v11 — Top 15 Features (by Boruta selection)

```
  Feature                  Importance
  ─────────────────────────────────────────────────────
  moneyness                ████████████████████████████████████  34.9%
  norm_distance            ██████████████████                   17.4%
  month_sin                ████                                  3.5%
  yield_curve              ███                                   2.4%
  vol_of_vol               ██                                    2.2%
  days_to_cpi              ██                                    2.0%
  days_to_fomc             ██                                    2.0%
  rsi_14                   ██                                    2.0%
  dxy                      ██                                    1.9%
  tte_days                 ██                                    1.8%
  ret_14d                  ██                                    1.8%
  ret_90d                  ██                                    1.7%
  drawdown_from_ath        ██                                    1.6%
  donchian_position        ██                                    1.6%
  vol_ratio_7d             ██                                    1.5%
```

### Crypto v11 — Feature Groups

```mermaid
pie title Feature Importance by Group (Crypto v6)
    "Contract Structure (moneyness, distance, tte)" : 54.1
    "Momentum (returns, RSI, trend, drawdown)" : 10.5
    "Calendar (FOMC, CPI, month, day-of-week)" : 9.7
    "Volatility (vol, vol-of-vol, Parkinson)" : 8.5
    "Macro (yield curve, DXY, VIX)" : 7.1
    "Microstructure (IBS, skew, SMA, S/R)" : 6.6
    "Volume (relative)" : 0.9
```

### NFL v3 — Top 10 Features

```
  Feature                        Importance
  ──────────────────────────────────────────────────────
  consensus_spread               ████                     3.5%
  opening_consensus              ██                       2.3%
  home_off_rush_yds_per_game     ██                       2.2%
  away_off_first_down_rate       ██                       1.7%
  opp_adj_rush_efficiency        ██                       1.7%
  res_nfelo_epa_weight_diff      █                        1.5%
  opp_adj_late_down_pass_epa     █                        1.4%
  injury_advantage               █                        1.4%
  sov_away                       █                        1.4%
  home_off_scoring_drives_pct    █                        1.3%
```

> NFL v3 has 418 features with a flat importance distribution — no single feature dominates, reflecting the multivariate nature of NFL prediction. The nfl_v4 experiment pruned to 92 features with slightly better accuracy (62.5% vs 61.8%) and AUC (0.677 vs 0.661).

## Model Lifecycle

```mermaid
stateDiagram-v2
    [*] --> experimental : sibyl train
    experimental --> staging : sibyl model promote --to-status staging
    staging --> production : sibyl model promote --to-status production
    production --> deprecated : new model promoted
    experimental --> deprecated : underperformed
    staging --> deprecated : failed validation

    note right of production
        Only 1 production model
        per domain at a time.
        Promoting auto-demotes
        the current production.
    end note
```

```
  Status Definitions:
  ───────────────────────────────────────────────────────
  production    Active in live/paper trading pipelines
  staging       Validated, pending promotion
  experimental  Under evaluation, may not be viable
  deprecated    Superseded by a newer version
```

## Directory Structure

Each model version is a directory containing JSON artifacts:

```
  models/
  ├── registry.json              ← gitignored local cache; PG is the catalog SoT (ADR-011)
  │
  ├── crypto_v11/                ← Production crypto model
  │   ├── model.json             ← XGBoost model (JSON dump)
  │   ├── features.json          ← Ordered feature name list (31 features)
  │   ├── metrics.json           ← Accuracy, AUC, Brier, sample counts
  │   ├── platt.json             ← Platt calibration coefficients
  │   └── feature_importance.json← Per-feature gain importance
  │
  ├── nfl_v3/                    ← Production NFL model
  │   ├── win_prob_model.json    ← Win probability XGBoost
  │   ├── spread_model.json      ← Spread prediction XGBoost
  │   ├── total_model.json       ← Total points XGBoost
  │   ├── feature_names.json     ← 418 feature names
  │   └── metadata.json          ← Training config + metrics
  │
  ├── crypto_v1/ ... crypto_v10/ ← Deprecated/experimental crypto versions
  ├── crypto_v12/, crypto_v13/, crypto_v14/ ← Experimental crypto versions
  ├── economics_bayesian_v1/     ← Deprecated: original 2-regime HMM
  ├── economics_bayesian_v2/     ← Deprecated: distributional model
  ├── economics_bayesian_v3/     ← Production: improved MCMC + CPI model
  ├── equities_v1/ ... equities_v6/ ← Experimental outperformance models
  ├── equities_v7*/              ← Cross-sectional rank variants (5 variants)
  ├── equities_v8*/              ← Horizon sweep variants (5d/10d/21d)
  ├── equities_v9/               ← Cross-sectional rank, 2yr train window
  ├── equities_v10*/             ← Binary/short/regression variants
  ├── sector_etf_v1/             ← Sector rotation ETF model
  ├── mlb_v1/, mlb_v2/           ← Experimental MLB versions
  ├── nhl_v1/                    ← Experimental NHL version
  ├── weather_v2/                ← Experimental weather version
  └── nfl_v4/                    ← Experimental NFL version
```

### Production Enhancements (not in model dir)

Production models are augmented at load time with components stored alongside or computed online:

```
  Model Artifacts (on disk)         Runtime Augmentation (factory)
  ─────────────────────────         ──────────────────────────────
  model.json (XGBoost)         +    5-seed ensemble (seeds 42-46)
  platt.json (calibration)     +    BetaCalibrator (Kull 2017)
  features.json                +    Venn-ABERS intervals
                               +    DirichletStacker (ML+BS weights)
                               +    CatBoostMetaStacker (8 meta-features)
                               +    MetaLabeler (profitability gate)
                               +    BorutaSHAPSelector (optional)
```

## Hyperparameters

### Crypto v11

| Parameter | Value | Notes |
|-----------|-------|-------|
| `max_depth` | 5 | Shallow trees for generalization |
| `gamma` | 0.5 | Pruning threshold |
| `min_child_weight` | 10 | Conservative leaf splits |
| `n_features` | 31 | Boruta-pruned from 129 original |
| `val_year` | 2025 | Temporal holdout |
| `stacker` | DirichletStacker (up to 12) | ML, BS, Options, TabPFN, TFT, ChronosLite, PatchTST, Mamba, iTransformer, KAN, WaveNet, Bayesian |

### NFL v3

| Parameter | Value | Notes |
|-----------|-------|-------|
| `max_depth` | 6 | Deeper trees (richer feature space) |
| `learning_rate` | 0.1 | Standard |
| `n_estimators` | 500 | With early stopping |
| `subsample` | 0.8 | Row sampling |
| `colsample_bytree` | 0.8 | Feature sampling |
| `reg_alpha` | 0.1 | L1 regularization |
| `reg_lambda` | 1.0 | L2 regularization |

## CLI Access

```bash
sibyl model list                               # List all registered models
sibyl model show crypto_v6                     # Full details + metrics
sibyl model compare crypto_v5 crypto_v6        # Side-by-side comparison
sibyl model promote crypto_v7 --to-status production   # Promote (auto-demotes old)
sibyl model scan --models-dir models           # Discover unregistered models
```

## Training New Models

```bash
# Crypto
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl train crypto --tune --mlflow --experiment my-exp

# NFL
sibyl train nfl --seasons 2022,2023,2024 --val-season 2025

# MLB
sibyl train mlb --seasons 2022,2023,2024 --val-season 2025

# NHL
sibyl train nhl --seasons 2022,2023,2024 --val-season 2025

# Weather
sibyl train weather --data-dir data/weather
```
