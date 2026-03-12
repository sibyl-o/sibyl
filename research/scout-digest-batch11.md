# Research Scout Digest — Batch 11
# Generated from full re-sweep of all 34 sources 2026-03-12

## Microstructure

### 11.1 Open-Source Polymarket LOB Data for Backtest Replay [Tier 1]
**Sources**: r/algotrading u/SammieStyles (671 upvotes, "Stop paying for Polymarket data. PMXT just open-sourced the orderbooks.")
**Finding**: PMXT released free, open-source Polymarket orderbook data extracted from the public blockchain RPC. Includes full trade history and orderbook snapshots. Combined with the separate "Open Source Historical Polymarket Trades" post (72 upvotes, same author), this provides the raw data needed for LOB replay backtesting on prediction markets. Previously, Polymarket historical data required expensive third-party services or custom chain indexing.
**Action**: Integrate PMXT Polymarket orderbook data into backtesting pipeline. Current MultiDomainBacktester simulates at contract-level without real orderbook data. With LOB snapshots: (1) download and store historical Polymarket orderbook data in parquet format, (2) enable LOB replay mode in backtester for realistic fill simulation, (3) validate FillProbabilityModel and QueuePositionModel against real Polymarket book data. This directly enables the LOB replay benchmark item (8.2) with real data.
**Files**: `exchanges/polymarket/scanner.py`, `backtesting/multi_domain_backtester.py`, `execution/fill_probability.py`
**Effort**: ~4 hrs
**Domains**: crypto, economics

## Regime

### 11.2 VIX×Correlation Regime Character Classification [Tier 1]
**Sources**: r/algotrading u/dragon_dudee (66 upvotes, "Market Regime Detection — Character Accuracy beats Directional Accuracy by 3X")
**Finding**: Extensive backtest (2021-2026, 1300+ samples) showing that regime "character" classification (calm/trending/volatile) achieves 75% weighted accuracy vs 25-54% for directional prediction (bullish/bearish). The key innovation is a 2D VIX×Correlation matrix: VIX tells you how much vol, correlation tells you what kind. High VIX + low correlation = idiosyncratic vol (trending, 66-71% accurate). High VIX + high correlation = systemic panic (volatile, 62-79% accurate). Low VIX + rising correlation = early warning (surface calm, building risk). COR term structure (short vs long correlation spread) was garbage (35%, killed). This directly maps to Sibyl's regime detection: stop predicting direction, classify the character of the market environment.
**Action**: Add VIX×Correlation character regime to regime detection. Current HMMRegimeDetector and CorrelationRegimeDetector classify regimes independently. The VIX×Correlation matrix approach: (1) compute rolling cross-asset correlation (already have CorrelationRegimeDetector), (2) combine with VIX/IV level into 2D matrix, (3) classify into character states (calm/trending/volatile/systemic) instead of directional states, (4) route to RegimeExecutionTactics using character not direction (trending → allow mean reversion, volatile → widen stops, calm → full size). This complements rather than replaces existing regime detection.
**Files**: `learning/correlation_regime_detector.py`, `learning/hmm_regime_detector.py`, `trading/regime_execution_tactics.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities, economics

## Strategy

### 11.3 Volga Surface Modeling for VRP Position Sizing [Tier 2]
**Sources**: r/options u/OptionsJive (104 upvotes, "Your safe short strangles just lost 2x more than your stress test predicted")
**Finding**: Detailed post with actual SPY Volga surface visualization showing that Vega is not constant — when IV spikes, short Vega positions become significantly MORE negative (Volga/Vomma effect). Standard stress tests show static exposure "right now" but don't model how exposure changes as vol moves. This is directly relevant to VRP Harvest: if we're short vol through VRP positions, our risk increases nonlinearly when vol spikes — the exact moment we most need accurate sizing. The poster demonstrates that position sizes based on current-surface Vega can underestimate true risk by 2-3x during vol spikes.
**Action**: Add Volga/Vomma adjustment to VRP Harvest position sizing. Current VRP strategy sizes based on edge and Kelly without modeling second-order vol risk. Add: (1) compute Vega sensitivity to IV changes (Volga = dVega/dIV) for VRP positions, (2) stress-test position under IV doubling scenario, (3) reduce position size proportional to Volga exposure. This prevents the "safe income trade that blows up" scenario. Could use existing SVI/eSSVI surface to compute Volga analytically.
**Files**: `trading/vrp_harvest.py`, `domains/crypto/options_implied.py`, `domains/equities/options_signal_generator.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities
