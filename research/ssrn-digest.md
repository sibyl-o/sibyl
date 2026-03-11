# SSRN Research Digest — Actionable Items for Sibyl

**Source**: ssrn.com (pre-print and working paper research, 2023-2026 focus)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented
**Searches conducted**: 14 queries across prediction markets, VRP, vol surface calibration, regime detection, Kelly, microstructure, execution, crypto derivatives, FOMC/CPI prediction, sports betting, deep hedging, HRP, LLM signals, 0DTE

---

## Tier 1: High Impact, Low Effort

### 1. Kalshi Favorite-Longshot Bias: High-Price Contracts as the Edge
**Source**: "Makers and Takers: The Economics of the Kalshi Prediction Market" — Bürgi, Deng, Whelan (September 2025). CESifo WP 12122. SSRN 5502658.
**Finding**: Analysis of 300,000+ Kalshi contracts. Contracts priced below 10¢ lose >60% of invested capital. Contracts priced above 50¢ earn small but statistically significant positive returns. Bias arises from microstructure: Makers (informed, posting offers) are slightly over-optimistic, Takers (accepting any offer) are systematically taking the wrong side of cheap contracts. The bias weakens as markets approach closing — accuracy improves over the contract lifecycle.
**Action**: (a) Add a longshot-bias penalty to Sibyl's `LiquidityGate` or `CVaRGate`: when a Kalshi contract is priced below 15¢, apply a calibration haircut of ~0.15 to the model's probability before computing Kelly edge. (b) Prefer Maker-side entries (limit orders) over Taker on sub-50¢ contracts — the bias is worse for Takers. (c) Track time-to-close as a feature in `EconomicsPredictionModel`: prediction error shrinks as expiry approaches — weight recent prices more heavily.
**Files**: `src/sibyl/risk/risk_manager.py`, `src/sibyl/markets/paper_client.py`, `src/sibyl/domains/economics/feature_extractor.py`
**Effort**: ~1 hr (calibration haircut in risk layer + feature addition)

### 2. Kalshi as High-Frequency Macro Benchmark
**Source**: "Kalshi and the Rise of Macro Markets" — Diercks, Katz, Wright (January 2026). NBER WP 34702 / SSRN 6093294. (Federal Reserve Board authors.)
**Finding**: Fed economists find Kalshi FOMC/CPI prediction markets provide a high-frequency, continuously updated, distributionally rich forecast benchmark. Kalshi outperforms Bloomberg survey consensus for near-term Fed policy predictions. Markets react to macroeconomic news releases within minutes. Key finding: the full distribution of Kalshi contract prices (not just modal outcome) carries incremental information vs point estimates from surveys.
**Action**: (a) In `EconomicsFeatureExtractor`, convert Kalshi FOMC contract prices to implied probability distributions across all rate-change buckets, not just the most-likely outcome. Feed distribution entropy and skewness as features. (b) Use Kalshi as the primary source for fedwatch probability in the `fedwatch` fetcher (already partially done) — the paper validates this choice. (c) Track how quickly Kalshi prices update after NFP/CPI releases vs strategy signal update latency — if strategy lags, reduce position size.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/domains/economics/fetchers/fedwatch.py`, `src/sibyl/domains/economics/fetchers/nowcast.py`
**Effort**: ~2 hr (distribution entropy feature + fetcher validation)

### 3. VRP Mean-Reversion Correction Improves Signal by 42%
**Source**: "Stock Return Predictability of Realized-Implied Volatility Spread and Abnormal Turnover" — Eksi, Roy (April 2025). SSRN 5234112.
**Finding**: Naive VRP (IV - RV) as a trading signal suffers from stale realized-volatility estimates when RV is temporarily elevated. Applying a mean-reversion correction to the RV estimate (exponentially weighted toward long-run mean) before computing VRP improves trading strategy returns by 42% on average vs uncorrected VRP. The correction is: `RV_adj = λ * RV_realized + (1-λ) * RV_longrun` where `λ ≈ 0.7`. Also: abnormal turnover (current volume / historical average) acts as an orthogonal signal — high VRP + high turnover = strongest signal.
**Action**: In `VRPHarvestStrategy` and `paper_vrp.py`, replace raw realized variance with mean-reversion-corrected RV before computing the VIX-to-realized spread. Add an abnormal-turnover feature computed from SPY volume (available via yfinance) as a filter gate: only enter VRP trades when turnover is above 1.2x the 30-day average.
**Files**: `src/sibyl/trading/strategies/vrp_harvest.py`, `scripts/paper_vrp.py`
**Effort**: ~1.5 hr (RV adjustment formula + turnover filter)

### 4. Crypto Volatility Regime Detection via Short/Long RV Ratio
**Source**: "Detecting Volatility Regimes in Crypto Markets using Realized Volatility Structure and Normalized Momentum" — Banerjee (December 2025). SSRN 5920642.
**Finding**: Three-state framework classifying BTC into Expansion / Neutral / Contraction regimes using only: (1) ratio of short-term to long-term realized volatility (RV_5d / RV_30d), and (2) normalized directional momentum (return / rolling RV, i.e. a realized Sharpe). Strategy-agnostic — works as a meta-signal on top of any model. Using 2024-2025 BTC high-frequency data, regimes exhibit "stable distributions and materially different volatility and tail-risk characteristics." Expansion regime (RV_5d/RV_30d > 1.2 AND positive momentum) shows highest positive skew; Contraction regime (RV_5d/RV_30d < 0.8) shows mean-reversion behavior.
**Action**: Add `rv_regime_signal` feature to crypto extractor: compute `rv_ratio = rv_5d / rv_30d` and `norm_momentum = return_5d / rv_5d`. Classify into 3 states and add as an integer feature (0/1/2). Feed into `CorrelationRegimeDetector` as an additional input dimension. Use regime as a modifier in `RegimeExecutionTactics` — avoid directional bets in Contraction regime.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/regime_execution.py`
**Effort**: ~1 hr (two new derived features + regime classification)

