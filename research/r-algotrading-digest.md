# r/algotrading Research Digest — Actionable Items for Sibyl

**Source**: reddit.com/r/algotrading (community discussions, top/hot posts, Feb–Mar 2026)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented
**Method**: Reddit MCP tools (top posts last month, hot posts) + Brave web search on key topics

---

## Tier 1: High Impact, Low Effort

### 1. Regime Character Classification: Predict Volatility Type, Not Direction
**Source**: "Market Regime Detection - Character Accuracy beats Directional Accuracy Predictions by 3X" (u/dragon_dudee, 65 upvotes, Feb 26 2026) — https://www.reddit.com/r/algotrading/comments/1rfhhw9/
**Finding**: Across 1,300 backtested regime outcomes, directional accuracy (bullish/bearish) landed at 25–54% — essentially random. Character accuracy (calm/trending/volatile) hit 75% weighted average: calm detection 97%+ when VIX is complacent, high-correlation volatile detection 96–98% at 3–5d horizons. The key signal combination is a **VIX × COR1M (CBOE 1-month implied correlation) matrix**. High VIX + low correlation = idiosyncratic vol where directional signals are valid 66–71% of the time. High VIX + high correlation = systemic panic where directional signals fail. Low VIX + rising correlation = early herding warning that pure VIX misses entirely. COR term-structure spread (short vs long correlation) was garbage — 35% accuracy, killed. A commenter added that the **Hurst exponent** (rolling) diverging from the VIX/COR reading often precedes character transitions by 1–2 days: H > 0.5 trending, H < 0.5 mean-reverting, H ≈ 0.5 random walk.
**Action**: Add COR1M (CBOE implied correlation index, freely downloadable) as a feature to the HMM regime detector and to the CorrelationRegimeDetector. Gate the existing 3-state regime not just on volatility percentile but on VIX×COR1M quadrant. In calm (low VIX, low COR) regimes, allow VRPHarvestStrategy full sizing; in systemic panic (high VIX, high COR), suppress all directional signals and reduce VRP sizing; in idiosyncratic vol (high VIX, low COR), allow directional signals at full edge. Also compute rolling Hurst exponent on BTC/ETH 1h series as a secondary early-warning feature.
**Files**: `src/sibyl/learning/regime_detector.py`, `src/sibyl/learning/correlation_regime_detector.py`, `src/sibyl/trading/vrp_harvest.py`, `src/sibyl/domains/crypto/features/extractor.py`
**Effort**: 3–5 hours (COR1M download script + feature integration + regime gate wiring)

---

### 2. Meta-Labeling: Use ML to Filter Signals, Not Generate Them
**Source**: "Meta Labeling for Algorithmic Trading: How to Amplify a Real Edge" (u/Yocurt, 603 upvotes, Jun 2025) — https://www.reddit.com/r/algotrading/comments/1lnm48w/
**Finding**: The core philosophy: **do not use ML to find an edge, use it to amplify an existing proven edge**. Pipeline: (1) run a primary strategy (rule-based or simple model) that generates all potential signals — this strategy only needs a small positive expectancy; (2) train a secondary ML classifier (XGBoost, RF, LightGBM, or an ensemble of all three) on the binary win/loss outcome of each primary signal, using features available at signal time; (3) the meta-model outputs a confidence score — only take signals where confidence exceeds a threshold. Trade count drops, but win rate and profit factor rise. The author uses 20–70 features across 6 base models, achieves 1.15 profit factor and 2.5 Calmar ratio on NQ/ES, with Level 3 order book features from Databento as key inputs. Labels can be binary (win/loss), P&L quantile, or a risk-adjusted metric. Slippage simulation using MBO data replay gives the most accurate pre-live estimates. The author recommends 5,000+ labeled trades before training. Deep learning was explicitly called overkill for this use case; XGBoost/LightGBM outperformed.
**Action**: Implement a meta-labeling wrapper around Sibyl's existing strategies. For each domain that has a trained PredictionModel (crypto, NFL, economics), add a MetaLabelFilter: a secondary XGBoost binary classifier trained on (signal features + primary model confidence → was the trade profitable?). Start with the crypto domain where there are enough labeled trades. The `MetaLabeler` class already exists in `src/sibyl/learning/meta_labeler.py` — wire it into `TradeExecutor` as an optional pre-execution filter: if meta-model confidence < threshold, skip the trade.
**Files**: `src/sibyl/learning/meta_labeler.py`, `src/sibyl/execution/executor.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: 4–6 hours (meta-model training pipeline + executor integration + threshold tuning)

---

### 3. Free PMXT Prediction Market Orderbook Data (Kalshi + Polymarket)
**Source**: "Stop paying for Polymarket data. PMXT just open-sourced the orderbooks." (u/SammieStyles, 665 upvotes, Feb 24 2026) — https://www.reddit.com/r/algotrading/comments/1rdhw2n/ and "I have months of L3 orderbook data across major prediction markets." — https://www.reddit.com/r/algotrading/comments/1r0y74f/
**Finding**: PMXT (`pip install pmxt`, github.com/pmxt-dev/pmxt) now provides: (1) free historical orderbook snapshots for Polymarket, Kalshi, Limitless (DomeAPI charges $40/month, Telonex $79/month for this); (2) incremental L2 (every price-change event, full price level size updates — note: Polymarket does not expose true L3/MBO); (3) a unified Python interface across exchanges; (4) Part 2 of the data release will include more exchanges; Part 3 will add all historical trade data. Kalshi's own API only returns bids — PMXT normalizes both sides. The library also offers cross-exchange order execution from a single interface (Polymarket + Kalshi).
**Action**: Integrate `pmxt` as an optional dependency for the crypto scanner and Polymarket scanner. Use PMXT historical orderbook data to backfill LOB features (bid-ask spread, depth imbalance, queue depletion) for the Kalshi/Polymarket domains. This directly improves the `MicroArbStrategy` and `ArbOrchestrator` by providing real spread data rather than estimated spreads. Also useful for backtesting the VRP paper trader with realistic market impact.
**Files**: `src/sibyl/domains/crypto/data/fetchers.py`, `src/sibyl/exchanges/kalshi/`, `src/sibyl/execution/arb_orchestrator.py`, `pyproject.toml`
**Effort**: 2–3 hours (add pmxt to optional deps, write a fetcher wrapper, update LOB feature pipeline)

---

### 4. Paper Trading vs Live: Limit Orders That Fill on Paper Won't Fill Live
**Source**: "First time making a bot... How much do live conditions effect profit" (u/Hydrogen_Ion, 162 upvotes) and comments on "Backtests lie. Live trading doesn't" (u/Thiru_7223, 77 upvotes, Mar 4 2026) — https://www.reddit.com/r/algotrading/comments/1rkghne/
**Finding**: The most consistently cited live-vs-paper discrepancy that is *not* slippage: **limit orders fill at the target price in paper trading even without sufficient queue depth, but in live trading they often do not fill at all if price only touches the limit level without trading through it**. Multiple practitioners confirmed the rule: for a limit order to fill in live conditions, price must trade *through* the level (at least one tick beyond), not just reach it. Additionally, on crypto perpetuals: (1) maker orders can silently convert to takers during liquidity bursts, destroying fee assumptions; (2) exchange latency creates windows where your model's signal is stale before your order lands; (3) for skew-arb strategies, even a 2ms latency asymmetry between legs was enough to determine profitability — "the whole game was really about latency." The regime assumption failure was cited as the #1 killer: complex models implicitly assume historical feature→outcome relationships hold; simpler drift/momentum models aged better across macro regime shifts.
**Action**: In `PaperMarketClient`, add a `conservative_fill_mode` flag: for limit orders, only mark as filled if the simulated price trades *through* (not just to) the limit price by at least one tick. This makes paper results more conservative and closer to live fills. Also add a configurable latency simulation parameter to the paper client to stress-test strategies under 50ms/200ms/500ms artificial delay. Document this as the primary paper→live calibration check.
**Files**: `src/sibyl/markets/paper_client.py`, `src/sibyl/config/schema.py`
**Effort**: 2–3 hours (paper client fill logic + latency simulation + config parameter)

---

## Tier 2: High Impact, Moderate Effort

### 5. IBS Mean Reversion: 70–75% Win Rate, Only 16–25% Time Invested
**Source**: "Found a simple mean reversion setup with 70% win rate but only invested 20% of the time" (u/vaanam-dev, 219 upvotes, Mar 3 2026) — https://www.reddit.com/r/algotrading/comments/1rjvxjy/
**Finding**: A concrete mean reversion setup with verifiable statistics across SPY, QQQ, and AAPL (2006–2026, 20 years). Entry condition: `close < (10d_high - 2.5 * avg_25d_range) AND IBS < 0.3` where `IBS = (close - low) / (high - low)`. IBS < 0.3 means price closed in the bottom 30% of today's range (weakness signal). Exit: `close > yesterday's high`. Results: SPY — 75% win rate, 240 trades, profit factor 2.02, 7.75% CAGR, 15.26% max drawdown, only 21% time invested. QQQ — 70.74% win rate, 188 trades, profit factor 2.15, 9.18% CAGR, 11.92% max drawdown, 16% time invested. The low time-in-market (16–25%) means capital can be deployed simultaneously in other strategies. Individual stocks show higher returns but higher drawdown. Broke down on ABNB (post-IPO downtrend), confirming it requires established liquid instruments.
**Action**: Add IBS as a feature to the equities and crypto mean reversion signal generators. Implement an `IBSMeanReversionSignal` component in `MeanReversionStrategy` as an optional entry filter: only enter mean reversion positions when IBS < 0.3 (or configurable threshold) AND the existing price-below-fair-value condition is met. For the equities domain, this could improve the OptionsSignalGenerator signal quality by only generating put-selling signals when IBS < 0.3 (oversold day). Cross-validate that the signal holds on BTC/ETH 1h OHLCV data (available in the parquet store).
**Files**: `src/sibyl/trading/mean_reversion.py`, `src/sibyl/domains/equities/signal_generator.py`, `src/sibyl/domains/crypto/features/extractor.py`
**Effort**: 4–6 hours (IBS feature + strategy filter + backtesting validation on crypto OHLCV)

