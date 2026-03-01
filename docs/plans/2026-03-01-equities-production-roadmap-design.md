# Equities Production Roadmap — Design Document

**Date**: 2026-03-01
**Status**: Approved
**Target**: Dual-exchange equities trading (Alpaca direct + Kalshi prediction markets)
**Approach**: Data-first ship v1 fast, build ensemble in parallel

---

## Current State Assessment

### What exists (built)
- 108-feature extractor (35 technical + 25 fundamental + 15 LLM + 7 insider + 8 macro + 14 alternative + 4 options)
- 14 data fetchers (5 Tier 1 core + 3 Tier 2 alternative + 3 Tier 3 supplementary + macro + orchestrator)
- XGBoost trainer with Boruta+SHAP, walk-forward 4-way split, VennAbers/Beta calibration
- Walk-forward backtester (monthly rebalance, SPY benchmark, Sharpe/IR/drawdown metrics)
- Claude LLM analyst (15-signal structured analysis with analysis cache)
- OptionsSignalGenerator (Python → IPC → OCaml sibyl-dx derivatives engine)
- Market scanner, paper trading config, 342 tests passing
- AlpacaClient (REST + paper mode, options chain/snapshot/order)
- OCaml sibyl-dx (BS/SVI/SABR/Heston/Rough Heston pricing, delta hedge, deep hedger, vol arb, market maker)

### What's missing (gaps)
1. **Zero data ingested** — `data/equities/` has only 1 AAPL analysis parquet
2. **No trained model** — `models/equities_v1/` does not exist
3. **model._extract_features() is stale** — only passes 5 of 11 params to extractor.extract()
4. **trainer._build_feature_matrix() is stale** — same issue, doesn't load new data types
5. **plugin.get_prediction_context() doesn't compute signals** — loads raw DataFrames but doesn't call compute_*_signals() static methods
6. **No BayesianExpert** — all other domains (crypto, economics, NHL, MLB) have one
7. **No DirichletStacker ensemble** — crypto has up to 11 experts
8. **No Kalshi contract generator** — MLB/NHL have them for market scanning
9. **No `sibyl train equities` CLI command** — trainer exists but no CLI entry point
10. **No systemd service** — no automated execution

---

## Phase 1: Data Foundation & Wiring Fixes

### 1A: Run Full Ingestion
Execute `sibyl ingest equities all` for 100 tickers. Expected output:
- `data/equities/prices/` — 100 parquet files (2+ years daily OHLCV from Polygon)
- `data/equities/fundamentals/` — 100 parquet files (ratios + key metrics from FMP)
- `data/equities/insider/` — ~60 parquet files (Form 4 from SEC EDGAR)
- `data/equities/earnings/` — 100 parquet files (surprise history from FMP)
- `data/equities/filings/` — 100 parquet files (10-K/10-Q metadata from EDGAR)
- `data/equities/news/` — 100 parquet files (headlines + sentiment from Polygon)
- `data/equities/institutional/` — 100 parquet files (13-F holdings from FMP)
- `data/equities/short_interest/` — 100 parquet files (semi-monthly from FMP)
- `data/equities/congressional/` — ~30 parquet files (STOCK Act disclosures)
- `data/equities/estimates/` — 100 parquet files (EPS estimates from FMP)

Rate limiting: ~49 minutes for 100 tickers (Polygon 12.5s, FMP 0.5s, EDGAR 0.15s).

### 1B: Fix Model Feature Wiring

**model.py `_extract_features()`** (line 294): Add 6 missing params:
```python
raw = self._feature_extractor.extract(
    prices=context.get("prices"),
    fundamentals=context.get("fundamentals"),
    llm_analysis=context.get("llm_analysis"),
    insider_signals=context.get("insider_signals"),
    macro=context.get("macro"),
    # NEW — wire alternative + options signals
    news_signals=context.get("news_signals"),
    institutional_signals=context.get("institutional_signals"),
    short_interest_signals=context.get("short_interest_signals"),
    estimates_data=context.get("estimates_data"),
    options_flow=context.get("options_flow"),
    congressional_signals=context.get("congressional_signals"),
)
```

