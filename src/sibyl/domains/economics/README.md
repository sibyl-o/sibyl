# Economics Domain

Macro indicator contracts on Kalshi: Fed rate decisions, CPI, GDP, and payrolls. Uses a **hybrid rule-based + Bayesian** model because economic events are too infrequent for pure ML (8-12x/year). The Bayesian expert is a 2-regime switching Stan HMM trained on 6 years of FRED data. Primary data source: FRED API.

## Model Architecture

```
Contract ID ──▶ EconomicsContractParser
                     │
        ┌────────────┼────────────┬───────────────┐
        ▼            ▼            ▼               ▼
    KXCPI-*     KXGDP-*    KXRATECUTCOUNT-*   KXPAYROLLS-*
    cpi         gdp         rate_cuts          payrolls
        │            │            │               │
        └────────────┼────────────┴───────────────┘
                     ▼
          EconomicsPredictionModel
          (rule-based + Bayesian, 50/50 blend)
                     │
            ┌────────┴────────┐
            ▼                 ▼
     Rule-based logic    EconomicsBayesianExpert
     (thresholds)        (2-regime HMM Stan)
            │                 │
            └────────┬────────┘
                     ▼
          EconomicsFeatureExtractor
          (17 features from FRED)
```

**Bayesian expert**: 2-regime (hawkish/dovish) switching logistic regression via Stan HMM. Trained on 310 weekly FRED observations (2020-2026). 4000 posterior draws, Rhat max 1.003, 0 divergences. Regime-marginalized: P(Y=1) = Σ_k P(regime=k) * E[sigmoid(X @ β_k)]. Online regime updating via softmax re-weighting after each observation.

Max confidence capped at 0.65 -- macro events have high inherent uncertainty.

## Feature Extractor (17 features, 5 groups)

| Group | Count | Features |
|-------|-------|----------|
| Rates | 5 | fed_funds_rate, yield_10y, yield_2y, yield_curve, rate_momentum |
| Volatility | 3 | vix, vix_change_7d, vix_level (categorical) |
| Calendar | 4 | days_to_fomc, is_fomc_week, days_to_cpi, post_fomc_hours |
| Trend | 3 | dxy, dxy_change_30d, rate_trend_90d |
| Consensus | 2 | prior_value, surprise_direction |

FRED series used: DFF, DGS10, DGS2, VIXCLS, DTWEXBGS

## Contract Parser Patterns (4 + generic fallback)

| Pattern | Type | Example |
|---------|------|---------|
| `KXCPI-{YY}{MON}` | cpi | `KXCPI-26FEB` |
| `KXCPI-{YY}{MON}-{T\|B}{VALUE}` | cpi (threshold) | `KXCPI-26FEB-T3.5` |
| `KXGDP-{YY}Q{1-4}` | gdp | `KXGDP-26Q1` |
| `KXGDP-{YY}Q{1-4}-{T\|B}{VALUE}` | gdp (threshold) | `KXGDP-26Q1-T2.0` |
| `KXRATECUTCOUNT-{YY}{MON}{DD}` | rate_cuts | `KXRATECUTCOUNT-26DEC31` |
| `KXPAYROLLS-{YY}{MON}` | payrolls | `KXPAYROLLS-26FEB` |
| `KXPAYROLLS-{YY}{MON}-{T\|B}{VALUE}` | payrolls (threshold) | `KXPAYROLLS-26FEB-T200` |

Direction: `T` = above, `B` = below. Generic fallback catches any unrecognized suffix.

## Contract Generator

`generate_paper_contracts()` creates Kalshi-format contract IDs for upcoming macro events (90-day horizon):
- Year-end rate cut count: `KXRATECUTCOUNT-{YY}DEC31`
- Monthly CPI: `KXCPI-{YY}{MON}`
- Monthly payrolls: `KXPAYROLLS-{YY}{MON}`
- Quarterly GDP: `KXGDP-{YY}Q{N}`

## Data Sources

| Source | Series | Usage |
|--------|--------|-------|
| FRED API | DFF (fed funds rate) | Current rate, regime detection |
| FRED API | DGS10, DGS2 | Yield curve, term spread |
| FRED API | VIXCLS | Volatility regime |
| FRED API | DTWEXBGS | Dollar index, trend |
| Shared calendar | FOMC/CPI dates | Event proximity features |

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `EconomicsDomainPlugin` -- 4 feature health groups, macro data injection |
| `parser.py` | `EconomicsContractParser` -- 4 indicator patterns + generic fallback |
| `model.py` | `EconomicsPredictionModel` -- rule-based, FRED-driven threshold logic |
| `features.py` | `EconomicsFeatureExtractor` -- 17 features across 5 groups |
| `contract_generator.py` | `generate_paper_contracts()` -- upcoming macro event IDs |
| `bayesian_expert.py` | `EconomicsBayesianExpert` -- regime-switching Stan model, R/Stan training pipeline |
| `bayesian/` | Stan model (`regime_switching.stan`), R scripts (`train_economics.R`, `export_posterior.R`) |

## Trained Bayesian Expert (v1)

| Metric | Value |
|--------|-------|
| Training data | 310 weekly FRED observations (2020-2026) |
| Posterior draws | 4000 (4 chains × 1000) |
| Regimes | 2 (hawkish, dovish) |
| Features | 17 (matching Python extractor) |
| Rhat max | 1.003 |
| ESS bulk min | 1438 |
| Divergences | 0 |
| Transition | [[0.983, 0.017], [0.030, 0.970]] |
| Artifact | `models/economics_bayesian_v1/bayesian/posterior.json` |

### Training

```bash
# Install R deps (once)
Rscript -e 'install.packages(c("arrow","posterior"), repos="https://cloud.r-project.org")'
Rscript -e 'install.packages("cmdstanr", repos=c("https://stan-dev.r-universe.dev","https://cloud.r-project.org"))'
Rscript -e 'cmdstanr::install_cmdstan(cores=8)'

# Train
Rscript src/sibyl/domains/economics/bayesian/train_economics.R \
  --output models/economics_bayesian_v1/bayesian

# Smoke test (synthetic data)
Rscript src/sibyl/domains/economics/bayesian/train_economics.R --test --output /tmp/econ_test
```