### 5. ML Sports Betting: Calibration Beats Accuracy as Model Selection Criterion
**Source**: "Machine Learning for Sports Betting: Should Model Selection Be Based on Accuracy or Calibration?" — Walsh, Joshi (January 2024). SSRN 4705918.
**Finding**: Across multiple sports and ML model types (XGBoost, LightGBM, neural nets, logistic regression), selecting the model with lowest Brier score / best calibration (ECE) produces better betting profits than selecting the model with highest accuracy. The intuition: betting P&L is a proper scoring rule that rewards calibrated probabilities, not binary accuracy. Best calibration metric: Expected Calibration Error (ECE) with 10 equally-spaced bins. Isotonic regression post-calibration further improves profits.
**Action**: In all sports domain trainers (NFL, MLB, NHL), change the final model selection criterion from validation accuracy/AUC to validation Brier score (already computed) — but explicitly rank candidate models by Brier then pick the lowest. Add ECE metric to validation reporting. Ensure isotonic regression calibration (already in `VennAbers` pipeline) is applied to all sports models — add it to NFL trainer which currently lacks explicit calibration.
**Files**: `src/sibyl/domains/nfl/trainer.py`, `src/sibyl/domains/mlb/trainer.py`, `src/sibyl/domains/nhl/trainer.py`
**Effort**: ~1 hr (change model selection sort key + ECE metric logging)

---

## Tier 2: High Impact, Moderate Effort

