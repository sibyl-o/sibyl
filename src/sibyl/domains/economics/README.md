# Economics Domain

Macro indicator contracts on Kalshi: Fed rate decisions, CPI, GDP, and payrolls. Uses a rule-based model (not ML) because economic events are too infrequent for training (8-12x/year). Primary data source: FRED API.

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
          (rule-based, no ML)
                     │
                     ▼
          EconomicsFeatureExtractor
          (17 features from FRED)
                     │
                     ▼
          Threshold logic:
          - Rate regime (tightening/easing/hold)
          - Yield curve inversion
          - Prior release momentum
          - VIX regime detection
```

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
