# H-Series: Alpha, Risk, Ensemble, Execution

## Goal

Close the remaining 13 proposed research registry items across 4 strategic directions: better features (vol surface, volume bars), proactive risk (drawdown prediction, dynamic EVT), ensemble depth (TabPFN, covariance denoising), and execution edge (implementation shortfall, propagator impact).

## Architecture

8 phases, ordered so each layer benefits from prior work. Features first (richer signals), risk second (protect capital), ensemble third (combine better), execution last (minimize leakage). Minimal inter-phase dependencies — H8 requires H7's data, all others are independent.

## Phases

### H1: Vol Surface Fitting
- Extend `OptionsImpliedCalculator` with SVI parameterization (Gatheral 2004)
- SVI model: `w(k) = a + b(ρ(k-m) + √((k-m)²+σ²))` where k = log-moneyness
- Fit to Deribit option chain IV data (already fetched by `OptionsFetcher`)
- Extract 5 surface features: atm_vol, skew_slope, smile_curvature, term_structure_slope, put_call_vol_spread
- Wire into CryptoFeatureExtractor (83→88 features)
- New: `src/sibyl/domains/crypto/vol_surface.py` (~200 LOC)
- Modify: `features/extractor.py`, `options_implied.py`

### H2: Volume/Dollar Bars
- New `bar_aggregators.py` with DollarBarAggregator and VolumeBarAggregator
- Historical Deribit trade ticks via REST → aggregate → parquet storage
- Derive 4 features: bar_duration_variance, volume_clock_speed, dollar_bar_return_autocorr, bar_volume_imbalance
- Training-time only (like frac-diff) — features computed during `sibyl train`
- New: `src/sibyl/domains/crypto/data/bar_aggregators.py` (~200 LOC)
- Modify: `features/extractor.py`, `data/store.py`, `trainer.py`

### H3: Drawdown Predictor
- XGBoost classifier: P(drawdown > 5% in next 7 days)
- Features: win_rate_30d, realized_vol_30d, consecutive_losses, vpin_toxicity, hmm_regime, max_dd_7d, sharpe_7d
- Layer 0 in risk hierarchy (before KillSwitch) — scales all Kelly caps by `1 - P(DD)`
- Trains on paper trading PnL history (DrawdownMonitor snapshots)
- New: `src/sibyl/risk/drawdown_predictor.py` (~250 LOC)
- Modify: `risk/manager.py`, `config/schema.py`, `cli/factory.py`

### H4: Dynamic POT-EVT
- Extend TailRiskEstimator with sliding-window refit
- Exponentially weighted observations (half-life configurable)
- Periodic refit trigger (every N settlements or daily)
- SettlementBus subscriber for automatic updates
- Modify: `risk/tail_risk.py` (~100 LOC additions), `cli/factory.py`

### H5: TabPFN Ensemble Member
- Add TabPFN as 4th expert in DirichletStacker: ["ml", "bs", "catboost", "tabpfn"]
- Zero-shot prediction — no training, uses in-context learning on feature matrix
- Graceful degradation if tabpfn not installed (optional dependency)
- New: `src/sibyl/learning/tabpfn_expert.py` (~150 LOC)
- Modify: `dirichlet_stacker.py`, `domains/crypto/model.py`, `trainer.py`

### H6: Covariance Denoising
- Marchenko-Pastur random matrix theory denoising
- Replace `np.eye(n) × 0.01` in BlackLittermanAllocator with denoised sample covariance
- Eigenvalue clipping: replace eigenvalues below MP upper bound with mean of clipped
- New: `src/sibyl/trading/covariance_denoising.py` (~150 LOC)
- Modify: `portfolio_allocator.py`

### H7: Implementation Shortfall Tracker
- Per-trade execution quality measurement
- Benchmarks captured at signal time: mid_price, best_bid, best_ask, vwap_5min
- Cost decomposition: delay_cost, market_impact, opportunity_cost (in basis points)
- TradeLogger extension: log_benchmark() at signal time, log_shortfall() at fill
- `sibyl execution-report` CLI command
- New: `src/sibyl/monitoring/implementation_shortfall.py` (~250 LOC)
- Modify: `monitoring/trade_logger.py`, `execution/trade_executor.py`, `cli/__init__.py`

### H8: Propagator Impact Model
- Bouchaud transient impact: impact(t) = η × v^δ × t^(-γ)
- Calibrate η, δ, γ from H7's shortfall data (OLS on log-log)
- Replace linear impact_coeff in DynamicCostModel with propagator-based estimate
- Pre-trade: predict expected impact given queue position and order size
- Feedback loop: shortfall → recalibrate → adjust cost model
- New: `src/sibyl/execution/propagator_model.py` (~200 LOC)
- Modify: `trade_executor.py` (DynamicCostModel extension)

## Dependency Graph

```
H1 (Vol Surface)     H2 (Dollar Bars)     [independent]
H3 (DD Predictor)    H4 (Dynamic EVT)     [independent]
H5 (TabPFN)          H6 (Cov Denoising)   [independent]
H7 (Impl Shortfall)                        [independent]
         ↓
H8 (Propagator)                            [depends on H7]
```

## Testing Strategy

Each phase: ~25-40 unit tests following existing patterns. Total: ~250 new tests.

## Registry Updates

All 8 items move from `proposed` to `implemented`. Remaining after H-series: 5 items (ppo-strategy-tuning, tft-crypto, stacking-ensemble, tail-gan, cusum-structural-breaks[stale]).
