# Research Scout Digest — Batch 8
# Generated from r/algobetting, ArXiv prediction market papers, FanGraphs, Pinnacle 2026-03-12

## Microstructure

### 8.1 Cross-Platform Semantic Matching and Persistent Price Fragmentation [Tier 1]
**Sources**: ArXiv 2601.01706 (Semantic Non-Fungibility, first human-validated cross-platform prediction market dataset)
**Finding**: ~6% of all prediction market events are concurrently listed across platforms. Semantically equivalent markets exhibit persistent execution-aware price deviations of 2-4% on average, even in highly liquid settings. Price fragmentation is structural (heterogeneous resolution semantics, institutional segmentation) not transient. Constructs and releases the first cross-platform aligned dataset with market descriptions, resolution semantics, oracle sources, and verified equivalence relations.
**Action**: Enhance cross-exchange contract matcher with semantic resolution matching. Current EmbeddingSimilarity uses TF-IDF + transformer cosine similarity for contract matching, but doesn't verify resolution semantics (different platforms may resolve "same" event differently). Add: (1) resolution semantic comparison (parse resolution criteria from contract descriptions), (2) temporal scope alignment (same event window), (3) persistent fragmentation tracking as an arb signal quality indicator.
**Files**: `domains/crypto/embedding_similarity.py`, `exchanges/polymarket/scanner.py`, `execution/smart_order_router.py`
**Effort**: ~5 hrs
**Domains**: crypto, economics, nfl

### 8.2 Prediction Market LOB Replay Benchmark [Tier 2]
**Sources**: ArXiv 2602.00133 (PredictionMarketBench — SWE-bench-style benchmark for trading agents)
**Finding**: Event-driven LOB replay framework for evaluating prediction market trading agents. Standardizes episode construction from raw exchange streams (orderbooks, trades, lifecycle, settlement), an execution-realistic simulator with maker/taker semantics and fee modeling, and a tool-based agent interface. Supports both classical strategies and LLM agents with reproducible trajectories.
**Action**: Integrate LOB replay methodology into backtesting framework. Current MultiDomainBacktester simulates at a higher level. A LOB-replay mode using historical Kalshi orderbook snapshots would enable realistic fill simulation, maker/taker fee modeling, and strategy comparison with ground-truth execution. Could also validate our FillProbabilityModel and QueuePositionModel against real orderbook data.
**Files**: `backtesting/multi_domain_backtester.py`, `execution/fill_probability.py`, `execution/queue_position.py`
**Effort**: ~8 hrs
**Domains**: nfl, crypto, economics

## Sizing