### 6. Polymarket Price Discovery Leads Kalshi — Use as Prior
**Source**: "Price Discovery and Trading in Modern Prediction Markets" — Ng, Peng, Tao, Zhou (July 2025). SSRN 5331995.
**Finding**: First study using common contracts traded on Polymarket, Kalshi, PredictIt, and Robinhood simultaneously (2024 U.S. election period). Polymarket leads Kalshi in price discovery (higher Hasbrouck information share), particularly when Polymarket has higher liquidity. Price disparities across platforms are common (up to 5-8¢), but arbitrage is partially constrained by Polymarket's US access restrictions and withdrawal friction. Polymarket outperforms polls. The platforms substantially converge near expiry.
**Action**: (a) In `ContractParser` / `CrossExchangeArbStrategy`, when the same binary event is listed on both Kalshi and Polymarket, use Polymarket's mid-price as a Bayesian prior for the "true" probability — weight it inversely by relative spread. (b) Widen the arb threshold: given 5-8¢ typical disparity, only trigger arb when spread > 6¢ net of fees (currently may be too tight). (c) Add a "time-to-close" decay weight so Polymarket's lead diminishes as expiry approaches and both platforms converge.
**Files**: `src/sibyl/execution/arb_orchestrator.py`, `src/sibyl/domains/shared/cross_domain_signals.py`, `src/sibyl/exchanges/polymarket/scanner.py`
**Effort**: ~3 hr (Hasbrouck-style prior weighting + arb threshold tuning)

### 7. SVI Calibration for Crypto: SLSQP with Stability Constraints
**Source**: "Techniques for creating consistent, stable and robust real time implied volatility calibrations in the nascent cryptocurrency markets" — Magadini, Sinclair, Chepal (July 2024). SSRN 4899357.
**Finding**: Standard SVI calibration fails in crypto because BTC/ETH option markets have: (a) sparse strikes, (b) non-log-normal return distributions, (c) time-varying liquidity. The paper proposes: (1) Initialize SVI with a "rough calibration" using matrix decomposition of observable quotes, not random initialization. (2) Apply SLSQP (Sequential Least SQuares Programming) with explicit no-static-arbitrage constraints (calendar spread arbitrage: σ²(T₁) ≤ σ²(T₂) for T₁ < T₂; butterfly: d²σ²/dk² ≥ 0). (3) Weight outlier strikes by bid-ask spread width to reduce their influence. Keywords: SVI, rough calibration, SLSQP, Bitcoin, volatility surface.
**Action**: In `src/sibyl/domains/crypto/vol_surface.py` (SVI fitting), replace the current gradient-descent initialization with a matrix-decomposition "rough calibration" seed, then apply SLSQP with calendar and butterfly no-arbitrage inequality constraints. Add bid-ask spread weighting to the objective function.
**Files**: `src/sibyl/domains/crypto/vol_surface.py`, `ocaml/lib/vol_surface/svi.ml`
**Effort**: ~4 hr (new initialization + constraint formulation in SciPy SLSQP)

### 8. HMM with Order Flow Imbalance for Microstructure-Aware Regimes
**Source**: "Asymmetric Hidden Markov Modeling of Order Flow Imbalances for Microstructure-Aware Market Regime Detection" — Salvi (June 2025). SSRN 5315733.
**Finding**: Extends standard HMM with directional asymmetry in transition probabilities: probability of transitioning from bull→bear ≠ bear→bull. Uses order flow imbalance (OFI = net buy volume / total volume, normalized) as the emission observable rather than returns. Captures "regime persistence, skewed liquidity conditions, and abrupt transitions" that standard Gaussian-emission HMMs miss. Using high-frequency equity data, the asymmetric HMM substantially outperforms symmetric HMM in regime prediction accuracy.
**Action**: Modify `HMMRegimeDetector` to use asymmetric transition matrices (separate A_up and A_down parameters). Add OFI as an input feature alongside returns. The asymmetric transition matrix can be parameterized with 2 × (n_states - 1) parameters instead of n_states × (n_states - 1) by constraining bull-regime transitions to be more persistent than bear-regime transitions.
**Files**: `src/sibyl/learning/hmm_regime.py`, `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~4 hr (asymmetric HMM parameter estimation in hmmlearn or custom EM)

### 9. Return-Adjusted HRP (RA-HRP): 5.31% Annual Excess vs Standard HRP
**Source**: "Return-Adjusted Hierarchical Risk Parity and Schur Portfolios" — Noguer i Alonso (July 2025). SSRN 5370624.
**Finding**: Standard HRP (Lopez de Prado 2016) ignores expected returns and allocates purely based on risk clustering. RA-HRP adds a return-adjustment layer using Schur decomposition of the covariance matrix: allocations are tilted toward assets where the eigenvector decomposition aligns with expected return direction. Result: Sharpe ratio 1.336 vs 1.270 for HRP, representing a 5.31% statistically significant annual excess return vs traditional HRP in out-of-sample testing.
**Action**: In `HRPAllocator`, after computing the standard HRP weights, apply a return-tilt using the Schur decomposition: `w_RA = w_HRP * (1 + γ * v_schur)` where `v_schur` is the leading eigenvector of the covariance matrix projected onto the expected return vector, and `γ` is a blending parameter (~0.3). This is a small post-processing step on top of existing HRP weights.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~3 hr (Schur decomposition + blending parameter optimization)

### 10. Multivariable Kelly with Direct Numerical Optimization
**Source**: "Multivariable Kelly Criterion and Optimal Leverage Calculation from Data" — Smirnov, Dapporto (March 2025). SSRN 5341539; and companion "Multivariable Kelly Criterion and Leverage" (February 2025). SSRN 5288640.
**Finding**: The Kelly criterion for multi-asset portfolios with correlations cannot be solved analytically in general. The paper proposes direct numerical optimization of the log-growth objective using scipy.optimize with constraints (sum of weights ≤ max leverage, individual position limits). Key result: for S&P 500, optimal Kelly leverage is ~1.8x (half-Kelly would be 0.9x). For multi-asset: the optimal leverage depends heavily on pairwise return correlations and is not simply the sum of single-asset Kelly fractions. The paper provides Python implementation snippets.
**Action**: In `PortfolioOrchestrator`, replace the current scalar Kelly fraction approach with a multi-asset numerical Kelly optimization when allocating across 3+ simultaneous positions. Use scipy.optimize.minimize on the negative expected log-return, with correlation matrix from the trailing 60-day return covariance. Apply half-Kelly as a safeguard (multiply result by 0.5).
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/strategies/directional.py`
**Effort**: ~4 hr (numerical optimizer + covariance matrix estimation)

### 11. Deep Hedging with IV Surface Feedback Outperforms Delta Hedging
**Source**: "Enhancing Deep Hedging of Options with Implied Volatility Surface Feedback Information" — François, Gauthier, Godin, Pérez Mendoza (July 2024). SSRN 4910867. (Extended April 2025 version: SSRN 5209935.)
**Finding**: Deep hedging agents that receive the full implied volatility surface as input (not just spot price and realized vol) outperform: (a) practitioner delta hedging, (b) smile-implied delta hedging, both in simulation and backtest. Outperformance is especially pronounced when transaction costs are included. Architecture: policy gradient RL agent with IV surface encoded as a fixed-size vector (ATM vol + term structure slope + smile skew at 3 tenors = ~6-9 numbers). The improvement comes from forward-looking information about expected hedging costs.
**Action**: In `DeepHedgeTrainer` (Python) and the OCaml deep hedger (`ocaml/lib/strategy/deep_hedger.ml`), add the IV surface as an observation to the NN policy input: encode as [atm_vol_1w, atm_vol_1m, atm_vol_3m, skew_1m, term_slope]. This 5-dimensional augmentation of the state space should improve hedge quality especially for BTC/ETH options via Deribit.
**Files**: `src/sibyl/domains/crypto/deep_hedge_trainer.py`, `ocaml/lib/strategy/deep_hedger.ml`
**Effort**: ~5 hr (state space extension + retraining)

---

## Tier 3: Medium Impact, Higher Effort

### 12. RL Execution with Time-Varying Liquidity (DDQL)
**Source**: "Reinforcement Learning for Optimal Execution when Liquidity is Time-Varying" — Macrì, Lillo (March 2024). SSRN 4747466. Published in Applied Mathematical Finance 31(5): 312–342.
**Finding**: Classical Almgren-Chriss assumes constant market impact parameters. This paper extends to time-varying impact using Double Deep Q-Learning (DDQL) with architecture: 5-layer fully connected networks, 30 hidden nodes per layer, leaky ReLU, ADAM optimizer. State space: (q_t, t) for basic version; (q_t, t, S_{t-1}) with mid-price. Actions: discrete liquidation quantities. Key results: DDQL recovers TWAP-optimal policies under constant impact (validation). Under decreasing impact, DDQL achieves within 1.51 bp of theoretical optimum — 22 bp improvement over TWAP. The key insight: adding mid-price to the state space is critical for time-varying scenarios.
**Action**: In `AlgoExecution`, augment the existing `RLExecutionAgent` (PPO) to use a DDQL architecture for liquidation tasks. Add mid-price as a state variable (currently absent). Model impact parameters as exponentially weighted moving averages that adapt during execution.
**Files**: `src/sibyl/execution/rl_execution.py`, `src/sibyl/execution/algo_execution.py`
**Effort**: ~8 hr (DDQL implementation + time-varying impact parameter estimation)