---

### 6. Overfitting Detection: Parameter Sensitivity Test + Reversed Time Series
**Source**: "What else can I do besides paper trading to see if it's not overfitted?" (u/amnitrade, 66 upvotes, Feb 22 2026) — https://www.reddit.com/r/algotrading/comments/1rc6wd3/ and comments on "I ADMIT IT. I OVERFIT." (u/Bulky_Sheepherder_14, 509 upvotes) — https://www.reddit.com/r/algotrading/comments/1rbxa35/
**Finding**: Community-consolidated anti-overfitting protocol beyond walk-forward:
(1) **Parameter sensitivity sweep**: Perturb each parameter ±10–20% from optimized values. If performance degrades rapidly (>20% Sharpe drop) with small perturbations, the strategy is overfit to a specific parameter value rather than a real pattern. Stable strategies show gradual degradation.
(2) **Reversed time series test**: Run the strategy on the time series in reverse order. Results should be materially worse. If they are similar or better, the strategy is not actually exploiting time-series structure.
(3) **Randomized trade order (permutation test)**: Shuffle the order of trades while keeping individual P&L intact. The equity curve P&L should converge near zero (P5–P95 all near the same value). If shuffled order still produces the same equity curve, the edge is beta exposure or position sizing, not signal timing.
(4) **Look-ahead bias verification**: Perturb the feature space starting at time k. The system should compute identical results up to k-1 and diverge only at k+. If perturbed and unperturbed results differ before k, there is a data leak.
(5) **Degrees of freedom rule**: Keep total free parameters ≤ 5 for parameter-based strategies. For ML models, use CPCV (Combinatorial Purged Cross-Validation, already in `CPCVSplitter`) religiously.
(6) **Multi-instrument test**: A strategy should show consistent (not identical) behavior across at least 3 uncorrelated instruments (e.g., SPY, IWM, QQQ). If it only works on the specific ticker it was optimized on, it is overfit to that ticker's noise structure.
**Action**: Add a `BacktestValidator` module to `src/sibyl/backtesting/` that runs the reversed time series, shuffled trade order, and parameter sensitivity sweeps automatically as part of the backtesting CLI. Surface the results in the `sibyl calibrate` or `sibyl compare` command. The look-ahead bias verifier can be wired into the existing `DataQualityMonitor`.
**Files**: `src/sibyl/backtesting/`, `src/sibyl/monitoring/data_quality_monitor.py`, `src/sibyl/cli/`
**Effort**: 6–10 hours (BacktestValidator module + CLI integration + test coverage)

