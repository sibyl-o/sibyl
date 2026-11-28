# Economics Domain

Macro indicator contracts on Kalshi: Fed rate decisions, CPI, GDP, and payrolls. Uses a **hybrid rule-based + Bayesian** model because economic events are too infrequent for pure ML (8-12x/year). Three Bayesian expert versions: v1 (2-regime HMM, production), v2 (distributional, deprecated), v3 (improved MCMC + per-indicator CPI, staging). Online Bayesian updating via SettlementBus. Primary data sources: FRED API, FMP, Kalshi (FedWatch fallback).

## Model Architecture

```
Contract ID ──▶ EconomicsContractParser
                     │
        ┌──────┬─────┼──────┬────────────┬───────────────┐
        ▼      ▼     ▼      ▼            ▼               ▼
    KXCPI-* KXGDP-* KXRATE* KXPAYROLLS-* KXFEDDECISION-* KXFEDCOMBO-*
    cpi     gdp     rate_cuts payrolls    fed_decision     fed_combo
        │      │     │      │            │               │
        │      │     │      │    ┌───────┘  KXLCPIMAXYOY-*
        │      │     │      │    │          cpi_max_yoy
        └──────┴─────┼──────┴────┴──────────┘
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
          (57 features, 12 groups)
                     │
    ┌────────────────┼────────────────┐
    ▼                ▼                ▼
  FRED API      FMP API      CrossDomainSignalProvider
  (17 series)   (macro)      (equity-derived signals)
```

**Bayesian expert**: 2-regime (hawkish/dovish) switching logistic regression via Stan HMM. Trained on 310 weekly FRED observations (2020-2026). 4000 posterior draws, Rhat max 1.003, 0 divergences. Regime-marginalized: P(Y=1) = Σ_k P(regime=k) * E[sigmoid(X @ β_k)]. Online regime updating via softmax re-weighting after each observation.

Max confidence capped at 0.65 -- macro events have high inherent uncertainty.

## Feature Extractor (57 features, 12 groups)

| Group | Count | Features |
|-------|-------|----------|
| Rates | 5 | fed_funds_rate, yield_10y, yield_2y, yield_curve, rate_momentum |
| Volatility | 3 | vix, vix_change_7d, vix_level (categorical) |
| Calendar | 4 | days_to_fomc, is_fomc_week, days_to_cpi, post_fomc_hours |
| Trend | 3 | dxy, dxy_change_30d, rate_trend_90d |
| Consensus | 2 | prior_value, surprise_direction |
| Leading | 7 | icsa_4wk_avg, icsa_change_4w, ccsa_level, ism_pmi, ism_change, mfg_employment, hy_spread |
| Inflation Expectations | 4 | breakeven_10y, breakeven_5y5y, breakeven_change_30d, real_rate |
| Nowcast | 4 | gdpnow_estimate, gdpnow_change, cpinow_estimate, cpinow_change |
| Consensus V2 | 4 | consensus_estimate, consensus_surprise_z, revision_direction, actual_vs_prior |
| Prior Actuals | 4 | prior_cpi_yoy, prior_gdp_qoq, prior_payrolls_k, prior_unemployment |
| FedWatch | 4 | fedwatch_hold_prob, fedwatch_cut_prob, fedwatch_year_end_cuts, fedwatch_vs_model_divergence |
| Fed LLM | 6 | fed_hawkish_score, fed_confidence, fed_dissent_count, fed_data_dependent, fed_stance_shift, fed_risk_tilt |
| FMP Macro | 3 | treasury_10y_realtime, sector_rotation_score, market_risk_premium |
| Equity-derived | 4 | equity_sector_rotation_score, equity_credit_spread_proxy, equity_market_breadth, equity_vix_term_structure |

FRED series used (17): DFF, DGS10, DGS2, VIXCLS, DTWEXBGS, ICSA, CCSA, MANEMP, IPMAN, T10YIE, T5YIFR, BAMLH0A0HYM2, UNRATE, CPIAUCSL, GDPC1, PAYEMS, PCE

## Contract Parser Patterns (7 + generic fallback)

