# GEMINI — Equities Alpha Development Report (v6 Structural Alpha)
**Date**: 2026-03-03
**Status**: v6 Structural Foundation Complete (Ready for Training)

## Executive Summary
This session successfully transitioned the equities domain from isolated stock modeling to a relational, multi-horizon structural alpha framework (v6). We leveraged FMP Premium data to build a peer-dependency graph and implemented advanced labeling for idiosyncratic residual returns.

## Structural Upgrades (v6)
### 1. Relational Alpha & Peer Dependency
- **FmpPeerFetcher**: Implemented a modern fetcher using the `/stable/company-screener` endpoint to identify industry peers.
- **Relational Features**: Integrated `peer_avg_momentum` (1m/3m) and `peer_relative_valuation` into the extractor.
- **Ingestion**: Updated CLI and `EquityIngestion` to support targeted peer data collection via `--tickers`.

### 2. Multi-Horizon & Residual Labeling
- **TargetGenerator**: Created a unified labeling engine in `labeling.py`.
- **Idiosyncratic Alpha**: Implemented idiosyncratic (residual) return calculation using rolling beta against market benchmarks (e.g., SPY).
- **Timeframes**: Standardized on 5-day (tactical), 21-day (swing), and 60-day (fundamental) horizons.

### 3. Pipeline Hardening
- **Trainer Fixes**: Resolved a critical `NameError` in the sample loop and optimized cross-ticker pre-calculations.
- **CLI Enhancement**: Added the `--v6` flag to `sibyl train equities` to trigger the new structural alpha mode.
- **Test Robustness**: Updated unit tests with comprehensive mocks and UTC-localized date handling.

## Previous Progress (v5 Recap)
- **Bayesian Expert**: Integrated a multi-regime Bayesian ensemble using macro/sector indicators.
- **Risk Hardening**: Implemented sector concentration limits (max 30% per GICS sector) in the unified `RiskManager`.
- **Ensemble**: Enabled `DirichletStacker` for online responsibility-weighted model combination.

## Final Status
The Equities v6 pipeline is now fully instrumented. The structural foundation for relational alpha is complete, and the system is ready for unified v6 model training.
