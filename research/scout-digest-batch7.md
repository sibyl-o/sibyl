# Research Scout Digest — Batch 7
# Generated from Reddit source sweep (r/options, r/quant, r/sportsbook, r/algotrading, r/SecurityAnalysis) 2026-03-12

## Strategy

### 7.1 Cross-Asset Tail Convexity Score [Tier 1]
**Sources**: r/options u/Meile13 (82 upvotes, "I screen 18 futures for the cheapest tail convexity")
**Finding**: Systematic method for screening 18 futures markets for underpriced tail risk. Key metric: "Tail Richness Ratio" = actual 3-sigma move frequency / normal-predicted frequency. Natural gas shows 20x more 3-sigma moves than normal, wheat 14x, SPX only 10x. Institutional put-buying makes SPX tails expensive while commodity tails are cheap. A "Convexity Score" (payoff multiple × Tail Richness Ratio) identifies where deep OTM options are most underpriced relative to realized tail frequency.
**Action**: Enhance VRP Harvest strategy with cross-asset tail screening. Currently VRP operates on single-asset basis. Add: (1) Tail Richness Ratio computation from historical return distribution vs normal CDF, (2) cross-asset Convexity Score ranking to identify cheapest tail protection. The straddle-like approach (both calls AND puts on top-ranked assets) differs from directional VRP and captures pure distributional mispricing.
**Files**: `trading/vrp_harvest.py`, `domains/equities/options_signal_generator.py`, `domains/crypto/options_implied.py`
**Effort**: ~6 hrs
**Domains**: equities, crypto

### 7.2 Drawdown-Resistant Vol Mean Reversion: Empirical Negative Result [Tier 3]
**Sources**: r/algotrading u/DanDon_02 (25 upvotes, "Volatility Mean Reversion Strategy"), u/Sweet_Brief6914 (9 upvotes, "Risk Adjustment and regime change detection")
**Finding**: Extensive empirical testing of regime overlays for UVIX/SVIX mean reversion: volatility scaling, VIX level filters, term structure changes, vol surface curvature, ML regime classifiers — all failed to improve risk-adjusted returns. Key insight: regime filters reduce both drawdowns AND returns proportionally, leaving Sharpe unchanged. Only meaningful improvement comes from adding uncorrelated strategies (diversification), not from single-strategy regime gating.
**Action**: Document as negative result for regime-gated VRP. Current RegimeExecutionTactics applies min_edge/kelly_cap scaling — this evidence suggests that for mean-reversion strategies specifically, regime gating may destroy alpha. Consider adding a strategy-type flag to RegimeExecutionTactics that softens regime scaling for mean-reversion strategies vs directional ones.
**Files**: `trading/regime_execution_tactics.py`, `trading/vrp_harvest.py`
**Effort**: ~2 hrs
**Domains**: crypto, equities

## Microstructure

### 7.3 Prediction Market LP Economics: Underwriting Not Market Making [Tier 1]
**Sources**: r/quant u/Competitive-Apple742 (152 upvotes, SSRN 6325658 "A Microstructure Perspective on Prediction Markets"), 5GB Kalshi NFL trade data analysis
**Finding**: Reconstructed passive LP exposure game-by-game across Kalshi NFL 2025 season. LPs accumulate directional outcome exposure that persists through settlement — profitability correlates with managing flow imbalance, not eliminating it. This is an insurance/underwriting return profile, not market making. Key distinction: unlike options MMs who can delta-hedge in the underlying, prediction market LPs have no hedging instrument, so they necessarily bear outcome risk.
**Action**: Adapt market maker strategy for prediction market reality. Current AvellanedaStoikov assumes traditional MM economics (capture spread, stay neutral). For prediction markets: (1) add flow imbalance tracking to detect when we're accumulating directional risk, (2) implement premium pricing based on information asymmetry of incoming flow (informed vs noise), (3) use AdverseSelectionAnalyzer to identify games/events where LP exposure is profitable vs toxic. Consider fetching the SSRN paper for regression methodology.
**Files**: `trading/market_maker.py`, `execution/adverse_selection.py`, `monitoring/adverse_selection_analyzer.py`, `trading/hawkes_market_maker.py`
**Effort**: ~5 hrs
**Domains**: nfl, crypto, economics

## Sports