### 13. qlikeHAR: Loss Function Choice Drives Realized Volatility Forecast Quality
**Source**: "Coherent Forecasting of Realized Volatility" — Schweikert, Puke (April 2025). SSRN 5233349.
**Finding**: The standard HAR (Heterogeneous Autoregressive) model for realized volatility is usually estimated by OLS (MSE loss). The paper shows that replacing OLS with QLIKE (quasi-likelihood) loss — `QLIKE = RV/σ² - log(RV/σ²) - 1` — produces forecasts that are more accurate and consistent in the Diebold-Mariano sense. QLIKE is scale-invariant and penalizes under-prediction of volatility more heavily, which matches the asymmetric cost of under-hedging vs over-hedging. The improvement is largest for longer-horizon forecasts (5-day, 22-day).
**Action**: In `CryptoFeatureExtractor`, the realized variance features currently use rolling standard deviation. Add HAR-QLIKE forecasted volatility as a separate feature alongside raw RV. Implement: daily HAR = α + β₁ * RV_1d + β₂ * RV_5d/5 + β₃ * RV_22d/22, estimated via QLIKE minimization (scipy.optimize or statsmodels). Use the 1-day ahead forecast as the `har_rv_forecast` feature.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/domains/crypto/data/ohlcv_fetcher.py`
**Effort**: ~3 hr (HAR model implementation + QLIKE loss optimizer)

### 14. Polymarket Bias: Overtrade YES / Default Contracts — Short the Crowd
**Source**: "Exploring Decentralized Prediction Markets: Accuracy, Skill, and Bias on Polymarket" — Reichenbach, Walther (December 2025). SSRN 5910522. (124 million trades from Polymarket.)
**Finding**: Despite overall accuracy, Polymarket exhibits a systematic bias: traders overtrade "YES" outcomes and the "default" (status quo) outcome. Overall calibration is good — prices track outcomes — but there is NO general longshot bias (unlike Kalshi). Only 30% of traders earn positive profits; skilled traders exploit the YES/default bias of less-skilled participants. Wash trading estimated at up to 60% of volume in December 2024 (network-based detection from SSRN 5714122), which inflates apparent liquidity.
**Action**: (a) In `PolymarketScanner`, apply a systematic YES-bias correction: when a contract's YES price is > 55¢, apply a -3¢ adjustment to the market probability before computing edge (accounts for crowd overtrading YES). (b) Flag contracts where trading volume is anomalously high relative to typical patterns as potential wash-trade contamination — reduce position sizing by 50% for flagged contracts. (c) In `CrossExchangeArbStrategy`, treat Polymarket volume figures with skepticism — use Kalshi as the more reliable volume signal.
**Files**: `src/sibyl/exchanges/polymarket/scanner.py`, `src/sibyl/execution/arb_orchestrator.py`
**Effort**: ~3 hr (bias correction + wash-trade volume filter)

### 15. Crypto Market Making: "Bar Portion" Alpha Signal for Perpetuals
**Source**: "Market Making in Crypto" — Stoikov, Zhuang, Chen, Zhang, Li, Wang, Shan (December 2024). SSRN 5066176.
**Finding**: By Avellaneda-Stoikov co-author Stoikov. Develops automated market-making algorithms for crypto perpetual contracts. Key innovation: the "Bar Portion" (BP) signal — defined as `BP = (close - open) / (high - low)` for a candlestick bar, ranging from -1 to +1. BP is robust as a directional alpha signal across cryptocurrencies. Positive BP (close near high) → lean ask inventory (reduce ask quote, widen bid); negative BP (close near low) → lean bid. The BP signal feeds into a modified Avellaneda-Stoikov reservation price adjustment: `r* = s - q * γ * σ² * T + α * BP` where `α` is the BP signal weight.
**Action**: Add `bar_portion = (close - open) / (high - low)` as a feature to `CryptoFeatureExtractor`. In `AvellanedaStoikov` market maker (Python and OCaml implementations), modify the reservation price formula to include a BP term. The BP signal can be computed from OHLCV data already fetched.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/avellaneda_stoikov.py`, `ocaml/lib/strategy/market_maker.ml`
**Effort**: ~2.5 hr (feature addition + reservation price formula update)

