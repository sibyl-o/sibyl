# Elite Trader Research Digest — Actionable Items for Sibyl

**Source**: elitetrader.com (long-running algo trading forum, ~60 threads surveyed, 25 analyzed in depth)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented

---

## Tier 1: High Impact, Low Effort

### 1. VRP Regime Conditioning by VIX Level
**Source**: ["VRP vs TRP" thread](https://www.elitetrader.com/et/threads/if-you-had-to-choose-between-vrp-and-trp.339940/)
**Finding**: Empirical VRP (IV-RV spread) measured over a decade using ORATS data, segmented by VIX regime:
- VIX < 20: **27.75%** average spread (3,102 days)
- VIX 20-30: **19.78%** spread (1,925 days)
- VIX 30-40: **13.73%** spread (407 days)
- VIX 40-50: **9.26%** spread (111 days)
- VIX > 50: **-11.52%** spread (56 days) — VRP *inverts*
Mean IVOL-RVOL spread (20-day basis): 0.80 points over a decade. Variance swaps extract VRP more efficiently than options (priced at 90% moneyness vs ATM).
**Action**: Add VIX-regime-conditional entry thresholds to `VRPHarvestStrategy`. Refuse entry when VIX > 50 (VRP inverts). Use vol points not percentages for VRP measurement (VIX is mean-reverting). Widen minimum edge requirement as VIX rises.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `scripts/paper_vrp.py`
**Effort**: ~1 hr (add VIX regime lookup table to existing strategy)

### 2. IBS Mean Reversion Entry Filter
**Source**: ["Mean Reversion Strategy with 2.11 Sharpe" thread](https://www.elitetrader.com/et/threads/a-mean-reversion-strategy-with-2-11-sharpe.379590/)
**Finding**: QQQ strategy over 25 years — Sharpe 2.11, 13% annual return, 20.3% max drawdown (vs 83% buy-hold), 69% win rate, profit factor 1.98, 414 trades, 15% time-in-market. Rules:
- IBS = (Close - Low) / (High - Low), enter when IBS < 0.3
- Lower band = Rolling High(10d) - 2.5 × Rolling Mean(H-L, 25d)
- Enter when price closes below lower band AND IBS < 0.3
- Exit when price exceeds prior day's high
**Action**: IBS is a strong short-term exhaustion indicator. Add `ibs` feature to crypto feature extractor (already have OHLCV). For `MeanReversionStrategy`, use IBS < 0.3 as confirmation filter alongside existing signals. Could also be used as entry signal for equities/ETF universe.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/mean_reversion.py`
**Effort**: ~1 hr (IBS is a trivial calculation from OHLCV)

### 3. Binary Expected Move for Options-Implied Probability
**Source**: ["Expected Move" thread](https://www.elitetrader.com/et/threads/how-to-use-expected-move-to-improve-your-options-trading-strategy.381036/)
**Finding**: Binary Expected Move (BEM) formula weights ATM options more heavily for event-driven pricing:
```
BEM = (ATM_straddle × 0.6) + (First_OTM_strangle × 0.3) + (Second_OTM_strangle × 0.1)
```
Standard expected move: `Price × IV × √(DTE/365)` — assumes symmetric/normal distribution. BEM captures event-driven IV spikes better (earnings, FOMC). ATM straddle represents the Mean Absolute Deviation (~58% probability), not 1 SD (~68%). Use BEM for binary events (Fed decisions, CPI), standard for steady-state.
**Action**: Add BEM as a 6th method in `OptionsImpliedCalculator`. Particularly useful for economics domain — FOMC/CPI contracts should use BEM-derived expected move rather than standard IV. Also a VRP entry signal: when BEM >> realized move, VRP is rich.
**Files**: `src/sibyl/domains/crypto/options_implied.py`, `src/sibyl/domains/economics/model.py`
**Effort**: ~1 hr

### 4. Vol-Regime Risk Calibration (Gradient, Not Binary)
**Source**: ["Market Regime Filter" thread](https://www.elitetrader.com/et/threads/market-regime-filter.352541/)
**Finding**: Binary regime filters (SPY < 200 SMA = no trading) **underperform** unfiltered strategies in backtests. A gradient approach works better: use SPY vs 200 SMA distance to **calibrate position size**, not to stop trading. Forward-looking vol (VIX) beats historical vol for regime detection because markets are discount mechanisms. Key insight: "vol wins" over price-based regime filters when tested head-to-head.
**Action**: `RegimeExecutionTactics` already uses regime for min_edge/Kelly. Verify it uses gradient scaling, not binary on/off. Add VIX percentile rank (vs 1Y history) as an input to regime-conditional sizing — more informative than absolute VIX level.
**Files**: `src/sibyl/trading/regime_execution_tactics.py`
**Effort**: ~1 hr (VIX percentile calculation + verify gradient behavior)

---

## Tier 2: High Impact, Medium Effort

### 5. IV-Based Covariance Matrix for Portfolio Allocation
**Source**: ["IV for Portfolio Optimization" thread](https://www.elitetrader.com/et/threads/using-implied-volatility-for-portfolio-optimization.339727/)
**Finding**: Replace diagonal of historical covariance matrix with implied volatilities: extract correlation matrix C from historical covar, create diagonal D from IVs, reconstruct NCV = D × C × D. This preserves empirical correlations while using forward-looking vol estimates. Better approach: use a **Corsi-style HAR-X model** with IV as exogenous variable rather than raw IV substitution — blends realized and implied vol optimally. For constrained (long-only) optimization, use `scipy.optimize` quadratic solver, not unconstrained linear solve.
**Action**: Add IV-enhanced covariance option to `HRPAllocator` and `EntropyPoolingAllocator`. Since Sibyl uses VIX-derived and Deribit IV data, we already have the inputs. HAR-X model (RV_daily, RV_weekly, RV_monthly + IV) could improve `VolatilityTracker` forecasts.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/trading/entropy_pool.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~3 hrs (covariance reconstruction + HAR-X model)

### 6. IS Zero Execution Algorithm
**Source**: ["Slippage Reduction Algos" thread](https://www.elitetrader.com/et/threads/slippage-reduction-algos.378439/)
**Finding**: Implementation Shortfall Zero (IS Zero) algorithm **reduced slippage by 37%** vs VWAP in a $20B controlled experiment. IS Zero uses market impact minimization schedule considering volume, volatility, and bid-offer spread — unlike VWAP which follows a predefined volume schedule regardless of conditions. Use IS Zero for zero-urgency orders, VWAP for high-urgency. Key metric: Implementation Shortfall = decision price - final execution price.
**Action**: Add IS-Zero-inspired logic to `AlgoExecution`. Currently has TWAP/VWAP — add a third mode that dynamically adjusts schedule based on real-time spread width and volatility. For Kalshi/Polymarket (thin books), this is critical: schedule more aggressive slicing when spreads are tight, pause when spreads blow out.
**Files**: `src/sibyl/execution/algo_execution.py`
**Effort**: ~3 hrs

### 7. Dispersion Trading Signals for Cross-Domain
**Source**: ["Volatility Arbitrage" thread](https://www.elitetrader.com/et/threads/volatility-arbitrage.320214/)
**Finding**: Index vol is systematically overpriced vs single-stock vol due to "regulatory pressure, structured products and general use of hedging." Dispersion trade: short index options, long single-stock options. Vega-notional equivalent hedge ratio (adjusted for beta). "Dirty" dispersion variant: short -10D index combos, long single-stock combos. Average holding period: 6.3 days. Sub-30-day expiration preferred. The index-vs-component vol spread is a regime signal — when correlation spikes, dispersion shrinks, indicating risk-off.
**Action**: Track SPX implied correlation (via CBOE COR index or compute from options) as a cross-domain risk signal. When implied correlation spikes → reduce all domain allocations, increase cash. Add as feature to `CrossDomainSignalProvider`.
**Files**: `src/sibyl/domains/shared/cross_domain_signal_provider.py`
**Effort**: ~3 hrs (need implied correlation data source)

### 8. Leverage-Drawdown Non-Linearity in Kelly Sizing
**Source**: ["Leverage and Drawdown" thread](https://www.elitetrader.com/et/threads/relationship-of-leverage-and-drawdown.116775/)
**Finding**: Drawdown scales **linearly** with leverage but recovery requirement scales **exponentially**: 1x → 25% recovery from 20% DD, 2x → 33%, 4x → 100%. Sharpe ratio reaches maximum at moderate leverage then deteriorates. Fat-tailed return distributions destabilize leverage calculations far more than normally-distributed ones. Systems with >50% win rate and low max-losing-trade support higher leverage.
**Action**: Add a non-linear leverage penalty to Kelly scaling. Current `VolatilityTracker.kelly_scale()` uses linear interpolation — should penalize more aggressively as leverage increases. Add a `tail_index` estimate (from recent return kurtosis) that reduces Kelly fraction when returns show fat tails.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `src/sibyl/risk/drawdown_predictor.py`
**Effort**: ~2 hrs

---

## Tier 3: Medium Impact, Low-Medium Effort

### 9. Parameter Plateau Test for Overfitting Detection
**Source**: ["Avoiding Overfitting" thread](https://www.elitetrader.com/et/threads/how-do-you-avoid-overfitting-or-over-optimization-in-your-backtest.192056/)
**Finding**: Key diagnostic: check if profitable parameters form a **plateau** (wide range of similar results) or an isolated peak. If parameters 36 and 38 fail while 37 is profitable, it's overfitting to lucky trades. Always select mid-range parameters from the plateau, never the peak. Rule: don't optimize if the bare strategy (no stops, no filters) isn't already significantly profitable. Any parameterized system is inherently optimized — the question is whether the optimization surface is smooth.
**Action**: Add `parameter_plateau_score` diagnostic to crypto/NFL trainer. After hyperparameter search, compute smoothness of performance surface (e.g., Laplacian of Sharpe over parameter grid). High Laplacian = spiky surface = overfit. Report alongside PBO.
**Files**: `src/sibyl/domains/crypto/trainer.py`, `src/sibyl/domains/nfl/trainer.py`
**Effort**: ~2 hrs

### 10. Walk-Forward Window Sizing Rules
**Source**: ["Walk-Forward Testing" thread](https://www.elitetrader.com/et/threads/your-thoughts-on-walk-forward-testing-to-assess-robustness.339240/)
**Finding**: Practical WFA sizing: initial build period 4 years (~350 trades), out-of-sample 2 years. Aggressive WFA (30-day optimization, 10-day OOS) "destroys" backtests — suggesting over-optimization. Key rule: **retraining period should match OOS test period** (e.g., fit 2 weeks, test 2 weeks). Optimizing more frequently than the natural timescale of the strategy degrades performance. Monte Carlo + ruin analysis as supplementary validation.
**Action**: Audit Sibyl's trainer WFA: ensure OOS window ≥ retraining window. For crypto (1h bars, ~60-day halflife), this means OOS ≥ 60 days. For NFL (season-based), OOS = 1 full season. Add WFA efficiency metric (OOS Sharpe / IS Sharpe) to trainer output — ratio < 0.5 flags concern.
**Files**: `src/sibyl/domains/crypto/trainer.py`, `src/sibyl/domains/nfl/trainer.py`
**Effort**: ~2 hrs

### 11. Vol Term Structure Carry Signal
**Source**: ["Vol Spreads" thread](https://www.elitetrader.com/et/threads/vol-spreads.384061/)
**Finding**: Vol term structure carry = (Front Month Price - Next Month Price) / Time. Contango (front < back) = negative carry for long vol, positive for short vol. Hedge ratios should use root-time vega: Ratio = Front Vega / Back Vega. Bergomi's ATM vol dynamics: `ATMvol(t) - ATMvol(t-1) ≈ 1.5 × Skew_1% × (S(t)/S(t-1) - 1)` — skew predicts how ATM vol responds to spot moves. Skew flattens with down moves, steepens with up moves (empirically).
**Action**: Add vol term structure carry as feature for VRP strategy. When VIX futures are in steep contango, VRP harvesting is more attractive (short vol benefits from roll). Bergomi's skew-spot relationship can improve `VolatilityTracker` predictions of future vol.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~2 hrs (need VIX futures term structure data)

### 12. Adverse Selection Detection for Market Making
**Source**: ["Adverse Selection" thread](https://www.elitetrader.com/et/threads/how-does-market-makers-prevent-against-adverse-selection.280466/) + ["MM in Directional Markets" thread](https://www.elitetrader.com/et/threads/market-making-in-directional-market.318307/)
**Finding**: Market makers use inventory-based quoting: spread width = f(inventory_size, trade_size, last_bid_ask). When inventory gets heavy on one side, post attractive quotes on the opposite side to attract rebalancing flow. Position limits are per-instrument, higher for liquid assets. Cross-hedge with correlated baskets when direct hedging unavailable. Key insight: "A successful market maker has scale — enough non-informed flow that it pays for informed flow losses." Adverse selection is inevitable, managed not eliminated.
**Action**: `AvellanedaStoikov` already models inventory skewing. Add a practical refinement: track fill asymmetry (buys vs sells over rolling window). When one side fills 2x+ the other, that's informed flow → widen spread and shift mid. `AdverseSelectionAnalyzer` exists in monitoring — wire its output to AS strategy as a real-time skew signal.
**Files**: `src/sibyl/trading/avellaneda_stoikov.py`, `src/sibyl/monitoring/adverse_selection.py`
**Effort**: ~2 hrs (wire existing analyzer to strategy)

---

## Tier 4: Lower Priority / Future Reference

### 13. GEX (Gamma Exposure) as Vol Prediction Signal
**Source**: ["Dealer Gamma" thread](https://www.elitetrader.com/et/threads/dealer-gamma-institutional-options-market-making.340500/) + ["SPX GEX" thread](https://www.elitetrader.com/et/threads/spy-spx-gamma-exposure-data-gex.382562/)
**Finding**: +$1B gamma at index 3001 means a 1-point move triggers ~$1B in counter-directional dealer hedging. Positive net gamma = vol suppression (dealers buy dips, sell rallies). Negative net gamma = vol amplification. Data sources: SpotGamma, SqueezeMetrics whitepaper. Forum skepticism about GEX reliability ("basically worthless" per one poster).
**Action**: Low priority given data access challenges and skepticism. If CBOE options OI becomes available via Polygon, compute net dealer gamma as a cross-domain feature. Monitor but don't rely on for now.

### 14. Range Bars for Regime Detection
**Source**: ["Market Regime" thread](https://www.elitetrader.com/et/threads/market-regime-trend-or-trading-range.384335/)
**Finding**: Range bars (constant-price-range candles instead of time-based) eliminate artificial time interference. Regime classification via smoothed velocity + fixed channel: readings inside channel = chop, outside = trend. Adaptive vs fixed bounds — update periodically.
**Action**: Sibyl already has dollar/volume/tick-imbalance bar aggregators in crypto data. Range bars could be added as another aggregation mode. Lower priority since HMM regime detection already handles this.

### 15. Half-Kelly as Practical Maximum
**Source**: ["Kelly Criterion Overview" thread](https://www.elitetrader.com/et/threads/kelly-criterion-positions-sizing-overview.381330/) + ["Does Kelly Work" thread](https://www.elitetrader.com/et/threads/does-kelly-method-practically-work-for-trading.170543/)
**Finding**: Betting 2× Kelly eliminates 100% of the edge. Betting > 2× Kelly produces negative expected compounded return. Practical ceiling: 20% of equity per position regardless of Kelly output. Full Kelly doesn't account for drawdowns — forum consensus is 1/4 to 1/2 Kelly for live trading.
**Action**: Sibyl already uses fractional Kelly (Baker-McHale shrinkage with n_effective=2000). Verify that the maximum Kelly fraction output never exceeds 0.5 (half-Kelly) anywhere in the codebase. Add a hard cap if missing.

---

## Not Relevant (Excluded)

- **Platform comparison threads** (IB vs TD vs Schwab) — infrastructure, not strategy
- **Python API setup threads** — Sibyl already has mature IBKR/Kalshi/Polymarket clients
- **Basic options education** (how to calculate IV, what is delta) — too elementary
- **"Is algo trading feasible?"** — motivational, no technical content
- **Specific broker slippage complaints** — anecdotal, not systematic
- **Book recommendation threads** — reference material, not actionable insights
- **Prediction market threads** — none found on Elite Trader (platform doesn't cover Kalshi/Polymarket)
- **Crypto platform threads** — generic "use CCXT + Binance" advice, Sibyl is far beyond this

## Key Observation

Elite Trader's value is **practitioner experience** rather than academic rigor. The best insights are VRP regime conditioning (item 1 — hard empirical numbers), IBS mean reversion (item 2 — fully specified strategy), and IV covariance (item 5 — practical portfolio construction). Most threads lack the quantitative specificity of Quantocracy's blog-post format — actionable numbers are scattered across long discussions with high noise-to-signal ratio. The forum excels at *operational* wisdom (slippage, execution, leverage pitfalls) more than *alpha generation*.