### 7.4 MLB Strikeout Props: Pitcher×Hitter Matchup Distribution [Tier 2]
**Sources**: r/sportsbook u/KSplitAnalytics (52 upvotes, "Something I think a lot of people miss when betting MLB strikeout props")
**Finding**: Strikeout props should be modeled as pitcher×hitter interaction, not pitcher K% alone. Two-component approach: (1) K probability per plate appearance (pitcher tendencies × lineup hitter K%), (2) batters faced distribution (innings, baserunners, pitch count). This produces a full K distribution per game — two pitchers can project identical expected Ks but have very different distribution shapes (tight vs heavy right tail), which matters enormously for over/under props.
**Action**: Add matchup-based K distribution to MLB feature extractor and model. Current MLB has platoon splits (v3 feature extractor) but not pitcher×batter K interaction features. Compute: (1) lineup-weighted opposing K% (sum of lineup hitter K rates weighted by expected PA), (2) pitcher K% vs lineup K% interaction term, (3) batters-faced variance proxy from pitcher efficiency (IP/pitch count history). For props modeling, output full K distribution shape (mean + variance) not just point estimate.
**Files**: `domains/mlb/feature_extractor.py`, `domains/mlb/model.py`
**Effort**: ~4 hrs
**Domains**: mlb

## Feature Engineering

### 7.5 Volume Anomaly with Sector Context as Equity Signal [Tier 2]
**Sources**: r/options u/earlflannelshirt69 (38 upvotes, "stopped overanalyzing charts and just started following volume")
**Finding**: Simple but effective equity screening: unusual volume (e.g., 2x average daily volume by 10am) as primary filter, but ONLY when the sector is also participating. Volume spike on a single name while the sector is declining is a trap; volume spike with sector confirmation is a higher-probability signal. Practitioner reports this outperforms all technical indicators for options entry timing.
**Action**: Add volume anomaly + sector participation features to equities extractor. Current equities features include technical indicators but no intraday volume anomaly detection or sector-relative volume signals. Compute: (1) relative volume ratio (current volume / N-day average), (2) sector volume z-score (is the sector also seeing elevated volume?), (3) stock-vs-sector volume divergence (isolated spike vs broad participation). These are cheap to compute from existing Polygon/Alpaca data.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/data/polygon_fetcher.py`
**Effort**: ~3 hrs
**Domains**: equities

### 7.6 Put/Call Skew Shift as Institutional Hedging Signal [Tier 2]
**Sources**: r/options u/Gullible_Parking4125 (29 upvotes, "Traders are starting to pay up for downside protection")
**Finding**: The relative price of OTM puts vs calls (skew) shifts when institutional hedging demand rises. Rising skew indicates funds paying up for portfolio protection. Paradoxically, when everyone is already hedged, this can dampen future realized volatility — the crash protection itself becomes a contrarian signal. Tracking skew changes over time (not just level) captures sentiment shifts that pure IV doesn't.
**Action**: Add skew change features to options-implied signals. Current crypto options_implied computes static vol surface (SVI/eSSVI) but doesn't track skew dynamics over time. Compute: (1) 25-delta risk reversal (put IV - call IV) change over trailing 5d/20d, (2) skew term structure slope (near vs far expiry skew), (3) put/call volume ratio z-score. These complement existing SVI parameters by capturing flow-driven skew shifts rather than just surface shape.
**Files**: `domains/crypto/options_implied.py`, `domains/equities/options_signal_generator.py`, `domains/crypto/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities

### 7.7 T+0 Event Impact Measurement via Jaccard Dedup [Tier 2]
**Sources**: r/algotrading u/Ok_Veterinarian446 (25 upvotes, "Exploiting the latency gap in Middle East OSINT")
**Finding**: Built T+0 geopolitical event engine that scrapes military OSINT nodes every 60s, deduplicates via Jaccard overlap (40ms latency, outperforms GPT-4 which added 4s latency + hallucinations), and measures T+2h price impact for each verified event. The Jaccard approach uses core noun extraction + rolling memory ledger to handle the echo chamber problem (8 channels reporting same event differently within 2 minutes).
**Action**: Enhance news sentiment pipeline with event impact measurement framework. We already have JaccardDedup for headlines — extend it with: (1) T+Nh price impact logging (record asset price at event time, then at T+1h/2h/4h/24h for backtestable signal validation), (2) core noun extraction for better dedup on paraphrased events (current Jaccard uses raw tokens). The price impact measurement framework is reusable across all domains — any event-driven signal can be validated this way.
**Files**: `domains/shared/jaccard_dedup.py`, `domains/crypto/data/news_sentiment_fetcher.py`, `monitoring/data_quality_monitor.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities, economics