---

## Not Relevant (Excluded)

- **Crypto wash trading at CEXes** (SSRN 4971590, Sila et al.): Focuses on centralized exchange manipulation detection using volume patterns — Sibyl operates on Kalshi/Polymarket, not CEX spot markets.
- **SABR deep learning calibration for interest rate caps** (SSRN 5592690): Targets IR derivatives with 200M training data points — Sibyl uses SABR only for equities options, and the crypto-specific SVI paper (item 7) is more applicable.
- **Rough Heston / Rough Hawkes models** (SSRN 4253827, 4647027, 4684016): OCaml engine already has Rough Heston implemented. These represent incremental theoretical refinements rather than new capabilities.
- **Quantum HRP** (SSRN 5330108): Quantum computing not available in production environment.
- **LLM agents as trading agents in simulation** (SSRN 5217340, Lopez-Lira): Evaluates GPT-4 as a market participant in sandbox — not applicable to Sibyl's live trading setup.
- **Conformal prediction for crop modeling** (SSRN 4959884): Domain irrelevant.
- **0DTE options gamma hedging** (SSRN 5329719, 4692190): Sibyl does not trade S&P 500 index 0DTE options — this is relevant for IBKR/Alpaca equities options only as a long-term expansion.
- **Yield curve forecasting with Nelson-Siegel + DL** (SSRN 5228495): Macro feature for economics domain, but Sibyl already has 17 FRED series; the incremental yield curve features are lower priority than items above.
- **Network-based Polymarket wash trading** (SSRN 5714122): Useful context (see item 14's note) but the algorithmic detection method requires on-chain graph data not currently ingested.
- **Reinforcement learning for market making with rebates** (SSRN 3646753): Rebate structure applies to equity markets, not prediction markets.
- **Sports betting regulation** (SSRN 6350738): Legal/regulatory analysis, not quantitative.

---

## Key Observation

SSRN occupies a distinct niche in Sibyl's research pipeline compared to Quantocracy, WilmottForums, NuclearPhynance, and EliteTrader. The platform's unique value is **primary academic research on the specific exchanges Sibyl trades** — the Kalshi microstructure paper (item 1) and the Kalshi macro benchmark paper (item 2) are Federal Reserve / CESifo working papers that directly characterize the trading environment in a way practitioner forums cannot. The prediction market price discovery paper (item 6) provides the first rigorous cross-platform comparison of Kalshi vs Polymarket using Hasbrouck information shares — directly actionable for Sibyl's cross-exchange arb logic. SSRN also surfaces practitioner-academic hybrids: Stoikov's crypto market-making paper (item 15) by the original Avellaneda-Stoikov author is written at the right level of rigor and implementation detail to directly extend Sibyl's existing `AvellanedaStoikov` class. The primary weaknesses of SSRN for Sibyl are: (1) many 2024-2025 papers are theoretical extensions of already-implemented methods (rough vol, deeper Kelly theory) with limited marginal implementation value; (2) SSRN's paywall-style 403 responses prevent full-text extraction, requiring secondary sources for details; (3) the volume of borderline-relevant ML papers (XGBoost for equities, general LLM trading agents) creates noise that requires careful filtering. Monthly SSRN monitoring for new Kalshi/Polymarket empirical papers is the highest-ROI use of this source.
