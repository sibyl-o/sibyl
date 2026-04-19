# Crypto Alpha Research: State of the Art (March 2026)

Research compiled from academic papers, practitioner reports, and market data (2024-2026).
Focused on practical, implementable insights for the Sibyl prediction market trading system.

---

## 1. Prediction Market Alpha on Kalshi/Polymarket Binary Crypto Contracts

### 1.1 Market Landscape

Prediction market volumes reached approximately $30 billion in 2025, with Kalshi and Polymarket
controlling 97.5% of market share. Kalshi posted $5.8B monthly volume in November 2025 (up 32%
month-over-month). These markets are now liquid enough to support systematic strategies but not so
liquid that alpha has been arbitraged away.

### 1.2 Six Proven Profit Models (from analysis of 95M on-chain transactions)

**Model 1: Information Arbitrage** -- Superior probability estimation.
- Documented case: $85M single trade by commissioning custom polling with novel methodology.
- Edge composition in systematic approaches: 60% probability estimation + 25% arbitrage + 15% microstructure momentum.
- Key insight: Markets process information in 15-180 minutes (vs. milliseconds in equities), creating information arbitrage windows.

**Model 2: Cross-Platform Arbitrage** -- Price discrepancies between Kalshi/Polymarket/PredictIt.
- Over $40M extracted collectively April 2024-April 2025; top 3 wallets made $4.2M.
- Typical returns: 0.5%-3% per opportunity, many closing within seconds.
- 78% of arbitrage in low-volume markets fail due to execution inefficiencies.
- NFL same-game contracts showed 6-8% cross-platform spreads during 2025 season.
- Bot code publicly available on GitHub; alpha narrowing as institutional capital enters.

**Model 3: High-Probability Bond Strategy** -- Buying 95c+ events (near-certainties).
- Annualized returns reported at 1800% through compounding; some traders earn $150K+/year.
- Typical per-event return: 5.2% over 3 days.
- Risk: Distinguishing genuine near-certainties from hidden black swan events.

**Model 4: Liquidity Provision / Market Making** -- Spread capture.
- 80%-200% annualized equivalent on new markets.
- Individual systems earning $700-800/day at peak.
- Post-election liquidity rewards decreased.
- Maker fees: 0% on Polymarket, small on Kalshi.
- Professional MM targets: 15-30% annual returns with low volatility.
- Kalshi data shows makers lose ~10% average vs takers losing ~32% average -- being a maker is significantly better.

**Model 5: Domain Specialization** -- Deep vertical expertise.
- $1.4M+ profits for sports specialists; 96% win rate for domain experts.
- 10-30 trades annually with extremely high confidence.
- One wallet: 73% win rate exclusively on sports markets while performing poorly on political bets.
- Hardest to replicate once established; highest moat.

**Model 6: Speed Trading** -- Information-to-market-digestion gaps.
- $4.2M total profit from 10,200+ speed trades (2024-2025).
- Windows compressed from minutes to seconds; arms race ongoing.
- Requires low-latency APIs, real-time monitoring, preset decision scripts.

### 1.3 The Favorite-Longshot Bias (FLB) -- Quantified

The FLB is the single most exploitable structural bias in prediction markets:

| Contract Price | True Win Rate | Average Return | Implication |
|----------------|---------------|----------------|-------------|
| <5c | ~2% | -60% | Massively overpriced |
| <10c | <10% | Highly negative | Retail lottery tickets |
| 50c+ | ~proportional | Small positive | Underpriced favorites |
| 95c | ~98% | Small positive | Reliable income |

- Pattern is "much stronger for takers than for makers."
- Researchers attribute it to: (a) overoptimism about contract success, (b) overestimation of small probabilities (~20% true prob perceived as ~23%).
- Average pre-fee return across ALL contracts: negative 20%.
- Only 0.51% of Polymarket wallets have realized profits exceeding $1,000.

**Actionable strategy**: Systematically sell longshots (<15c) and buy favorites (>85c). Combine with Kelly sizing to manage the rare but catastrophic longshot wins.

### 1.4 Contract Lifecycle Alpha

**Opening phase**: New contracts exhibit wider spreads and greater mispricing. Market makers earn the highest returns on new markets (80-200% annualized equivalent). Information advantage is largest here.

**Mature phase**: Spreads tighten, pricing becomes more efficient. Standard microstructure alpha (order flow, OBI) dominates.

**Terminal phase (approaching settlement)**: Gamma explosion. Small probability shifts cause exponential price volatility. Position sizing should follow: `size = initial_size * sqrt(T_remaining / T_total)`. Reduce exposure ~65% in final week. Near-expiry binary contracts exhibit "incredibly wide" bid-ask spreads analogous to 0DTE options but more severe. Fast cancellation of stale orders is essential.

### 1.5 Cross-Contract Correlation

- BTC and ETH maintain 0.85+ historical correlation. "BTC > $100K" and "ETH > $4K" are highly correlated events.
- No-arbitrage constraint: mutually exclusive outcomes must sum to $1.00. When they sum to <$1.00, buy all outcomes for guaranteed profit.
- Hedging: Corr(Election_outcome, VIX) ~ -0.35 enables cross-asset hedging of prediction market positions.
- Statistical arbitrage applies: when historically correlated contracts diverge, long the underperformer and short the outperformer.

### 1.6 Market Making vs Directional: Which Generates More Alpha?

**Market making wins for risk-adjusted returns**:
- Makers lose ~10% average (much of this is the FLB, which can be avoided with discipline).
- Takers lose ~32% average.
- Sports markets are 90% of Kalshi volume and represent the richest vein for market making.
- Professional MMs target 15-30% annual returns with low volatility.
- Requires: sub-10ms latency, VPS near exchange data centers, automated quote management.

**Directional wins for absolute returns** (if you have genuine edge):
- Kelly optimal sizing: `f* = (P_true - P_market) / (1 - P_market)`.
- Industry standard: 25-50% fractional Kelly to reduce ruin probability from 33% to <3%.
- Systematic performance targets: 15-25% annually, Sharpe 2.0-2.8, win rate 52-58%.

### 1.7 Kalshi Ultra-Short-Term Crypto Contracts

Kalshi launched 15-minute BTC/ETH/SOL contracts in 2025. These are effectively binary options with extremely short expiry. The pricing model for these follows:

```
F_y = e^(-r*tau) * Phi(d2)
where d2 = [ln(S/K) + (r - sigma^2/2)*tau] / (sigma*sqrt(tau))
```

For 15-minute contracts, `r ~ 0` and the sole unknown is sigma. The spread scales as `sigma * sqrt(tau) * phi(d2)` -- peaks at-the-money. Volatility risk premium in these ultra-short contracts should be substantial and systematically sellable.

---

## 2. Crypto Microstructure Alpha

### 2.1 Funding Rate Arbitrage and Basis Trading

**Current returns (2025 data)**:
- Average annualized return: 19.26% (up from 14.39% in 2024).
- Average funding rate: 0.015% per 8-hour period for major pairs (50% increase from 2024).
- ML-optimized approach: 31% annual returns, Sharpe 2.3 (vs 18% and Sharpe 1.4 for static rules).
- Maximum drawdown decreased from 1.20% to 0.85%.
- Sharpe/Calmar ratios: 5-10 for well-managed strategies.
- Cross-platform return differences can reach 28.1% annualized.

**Academic findings (60 arbitrage scenarios across CEX + DEX)**:
- Returns reached up to 115.9% over six months.
- Maximum loss: 1.92%.
- No correlation with HODL strategies -- provides true diversification.
- Platforms studied: Binance, BitMEX (CEX), ApolloX, Drift (DEX).
- Leverage impact is non-linear and requires careful consideration.

**Implementation**:
1. Monitor real-time funding rates across exchanges (CoinGlass, Loris Tools, or custom).
2. When positive funding dominates: short perps + buy spot to collect funding spread.
3. Dynamic position sizing with ML reduces slippage by ~40%.
4. Cross-platform opportunities (long low-rate exchange, short high-rate exchange) add 3-5% annualized.

**Relevance to Sibyl**: The Kraken exchange client is already implemented. Adding funding rate monitoring to the crypto data pipeline and a basis trading strategy would be straightforward.

### 2.2 Cross-Exchange Latency Arbitrage

**Current state**: Highly competitive, dominated by institutional HFT.
- Exchanges: Coinbase, Kraken, Binance reduced latency from 10-20ms to 5-10ms.
- Retail operates at 100-500ms -- insufficient to compete on latency.
- Jump Trading, DRW/Cumberland, Wintermute dominate.
- Net margins per trade: 0.01-0.1%.
- Mean-reversion half-life: ~24 minutes for cross-exchange deviations.

**Practical assessment**: Pure latency arb is not viable for Sibyl without colocation infrastructure. However, the 24-minute convergence half-life for larger deviations creates windows for statistical arbitrage at slower speeds. The existing `LatencyArbDetector` and `CrossExchangeArbStrategy` in Sibyl can exploit these slower convergences.

### 2.3 Options-Implied Probability vs Spot Prediction

**Volatility Risk Premium (VRP)** in crypto is massive:
- BTC: 68% IV vs 55% RV = +13% VRP.
- ETH: +14% VRP.
- SOL: +25% VRP (3-4x higher than traditional markets).
- This makes option selling systematically profitable (with tail risk management).

**IV as a signal**:
- IV Rank: 82% accuracy for 7-day volatility direction (but NOT price direction).
- IV spikes precede major moves 68% of the time, but direction remains unpredictable.
- BTC/ETH IV divergence since mid-2024 creates relative value opportunities.
- Skew signals: BTC puts at -6% to -8% skew; ETH at -12% (stronger downside fear).
- Term structure in backwardation (7d: 70%, 30d: 65%, 90d: 61%) signals near-term uncertainty.

**For prediction markets**: IV-derived probabilities can be converted to prediction market fair values for BTC threshold contracts. The touch probability (from SVI surface) is directly comparable to "BTC above X by date Y" contract prices. The existing `OptionsSignalGenerator` and SVI/eSSVI infrastructure in Sibyl's crypto domain already support this.

### 2.4 On-Chain Flow Signals

**Eight signals that predicted Bitcoin moves in 2025**:

1. **ETF Daily Net Inflows**: Strings of positive inflows preceded price advances. Redemption clusters telegraphed air-pocket days.
2. **LTH vs STH Supply in Profit/Loss**: "The market's emotional posture made quantitative." Distribution vs accumulation phases.
3. **Short-Term Holder Cost Basis**: Price below this = "stress line for the marginal seller." Capitulation trigger or support zone.
4. **Realized Price**: Global cost basis. Gap between spot and realized price was "a better compass than social sentiment."
5. **MVRV Ratio**: Ratios above 1.0 signal increasingly speculative valuations.
6. **Network Fees and Activity Distribution**: Where builders' scaling claims materialized.
7. **Exchange Reserves**: Declined below 2.5M BTC by April 2025 -- steady outflows into cold storage.
8. **Bitcoin Whale Ratio**: Exchange whale transactions / total exchange transactions. Above 85% preceded 30%+ drawdowns.

**Whale activity as leading indicator**:
- Whale transaction signals show significant contagion mainly after 6 and 24 hours.
- Late 2025: Whales accumulated 375,000 BTC over 30 days, absorbed 240% of yearly issuance.
- Deep learning models on whale data outperform traditional methods for extreme volatility prediction.

**For Sibyl**: The crypto domain already has on-chain fetchers (CoinMetrics, CryptoQuant, exchange flow). The signals above should be prioritized as features. STH cost basis and MVRV are particularly actionable for the 21-day prediction horizon.

### 2.5 VPIN/Toxicity Flow as Alpha

**Recent research (Kitvanitphasu et al., 2025)**:
- VPIN significantly predicts future price jumps in Bitcoin.
- Positive serial correlation in both VPIN and jump size -- suggests momentum and herding.
- Bidirectional but asymmetric: VPIN forecasts subsequent price movements robustly, but price jumps only occasionally affect VPIN.
- Time-zone and day-of-week effects exist in VPIN -- global trading patterns matter.
- VPIN is a complementary signal to macro-stress channels.

**Practical application for Sibyl**: The existing VPIN risk layer and `PINModel` (Easley-O'Hara) in the execution module already compute these metrics. Elevating VPIN from a pure risk signal to an alpha signal (high VPIN + direction from order flow = predictive) is a natural extension.

**Order flow imbalance**:
- OBI explains ~65% of short-interval price variance (R^2 = 0.65) -- vs 32% for trade imbalance alone.
- When Bid_Volume/(Bid+Ask) > 0.65, contracts appreciate within 15-30 minutes at 58% directional accuracy.

---

## 3. ML Approaches That Actually Work in Production

### 3.1 Features That Matter (Not What Looks Good in Backtest)

**"70% of model performance comes from features, 30% from model choice."**

Tier 1 -- Essential features (consistently predictive in production):
- Multi-timeframe momentum (1h, 4h, 24h, 1w) capturing different trader types
- Realized volatility estimators (Parkinson, Garman-Klass) -- NOT just close-to-close
- Order flow imbalance (bid/ask pressure, trade flow asymmetry)
- Volatility-adjusted returns (normalize by risk for comparability)
- Market microstructure (Amihud illiquidity, effective spreads)
- Funding rate and basis

Tier 2 -- High value when available:
- On-chain flows (exchange reserves, STH cost basis, whale ratio)
- Options-derived (IV rank, skew, VRP)
- Cross-asset correlation state

Tier 3 -- Marginal value, high noise:
- Social sentiment (requires heavy filtering, LLM denoising)
- News sentiment (stale by the time it's in the model)
- Raw OHLCV (needs domain-expert preprocessing)

### 3.2 Five Critical Backtest-to-Live Failure Modes

1. **Overfitting**: Only ~17,520 hourly BTC samples per year. Models memorize noise.
2. **Non-stationarity**: Bull market strategies catastrophically fail in bear markets.
3. **Look-ahead bias**: Normalizing entire datasets before train/test split contaminates results.
4. **Transaction costs**: 52% win rate with 0.5% average gain disappears after 0.30% round-trip costs.
5. **Feature engineering gaps**: Raw OHLCV requires substantial domain expertise preprocessing.

### 3.3 Regime-Aware Models vs Single Regime

**Regime awareness is not optional in crypto**. Models trained on one regime perform poorly when the regime shifts.

Approaches that work:
- **Direct regime conditioning**: Incorporate regime as a feature, let model learn regime-conditional policies.
- **Separate models per regime**: Train bull/bear/sideways models, use HMM/NeuralRegime for detection and switching.
- **Evaluate stratified by regime**: Track metrics separately for low/medium/high volatility.

Sibyl's existing infrastructure is well-positioned: HMM regime detector, NeuralRegimeDetector, CorrelationRegimeDetector, VolPercentileRegime, and RegimeMOEStacker already support this. The key gap is ensuring the crypto trainer evaluates accuracy per-regime, not just overall.

### 3.4 Ensemble Diversity -- What Combinations Produce Uncorrelated Alpha

**Proven ensemble architecture** (from practitioners):
- One model for direction (XGBoost/LightGBM on tabular features)
- One model for volatility (GARCH-family or realized vol models)
- One model for regime detection (HMM/clustering)
- Meta-model learns optimal combination weights (DirichletStacker or CatBoost meta)

**Research findings**:
- LSTM+XGBoost hybrid consistently outperforms standalone models on MAPE and RMSE.
- Stacking: ARIMA (statistical) + Random Forest (ML) + LSTM/GRU/Transformer (DL) + XGBoost meta = best overall.
- Deliberate diversity (different model families, different feature subsets, different time horizons) matters more than adding more models of the same type.
- A 4-hour BTC direction model: 0.58 AUC with single XGBoost; 0.62 AUC with diverse ensemble (30% max drawdown reduction).

**For Sibyl**: The crypto domain already runs up to 12 DirichletStacker experts (ChronosLite, TFT, PatchTST, Mamba, iTransformer, KAN, WaveNet, BayesianExpert, etc.). The key improvement is ensuring these experts are truly diverse -- different feature subsets, different time horizons, different model families -- rather than all seeing the same 129+ features.

### 3.5 Calibration That Survives Regime Shifts

Standard approaches and their crypto-specific performance:
- **Platt scaling**: Fast, simple, but assumes logistic form. Breaks when distribution shifts.
- **Isotonic regression**: Non-parametric, more flexible. Better for non-stationary data.
- **Venn-Abers**: Outputs probability intervals (not point estimates). Natural uncertainty quantification. Recent 2025 extension to generic loss functions beyond binary classification.
- **Temperature scaling + focal loss**: Neural calibration. Good for deep learning ensemble outputs.
- **Online recalibration**: River-based incremental updates. Naturally adapts to non-stationarity.

**Recommendation for Sibyl**: The existing VennAbers, TemperatureScaler, BetaCalibrator, and LaSCalRecalibrator provide good coverage. The gap is online/streaming recalibration -- using the SettlementBus to trigger recalibration after each settlement would keep calibration current through regime shifts.

### 3.6 Edge Residual Learning vs Outcome Prediction

**Edge residual learning**: Train model to predict `actual_outcome - market_price` rather than raw outcome.

Advantages:
- Model focuses on where the market is wrong, not on predicting the event itself.
- Naturally adapts to market efficiency -- as markets improve, residuals shrink.
- Crypto v14 (edge_residual mode): 84.5% acc, 0.941 AUC, 0.323 RMSE, PBO 0.000.

Disadvantages:
- Requires reliable market price data at prediction time.
- The distribution of residuals can be non-stationary.
- If the market is already efficient, there is no residual to learn.

**Practical guidance**: Use edge_residual for mature markets where the market price is a strong prior. Use outcome prediction for new or illiquid markets where the market price is unreliable. The Sibyl trainer already supports `--target-mode edge_residual` for the crypto domain.

---

## 4. Prediction Market-Specific Alpha Sources

### 4.1 Favorite-Longshot Bias Exploitation (Detailed)

**From Whelan (2025) Kalshi study**:
- Contracts <10c win less than their price implies. Buyers of cheap contracts lose 60%+ of money.
- Contracts >50c earn small positive returns.
- The bias appears "across many different sub-samples" -- politics, entertainment, economic data.
- Overestimation: approximately 20% true probability perceived as 23%.
- Takers lose 32% average; makers lose 10% average.

**Implementation in Sibyl**:
- The `LongshotFaderStrategy` already targets this. The key refinement is:
  1. Apply domain-specific calibration to convert model probability to true probability.
  2. Systematically sell contracts priced at <15c where model probability is <10%.
  3. Systematically buy contracts priced at >85c where model probability is >90%.
  4. Use fractional Kelly (25-50%) to survive the rare longshot wins.

### 4.2 Settlement Timing Effects

- Markets tend to favor one outcome more strongly as settlement approaches.
- Position sizing should decay as `sqrt(T_remaining / T_total)`.
- Terminal gamma creates opportunity for market makers (wide spreads) but danger for directional traders.
- Fast cancellation of stale orders is critical in the final hours.

**For Sibyl**: The `ExpiryGammaScaler` in the risk module already handles some of this. Extending it to explicitly scale alpha signals by time-to-settlement would improve risk management.

### 4.3 Contract Lifecycle Alpha

| Phase | Alpha Source | Risk Level | Strategy |
|-------|-------------|------------|----------|
| Opening | Mispricing, wide spreads | Medium | Market making, directional |
| Mature | Order flow, microstructure | Low | Microstructure momentum |
| Terminal | Gamma, convergence | High | Reduce exposure, sell premium |

Opening premium is real: new markets on Polymarket with liquidity rewards yielded 40-120% APY during peak weeks in 2025.

### 4.4 Cross-Contract Correlation

**Exploitable patterns**:
- BTC/ETH threshold contracts are correlated (rho ~0.85). If "BTC > $100K" moves but "ETH > $4K" does not, the lagging contract is mispriced.
- Mutually exclusive outcomes must sum to $1.00. When they don't, buy all outcomes.
- Political outcomes correlate with VIX (rho ~ -0.35). Hedge prediction market exposure with VIX instruments.

**For Sibyl**: The `StatArbStrategy` and `CrossExchangeArbStrategy` can be adapted for intra-market cross-contract arbitrage. The correlation tracking infrastructure (`LeaderCorrelationTracker`) could be repurposed for contract pair correlation.

### 4.5 Market Making vs Directional -- Decision Framework

| Factor | Market Making | Directional |
|--------|---------------|-------------|
| Capital requirement | $25K+ for automation | $1K+ |
| Annual return target | 15-30% | 15-25% |
| Risk profile | Low volatility | Higher drawdowns |
| Alpha source | Spread capture, FLB | Superior probability |
| Infrastructure | Sub-10ms latency, VPS | Model + data |
| Scalability | Limited by market liquidity | Limited by edge decay |
| Recommended for Sibyl | Yes -- existing MM strategies | Yes -- existing directional |

**Verdict**: Both, but allocate more capital to market making for risk-adjusted returns. Use directional for high-conviction opportunities where model edge exceeds 3%.

---

## 5. Copy Trading and Social Alpha

### 5.1 Whale Wallet Tracking Effectiveness

**Polymarket ecosystem has matured** -- 170+ third-party tools across 19 categories:
- Polycool: Monitors top 0.5% of wallets (57.9-73% win rate, $11K-$75K PnL).
- Polywhaler: Tracks $10K+ trades for insider detection.
- PolyTrack: Real-time tracking and PnL analytics.

**What works**:
- Specialists outperform generalists. One wallet: 73% win rate on sports, poor on politics.
- Entry timing matters more than conviction. "Getting in at 20c and selling at 60c beats getting in at 55c and holding to resolution."
- Insider positioning is detectable: dozens of positions in same category, all before anyone else.

**Quantitative evidence**:
- Top traders: 5-12 simultaneous positions, 20-40% capital reserve, 5-10% max single-trade risk.
- Only 0.51% of wallets exceed $1,000 in profits.
- Domain-specialist wallets are the most reliable copy targets.

### 5.2 Smart Money Signals from Polymarket Leaderboard

**Profitability distribution**:
- WindWalk3: $1.1M+ profits (RFK Jr. predictions).
- Erasmus: $1.3M+ (political markets, polling + policy + campaign momentum).
- ~$200K/month possible but represents top 0.5%.

**Signal extraction approach**:
1. Track top performers' positions by category.
2. Weight by category-specific win rate (not overall).
3. Time entries to be within 1-5 minutes of whale entry (latency-critical).
4. Filter for wallets with 100+ trades and 55%+ category win rate.

### 5.3 When Copy Trading Fails

**Failure modes**:
1. **Entry slippage**: Whale buys at 30c, you enter at 40c = 33% worse entry, dramatically reduced upside.
2. **Wash trading**: ~25% of Polymarket volume may be fake. High volume but low PnL = gaming airdrops.
3. **Regime change**: Historical win rate does not predict future performance in new regimes.
4. **Leverage misalignment**: Whales can afford 100% loss on a position; retail cannot.
5. **Adverse timing**: Whale at $0.30 before event, you at $0.55 after event already priced in.
6. **Panic contagion**: Whale exits during correction, followers panic sell at worse prices.

**Documented failures (2025)**:
- Address went long BTC, rapid downturn led to panic sell = $217K loss in 4 hours.
- Another bought BTC/ETH at peak, held $36.87M, liquidated during decline = $1.061M loss in 24 hours.

### 5.4 Sibyl Copy Trading Assessment

The existing `PolymarketWalletMonitor`, `CopyTradeExecutor`, `LeaderScorer`, `LeaderSettlementTracker`, `LeaderBanditSelector`, `LeaderCorrelationTracker`, and `AdversarialDetector` represent a sophisticated copy trading infrastructure. Key improvements based on this research:

1. **Category-specific scoring**: LeaderScorer should weight by domain win rate, not overall.
2. **Entry latency budget**: If entry is >5 minutes after whale, reduce position size or skip.
3. **Wash trade detection**: Flag wallets with high volume but low realized PnL.
4. **Regime conditioning**: Deweight whale signals during regime transitions (use HMM state).
5. **Adverse selection awareness**: If price has already moved >5c since whale entry, the edge is likely consumed.

---

## 6. Implementation Priority for Sibyl

Based on this research, ranked by expected alpha / implementation effort:

### High Priority (Immediate)

1. **FLB exploitation** -- Enhance `LongshotFaderStrategy` with Kalshi-specific calibration. Sell <15c contracts where model says <10%. The data says this is the most persistent edge.

2. **Funding rate arbitrage** -- Add funding rate monitoring to crypto data pipeline. Use Kraken client + one additional exchange. 19% annualized, Sharpe 5-10. Market neutral.

3. **On-chain flow features** -- Prioritize STH cost basis, MVRV, exchange reserves, whale ratio in crypto feature extractor. These predicted most 2025 BTC moves.

4. **VPIN as alpha signal** -- Elevate from risk layer to alpha input. High VPIN + directional order flow = predictive combination.

### Medium Priority (Next Quarter)

5. **Cross-contract correlation arb** -- Monitor BTC/ETH threshold contract pairs for lagging mispricing. Adapt StatArbStrategy.

6. **Contract lifecycle position sizing** -- Implement time-to-settlement decay in position sizing beyond what ExpiryGammaScaler already does.

7. **Category-specific copy trade scoring** -- Update LeaderScorer to weight by domain-specific win rate.

8. **Online recalibration** -- Trigger Venn-Abers recalibration on each settlement via SettlementBus.

### Lower Priority (Research Phase)

9. **Ultra-short-term Kalshi contracts** -- Binary option pricing for 15-minute BTC contracts. Requires low-latency execution infrastructure.

10. **Volatility risk premium harvesting** -- Systematic option selling using IV/RV spread. Requires Deribit integration.

11. **Per-regime model evaluation** -- Stratify all accuracy metrics by vol regime. Ensure no regime-dependent failure.

---

## 7. Key Quantitative Benchmarks

| Metric | Value | Source |
|--------|-------|--------|
| Prediction market info processing speed | 15-180 minutes | Substack/practitioner |
| Order book imbalance R^2 | 0.65 | Empirical research |
| OBI directional accuracy | 58% at 15-30 min horizon | Empirical research |
| FLB: <10c contract true win rate | <10% (vs price implies 10%) | Whelan 2025 |
| FLB: taker average loss | 32% | Whelan 2025 |
| FLB: maker average loss | 10% | Whelan 2025 |
| Funding rate arb annual return | 19.26% (2025 avg) | Gate.io |
| Funding rate arb Sharpe | 5-10 | Practitioner reports |
| Funding rate arb max drawdown | 0.85% | Gate.io |
| Cross-exchange convergence half-life | ~24 minutes | Academic research |
| Crypto VRP (BTC) | +13% (68% IV vs 55% RV) | LiveVolatile |
| Crypto VRP (ETH) | +14% | LiveVolatile |
| IV Rank accuracy for vol direction | 82% at 7-day horizon | LiveVolatile |
| IV spikes precede major moves | 68% of the time | LiveVolatile |
| Whale signal contagion horizon | 6 and 24 hours | Magner & Sanhueza 2025 |
| Whale Ratio threshold for correction | >85% | Market data |
| Polymarket wash trading estimate | ~25% of volume | On-chain analysis |
| Profitable Polymarket wallets (>$1K) | 0.51% | ChainCatcher analysis |
| Kelly fraction (industry standard) | 25-50% of full Kelly | Practitioner consensus |
| Systematic PM annual return target | 15-25% | Practitioner consensus |
| Systematic PM Sharpe target | 2.0-2.8 | Practitioner consensus |

---

## Sources

### Academic Papers
- Whelan, K. (2025). "Makers and Takers: The Economics of the Kalshi Prediction Market." UCD Economics Working Paper WP2025_19.
- Kitvanitphasu et al. (2025). "Bitcoin wild moves: Evidence from order flow toxicity and price jumps." North American Journal of Economics and Finance.
- Magner, N. & Sanhueza, A. (2025). "Bitcoin whale contagion on the cryptocurrency market." Finance Research Letters.
- Du (2025). "Pricing Cryptocurrency Options With Volatility of Volatility." Journal of Futures Markets.
- Alexander (2025). "Latency Arbitrage in Cryptocurrency Markets." SSRN 5143158.
- "Exploring Risk and Return Profiles of Funding Rate Arbitrage on CEX and DEX." ScienceDirect 2025.
- "High-frequency dynamics of Bitcoin futures." ScienceDirect 2025.
- "The good, the bad, and latency: exploratory trading on Bybit and Binance." Quantitative Finance 2025.

### Practitioner Sources
- Bawa, N. "The Mathematical Execution Behind Prediction Market Alpha." Substack.
- "Market Making on Prediction Markets: Complete 2026 Guide." NYC Servers.
- "Machine Learning Models That Actually Work in Crypto Trading." Medium (Adrian Keller).
- "Polymarket 2025 Six Major Profit Models." ChainCatcher.
- "The Ultimate Guide to Funding Rate Arbitrage." Amberdata.
- "Crypto Options and Implied Volatility Trading 2026." LiveVolatile.
- "Digital Option Market Making on Prediction Markets." HangukQuant Research.
- "Perpetual Contract Funding Rate Arbitrage Strategy in 2025." Gate.io.

### Market Data
- CEPR VoxEU: "The economics of the Kalshi prediction market."
- CryptoSlate: "The 8 charts that explain crypto in 2025."
- ainvest: "Whale Activity as a Leading Indicator in Crypto Markets."
- Polymarket Analytics: Leaderboard data.
- VanEck: "Mid-December 2025 Bitcoin ChainCheck."