---

### 7. Prediction Market Economics Modeling: Text-Feature Baseline + Kalshi Economic Edge
**Source**: "Anyone else messing with prediction markets? The inefficiency is wild." (u/Upbeat_Owl_3383, 273 upvotes, Jan 8 2026) — https://www.reddit.com/r/algotrading/comments/1q7nq7k/ and "Random Forest on ~100k Polymarket questions — 80% accuracy (text-only)" (33 upvotes) — https://www.reddit.com/r/algotrading/comments/1r6ov4x/
**Finding**: Key practitioner insights on prediction market inefficiency:
(1) **Economics events are more modelable than politics**: Kalshi economic contracts (FOMC, CPI) have quantitative features (FRED data, consensus forecasts) whereas political markets are sentiment-driven. The economics edge holds up live "okayish" but is noisier than backtests — 50–100% edge haircut is common.
(2) **Liquidity is the primary risk**: Prediction market backtests are "excessively optimistic" without accurate liquidity/impact modeling. Any exit requires price to trade *through* the target, and thin books cause significant slippage. Model bid-ask spread as a percentage of the implied probability range, not as a fixed number.
(3) **Text-only Random Forest baseline**: Training on TF-IDF (word n-grams) + keyword flags (date/number/%, election/macro/M&A keywords) on ~90,000 resolved Polymarket questions gave 80% accuracy on held-out data and decent Brier scores after calibration. This is a pure text signal with no price data — and it is cross-validated to Kalshi with similar results. This baseline should be compared against Sibyl's ContractParser + domain models to identify questions where the text alone implies strong directional edge.
(4) **Capital opportunity cost**: Apparent inefficiencies are partly just illiquidity risk premium and opportunity cost of capital tied up for weeks/months waiting for resolution. The true edge must exceed the risk-free rate for the lock-up period.
**Action**: Add a `TextBaselineModel` to the economics domain that uses TF-IDF on contract title + description to produce a prior probability. Use this as the 6th expert in the economics DirichletStacker (alongside the existing rule-based, Bayesian v3, distribution, FMP macro, and consensus experts). Wire capital opportunity cost into the `ExpiryGammaScaler`: discount expected edge by the risk-free rate (FRED 3-month T-bill) times the days-to-expiry before Kelly sizing.
**Files**: `src/sibyl/domains/economics/model.py`, `src/sibyl/risk/expiry_gamma_scaler.py`, `src/sibyl/domains/economics/features/`
**Effort**: 6–10 hours (TF-IDF model + Dirichlet stacker integration + opportunity cost discounting)

---

