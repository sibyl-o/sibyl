# L2: Observability & Measurement — Design

## Context

Paper trading v6/v7/v8/v9 are running. Before optimizing model accuracy (L3), execution (L5), or risk (L6), we need to measure where ROI is gained and lost. L2 instruments the pipeline to answer: "How much of the model's edge survives execution?"

## Design Decisions

1. **P&L attribution vs TCA**: Two separate modules. P&L attribution is strategy-level (did the model's edge survive?), TCA is execution-level (how much did execution cost?). Different consumers, different granularity.
2. **Data quality monitor**: External monitor (not fetcher-integrated). Inspects parquet files independently — no changes to 8 existing fetchers. Follows PaperMonitorEngine pattern.
3. **Latency tracker**: Feeds into CostModel only (not execution timing). L2 is about measuring; execution timing optimization belongs in L5.

## Modules

### 1. DataQualityMonitor (`src/sibyl/monitoring/data_quality.py`)

External monitor for all parquet data sources. Checks:
- **Staleness**: file mtime + last dataframe timestamp vs expected update frequency
- **Completeness**: actual bars / expected bars (pd.date_range)
- **Anomalies**: Z-score on close/volume columns
- **NaN ratio**: fraction of NaN cells across numeric columns

Config: `DataQualityConfig(max_staleness_hours=2.0, min_completeness=0.95, anomaly_zscore=4.0, min_rows=100, nan_ratio_threshold=0.05)`

Returns `QualityReport` per source (is_healthy bool + issues list). `check_all()` globs parquet files, returns sorted by severity.

### 2. LatencyTracker (`src/sibyl/execution/latency_tracker.py`)

Per-exchange round-trip latency measurement. Rolling deque window, on-demand stats (mean, median, p95, p99). Converts to estimated cost via `cost_bps = multiplier * p95_ms / 100`.

Config: `LatencyConfig(window=200, cost_multiplier_bps=0.5, high_latency_threshold_ms=500)`

Integration: TradeExecutor records latency around `client.create_order()`. `estimated_cost_bps()` available to cost models.

### 3. PnLAttributor (`src/sibyl/monitoring/pnl_attribution.py`)

Strategy-level P&L decomposition per trade:
- `gross_edge_cents = abs(predicted_prob * 100 - market_price_cents)`
- `timing_cost_cents = abs(mid_at_fill - market_price)` (signal→fill drift)
- `execution_cost_cents = abs(fill_price - mid_at_fill)` (spread + impact)
- `net_edge_cents = gross - execution - timing`
- `edge_captured_pct = realized_pnl / gross` (post-settlement)

Key metric: `cost_as_pct_of_edge` — if >30%, prioritize L5 execution alpha.

Summarizes by day/week. Called from LiveTrader after fills + from SettlementBus for realized.

### 4. TransactionCostAnalyzer (`src/sibyl/monitoring/transaction_cost.py`)

Execution-level 3-way slippage decomposition (extends Perold/Bacidore):
- `spread_bps = (spread/2) / mid * 10,000`
- `timing_bps = |fill_mid - signal_mid| / signal_mid * 10,000`
- `impact_bps = |fill_price - fill_mid| / signal_mid * 10,000`

Finer than ImplementationShortfallTracker's 2-way (delay + impact). Adds per-exchange breakdown, outlier detection, percentile stats. Called alongside shortfall tracker.

### 5. Registry Updates

5 items → implemented: data-quality-monitoring, live-pnl-attribution, slippage-attribution, post-trade-tca, latency-aware-execution.

## Key Outcome

Dashboard of where money is made and lost → informs whether to prioritize L3 (accuracy), L5 (execution), or L6 (risk) next.