### 8.3 Edge Threshold Optimization by Odds Range [Tier 1]
**Sources**: r/algobetting u/Acidic92 (6 upvotes, "Soft Book vs SBOBET: 11,000+ football matches, 830K runners")
**Finding**: Comprehensive empirical analysis of 11,000+ matches shows that edge profitability varies dramatically by odds range. Low-to-mid odds (1.3-2.5) provide positive ROI while high odds (2.5+) are structural losers even with edges. Sweet spot: odds 1.5-2.5 with edge ≥5% yields +11-20% ROI. Asian handicap markets are profitable; half-time/full-time markets are extremely poor (-20% ROI). Edge filters below 5% are insufficient — 0-2% edge bets are net negative.
**Action**: Add odds-range-aware edge thresholds to directional strategy. Current min_edge is a single global threshold. Implement tiered edge requirements: (1) contracts priced 30-65c (equivalent to 1.5-3.3 odds) require lower min_edge since they're structurally more profitable, (2) contracts priced <15c or >85c (longshots/heavy favorites) require higher min_edge. This maps directly to Kalshi's cent-based pricing. Also add per-market-type thresholds if data allows.
**Files**: `trading/directional.py`, `trading/hybrid.py`, `config/schema.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl, economics

## Ensemble

### 8.4 Consensus-Filtered Multi-Model Ensemble [Tier 2]
**Sources**: r/algobetting u/Sensitive-Soup6474 (23 upvotes, "50-model walk-forward NFL O/U ensemble, only betting when top 3 agree, +40u over 290 picks")
**Finding**: 50-model walk-forward ensemble for NFL over/under, but only bets when the top 3 models agree on direction. +40 units over 290 picks. The consensus filter (agreement among top-K models) acts as a confidence gate that dramatically reduces false signals. This is distinct from simple probability averaging — it's about model agreement, not average probability.
**Action**: Add consensus agreement gate to DirichletStacker output. Current stacker produces a single blended probability. Add: (1) track individual expert agreement (how many of 12 experts agree on direction), (2) gate betting on minimum K-of-N agreement threshold, (3) weight edge by agreement level (full consensus → larger position, marginal consensus → smaller). This complements existing Kelly sizing by adding a discrete confidence filter before sizing.
**Files**: `learning/dirichlet_stacker.py`, `trading/directional.py`, `learning/neural_stacker.py`
**Effort**: ~4 hrs
**Domains**: crypto, nfl, mlb, nhl

## Sports

### 8.5 MLB as Factor Model: Uncorrelated Strategy Portfolio [Tier 2]
**Sources**: r/algobetting u/Aggressive-Builder21 (17 upvotes, "I treated MLB games like a factor model for 3 years, 7-season backtest, 10.5% avg ROI")
**Finding**: Reframes MLB betting as a multi-factor pricing problem (like equities) rather than a prediction problem. 4 independent, uncorrelated strategies targeting different structural inefficiencies. Profitable 6/7 years (only loss: 2020 shortened season). Best single strategy: +24.3% in one season. Most consistent: 12-14% annually. Key insight: "stop trying to predict baseball, start trying to predict where the market is wrong."
**Action**: Restructure MLB model output to support multiple uncorrelated strategy signals. Current MLB model produces a single win/spread/total probability. Instead: (1) identify distinct market inefficiency types (e.g., pitching matchup pricing, bullpen fatigue, weather impact, travel schedule), (2) generate separate edge signals per inefficiency, (3) combine via portfolio allocation (not probability averaging). This mirrors the factor model approach — each "factor" captures a different source of mispricing.
**Files**: `domains/mlb/model.py`, `domains/mlb/plugin.py`, `trading/directional.py`
**Effort**: ~6 hrs
**Domains**: mlb

## Feature Engineering

### 8.6 Pinnacle Odds Movement Prediction [Tier 2]
**Sources**: r/algobetting u/Zestyclose-Goat1057 (17+12 upvotes, two posts: "ML model trained on 48k Pinnacle odds movements", "Tracking Pinnacle sharp movements before the market reacts")
**Finding**: ML model trained on 48k Pinnacle odds movements to predict direction of closing line movement. Early results suggest sharp money flow patterns are detectable before the market fully adjusts. This is essentially "front-running" the closing line by predicting which direction the sharp money will push the odds.
**Action**: Add line movement features to sports models. Current sports feature extractors don't track odds dynamics. Compute: (1) opening-to-current line movement magnitude and direction, (2) velocity of line movement (rate of change in last N hours), (3) line movement relative to public betting percentages (sharp vs recreational flow proxy). These features could be extracted from Kalshi orderbook snapshots over time.
**Files**: `domains/nfl/feature_extractor.py`, `domains/mlb/feature_extractor.py`, `domains/nhl/feature_extractor.py`
**Effort**: ~5 hrs
**Domains**: nfl, mlb, nhl

### 8.7 Live Line Range as Bet Quality Metric [Tier 3]
**Sources**: r/algobetting u/manekiiiii (9 upvotes, "new metric: min/max live lines reached after placing bet")
**Finding**: For each bet, track the heaviest favorite and biggest underdog the line reaches during live play. If your pre-match bet at -150 goes to -800 live (even if it loses), that indicates a structurally good bet. If it hits +600 before winning, that was lucky. This decomposes bet quality into "value captured" and "variance experienced" dimensions beyond simple CLV.
**Action**: Add post-bet line tracking to paper trading monitor. Current PaperMonitorEngine tracks P&L but not how the market moved after bet placement. For Kalshi markets: log the min/max contract price between bet time and settlement. Compute "peak favorability" and "peak adversity" metrics. This would provide richer bet quality signals for the Supervisor's Analyst to use in diagnosis.
**Files**: `monitoring/paper_monitor.py`, `supervisor/analyst.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl, economics

## LLM Signals

### 8.8 LLM Semantic Market Clustering for Relationship Discovery [Tier 2]
**Sources**: ArXiv 2512.02436 (Semantic Trading: Agentic AI for Clustering in Prediction Markets)
**Finding**: LLM-based agent reads market text, clusters markets into coherent topical groups, then discovers within-cluster relationships between market pairs (same vs different outcome). ~60-70% accuracy on relationship discovery, ~20% average return over week-long horizons. Key: "same/different" pair hypotheses enable hedging and relative value strategies.
**Action**: Enhance market scanner with LLM-based contract relationship discovery. Current ContractParser routes to domains independently. Add: (1) cross-domain market clustering (e.g., "Fed rate decision" contracts on Kalshi + related crypto contracts), (2) within-cluster correlation scoring (do these markets move together?), (3) relative value signals (if two related markets diverge, bet convergence). This extends our existing CrossDomainSignalProvider with semantic contract analysis.
**Files**: `domains/shared/cross_domain_signal_provider.py`, `domains/crypto/llm_signals.py`, `cli/scanner.py`
**Effort**: ~5 hrs
**Domains**: crypto, economics, nfl

## Execution

### 8.9 Friction-Aware Regime Kelly Sizing [Tier 2]
**Sources**: ArXiv 2511.08571 (Forecast-to-Fill: Benchmark-Neutral Alpha, walk-forward gold 2015-2025)
**Finding**: Converts weak trend-momentum regime signal into volatility-targeted, friction-aware positions via fractional, impact-adjusted Kelly sizing and ATR-based exits. Key innovations: (1) smoothing to suppress noise, (2) confidence mapping to scale conviction, (3) volatility targeting to stabilize risk, (4) friction-adjusted Kelly that accounts for market impact and fees, (5) ATR exits to bound losses. Walk-forward on 2,793 trading days.
**Action**: Enhance Kelly sizing with friction/impact adjustment. Current Baker-McHale shrinkage handles probability estimation uncertainty but doesn't adjust Kelly for transaction costs and market impact. Add: (1) cost-adjusted Kelly (reduce optimal fraction by expected round-trip cost), (2) ATR-based or volatility-based exit thresholds (bound losses at N×ATR from entry), (3) confidence-mapped position scaling (higher conviction → closer to full Kelly). Integrates with existing DynamicCostModel and PropagatorCostModel.
**Files**: `trading/directional.py`, `trading/hybrid.py`, `execution/cost_model.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities
