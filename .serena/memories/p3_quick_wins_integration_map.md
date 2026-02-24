# P3 Quick-Win Research Items: Integration Map

> **STATUS: ALL 8 ITEMS IMPLEMENTED (Session E5, 2026-02-23)**
> This document is now a historical reference. All items were implemented with +117 tests.
> See MEMORY.md session E5 entry for final implementation details.

## Summary
8 research items mapped to specific files, classes, methods, and configuration fields for implementation. All items were implemented in session E5.

---

## Item #1: Adverse Selection Cost Measurement

**Purpose**: Track and report the cost of adverse price movement between order submission and execution.

**Integration Points**:

1. **Trade Logging** (`src/sibyl/monitoring/trade_logger.py`)
   - Class: `TradeLogger`
   - Method: `log_fill()` (lines 192-209)
   - Action: Extend to capture post-fill VWAP as additional field
   - Current fields: order_price, fills (list), aggregate_fill_price
   - Add: `post_fill_vwap_5s`, `post_fill_vwap_10s` to track subsequent price movement

2. **PnL Tracking** (`src/sibyl/monitoring/pnl_tracker.py`)
   - Class: `PnLTracker`
   - Method: `record_fill()` (lines 96-176)
   - Action: Extend to compute realized adverse selection from market updates
   - Key: After FIFO matching, compute delta between fill_price and current market_price
   - Store in: `_auxiliary_fills` metadata or new `adverse_selection_cents` field

3. **Settlement Recording** (`src/sibyl/monitoring/pnl_tracker.py`)
   - Class: `PnLTracker`
   - Method: `record_settlement()` (lines 224-250)
   - Action: Correlate settlement outcome with original adverse selection impact
   - Metric: Does adverse selection predict settlement loss?

4. **Paper Monitor** (`src/sibyl/monitoring/paper_monitor.py`)
   - Class: `MonitorReading` (lines 47-71)
   - Action: Add `avg_adverse_selection_cents` to MonitorReading
   - Class: `PaperMonitorEngine`
   - Method: `_collect_from_logs()` (lines 301-401)
   - Query: `SELECT AVG(CAST(json_extract(data, '$.post_fill_vwap_5s') - json_extract(data, '$.aggregate_fill_price') AS DOUBLE)) FROM logs WHERE event = 'fill'`

5. **Config Threshold** (`src/sibyl/config/schema.py`)
   - Add to `MonitorConfig`: `adverse_selection_threshold_cents: int = 5`
   - Trigger rule in `PaperMonitorEngine.evaluate_rules()`: if avg_adverse_selection > threshold, increase `min_edge_cents`

**Estimated Effort**: 2-3 hours (mostly query extension, minimal new logic)

---

## Item #2: Alpha Decay Monitor

**Purpose**: Track predictive power degradation of signals over time to trigger model retraining.

**Integration Points**:

1. **Signal Logging** (`src/sibyl/monitoring/trade_logger.py`)
   - Class: `TradeLogger`
   - Method: `log_signal()` (lines 148-171)
   - Current: Logs prediction, edge, model_version
   - Action: Extend to store `signal_confidence` from DirectionalStrategy confidence score

2. **Settlement Calibration** (`src/sibyl/learning/calibration_tracker.py`)
   - Class: `PerModelTracker`
   - Action: Already tracks per-model settlement calibration; extend to compute windowed Brier score
   - Method: Add `compute_brier_decay(window_days: int)` returning time-series degradation

3. **Paper Monitor** (`src/sibyl/monitoring/paper_monitor.py`)
   - Class: `MonitorReading`
   - Action: Add `signal_alpha_brier_7d` and `signal_alpha_brier_30d` fields
   - Method: `_collect_from_logs()` (lines 301-401)
   - Query: Compute windowed Brier score via LogQueryEngine DuckDB
     ```sql
     SELECT 
       COUNT(*) as count,
       AVG(POWER(CAST(json_extract(data, '$.model_prob') AS DOUBLE) - 
                 CAST(json_extract(data, '$.outcome') AS INTEGER), 2)) as brier
     FROM logs WHERE event = 'settlement' AND timestamp > now() - interval '7 days'
     ```