**plugin.py `get_prediction_context()`**: Compute signals from raw DataFrames before returning context:
```python
# After loading news_df from store:
if not news_df.empty:
    from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher
    articles = news_df.to_dict("records")
    ctx["news_signals"] = EquityNewsFetcher.compute_news_signals(articles)
```
Same pattern for institutional_signals, short_interest_signals, congressional_signals, options_flow.

**trainer.py `_build_feature_matrix()`**: Load new data types from store per ticker and pass signals to extractor.

### 1C: Add `sibyl train equities` CLI Command

Follow crypto training CLI pattern:
```bash
sibyl train equities [--output-dir models/equities_v1] [--no-boruta]
```

---

## Phase 2: Train v1 & Establish Baseline

### Training Pipeline (already built)
1. Load data from 100 tickers × 2+ years → ~50K+ samples
2. 108-feature extractor → Boruta+SHAP prunes to ~40-60 features
3. Binary target: stock outperforms cross-sectional median over next 30 days
4. Walk-forward: 3yr train / 1yr val (60% ES + 40% cal) / 6mo test
5. VennAbers + Beta calibration
6. Save to `models/equities_v1/`

### Expected Baseline
Stock outperformance is harder than crypto (efficient market):
- Accuracy: 52-55% (even 52% is profitable with proper sizing)
- AUC: 0.53-0.58
- Brier: < 0.25

### Backtesting
Run `EquityBacktester` with trained model:
- Monthly rebalance, top 20 stocks by predicted outperformance
- SPY benchmark comparison
- Metrics: Sharpe ratio, max drawdown, information ratio, turnover
- Transaction cost: 5 bps (realistic for liquid large-caps)

---

## Phase 3: Dual Exchange Paper Trading

### 3A: Alpaca Direct Trading (Primary)

**Stock selection**: Monthly rebalance → top-N ranked by outperformance probability.
**Options overlay**: OptionsSignalGenerator → IPC → OCaml sibyl-dx for:
- Covered calls on top holdings (income, low risk first)
- Directional options (after model confidence validated)

**Config**: `configs/paper_equities_alpaca.toml`
**Systemd**: `deploy/systemd/sibyl-equities-paper.service`

### 3B: Kalshi Prediction Markets (Secondary)

**New modules needed**:
- `contract_generator.py` — map tickers to Kalshi equity contract IDs
- Enhance `scanner.py` to query Kalshi API for active equity contracts
- Wire into existing `LiveTrader` + `DirectionalStrategy`

**Reality check**: Kalshi equity contract availability is limited/seasonal. Alpaca is the more reliable path. Wire Kalshi when contracts are available.

### 3C: Paper Validation Criteria
Run paper trading for 30+ days before live deployment:
- Positive Sharpe ratio (> 0.5 annualized)
- Max drawdown < 15%
- Model calibration within 5% of predicted probabilities
- No systematic execution errors

---

## Phase 4: Ensemble & Alpha Maximization (Parallel Track)

Build while v1 paper trades. Each component is independently valuable.

### 4A: EquitiesBayesianExpert (R/Stan)
Sector rotation regime model:
- 2-regime HMM (risk-on vs risk-off) on sector returns
- 17 macro features from FRED (VIX, yield curve, credit spread, etc.)
- Stan model with ordered intercepts (prevents label switching)
- Weekly data, conjugate priors
- Reuses `BayesianExpert` base class + `train_equities_bayesian.R`

### 4B: DirichletStacker (3-4 Experts)
Wire into DirichletStacker ensemble:
1. **ml** — XGBoost base model (v1)
2. **bayesian** — EquitiesBayesianExpert (regime priors)
3. **llm** — Claude analyst signals (15-signal structured, already built)
4. **tabpfn** — TabPFN zero-shot (if sample count < 10K)

### 4C: Cross-Asset Signals
Leverage other 6 domains for unique alpha:
- Crypto regime (BTC correlates with NASDAQ risk-on/risk-off)
- Economics model output (recession probability, inflation expectations)
- Congressional trades (already built, unique non-public signal)

### 4D: Sector Rotation Overlay
Beyond stock-picking, add portfolio-level strategy:
- `CorrelationRegimeDetector` on sector ETFs (already built)
- HRP allocation across sectors (already built)
- Monthly: sector weights × within-sector stock selection

### 4E: Options Strategy Expansion (OCaml sibyl-dx)
Full derivatives stack already available:
- Delta hedging for existing equity positions
- Vol surface arbitrage (SVI/SABR/Heston/Rough Heston)
- Deep hedging (Bühler et al. 2019, NN policy)
- Covered calls → put spreads → directional → vol arb (graduated risk)

---

## Phase 5: Production Hardening

### Monitoring
- OpsDashboard already has `/api/equities` endpoint — verify data flow
- `FeaturePSIMonitor` for 108-feature drift
- `CalibrationDriftDetector` on Bayesian tracker
- `ExecutionQualityTrigger` for retrain signals
- `SignalCorrelationMonitor` for prediction-vs-outcome drift

### Risk
- 6-layer hierarchy applies (KillSwitch → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate)
- New: max sector concentration (no > 30% in one sector)
- New: correlation-aware position limits (correlated stocks share limit)

### Deployment
- `sibyl-equities-paper.service` systemd unit
- Ingest cron: daily after market close (4:30 PM ET)
- Retrain: monthly or on ExecutionQualityTrigger

---

## Implementation Sequence

```
Phase 1 (Week 1) — Foundation:
  1. Fix model.py _extract_features() to pass all 11 params
  2. Fix plugin.py get_prediction_context() to compute signals from raw data
  3. Fix trainer.py _build_feature_matrix() to load new data types
  4. Add `sibyl train equities` CLI command
  5. Run `sibyl ingest equities all` (49 min)
  6. Smoke test: verify parquet files exist for all data types

Phase 2 (Week 1-2) — Train & Backtest:
  7. Train equities v1 XGBoost
  8. Run backtest against SPY benchmark
  9. Evaluate: if AUC > 0.52, proceed; if not, debug features

Phase 3 (Week 2-3) — Paper Trading:
  10. Wire Alpaca paper execution (monthly rebalance loop)
  11. Create systemd service for paper trading
  12. Build Kalshi contract generator (if equity contracts available)
  13. Start 30-day paper validation

Phase 4 (Week 2-4, parallel) — Ensemble:
  14. Build EquitiesBayesianExpert (R/Stan sector regime model)
  15. Wire DirichletStacker with ml + bayesian + llm experts
  16. Add cross-asset signals (crypto regime, economics output)
  17. Retrain v2 with ensemble

Phase 5 (Week 4+) — Production:
  18. Monitor paper results, calibration drift
  19. Add sector concentration limits to risk
  20. Deploy live (after 30+ days validation)
```

---

## Files Summary

### New Files (~10)
| File | Purpose |
|------|---------|
| `src/sibyl/domains/equities/bayesian_expert.py` | R/Stan sector regime BayesianExpert |
| `src/sibyl/domains/equities/contract_generator.py` | Kalshi equity contract ID generator |
| `src/sibyl/domains/equities/ingestion/train_equities_bayesian.R` | Stan training R script |
| `src/sibyl/domains/equities/ingestion/equities_bayesian.stan` | Stan model |
| `configs/paper_equities_alpaca.toml` | Alpaca paper config |
| `deploy/systemd/sibyl-equities-paper.service` | Paper trading service |
| `tests/unit/domains/equities/test_bayesian_expert.py` | BayesianExpert tests |
| `tests/unit/domains/equities/test_contract_generator.py` | Contract generator tests |

### Modified Files (~8)
| File | Changes |
|------|---------|
| `src/sibyl/domains/equities/model.py` | Wire 6 new params to _extract_features() |
| `src/sibyl/domains/equities/trainer.py` | Load new data types in _build_feature_matrix() |
| `src/sibyl/domains/equities/plugin.py` | Compute signals from raw DataFrames |
| `src/sibyl/cli/__init__.py` | Add `sibyl train equities` command |
| `src/sibyl/domains/equities/scanner.py` | Add Kalshi contract scanning |
| `src/sibyl/domains/equities/parser.py` | Handle Kalshi equity contract IDs |
| `src/sibyl/config/schema.py` | Equities-specific config fields |
| `tests/unit/domains/equities/test_model.py` | Test new signal wiring |
