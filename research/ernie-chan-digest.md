# Ernie Chan Research Digest — Actionable Items for Sibyl

**Source**: epchan.blogspot.com (Quantitative Trading blog, 2007–2025, ~120 posts surveyed, 35 analyzed in depth)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented

---

## Tier 1: High Impact, Low Effort

### 1. Hurst Exponent Regime Detection: Specific Thresholds and Time-Scale Crossover
**Source**: ["Mean reversion, momentum, and volatility term structure"](https://epchan.blogspot.com/2016/04/mean-reversion-momentum-and-volatility.html) (Apr 2016)
**Finding**: Chan computes Hurst exponent H by regressing log(Var(τ)) vs log(τ) — slope/2 = H. Empirical results from Jan 2013–Jan 2016:
- **SPY intraday**: H = 0.494 ± 0.003 (near-random), **SPY daily**: H = 0.469 ± 0.007 (mean-reverting)
- **GLD intraday**: H = 0.505 ± 0.002 (slightly trending), **GLD daily**: H = 0.469 ± 0.007 (mean-reverting)
- **USO**: H = 0.515 intraday, H = 0.56 daily (strongly trending at all scales)
- "Significant" = >2 standard deviations from 0.5 (< 2.5% probability by chance)
- 1 trading day = 10 trading hours when bridging intraday/daily variance
- **Transition point for GLD**: 16–32 days marks the regime shift from trend to mean-reversion
- Transaction cost assumptions: 5 bps one-way for S&P 500 stocks, 10 bps for Russell 2000
**Action**: Sibyl's `HMMRegimeDetector` and `CorrelationRegimeDetector` detect regime but do not use the Hurst exponent directly. Add a `HurstRegimeDetector` that computes H via log-log variance regression (not autocorrelation shortcut) for the crypto 1h bars. Use H < 0.45 as strong mean-reversion signal (increase `MeanReversionStrategy` allocation), H > 0.55 as strong momentum signal. The log-log method provides a clean per-asset, per-timeframe diagnostic unavailable from HMM.
**Files**: `src/sibyl/learning/regime_detector.py`, `src/sibyl/trading/mean_reversion.py`, `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~2 hrs (log-log regression is ~20 lines of numpy)

### 2. VRP Quartile Bands with Asset-Direction Correction
**Source**: ["Variance Risk Premium for Return Forecasting"](https://epchan.blogspot.com/2014/01/variance-risk-premium-for-return.html) (Jan 2014)
**Finding**: VRP = implied_vol − realized_vol (using 5-min returns for RV — "5 minutes is long enough to avoid bid-ask bounce, short enough to sample intraday volatility"). Key insight: **the relationship between VRP and future returns is asset-dependent and can be opposite-signed**:
- **Crude oil (CL)**: High VRP → lower future returns (negative coefficient) — *contrarian signal*
- **S&P 500 (ES)**: High VRP → higher future returns (positive coefficient) — *confirming signal*
- Band construction: **moving quartiles over 90-day lookback**, not standard deviations — "VRP is far from normally distributed"
- Entry thresholds: buy when VRP < Q1, short when VRP > Q3 (for CL); reverse for ES
- Backtest: CL ~17% annualized return; R² = 0.002 (VRP alone has tiny explanatory power but tail regime matters)
**Action**: `VRPHarvestStrategy` currently uses VIX-derived synthetic pricing. Add an explicit VRP signal (OVX for crypto-proxy, VIX for general): (1) replace std-dev Bollinger bands with 90-day moving quartile bands, (2) hard-code the asset-direction mapping (crypto VRP relationship needs empirical testing but likely positive like ES, not negative like CL). The quartile-band approach is a 1-line change in `paper_vrp.py` and is more robust to the heavy tail of VRP.
**Files**: `scripts/paper_vrp.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~1 hr

### 3. Kelly Subaccount Method for Drawdown Control
**Source**: ["How do you limit drawdown using Kelly formula?"](https://epchan.blogspot.com/2010/04/how-do-you-limit-drawdown-using-kelly.html) (Apr 2010)
**Finding**: Correct drawdown-bounded Kelly requires a **subaccount construction** — NOT simply applying fractional Kelly to total capital:
- Set aside D% of total equity for active trading (the "subaccount")
- Apply full Kelly leverage K to the subaccount only
- Remaining (1-D)% sits in cash
- Overall leverage = K × D
- Only reset the subaccount at new equity high watermarks
- This differs from CPPI (similar structure: drawdown = cushion, K = multiplier)
- The critical advantage: portfolio responsiveness stays proportional to actual P&L, guaranteeing max drawdown ≤ D% mathematically, without sacrificing Kelly optimality within the subaccount
- Rebalancing frequency should match strategy volatility — daily for crypto, weekly for slow strategies
**Action**: Sibyl's `DrawdownMonitor` tracks drawdown but does not implement the subaccount rebasing. Add a `KellySubaccount` position-sizing wrapper: given max_dd parameter D and Kelly fraction K, scale position sizes by `min(1.0, equity / peak_equity) × D × K`. This is superior to the current half-Kelly heuristic because it adapts dynamically to actual drawdown while preserving Kelly growth properties.
**Files**: `src/sibyl/execution/trade_executor.py`, `src/sibyl/risk/drawdown_monitor.py`
**Effort**: ~2 hrs

### 4. Continuous Kelly — Use Log Returns, Not Arithmetic Returns
**Source**: ["Kelly formula revisited"](https://epchan.blogspot.com/2009/02/kelly-formula-revisited.html) (Feb 2009) + ["Loss aversion is not a behavioral bias"](https://epchan.blogspot.com/2018/06/loss-aversion-is-not-behavioral-bias.html) (Jun 2018)
**Finding**: Continuous-finance Kelly (Thorp) gives leverage ratios > 1 because it assumes log-normal prices. Multi-asset formula: **F = C⁻¹ × M** where F is leverage vector, C is covariance matrix, M is mean excess return vector. Practical implementation details from Chan:
- Lookback: 500-day rolling window for C and M
- Apply **half-Kelly** to account for estimation error (fat tails, model error)
- Non-trading days count as zero-return periods when computing M (annualize correctly)
- When data sparse, **assume zero correlation** rather than using noisy estimates
- The key insight from ergodicity: maximize expected log return, NOT expected wealth — "wealth is not ergodic; log returns are"
- Compound growth rate = m − s²/2 (risk genuinely reduces growth for a single investor, even though ensemble average exp(t·m) suggests otherwise)
**Action**: Sibyl's `VolatilityTracker` does Kelly scaling but uses arithmetic returns. Verify that `kelly_fraction` calculations in `DirectionalStrategy` and `HybridStrategy` use log returns for mean/variance estimation, not arithmetic. The 500-day lookback recommendation is specific — compare to current window. For multi-asset: confirm `HRPAllocator` uses the F = C⁻¹ × M form rather than inverse-vol only.
**Files**: `src/sibyl/trading/directional.py`, `src/sibyl/trading/hybrid.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~1 hr (audit + log-return correction)

### 5. Cointegration Half-Life as Lookback Period — Iterative Convergence
**Source**: ["When cointegration of a pair breaks down"](https://epchan.blogspot.com/2011/06/when-cointegration-of-pair-breaks-down.html) (Jun 2011)
**Finding**: Chan's recommendation: **set regression lookback equal to the half-life of mean reversion, then iterate to convergence**:
1. Start with arbitrary lookback L₀
2. Fit OLS hedge ratio over L₀ bars
3. Compute spread, fit OU process, extract half-life τ = −ln(2)/θ
4. Set new lookback L₁ = τ
5. Repeat until L converges (usually 2–3 iterations)
This ensures the lookback "sees" exactly one mean-reversion cycle. Additional actionable details:
- Use Johansen test (not Engle-Granger CADF) to avoid order-dependence
- When pair breaks down: expand to triplets (add a third cointegrating instrument, e.g., GLD-GDX-USO when GLD-GDX drifts)
- Dynamic hedge ratios with 10–20-day lookback allow "short-term mean-reversion" profits even when strict cointegration is lost
- If cointegration breaks: continue paper trading to detect recovery; exit live positions immediately on cointegration loss
**Action**: `StatArbStrategy` uses a fixed lookback. Replace it with the iterative half-life convergence procedure. The OU half-life is already used for signal generation — the missing piece is feeding it back as the regression window. Also: add a cointegration monitor to `SignalCorrelationMonitor` that retests the Johansen rank daily and alerts when rank drops.
**Files**: `src/sibyl/trading/stat_arb.py`, `src/sibyl/monitoring/signal_correlation_monitor.py`
**Effort**: ~2 hrs

---

## Tier 2: High Impact, Medium Effort

### 6. Conditional Parameter Optimization (CPO) via ML for Regime-Adaptive Strategy
**Source**: ["Conditional Parameter Optimization"](https://epchan.blogspot.com/2021/04/conditional-parameter-optimization.html) (Apr 2021) + ["Conditional Portfolio Optimization"](https://epchan.blogspot.com/2022/10/conditional-portfolio-optimization.html) (Oct 2022)
**Finding**: CPO trains a random forest / neural network to predict optimal strategy parameters given current market conditions (regime features). Unlike walk-forward optimization with a rolling window, CPO can adapt parameters daily regardless of training set size. Results:
- Bollinger Band mean reversion on GLD: Sharpe 1.947 → **2.325** (+19%), Calmar 0.984 → **1.454** (+48%)
- Crypto portfolio (8 assets, CPO vs Markowitz): Sharpe **1.00 vs 0.26** (3.8x improvement)
- S&P 500 (unconstrained): Sharpe **0.96 vs 0.31** (3.1x improvement)
- Process: features = market conditions + parameter combinations; label = forward Sharpe; predict optimal params daily
- Retraining trigger: when new data exceeds 10% of training set size
- Feature aggregation: minute bars → daily labels via statistical summaries (sum, mean, max, min)
**Action**: Sibyl already has `PPOStrategyTuner` (RL parameter tuning) and `ConfigAdjuster`. CPO offers a supervised alternative that is more sample-efficient than RL and directly applicable to Bollinger/mean-reversion parameter tuning. Implement a `ConditionalParameterOptimizer` in `trading/`: train XGBoost (not random forest — better for tabular data) on (regime_features × parameter_grid → 7-day forward Sharpe). Use the `MacroDataProvider` + `CrossDomainSignalProvider` features as the regime feature set.
**Files**: `src/sibyl/trading/` (new file), `src/sibyl/config/schema.py`, `src/sibyl/supervisor/retrainer.py`
**Effort**: ~6 hrs

### 7. Cluster-Based Feature Selection (cMDA) — Drop-in Improvement for Crypto Extractor
**Source**: ["The Amazing Efficacy of Cluster-Based Feature Selection"](https://epchan.blogspot.com/2021/01/the-amazing-efficacy-of-cluster-based.html) (Jan 2021)
**Finding**: Standard feature importance (MDA, SHAP) is **unstable across random seeds** — a feature at rank 1 in one run drops to the bottom in another. Cluster-based MDA (cMDA) applies hierarchical clustering to features first, then runs MDA on cluster representatives:
- S&P 500 monthly return prediction: cMDA AUC **0.779 vs MDA 0.716 vs Full 0.467**
- Tail Reaper metalabeling: cMDA AUC **0.672 vs MDA 0.537 vs Full 0.416** — accuracy 0.614 vs 0.529
- Cluster top importance rankings "almost never change" under 100 random seeds
- Clusters form semantically meaningful groups: fundamental vs technical, geometry vs texture
- Implementation: hierarchical clustering (Ward linkage) → assign features to clusters → permute cluster block → measure AUC drop
**Action**: Sibyl has `ConsensusFeatureSelector` (multi-model rank-based voting) and `BorutaSHAPSelector`. Add `ClusterMDASelector` using sklearn `AgglomerativeClustering` on the feature correlation matrix, then run permutation importance at the cluster level. Apply to crypto v15 training — with 129 features, this should produce more stable pruning than Boruta. Also stabilize the equities feature selector (123 features, many NaN-heavy columns where SHAP is unreliable).
**Files**: `src/sibyl/learning/feature_selector.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~4 hrs

### 8. Metalabeling: Use ML for Bet Sizing, Not Return Direction
**Source**: ["Metalabeling and the duality between cross-sectional and time-series factors"](https://epchan.blogspot.com/2021/07/metalabeling-and-duality-between-cross.html) (Jul 2021) + ["Applying Corrective AI to Daily Seasonal Forex Trading"](https://epchan.blogspot.com/2023/03/applying-corrective-ai-to-daily.html) (Mar 2023)
**Finding**: Chan advocates metalabeling (López de Prado's term) where the secondary ML model controls **bet size, not trade direction**. "We do not want the ML algorithm to learn or predict the side, just to tell us what is the appropriate size." Corrective AI implementation details:
- Primary strategy: intraday FX seasonality in EURUSD
- Secondary model: gradient-boosting on 100+ market features; target = P(profit) for next bar
- Bet sizing: binary step function — if P(profit) > 0.5 → size = 1; else size = 0
- Outcome: Sharpe 0.88 → **1.29** (+47%), max drawdown -3.5% → **-1.9%** (-46%)
- Cross-sectional → time-series factor conversion: rank all stocks by factor → long top quartile, short bottom quartile → use **inverse volatility weighting** with 2-month rolling std dev → daily returns become a time-series factor
- Ranking dates: Jan 15, Apr 15, Jul 15, Oct 15 (post-earnings filing)
**Action**: Sibyl has `MetaLabeler` in `learning/`. The corrective AI pattern (binary bet-sizing filter) is directly applicable to all paper traders. Add a `CorrectiveAIFilter` wrapper: train a lightweight XGBoost on `{vix, spy_1d_return, regime_state, strategy_edge, spread_percentile}` with target = trade_profit > 0. Apply as a final pass in `TradeExecutor.execute_signal()` before order submission. The factor conversion (cross-sectional → time-series) is directly applicable to the equities domain for creating new features.
**Files**: `src/sibyl/learning/meta_labeler.py`, `src/sibyl/execution/trade_executor.py`, `src/sibyl/domains/equities/feature_extractor.py`
**Effort**: ~5 hrs

### 9. AR + GARCH Simulation for Parameter Optimization Without Overfitting
**Source**: ["Optimizing trading strategies without overfitting"](https://epchan.blogspot.com/2017/11/optimizing-trading-strategies-without.html) (Nov 2017)
**Finding**: Instead of optimizing parameters directly on historical price data (sparse trades), fit an AR(1)+GARCH(1,1) model to the price series, generate 1,000 simulated price paths, optimize across all paths, and select the **mode** of the optimal-parameter distribution (not the mean). Steps:
1. Fit AR(1)+GARCH(1,1) via maximum likelihood to log midprices (rolling 12-month window, refit monthly)
2. Simulate 1,000 paths with identical statistical properties
3. Backtest strategy across all simulated paths
4. Pick the parameter set with highest mode frequency (not single-path optimum)
- Example: AUDCAD strategy, K=0 was modal optimum → ~4.5% CAGR with zero transaction costs
- Theoretical connection: stochastic optimal control theory for OU processes gives closed-form solutions; GARCH simulation substitutes when closed-form unavailable
**Action**: Sibyl's `PPOStrategyTuner` uses RL on historical data. Add a simulation-based optimizer for the mean-reversion strategies: fit GARCH to crypto returns, generate paths, sweep Bollinger lookback/width parameters, pick modal optimum. This would replace the current walk-forward optimization and reduce overfitting on sparse crypto trade histories. Especially valuable for VRP harvest strategy where trades are infrequent.
**Files**: `src/sibyl/trading/` (new `garch_param_optimizer.py`), `src/sibyl/trading/mean_reversion.py`
**Effort**: ~5 hrs (GARCH fitting via `arch` library, simulation loop)

### 10. Volume Bars for Crypto Feature Engineering — More Normal Returns
**Source**: ["800+ New Crypto Features"](https://epchan.blogspot.com/2022/01/800-new-crypto-features.html) (Jan 2022) + ["How Useful is Order Flow and VPIN?"](https://epchan.blogspot.com/2013/10/how-useful-is-order-flow-and-vpin.html) (Oct 2013)
**Finding**: Dollar-bar-based features produce more normally distributed returns than time-bar features. QTS's 879-feature crypto system uses **dollar imbalance bars** (Binance), computing:
- Kyle's Lambda (price-orderflow sensitivity)
- SCOF (signed order flow autocorrelation)
- VPIN (Volume-synchronized Probability of Informed Trading)
- Dollar Speed (average signed dollars exchanged per second)
- Metalabeling improvement with these features: Sharpe 3.1 → **5.6**, annual return ~7x to 227%, max drawdown -6.25% → **-4.99%**
- VPIN caveat: "the change is often too small to overcome transaction costs" in futures — but crypto markets with no standard lot size may be different
- Volume bars vs time bars: "returns based on volume bars are more normally distributed than time bars" — improves model assumptions
**Action**: Sibyl's crypto feature extractor uses 1h/4h/1d time bars exclusively. Add dollar-volume bar aggregation as an alternative data path. At minimum, compute SCOF (order flow autocorrelation) and Dollar Speed as features from the Binance trade-level data already fetched by `data/ohlcv_fetcher.py`. These 2 features capture microstructure not present in the current 178 features. The normality improvement from volume bars is also worth testing for the XGBoost model.
**Files**: `src/sibyl/domains/crypto/data/ohlcv_fetcher.py`, `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/domains/crypto/data/bar_aggregators.py`
**Effort**: ~4 hrs (bar aggregator already exists; add SCOF + DollarSpeed features)

---

## Tier 3: Medium Impact, Medium Effort

### 11. Cointegration in Log Prices vs Raw Prices — When to Use Each
**Source**: ["Cointegration Trading with Log Prices vs. Prices"](https://epchan.blogspot.com/2013/11/cointegration-trading-with-log-prices.html) (Nov 2013)
**Finding**: Log-price cointegration captures mean-reversion in **relative performance** (growth rates), not absolute price differences. The mathematical distinction:
- Raw price spread: fixed share ratios (hA:hB); exit when price difference returns to historical mean; no daily rebalancing needed
- Log-price spread: fixed market value ratios; requires **daily rebalancing** as prices change; exit when growth rate ratio reverts
- When log prices cointegrate but raw prices don't: the raw price spread continues rising long-term, so trading raw spreads loses money
- The condition for log-price cointegration with zero drift: covariance(A,B) = (varA + varB) / 2
- Hedge ratio: linear regression on log-price levels (not returns)
- Lookback: minimum 1 year, 3 years more stable; monthly retest acceptable
**Action**: `StatArbStrategy` should test cointegration on both raw and log prices. If only log-price cointegration exists, switch to log-price spread trading with daily rebalancing (currently not implemented). Add a `cointegration_mode: Literal["price", "log_price", "auto"]` parameter to the stat arb strategy; "auto" runs Johansen on both and picks whichever has lower p-value.
**Files**: `src/sibyl/trading/stat_arb.py`
**Effort**: ~3 hrs

### 12. Stop Losses on Mean-Reverting Strategies: Loose Insurance, Not Optimization
**Source**: ["Stop loss, profit cap, survivorship bias, and black swans"](https://epchan.blogspot.com/2011/09/stop-loss-profit-cap-survivorship-bias.html) (Sep 2011)
**Finding**: Chan initially opposed stop-losses on mean-reversion because backtests showed reduced returns and Sharpe. He revised this view for two reasons:
1. **Survivorship bias**: strategies are backtested only on price series that eventually reverted — those that didn't are never analyzed
2. **Black swans**: stop-losses should be "loose enough to have no effect on backtest performance, tight enough to prevent career-ending losses"
- Recommended approach: **intraday stop-loss only** — prevents single-day catastrophe without affecting multi-day mean-reversion dynamics
- Profit caps remain inappropriate for momentum strategies: "any black swan can only result in unprecedented one-day gain instead of loss"
- Rule of thumb: set stop at 2–3× the historical daily volatility of the spread (wide enough to not fire on normal moves, close enough to cap tail losses)
**Action**: `MeanReversionStrategy` and `StatArbStrategy` currently lack explicit stop-loss parameters in the strategy layer (risk management is handled by `KillSwitch` and `PositionLimits`). Add an `intraday_stop_multiplier` parameter (default: 3.0 × σ_daily) that triggers a same-session liquidation. This is separate from the 6-layer risk hierarchy — it is strategy-level position management.
**Files**: `src/sibyl/trading/mean_reversion.py`, `src/sibyl/trading/stat_arb.py`
**Effort**: ~3 hrs

### 13. Bayesian Information Criterion (BIC) Feature Selection: Select 2 of 27
**Source**: ["More Data or Fewer Predictors: Which is a Better Cure for Overfitting?"](https://epchan.blogspot.com/2017/03/more-data-or-fewer-predictors-which-is.html) (Mar 2017)
**Finding**: Comparison of anti-overfitting approaches on S&P 500 fundamental factors (27 features, quarterly predictions, 2012–2014 OOS):
- **Bagging (100 bootstrap samples)**: 15.1% CAGR (marginal improvement from 14.7%)
- **Random subspace (50% of features × 100 models)**: 15.1% CAGR (no improvement)
- **Stepwise BIC**: selected **only 2 of 27 features** → **19.1% CAGR** (+30%), same Sharpe as full model
- BIC penalty term: k·log(n) where k = number of parameters, n = sample size
- Key finding: aggressive feature reduction (not just selection) dramatically improves OOS performance. The 2-feature model outperformed the 27-feature model by 30% in CAGR.
**Action**: Sibyl's feature selection uses Boruta, cMDA (proposed above), and consensus voting — all retaining many features. Add BIC-based stepwise regression as an additional selector, especially for the economics domain (57 features, small training set of ~20 FOMC events) and equities domain (123 features, many with NaN). For small-data regimes, BIC's aggressive pruning will reduce overfitting more than ensemble selection methods.
**Files**: `src/sibyl/learning/feature_selector.py`, `src/sibyl/domains/economics/trainer.py`
**Effort**: ~3 hrs (statsmodels `BIC` stepwise is straightforward)

### 14. GARCH-Predicted Volatility Direction for Short-Vol Timing
**Source**: ["Predicting volatility"](https://epchan.blogspot.com/2015/11/predicting-volatility.html) (Nov 2015)
**Finding**: GARCH model predicting **directional sign** of next-day realized volatility change achieves 58% accuracy on SPY (2005–2015). Key insight: increases in realized volatility are **negatively correlated** with implied volatility (VXX) changes during positive SPX return days. Trading rule: short VXX when GARCH predicts increased realized volatility tomorrow:
- CAGR: 78% (after 5 bps transaction costs)
- Sharpe: 1.3
- Max drawdown: 34%
- Training: Dec 2005–Dec 2011; Test: Dec 2011–Nov 2025
- Important caveat: zero correlation exists on average; the negative correlation appears during positive SPX days specifically
**Action**: `VRPHarvestStrategy` currently uses VIX-derived synthetic pricing without a volatility direction forecast. Add a GARCH(1,1) model (via `arch` Python library) to `VolatilityTracker` that generates a binary `vol_will_increase` signal. Use this to gate VRP entries: enter VRP harvest when GARCH predicts increasing RV AND VIX is elevated. This combines Chan's timing signal with Sibyl's existing VRP framework.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~3 hrs (GARCH fitting already referenced in optimizer; expose as signal)

### 15. Primary Exchange Close Prices vs Consolidated — Critical for Backtesting
**Source**: ["Beware of Low Frequency Data"](https://epchan.blogspot.com/2015/04/beware-of-low-frequency-data.html) (Apr 2015) + ["Really, Beware of Low Frequency Data"](https://epchan.blogspot.com/2016/09/really-beware-of-low-frequency-data.html) (Sep 2016)
**Finding**: Consolidated daily closing prices aggregate trades from multiple exchanges at random times, creating phantom cointegration signals. Chan's empirical test on USO-DNO (theoretically perfect -1× pair):
- **With consolidated prices**: Sharpe 1.0, decent equity curve
- **With 1-minute BBO data**: nearly zero profitable trades, loses money on almost every trade
- Problem: a thinly-traded ETF closing at 3:55 PM paired with a liquid ETF closing at 4:00 PM creates 5 minutes of false deviation
- Rule: "Apparent deviation from efficient market is allowed when no one can profitably trade on the arbitrage opportunity"
- Fix: use primary exchange closing prices (Bloomberg, CRSP) or closing bid-ask quotes; deduct half-spread from every backtest PnL
**Action**: Sibyl's crypto backtesting uses Binance OHLCV data which has a consistent exchange close — this specific issue does not apply. However, the equities domain uses Alpaca IEX feed (aggregated) for backtesting. Add a data quality check in `DataQualityMonitor`: flag any pair in `StatArbStrategy` where the two legs have different exchange sources. For equities pairs trading (if implemented), explicitly require same-exchange closing prices and subtract half-bid-ask-spread from all stat arb backtest trades.
**Files**: `src/sibyl/monitoring/data_quality_monitor.py`, `src/sibyl/domains/equities/data/price_fetcher.py`
**Effort**: ~2 hrs (data quality check + documentation)

---

## Not Relevant (Excluded)

- **FX intraday seasonality** (EURUSD invoice effect, London breakout): Sibyl does not trade FX
- **Leveraged ETF decay analysis**: Not a traded instrument in Sibyl
- **Sports arbitrage** (Jan 2018 post): Different domain from prediction markets — bookmaker arb with different mechanics
- **Insider trading database** (Jul 2017): Covered by Sibyl's equities insider feature extractor (SEC EDGAR) already
- **StockTwits sentiment** (Sep 2017): Sibyl already has `ClaudeNewsAnalyzer` and `NarrativeRegimeDetector`
- **COT strategy on soybean futures** (Feb 2015): Sibyl does not trade commodity futures
- **Genetic algorithm parameter optimization** (Oct 2015): Sibyl uses PPO (RL); genetic algorithms would be redundant
- **Pre-earnings announcement strategy** (Nov 2016): Covered by equities domain options signal already
- **Triple leveraged ETF long-term holding** (Jul 2009): Not applicable to short-term systematic trading
- **Nonfarm payroll alternative data** (Dec 2019): Sibyl tracks FOMC/CPI economics but NFP is not a current market scanner target
- **GAN for return simulation** (Dec 2019): Sibyl already has `TailGAN` (WGAN-GP stress scenarios)
- **HMM applied to FX** (Mar 2012): Low Sharpe (0.11–0.71) and Sibyl already has `HMMRegimeDetector`; this post's results were unimpressive
- **Momentum crash analysis** (Jul 2013): Actionable insight (avoid momentum post-crisis, high-volatility regimes) is already captured by Sibyl's `CorrelationRegimeDetector` and `FlashCrashDetector` kill logic
- **VPIN as primary trading signal**: Chan himself noted VPIN "underperformed Quote Rule" and transaction cost barrier is severe; Sibyl already has VPIN as an opt-in risk gate rather than a return signal
- **Deep latent variables / transformers** (2025 posts): Full technical detail is behind Substack paywall; architectural ideas (attention-weighted feature transformation) are already in Sibyl's `iTransformer` and `PatchTST` expert members

---

## Key Observation

Chan's unique value relative to academic sources (López de Prado) and forum sources (Elite Trader) is his **empirical debunking of intuitive heuristics with specific numbers**. His most reusable contributions to Sibyl are not novel strategies but rather corrections to approaches Sibyl already uses: the Hurst exponent should be computed via log-log variance regression (not autocorrelation), VRP bands should use quartiles (not standard deviations), Kelly subaccount construction is mathematically superior to fractional Kelly, and cointegration lookbacks should iterate to half-life convergence rather than being set arbitrarily. His CPO / conditional parameter optimization work also provides a supervised-learning complement to Sibyl's existing RL-based `PPOStrategyTuner` — specifically the finding that random forest / gradient boosting on regime features outperforms fixed-parameter walk-forward with Sharpe improvements of 1.9x–3.8x across multiple asset classes. The cluster-based feature selection result (cMDA AUC 0.779 vs standard MDA 0.716) is directly applicable to Sibyl's next crypto model training and addresses the known instability of SHAP rankings under different random seeds.