4. **Monitor Rules** (`src/sibyl/monitoring/paper_monitor.py`)
   - Class: `PaperMonitorEngine`
   - Method: `evaluate_rules()` (lines 199-265)
   - Add Rule: "alpha_decay_detected"
   - Trigger: if brier_7d > brier_30d * 1.2 (7-day Brier >20% worse than 30-day)
   - Action: "trigger_refit" (recommend model retraining)

5. **Config Schema** (`src/sibyl/config/schema.py`)
   - Add to `MonitorConfig`: 
     - `alpha_decay_threshold_pct: float = 1.20`
     - `brier_window_days: int = 7`

6. **Factory Integration** (`src/sibyl/cli/factory.py`)
   - In `create_settlement_subscribers()`: PerModelTracker already wired; ensure Brier computation enabled

**Estimated Effort**: 2-3 hours (DuckDB window aggregation, rule addition)

---

## Item #3: Expiry Gamma Position Scaler

**Purpose**: Adjust position sizing as contracts approach expiry based on gamma (convexity of payoff).

**Integration Points**:

1. **Feature Extraction** (`src/sibyl/domains/crypto/features/extractor.py`)
   - Class: `CryptoFeatureExtractor`
   - Method: `extract()` (lines 65-102)
   - Action: Already computes TTE (Time-To-Expiry) in contract-specific features
   - Add: Compute gamma-like proxy = (price - lower_bound) / (upper_bound - lower_bound) * (1 - TTE)
   - Store in feature set (count: 80 → 84)

2. **Kelly Sizing** (`src/sibyl/trading/directional.py`)
   - Class: `DirectionalStrategy`
   - Method: `_compute_kelly_position()` or Kelly sizing logic (embedded in signal generation ~line 200+)
   - Current: Uses regime_kelly_caps, uses_wasserstein_kelly, kelly_fraction_cap
   - Add Config Field: `gamma_kelly_scaler: float = 1.0` (multiplicative)
   - Modification: Retrieve gamma feature from features dict, compute scaler = 1.0 + gamma * (1 - TTE) * gamma_kelly_scaler_coef
   - Apply: kelly_fraction = kelly_fraction_base * scaler

3. **Config Schema** (`src/sibyl/config/schema.py`)
   - Add to `DirectionalConfig`:
     - `gamma_kelly_scaler_coef: float = 0.25`
     - `gamma_kelly_enabled: bool = False` (opt-in)

4. **Factor Integration** (`src/sibyl/cli/factory.py`)
   - In `create_domain_plugin()` → CryptoDomainPlugin initialization
   - Pass gamma_kelly_enabled and gamma_kelly_scaler_coef from config

**Estimated Effort**: 1.5-2 hours (feature extraction already done, Kelly modification straightforward)

---

## Item #4: Intra-Market Micro-Arbitrage

**Purpose**: Detect YES+NO prices < 100¢ on same contract and exploit spread.

**Integration Points**:

1. **Contract Parser** (`src/sibyl/domains/crypto/contract_matcher.py`)
   - Class: `CryptoContractMatcher` or new `MicroArbDetector`
   - Method: Add `detect_arbitrage_pairs()` scanning market data
   - Logic: For each contract, check if YES_price + NO_price < 100
   - Compute spread: arb_profit = 100 - (YES + NO) - round_trip_costs

2. **Cost Modeling** (`src/sibyl/execution/trade_executor.py`)
   - Class: `DynamicCostModel`
   - Method: `round_trip_cost_cents()` (lines 77-79)
   - Action: Already computes entry + exit cost; ensure both legs included in arb spread calculation
   - Current: per_side_cost_cents() * 2
   - Verify: maker-taker asymmetry handled (buy YES at ask, sell NO at bid)

3. **Strategy Integration** (`src/sibyl/trading/directional.py` or new module)
   - New Strategy Class: `MicroArbStrategy(TradingStrategy)`
   - Method: `on_market_data()`
   - Logic:
     ```python
     arb_pairs = self._detect_pairs(market_data)  # YES+NO < 100
     for pair in arb_pairs:
         net_profit = 100 - (pair.yes_price + pair.no_price) - cost_model.round_trip_cost_cents(pair)
         if net_profit > min_arb_cents:
             # Generate paired signals: BUY YES + SELL NO
             return Signal(pair=[yes_signal, no_signal], arb=True)
     ```

4. **Risk Manager** (`src/sibyl/risk/risk_manager.py`)
   - Method: `check_signal()` (main orchestration)
   - Add: Special handling for arb pairs — both legs must pass or both rejected
   - Layer 1 (PositionLimits): Check that pairing doesn't violate net neutrality

5. **Execution** (`src/sibyl/execution/trade_executor.py`)
   - Class: `TradeExecutor`
   - Extend: Ensure atomic order pair submission (IOC for both, or none)
   - Prevent: Partial fills that break arbitrage relationship

6. **Config Schema** (`src/sibyl/config/schema.py`)
   - New: `MicroArbConfig` with fields:
     - `enabled: bool = False`
     - `min_profit_cents: int = 2`
     - `max_pair_age_ms: int = 500` (order pair freshness)

**Estimated Effort**: 3-4 hours (new strategy class, atomic pair handling, integration with executor)

---

## Item #5: Polymarket Wash Trading Volume Discount

**Purpose**: Reduce position sizing on Polymarket tokens with detected wash trading (inflated volume, low unique traders).

**Integration Points**:

1. **Polymarket Scanner** (`src/sibyl/domains/crypto/polymarket_scanner.py`)
   - Class: `PolymarketScanner`
   - Method: Add `compute_wash_trading_score(market_id)` returning (0.0, 1.0)
   - Metrics: (total_volume / (unique_traders * avg_trade_size))
   - Heuristic: volume_ratio > 10 + (market_age_days < 7) = likely wash trading

2. **Contract Registry** (`src/sibyl/domains/crypto/contract_registry.py`)
   - Class: `ContractRegistry` or `PolymarketContractMetadata`
   - Add field: `wash_trading_score: float = 0.0`
   - Update: During market refresh, compute wash_trading_score for each market

3. **Liquidity Gate** (`src/sibyl/risk/liquidity_gate.py`)
   - Class: `LiquidityConfig`
   - Add field: `wash_trading_scale_floor: float = 0.3` (min 30% of size on suspect tokens)
   - Method: `check()` (lines 70-157)
   - Add logic after spread check (line 141+):
     ```python
     if contract.platform == "polymarket" and contract.wash_trading_score > 0.6:
         scaled = min(scaled, 1.0 - contract.wash_trading_score)
     ```

4. **Config Schema** (`src/sibyl/config/schema.py`)
   - Add to `LiquidityConfig`:
     - `polymarket_wash_trading_enabled: bool = True`
     - `wash_trading_score_threshold: float = 0.6`
     - `wash_trading_scale_floor: float = 0.3`

5. **Paper Monitor** (`src/sibyl/monitoring/paper_monitor.py`)
   - Class: `MonitorReading`
   - Add: `polymarket_avg_wash_score` computed from contract metadata
   - Informational only (no automatic rule, just monitoring)

**Estimated Effort**: 2-3 hours (metric computation, LiquidityGate extension, config wiring)

---

## Item #6: Sample Uniqueness Weights

**Purpose**: Weight training samples down if they are very similar to other samples in the dataset.

**Integration Points**:

1. **Feature Space Distance** (`src/sibyl/domains/crypto/trainer.py`)
   - Class: `CryptoModelTrainer`
   - Method: `train()` (lines 74-94)
   - Add: Compute pairwise distances in feature space (use cosine similarity or Euclidean)
   - For each sample i: uniqueness_weight = 1 / (1 + mean_similarity_to_k_neighbors)
   - Library: scikit-learn `NearestNeighbors` or scipy `pdist`

2. **Weight Combination** (`src/sibyl/domains/crypto/trainer.py`)
   - Method: `_compute_weights()` (lines 1110+)
   - Current: exponential decay only → `weights = exp(-decay * days_ago)`
   - New: Combine with uniqueness
     ```python
     decay_weights = exp(-decay * days_ago)
     uniqueness_weights = compute_uniqueness(X_train)
     combined = decay_weights * uniqueness_weights
     return combined / combined.sum() * len(combined)  # renormalize
     ```

3. **Trainer Integration** (`src/sibyl/domains/crypto/trainer.py`)
   - Method: `train()` (lines 297-302) where sample_weight is passed to model.fit()
   - No change needed here; just uses combined weights

4. **Feature Extractor Cache** (`src/sibyl/domains/crypto/features/extractor.py`)
   - Class: `CryptoFeatureExtractor`
   - Action: Ensure features are normalized before distance computation (StandardScaler)

5. **Config Schema** (`src/sibyl/config/schema.py`)
   - Add to trainer config:
     - `use_uniqueness_weights: bool = True`
     - `uniqueness_k_neighbors: int = 5`
     - `uniqueness_weight_power: float = 1.0`

**Estimated Effort**: 1.5-2 hours (distance computation, weight combination formula)

---

## Item #7: Sequential Bootstrap

**Purpose**: Use bootstrap resampling with replacement for out-of-sample performance estimation.

**Integration Points**:

1. **Sample Resampling** (`src/sibyl/domains/crypto/trainer.py`)
   - Class: `CryptoModelTrainer`
   - Method: Add `_generate_bootstrap_samples(X, y, weights, n_bootstraps: int)` 
   - Logic: For each bootstrap iteration b:
     - Draw indices with replacement from range(len(X)), weighted by sample_weight
     - Create X_boot, y_boot, weights_boot
     - Train model_b on bootstrap sample
     - Evaluate on OOB (out-of-bag) samples

2. **Training Loop** (`src/sibyl/domains/crypto/trainer.py`)
   - Method: `train()` (lines 74-94)
   - Add mode: `bootstrap_iterations: int = 10` (config field)
   - If bootstrap_iterations > 0:
     ```python
     oob_scores = []
     for b in range(bootstrap_iterations):
         X_boot, y_boot, idx_oob = bootstrap_sample(X_train, y_train, weights)
         model_b = XGBClassifier(...)
         model_b.fit(X_boot, y_boot, ...)
         oob_score = model_b.score(X_train[idx_oob], y_train[idx_oob])
         oob_scores.append(oob_score)
     bootstrap_auc = np.mean(oob_scores)
     ```

3. **Model Evaluation** (`src/sibyl/domains/crypto/trainer.py`)
   - Extend `train()` return dict to include `bootstrap_auc`, `bootstrap_std`
   - Store in model registry metadata

4. **Config Schema** (`src/sibyl/config/schema.py`)
   - Add to trainer config:
     - `use_sequential_bootstrap: bool = True`
     - `bootstrap_iterations: int = 10`
     - `bootstrap_seed: int = 42`

5. **Backtest Integration** (`src/sibyl/domains/crypto/backtest.py`)
   - Use bootstrap_auc instead of (or in addition to) validation AUC for model quality assessment
   - Report: "Bootstrap AUC ± std" in backtest summary

**Estimated Effort**: 2-2.5 hours (resampling logic, loop integration, evaluation reporting)

---

## Item #8: VPIN Toxicity Gate

**Purpose**: Pre-trade check blocking/scaling on high order flow toxicity (volume-synchronized probability of informed trading).