| Pattern | Type | Example |
|---------|------|---------|
| `KXCPI-{YY}{MON}` | cpi | `KXCPI-26FEB` |
| `KXCPI-{YY}{MON}-{T\|B}{VALUE}` | cpi (threshold) | `KXCPI-26FEB-T3.5` |
| `KXGDP-{YY}Q{1-4}` | gdp | `KXGDP-26Q1` |
| `KXGDP-{YY}Q{1-4}-{T\|B}{VALUE}` | gdp (threshold) | `KXGDP-26Q1-T2.0` |
| `KXRATECUTCOUNT-{YY}{MON}{DD}` | rate_cuts | `KXRATECUTCOUNT-26DEC31` |
| `KXPAYROLLS-{YY}{MON}` | payrolls | `KXPAYROLLS-26FEB` |
| `KXPAYROLLS-{YY}{MON}-{T\|B}{VALUE}` | payrolls (threshold) | `KXPAYROLLS-26FEB-T200` |
| `KXFEDDECISION-{YY}{MON}-{H\|C\|I}{N}` | fed_decision | `KXFEDDECISION-26MAR-H0` |
| `KXFEDCOMBO-{YY}{MON}-{CHG}-T{N}` | fed_combo | `KXFEDCOMBO-26MAR-0-T0` |
| `KXLCPIMAXYOY-{YY}-P{VALUE}` | cpi_max_yoy | `KXLCPIMAXYOY-27-P3.5` |

Direction: `T` = above, `B` = below. Fed decision codes, as the venue states them (`custom_strike`, fixture `tests/fixtures/kalshi/venue_20261128_kxfeddecision/`): `H0` = hold ("Hike 0bps", "Fed maintains rate"), `H{N}` = hike N bps, `C{N}` = cut N bps, and N = 25k+1 is ">25k" (`H26` = hike >25bps); `I` appears on no listed market and reads as a hike. Until 2026-11-28 the parser read every `H` as a hold and N as N × 25bp (#2594); the model still refuses every Fed code. Fed combo: rate change (N × 25bp, signed) + dissent threshold. CPI max YoY: annual ceiling exceedance. Generic fallback catches any unrecognized suffix.

## Contract Generator

`select_paper_contracts(markets)` picks the paper universe from the venue's own open listings (`cli/factory._make_economics_refresher` scans them at startup and every `contract_refresh_interval_seconds`). Nothing is synthesized:
- series KXFEDDECISION, KXCPI, KXGDP, KXPAYROLLS only (`DISCOVERY_SERIES`); KXRATECUTCOUNT is "Exactly N" on the venue, KXFEDCOMBO / KXLCPIMAXYOY have no settler
- the ticker parses as its series' type (drops the venue's negative strikes, which the parser cannot sign)
- a `-T` strike matches the venue's `strike_type` (`greater`) and `floor_strike`; a KXFEDDECISION outcome is one of the five codes in `FED_DECISION_TERMS` with the venue's `custom_strike` for it (listings fetched `with_custom_strike=True`)
- a two-sided quote, and the nearest open event per series (`EVENTS_PER_SERIES`)
- at most `strikes_per_event` per event (`[domains.economics]`, default `STRIKES_PER_EVENT` = 3), nearest the money: one event's strikes are one bet. The risk layer already holds the whole book in ONE correlation group (`economics`: its metadata has no `asset`/`team`), so the cap bounds how many ways one event is priced, not the exposure limit

## Data Sources

| Source | Series / Endpoint | Usage |
|--------|-------------------|-------|
| FRED API | DFF (fed funds rate) | Current rate, regime detection |
| FRED API | DGS10, DGS2 | Yield curve, term spread |
| FRED API | VIXCLS | Volatility regime |
| FRED API | DTWEXBGS | Dollar index, trend |
| FRED API | ICSA, CCSA | Weekly claims (leading indicators) |
| FRED API | IPMAN, MANEMP | Manufacturing PMI, employment |
| FRED API | T10YIE, T5YIFR | Inflation expectations (breakeven) |
| FRED API | BAMLH0A0HYM2 | High-yield spread |
| FRED API | UNRATE, CPIAUCSL, GDPC1, PAYEMS, PCE | Prior actuals |
| FMP API | Treasury rates, sector performance | Real-time macro |
| CrossDomainSignalProvider | Equities signals | Sector rotation, credit spread proxy |
| Shared calendar | FOMC/CPI dates | Event proximity features |

### Data Fetchers