### 8. Walk-Forward: Trade Count vs Performance Anti-Correlation is a Definitive Overfit Signal
**Source**: "Walk Forward Analysis (OVERFITTING QUESTION DUMP)" and "My Walkforward Optimization Backtesting System" (u/GarbageTimePro, 76 upvotes) — https://www.reddit.com/r/algotrading/comments/1j187b3/
**Finding**: The most precise overfit detection signal from walk-forward analysis: if **performance is inversely correlated with trade count across walk-forward windows** (more trades → worse performance), the parameter being optimized is not predicting price movement — it is filtering the strategy to only trade within a specific over-optimized historical window. The strategy is effectively stop-trading outside its in-sample sweet spot. A genuine edge shows stable performance as trade count increases. A practical walk-forward protocol: split data (2016–2024) into rolling 18-month in-sample / 6-month out-of-sample windows with 6-month step size; optimize on IS, evaluate on OOS; compute the correlation between OOS trade count and OOS Sharpe across all windows — if correlation is negative, the strategy is overfit to volume/regime filters.
**Action**: Add this correlation diagnostic to the `MultiDomainBacktester`: after running walk-forward windows, compute `spearman_corr(oos_trade_count, oos_sharpe)` across windows and surface it in the backtesting report. If the correlation is < -0.3, emit a warning. This is a one-line addition to the existing walk-forward reporting code.
**Files**: `src/sibyl/backtesting/multi_domain_backtest.py`
**Effort**: 1–2 hours (single diagnostic metric addition)

---

## Tier 3: Moderate Impact, Low–Moderate Effort

### 9. HMM for Crypto Regime: Hourly Data + Volume-Weighted Confirmation
**Source**: "My journey into automated crypto trading" (u/SquallLionheart, 57 upvotes, Feb 11 2026) comments — https://www.reddit.com/r/algotrading/comments/1r1x7mp/ and related web discussions
**Finding**: Practitioners consistently report that HMMs on daily crypto data are too slow to detect regime transitions — crypto regimes can flip within hours. The recommended setup: train HMM on **4H OHLCV data** with a **volume-weighted confirmation signal** before accepting a state transition. Do not transition regime state on a single bar; require 2–3 consecutive bars in the new state with volume above the trailing 20-bar average. Features that add real information beyond OHLCV for crypto HMM: order book imbalance (bid volume minus ask volume), funding rates for perpetuals, and BTC dominance. A sentiment velocity feature (rate of change of sentiment score, not the score itself) showed more edge than the raw sentiment score. The LSTM "false sense of genius" failure mode: LSTM trained naively on all OHLCV + indicators gave impressive in-sample accuracy but lost money live because the features were not normalized correctly across regimes, and the model was not validated time-serially.
**Action**: Modify `NeuralRegimeDetector` to use 4H OHLCV bars instead of 1H for the state transition signal, while keeping 1H bars for feature extraction. Add a volume-confirmation gate: regime state transitions are only accepted when the current bar volume exceeds the rolling 20-bar median. Add BTC dominance (available from CoinMetrics or DeFiLlama) as a feature in the HMM regime detector for ETH and altcoin contracts.
**Files**: `src/sibyl/learning/neural_regime_detector.py`, `src/sibyl/learning/regime_detector.py`, `src/sibyl/domains/crypto/features/extractor.py`
**Effort**: 3–5 hours (bar-size parameter + volume gate + BTC dominance feature)

---

### 10. Multi-Strategy Portfolio: Keep Inter-Strategy Correlation Below 0.4
**Source**: "Diversified multi-strategy portfolio" (u/luncheonmeat79, 114 upvotes, Feb 10 2026) — https://www.reddit.com/r/algotrading/comments/1r1gwo6/ and comments
**Finding**: Community consensus on multi-strategy portfolio construction: the primary value of multiple strategies is **drawdown reduction, not return enhancement**. A comment noted the portfolio outperformed SPY only during regime transitions (2014, early 2020, 2022), and the critic's valid point is that if outperformance clusters around 3–4 rare events, it may be fitted to those events rather than reflecting genuine diversification. The practitioner standard: keep pairwise inter-strategy correlation below |0.4| at all times. Man Group published a portfolio optimization paper ("Cooking up Sharpe") that received multiple recommendations in the thread. The key insight: a strategy that returns the same as SPY but with 33% less max drawdown is genuinely valuable for leveraged accounts — same Sharpe, higher Calmar. One practitioner runs BTC/ETH futures with 10x leverage at >300% return and 43% max DD and Sharpe >3 over 5 years by focusing on a single strategy perfected rather than many mediocre ones.
**Action**: The `PortfolioOrchestrator` already computes HRP (Hierarchical Risk Parity) allocation. Add a correlation-monitoring step: after every reallocation, compute and log pairwise strategy correlations to `allocation.json`. If any pair exceeds 0.4, emit a warning and suggest reducing the higher-variance strategy's weight. Surface this in the OpsDashboard correlation endpoint. Also reference the Man Group "Cooking up Sharpe" paper for the next portfolio optimization review.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/monitoring/ops_dashboard.py`
**Effort**: 2–3 hours (correlation matrix computation + dashboard endpoint + allocation warning)

---

### 11. Bonferroni-Corrected Feature Selection for Crypto and Equities
**Source**: Comments on "My journey into automated crypto trading" (u/AusChicago comment, 2026) — https://www.reddit.com/r/algotrading/comments/1r1x7mp/
**Finding**: The most rigorous practitioner advice on feature selection: run **univariate significance testing of each feature against the binary trade outcome**, then apply Bonferroni correction for the number of features tested. If testing 50 features, the per-feature significance threshold becomes p < 0.05/50 = 0.001. Most features that look predictive in isolation will fail this corrected threshold. Features that survive Bonferroni correction and also show **consistent directional predictiveness across time periods** (not just overall) are the real signals — the comment cited features that showed 95th percentile p-values overall but flipped direction between bull and bear regimes. Also: measure Maximum Favorable Excursion (MFE) — the best price reached after entry — to set realistic profit targets based on the actual distribution of outcomes rather than theory.
**Action**: Add Bonferroni-corrected univariate feature pre-screening as a step before Boruta/ConsensusFeatureSelector in the crypto and equities trainers. Compute the MFE distribution for the crypto trainer as a diagnostic — plot it against the current `profit_target` parameter in `VRPHarvestStrategy` and `MeanReversionStrategy` to confirm targets are within the 80th percentile of realistic excursions.
**Files**: `src/sibyl/domains/crypto/trainer.py`, `src/sibyl/domains/equities/trainer.py`, `src/sibyl/learning/consensus_feature_selector.py`
**Effort**: 3–4 hours (Bonferroni wrapper + MFE diagnostic + trainer integration)

---

## Tier 4: Lower Priority / Informational

### 12. IBKR Adaptive Algos Hide Fill Logic — Use Limit Orders and Log Decision Price vs Fill Price
**Source**: Web discussions on IBKR slippage + "What I learned building a live crypto strategy simulation engine" (u/Tasty_Director_9553, 31 upvotes) — https://www.reddit.com/r/algotrading/comments/1pumtdb/
**Finding**: IBKR's "adaptive" order type is convenient but obscures micro-decisions about fill behavior, making it hard to reason about why fills deviated from expected price. The key advice: log the **decision price** (price at which the algorithm decided to trade) separately from the **fill price** (actual execution). The gap between these two numbers is your true realized slippage including any queue position effect. IBKR paper trading models fees but not slippage or partial fills accurately, and specifically does not simulate the fact that your order joining a queue may not reach the front before price moves. The comment "IBKR's paper trading gives accurate slippage" in one thread was disputed by multiple practitioners — it models fees well but fill behavior is idealized. One commenter noted: "if your edge decays fast enough to need real-time adjustment, it might not be an edge at all — just autocorrelation in noise. Stable edges tend to be structural (market microstructure, order flow) rather than statistical."
**Action**: In `LiveTrader` and `IBKRClient`, add logging of `decision_price` at order creation time alongside `fill_price` at confirmation. Store both in the trade log. Add a `ImplementationShortfallTracker` metric (already exists) that explicitly tracks `fill_price - decision_price` and surfaces it in the `sibyl execution-report` CLI. Prefer limit orders over IBKR adaptive algos for Sibyl's equities/ForecastEx trades; use adaptive only when immediacy is required.
**Files**: `src/sibyl/exchanges/ibkr/client.py`, `src/sibyl/monitoring/implementation_shortfall_tracker.py`, `src/sibyl/execution/live_trader.py`
**Effort**: 2–3 hours (logging addition + tracker wiring)

