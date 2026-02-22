# Crypto Domain End-to-End Audit

This audit maps the crypto domain implementation from data ingestion through execution/monitoring, based on the repository architecture in `CLAUDE.md` and the current code under `src/sibyl/domains/crypto/`.

## 1) Data Ingestion & Storage

**Primary components**
- `src/sibyl/domains/crypto/data/store.py` (`CryptoDataStore`)
- `src/sibyl/domains/crypto/data/fetcher.py` (spot OHLCV)
- `src/sibyl/domains/crypto/data/derivatives_fetcher.py`
- `src/sibyl/domains/crypto/data/iv_fetcher.py`
- `src/sibyl/domains/crypto/data/onchain_fetcher.py`
- `src/sibyl/domains/crypto/data/defi_fetcher.py`
- `src/sibyl/domains/crypto/data/macro_fetcher.py`
- `src/sibyl/domains/crypto/data/fear_greed_fetcher.py`
- `src/sibyl/domains/crypto/data/options_fetcher.py`
- `src/sibyl/domains/crypto/data/price_service.py` (`CryptoPriceService`)

**Audit notes**
- Coverage is broad (spot, derivatives, IV, on-chain, macro, sentiment, options).
- `CryptoPriceService` is wired in CLI factory for paper/live workflows.
- Storage path defaults to parquet-backed `data/crypto` flow.

## 2) Contract Parsing & Domain Routing

**Primary components**
- `src/sibyl/domains/crypto/plugin.py` (`CryptoDomainPlugin`)
- `src/sibyl/domains/crypto/parser.py` (`CryptoContractParser`)
- `src/sibyl/domains/crypto/polymarket_parser.py` (`PolymarketCryptoParser`)
- `src/sibyl/domains/crypto/contract_registry.py` (`UnifiedContractRegistry`)
- `src/sibyl/domains/crypto/contract_matcher.py` (`ContractMatcher`)

**Audit notes**
- Kalshi-style and Polymarket token-ID parsing both exist.
- Cross-exchange canonical matching layer is present (registry + matcher).

## 3) Feature Engineering

**Primary components**
- `src/sibyl/domains/crypto/features/extractor.py` (`CryptoFeatureExtractor`)
- `src/sibyl/domains/crypto/features/denoising.py` (`SavitzkyGolayDenoiser`)
- `src/sibyl/domains/crypto/correlation.py` (`EWMACorrelationTracker`)
- `src/sibyl/domains/crypto/options_implied.py` (`OptionsImpliedCalculator`)

**Audit notes**
- Feature extractor is integrated with broad market/macro/derivatives signal families.
- Denoising and correlation-aware sizing inputs are implemented.
- Options-implied probabilities are available as an additional expert input path.

## 4) Modeling, Training, Calibration, Backtesting

**Primary components**
- `src/sibyl/domains/crypto/model.py` (`CryptoPredictionModel`)
- `src/sibyl/domains/crypto/trainer.py` (`CryptoModelTrainer`)
- `src/sibyl/domains/crypto/backtest.py` (`CryptoBacktester`)
- `src/sibyl/learning/` (Dirichlet stacking, Venn-Abers intervals, beta calibration, drift tooling)

**Audit notes**
- Crypto model supports ML + BS fallback + ensemble/stacking/calibration logic from learning modules.
- Backtesting support exists and is used by `sibyl calibrate crypto`.

## 5) Strategy, Risk, Execution, Monitoring Integration

**Primary components**
- Strategy: `src/sibyl/trading/directional.py`
- Risk gates: `src/sibyl/risk/risk_manager.py` + kill switch/limits/liquidity/feature health/drift layers
- Execution: `src/sibyl/execution/trade_executor.py`, `src/sibyl/execution/dual_executor.py`, `src/sibyl/execution/arb_orchestrator.py`
- Monitoring: `src/sibyl/monitoring/` (PnL tracker, trade logger, calibration audit, alerts)
- Factory wiring: `src/sibyl/cli/factory.py`

**Audit notes**
- End-to-end path is wired through CLI factory for crypto plugin creation, price service, parser registration, and optional dual-exchange/arb orchestration.
- Calibration auditing for crypto is exposed via `sibyl calibrate crypto`.
- Drift + health monitoring are wired in production: `PCADriftDetector` (`src/sibyl/learning/feature_drift.py`) flows through `FeatureHealthChecker` (`src/sibyl/risk/feature_health.py`), and `CalibrationDriftDetector` (`src/sibyl/learning/drift_detector.py`) feeds `DriftGate` (`src/sibyl/risk/drift_gate.py`) in `RiskManager`.
- Refit recommendation infrastructure exists (`BayesianRefitTrigger`, `EloRefitTrigger`, `EconomicsRefitTrigger`), though this repository currently focuses on recommendation signaling rather than an automatic retrain scheduler loop.
- Cross-exchange slippage/cost budgeting is implemented with layered controls: strategy-level net-edge checks (`src/sibyl/trading/cross_exchange_arb.py`), per-exchange cost configuration in factory wiring, and executor-level price adjustment (`CostModel.adjusted_price` in `src/sibyl/execution/trade_executor.py`).
- IV-related fallback paths exist in crypto modeling (realized-vol and defaults) plus conservative fail-safe behavior in `OptionsImpliedCalculator` when option-derived signals are unavailable.

## 6) Clarified Gap Assessment

Based on current code wiring, the most defensible remaining gaps are:

- **Manual event-calendar maintenance**: shared FOMC/CPI calendars are file-maintained (no external auto-sync fetcher).
- **Last-mile refit automation**: refit triggers provide recommendations, but no built-in scheduler loop in this repo automatically executes retraining from those recommendations.
- **Explicit settlement-lag modeling**: cross-exchange basis-risk haircuts are present, but there is no dedicated settlement timing model for asynchronous venue settlement mechanics.

## 7) Operational Verification Checklist

Run these targeted checks to validate the crypto path end-to-end:

```bash
# 1) Crypto unit tests
uv run pytest tests/unit/domains/crypto/ -q

# 2) Cross-exchange and execution safety tests
uv run pytest tests/unit/execution/ -q

# 3) Risk path tests
uv run pytest tests/unit/risk/ -q

# 4) Calibration audit entrypoint
uv run python -m sibyl.cli calibrate crypto --help

# 5) Compare cross-exchange scanner entrypoint
uv run python -m sibyl.cli compare --help
```

If `uv` is unavailable in the environment, run the equivalent commands in your configured project virtualenv.