| Fetcher | Source | Fallback |
|---------|--------|----------|
| `NowcastFetcher` | Atlanta Fed GDPNow, Cleveland Fed CPI nowcast | FRED proxy series (GDPC1, CPIAUCSL) |
| `FedWatchFetcher` | CME FedWatch | Kalshi rate cut contract prices |
| `ConsensusFetcher` | Consensus economics API | Cached prior values |
| `FedStatementFetcher` | federalreserve.gov (live scraping) | Local FOMC text files |

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `EconomicsDomainPlugin` -- feature health groups, macro data injection |
| `parser.py` | `EconomicsContractParser` -- 7 indicator patterns + generic fallback (10 prefixes) |
| `model.py` | `EconomicsPredictionModel` -- rule-based + Bayesian blend, distribution model, fed_decision/fed_combo/cpi_max_yoy |
| `features.py` | `EconomicsFeatureExtractor` -- 57 features across 12 groups |
| `contract_generator.py` | `select_paper_contracts()` -- the paper universe, from the venue's open listings |
| `release_calendar.py` | `expected_release_date()` / `resolution_date()` -- when a contract's outcome is determined; one schedule for the settler and the live trader's past-date universe filter |
| `venue_terms.py` | `published_value()` / `venue_outcome()` / `pricing_threshold()` / `published_cpi_change()` -- the venue's settlement TERMS (a `-T` strike is strict on the published value; `KXRATECUTCOUNT -T{N}` is exactly N), shared by the FRED reader's agreement check and the model's cut-point (#2533) |
| `bayesian_expert.py` | `EconomicsBayesianExpert` -- regime-switching Stan model, online updating |
| `bayesian_update_subscriber.py` | `BayesianUpdateSubscriber` -- SettlementBus subscriber for online regime learning |
| `backtest.py` | `EconomicsBacktester` -- historical event replay with Brier/calibration/PnL scoring |
| `prediction_cache.py` | Feature cache with 48h TTL for expensive API calls |
| `data/nowcast_fetcher.py` | GDPNow + CPI nowcast with FRED fallbacks |
| `data/fedwatch_fetcher.py` | FedWatch probabilities with Kalshi fallback |
| `data/consensus_fetcher.py` | Consensus estimates for macro indicators |
| `data/fed_statement_fetcher.py` | FOMC statement text scraping + local cache |
| `bayesian/` | Stan models + R training scripts (see below) |

### Bayesian Training Artifacts

| File | Purpose |
|------|---------|
| `bayesian/regime_switching.stan` | v1: 2-regime HMM logistic regression |
| `bayesian/regime_switching_distributional.stan` | v2/v3: distributional model with constant sigma per regime |
| `bayesian/train_economics.R` | v1 training (17 features, 310 weekly observations) |
| `bayesian/export_posterior.R` | v1 posterior export |
| `bayesian/train_economics_v2.R` | v2/v3 training (32→15 features, distributional outcome) |
| `bayesian/export_posterior_v2.R` | v2/v3 export (un-standardizes coefficients, sigma_regimes) |
| `bayesian/train_economics_v3.R` | v3 training (treedepth=14, adapt_delta=0.97) |
| `bayesian/train_cpi_model.R` | Per-indicator CPI model (K=1, 6 features) |

## Trained Bayesian Experts

### v1 (Production)

| Metric | Value |
|--------|-------|
| Training data | 310 weekly FRED observations (2020-2026) |
| Posterior draws | 4000 (4 chains × 1000) |
| Regimes | 2 (hawkish, dovish) |
| Features | 17 (matching Python extractor groups 1-5) |
| Rhat max | 1.003 |
| ESS bulk min | 1438 |
| Divergences | 0 |
| Transition | [[0.983, 0.017], [0.030, 0.970]] |
| Artifact | `models/economics_bayesian_v1/bayesian/posterior.json` |

### v2 (Deprecated — superseded by v3)

| Metric | Value |
|--------|-------|
| Training data | 318 weekly observations |
| Features | 15 (reduced from 32 for parameter-to-observation ratio) |
| Model type | Distributional: continuous outcome in bps, constant sigma per regime |
| Rhat max | 1.008 |
| ESS bulk min | 720 |
| Divergences | 0 |
| Sigma | Regime 1: 6.15 (high var) vs Regime 2: 1.63 (low var) |
| Transition | [[0.987, 0.013], [0.008, 0.992]] |

### v3 (Staging)

| Metric | Value |
|--------|-------|
| Features | Expanded to match 65-feature Python extractor (57 base + 8 KOL-thesis stress) |
| MCMC | treedepth=14, adapt_delta=0.97 (improved convergence) |
| Per-indicator | Additional CPI-specific K=1 Stan model (6 features) |
| Artifact | `models/economics_bayesian_v3/bayesian/posterior.json` |

### Training

```bash
# Install R deps (once)
Rscript -e 'install.packages(c("arrow","posterior"), repos="https://cloud.r-project.org")'
Rscript -e 'install.packages("cmdstanr", repos=c("https://stan-dev.r-universe.dev","https://cloud.r-project.org"))'
Rscript -e 'cmdstanr::install_cmdstan(cores=8)'

# Train v1
Rscript src/sibyl/domains/economics/bayesian/train_economics.R \
  --output models/economics_bayesian_v1/bayesian

# Train v3
Rscript src/sibyl/domains/economics/bayesian/train_economics_v3.R \
  --output models/economics_bayesian_v3/bayesian

# Smoke test (synthetic data)
Rscript src/sibyl/domains/economics/bayesian/train_economics.R --test --output /tmp/econ_test
```