---

### 13. PR Wire Latency Alpha on Small Caps — Jaccard Deduplication for News Feeds
**Source**: "How PR wires move small caps before anyone else sees the news" (u/xeroshogun, hot post, Mar 10 2026) — https://www.reddit.com/r/algotrading/comments/1rq187e/
**Finding**: The latency hierarchy for news-driven moves: Business Wire / PR Newswire / GlobeNewswire direct feed (sub-second) → Benzinga API (seconds to minutes, inconsistent) → Yahoo/Google Finance (3–10 minutes). For instruments with market cap < $200M, the entire move (40–80%) happens in the first 2–5 minutes after wire publication. Institutional desks pay $10–50K/month for direct feeds. The critical engineering problem is **echo chamber deduplication**: a single event triggers 8+ reports within 2 minutes, each phrased slightly differently. GPT-4 added 4-second latency and hallucinated correlations. The solution: **Jaccard similarity on core nouns** (strip stop words, compute overlap ratio against a rolling memory ledger of the past 10 minutes of events) in ~40ms. Events with Jaccard similarity > 0.7 against a recently seen event are deduplicated. This is directly relevant to Sibyl's `ClaudeNewsAnalyzer` and `NarrativeRegimeDetector` LLM signal modules.
**Action**: Add a fast Jaccard deduplication pre-filter to `ClaudeNewsAnalyzer` before any API calls. Strip English stop words and punctuation, extract core noun tokens, compute Jaccard overlap against a 10-minute rolling event cache. If overlap > 0.65 with a cached event, skip the Claude API call and return the cached analysis. This reduces Claude API cost and latency for the news signal pipeline and prevents double-counting the same event as multiple distinct signals.
**Files**: `src/sibyl/domains/crypto/llm_signals.py`, `src/sibyl/domains/equities/claude_analyst.py`
**Effort**: 2–3 hours (Jaccard deduplication class + integration into both LLM pipelines)

---

### 14. Prediction Market Arb via PMXT: Cross-Exchange Same-Outcome Price Spread
**Source**: "Automating the Prediction Market Arb: Programmatically capturing the 5% spread" (u/SammieStyles, 50 upvotes, 2026) — https://www.reddit.com/r/algotrading/comments/1qbq7j1/
**Finding**: PMXT now supports unified order creation across Polymarket and Kalshi from a single Python API: `pmxt.Polymarket` and `pmxt.Kalshi` with the same `createOrder` interface, enabling cross-exchange arbitrage where the same binary outcome trades at different implied probabilities on each platform. The observed spread on economic events is reported at ~5% (e.g., CPI outcome trading at 48c on Kalshi vs 53c on Polymarket). The primary constraint is liquidity: the arb leg that needs to be lifted first often has insufficient book depth to fill the full intended size without moving the market. The practical approach: cap cross-exchange arb size at the available book depth at the target price × 0.5 (leave half the visible liquidity for others), use limit orders on both legs, and accept that one leg may not fill.
**Action**: The `ArbOrchestrator` and OCaml arb executor already handle Kalshi/Polymarket cross-exchange arb. Review whether PMXT's unified interface is simpler than the current dual-client approach in `src/sibyl/exchanges/`. If so, add PMXT as an optional thin execution layer for the arb scanner. More importantly, add book depth constraint to the arb size calculation: `max_arb_size = min(kalshi_book_depth_at_price, polymarket_book_depth_at_price) * 0.5`.
**Files**: `src/sibyl/execution/arb_orchestrator.py`, `ocaml/bin/arb_executor.ml`
**Effort**: 2–4 hours (book depth constraint + optional PMXT executor wrapper)

---