**Integration Points**:

1. **VPIN Computation** (`src/sibyl/execution/trade_executor.py` or new module)
   - New Class: `VPINCalculator`
   - Method: `compute_vpin(orderbook_events: list, window_ticks: int)`
   - Algorithm (Easley, Lopez de Prado, O'Hara):
     - Split volume into buyer-initiated vs seller-initiated (using bid-ask mid tick direction)
     - For each window: buys / (buys + sells)
     - VPIN = E[probability of informed] over recent windows
     - Range: [0, 1], high = toxic (informed traders present)

2. **Order Book Stream** (`src/sibyl/execution/live_trader.py`)
   - Class: `LiveTrader`
   - Method: `run()` (main loop)
   - Action: On each orderbook update, feed to VPINCalculator
   - Maintain rolling window of last K orderbook ticks

3. **Risk Manager Layer** (`src/sibyl/risk/risk_manager.py`)
   - New Layer: Insert before Layer 1 (KillSwitch) or as Layer 0
   - New Class: `VPINToxicityGate(RiskGate)`
   - Method: `check()` returning RiskCheckResult
   - Logic:
     ```python
     vpin = self._vpin_calculator.compute_vpin()
     if vpin > self.config.vpin_hard_block_threshold:  # e.g., 0.8
         return RiskCheckResult(approved=False, reason="VPIN toxicity blocked", layer=0)
     if vpin > self.config.vpin_soft_scale_threshold:  # e.g., 0.6
         scale = 1.0 - (vpin - threshold) / (1.0 - threshold) * self.config.vpin_scale_factor
         return RiskCheckResult(approved=True, scaled=scale, reason=f"VPIN {vpin:.2f} scaled")
     return RiskCheckResult(approved=True)
     ```

4. **Risk Manager Orchestration** (`src/sibyl/risk/risk_manager.py`)
   - Method: `check_signal()` (lines 78-103)
   - Add vpin_gate as Layer 0 in gate execution order:
     ```python
     gates = [
         (0, "vpin_toxicity", self._vpin_gate.check(signal, market_data)),
         (1, "kill_switch", self._kill_switch.check(...)),
         ...
     ]
     ```

5. **Config Schema** (`src/sibyl/config/schema.py`)
   - New: `VPINConfig` with fields:
     - `enabled: bool = False`
     - `hard_block_threshold: float = 0.8`
     - `soft_scale_threshold: float = 0.6`
     - `scale_factor: float = 0.5`
     - `window_ticks: int = 100`

6. **Factory Integration** (`src/sibyl/cli/factory.py`)
   - In `create_risk_manager()`: instantiate VPINToxicityGate if enabled
   - Pass orderbook stream from market client to VPINCalculator

7. **Paper Monitor** (`src/sibyl/monitoring/paper_monitor.py`)
   - Class: `MonitorReading`
   - Add: `avg_vpin` field computed from recent trades
   - Rule: if avg_vpin > 0.7, log informational alert

**Estimated Effort**: 3-4 hours (VPIN algorithm, gate class, risk manager layer insertion, orderbook event wiring)

---

## Implementation Priority & Dependencies

**Phase 1 (Lowest Effort, Highest Confidence)**:
- Item #6 (Sample Uniqueness Weights) — 1.5-2h
- Item #3 (Expiry Gamma Scaler) — 1.5-2h
- Item #1 (Adverse Selection Cost) — 2-3h
- **Subtotal**: 5-7 hours

**Phase 2 (Medium Effort)**:
- Item #2 (Alpha Decay Monitor) — 2-3h
- Item #5 (Polymarket Wash Trading Discount) — 2-3h
- Item #7 (Sequential Bootstrap) — 2-2.5h
- **Subtotal**: 6-8.5 hours

**Phase 3 (Higher Effort, Architectural Impact)**:
- Item #4 (Intra-Market Micro-Arbitrage) — 3-4h (new strategy class, executor wiring)
- Item #8 (VPIN Toxicity Gate) — 3-4h (new risk layer, orderbook event wiring)
- **Subtotal**: 6-8 hours

**Total Estimated**: 17-23.5 hours (~2-3 engineering days)

---

## Cross-Item Dependencies

- Items #6 and #7 both use trainer.train() sample_weight parameter — can be combined
- Items #1, #2, #5 all feed into PaperMonitorEngine — centralize LogQueryEngine queries
- Items #3, #8 impact positioning/sizing — ensure consistent config schema
- Items #4, #8 require fast orderbook updates — verify LiveTrader async loop handles volume

---

## Testing Strategy

1. **Unit Tests** (per item):
   - Item #1: Test adverse_selection_cents calculation with synthetic fills
   - Item #2: Test Brier decay detection with mock settlement logs
   - Item #3: Test gamma scaler effect on Kelly fraction
   - Item #4: Test arb detection (YES + NO < 100)
   - Item #5: Test wash_trading_scale application in LiquidityGate
   - Item #6: Test uniqueness_weight computation with duplicated samples
   - Item #7: Test bootstrap resample creates valid out-of-bag sets
   - Item #8: Test VPIN computation on synthetic orderbook events

2. **Integration Tests**:
   - Items #1, #2: Full paper trading cycle with log query validation
   - Items #3, #5: Signal through RiskManager with scalers applied
   - Items #4, #8: Pair atomic submission, VPIN gate rejection

3. **Backtests**:
   - Items #1, #2: Compare Sharpe with/without adjustment
   - Items #3, #7: Compare Kelly position sizing with baseline

---

## Summary Table

| Item | Files | Classes | Methods | Config Fields | Est. Hours |
|------|-------|---------|---------|---------------|-----------|
| #1 Adverse Selection | trade_logger, pnl_tracker, paper_monitor | TradeLogger, PnLTracker, MonitorReading, PaperMonitorEngine | log_fill, record_fill, _collect_from_logs | adverse_selection_threshold_cents | 2-3 |
| #2 Alpha Decay | trade_logger, calibration_tracker, paper_monitor | TradeLogger, PerModelTracker, MonitorReading, PaperMonitorEngine | log_signal, compute_brier_decay, _collect_from_logs, evaluate_rules | alpha_decay_threshold_pct, brier_window_days | 2-3 |
| #3 Expiry Gamma | extractor, directional, config | CryptoFeatureExtractor, DirectionalStrategy, DirectionalConfig | extract, _compute_kelly_position | gamma_kelly_enabled, gamma_kelly_scaler_coef | 1.5-2 |
| #4 Micro-Arbitrage | contract_matcher, trade_executor, directional, risk_manager, config | MicroArbDetector, DynamicCostModel, MicroArbStrategy, RiskManager, MicroArbConfig | detect_arbitrage_pairs, round_trip_cost_cents, on_market_data, check_signal | min_profit_cents, max_pair_age_ms | 3-4 |
| #5 Wash Trading | polymarket_scanner, contract_registry, liquidity_gate, config | PolymarketScanner, PolymarketContractMetadata, LiquidityGate, LiquidityConfig | compute_wash_trading_score, check | polymarket_wash_trading_enabled, wash_trading_scale_floor | 2-3 |
| #6 Sample Uniqueness | trainer, config | CryptoModelTrainer | _compute_weights, train | use_uniqueness_weights, uniqueness_k_neighbors | 1.5-2 |
| #7 Sequential Bootstrap | trainer, config | CryptoModelTrainer | _generate_bootstrap_samples, train | use_sequential_bootstrap, bootstrap_iterations | 2-2.5 |
| #8 VPIN Toxicity | trade_executor, risk_manager, live_trader, config | VPINCalculator, VPINToxicityGate, LiveTrader, RiskManager, VPINConfig | compute_vpin, check, run | vpin_enabled, vpin_hard_block_threshold | 3-4 |