### 15. Volatility Mean Reversion on VIX Products: Drawdown from Regime Transitions, Not the Strategy Logic
**Source**: "Volatility Mean Reversion Strategy" (u/DanDon_02, 24 upvotes, Mar 9 2026) — https://www.reddit.com/r/algotrading/comments/1roxy1x/
**Finding**: A practitioner running UVIX/SVIX mean reversion (Sharpe > 2, 46% annualized vol) was up 30% YTD before the sudden vol spike in Feb/Mar 2026 (geopolitical event) erased much of the gain. The key lesson from their exhaustive drawdown analysis: VIX scaling, stop-losses (gap risk on VIX ETPs means stops often don't execute at intended price — gaps are 20–40% common), and ML-based vol transition predictors all **failed to improve risk-adjusted performance** in this specific strategy. The one thing that worked in principle: adding uncorrelated strategies to the portfolio. The concrete finding for VRP strategies: SL orders on levered vol ETPs (UVIX, SVIX, SVOL-type products) frequently get filled at drastically worse prices than set due to gap openings — model SL execution as 30–50% worse than the stated stop price when backtesting VRP strategies.
**Action**: In `VRPHarvestStrategy` and `scripts/paper_vrp.py`, model stop-loss fills at 30–50% slippage relative to the stop level (configurable parameter `vix_etp_gap_multiplier`). This gives a more realistic drawdown estimate. Also explicitly test the VRP paper trader's current stop-loss logic against a simulated gap scenario (VIX spikes +40% overnight with no fill at the stop price).
**Files**: `scripts/paper_vrp.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: 1–2 hours (parameter addition + gap scenario test)

---

## Not Relevant (Excluded)

- **MetaTrader / TradingView PineScript execution**: Platform-specific, Sibyl uses its own execution stack (IBKR, Kalshi, Alpaca)
- **Prop firm challenge strategies**: Prop firm drawdown rules and evaluation-specific tactics don't apply to Sibyl's own-capital deployment
- **MQL5 Expert Advisors**: MT4/MT5 ecosystem, Sibyl is Python/OCaml
- **Basic OHLCV indicator strategies (RSI+MACD, simple crossovers)**: These are covered by Sibyl's existing strategies; the IBS entry was extracted as the one genuinely novel element
- **Beginner coding questions (how to connect TradingView to brokers, basic Python setup)**: Infrastructure already in place
- **LLM hallucination failures for direct trade execution**: Already known, Sibyl uses LLMs for signal generation only (ClaudeNewsAnalyzer, EquitiesPredictionModel) with structured output validation, not for order execution decisions
- **Crypto wash trading / fraud on Polymarket**: Regulatory/legal discussion, not actionable for system design
- **Futures scalping at HFT latencies**: Sibyl operates at minute-to-hour timescales; sub-millisecond latency competition is out of scope

---

## Key Observation

r/algotrading's unique value for Sibyl research is its **practitioner failure documentation**: unlike academic papers that report successes, the community threads heavily skew toward post-mortems of strategies that worked in backtests and failed live. The March 2026 snapshot shows three recurring failure modes that directly apply to Sibyl: (1) regime assumption failure — the complex ML models implicitly inherit the feature→outcome relationships from their training regime and break when character of the market changes, while simpler drift/momentum models survive better; (2) prediction market liquidity idealization — any backtest on Kalshi/Polymarket that does not model book depth and the requirement for price to trade *through* a level (not just touch it) will overstate edge by 30–100%; (3) meta-labeling as the correct use of ML — the 603-upvote post crystallizes the community consensus that ML should filter an existing rule-based edge rather than generate signals from scratch, which maps precisely to how Sibyl should evolve its signal ensemble (the existing `MetaLabeler` class is the right approach but needs to be wired into the execution path). The regime character work (item 1) is the single highest-leverage finding: Sibyl's HMM currently classifies regimes on volatility magnitude alone; adding the VIX×COR1M orthogonal dimension would identify the specific market character where each strategy performs, rather than just attenuating sizing uniformly during high-vol periods.
