# Alpha Architect Research Digest — Actionable Items for Sibyl

**Source**: alphaarchitect.com (factor investing, research-driven blog — ~200+ articles surveyed across 10 query runs)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented

---

## Tier 1: High Impact, Low Effort

### 1. Volatility Targeting as Momentum Overlay (10% Annual Vol Target)
**Source**: "Volatility Targeting Improves Risk-Adjusted Returns" — Harvey, Hoyle, Korgaonkar, Rattray, Sargaison, Van Hemert (JPM Fall 2018); https://alphaarchitect.com/volatility-targeting-improves-risk-adjusted-returns/
**Finding**: Targeting 10% annualized volatility on a 60-asset cross-section (daily data 1926–2017) using standard deviation of daily returns as the vol estimator: (a) reduced maximum drawdowns for both balanced and risk-parity portfolios; (b) reduced excess kurtosis — cutting both tails; (c) improved Sharpe ratios for risk assets by effectively introducing implicit momentum (positions are cut when vol spikes, which correlates with bear markets); (d) robust to intraday vol measures as alternative estimator. The mechanism: risk assets exhibit a negative return/vol relationship, so vol scaling cuts exposure during drawdowns and increases during recoveries — same directional action as time-series momentum. Authors include estimates of trading costs and results hold net of costs.
**Action**: Sibyl's `VolatilityTracker` already uses EWMA vol for Kelly scaling, but the 10% annualized target regime is not implemented. Add a `vol_target_scalar` = (0.10 / ewma_vol_annual) to scale position sizes in `DirectionalStrategy` and `VRPHarvestStrategy`. Cap scalar at 2.0 to prevent excessive leverage in low-vol regimes.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `src/sibyl/trading/directional.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~1 hr (add target scalar to `VolatilityTracker.kelly_scale()`, wire into directional position sizing)

---

### 2. Smart Rebalancing: Priority-Best Signal-Ranked Turnover Control
**Source**: "Can Smart Rebalancing Improve Factor Portfolios?" — Arnott, Li, Linnainmaa (Financial Analysts Journal 2024); https://alphaarchitect.com/can-smart-rebalancing-improve-factor-portfolios/
**Finding**: Three rebalancing methods tested — priority-best (trades ranked by strongest factor signal first), proportional (evenly distributed trades), priority-worst (weakest signals first). Priority-best produced positive and significant CAPM alphas when turnover is constrained at 10%, 20%, 50%, 100% limits (Table 3, Panel B vs Panel F). Net-of-cost alpha was highest for slow-signal factors (value, profitability) and lowest for momentum. Non-calendar, threshold-triggered rebalancing (rebalance when portfolio deviation from target exceeds a preset threshold) outperforms calendar-based for high-turnover strategies like momentum. The mechanism: focus execution budget on trades with the highest expected performance impact.
**Action**: Sibyl's `SignalEnsemble` and `PortfolioOrchestrator` should implement priority-best ordering when position changes are constrained. When `max_turnover_pct` is set, rank pending trades by absolute signal strength (edge magnitude) descending and execute top N trades only. For crypto and momentum signals (high turnover), switch from calendar to threshold-triggered rebalancing (threshold = ±5% deviation from target weight).
**Files**: `src/sibyl/trading/signal_ensemble.py`, `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/rebalancing_engine.py`
**Effort**: ~2 hrs (add `max_turnover_pct` arg + signal-strength sort to rebalancing logic)

---

### 3. Momentum Crash Protection: Near-52-Week-High Neutral Filter
**Source**: "Reducing the Risk of Momentum Crashes" — Byun & Jeon (Financial Analysts Journal 2023); https://alphaarchitect.com/risk-of-momentum-crashes/
**Finding**: Momentum crashes (−4.16%/month average during bear-market rebounds in 1926–2015 sample) are driven almost entirely by stocks near their 52-week high being shorted in the momentum portfolio. A near-high-neutral momentum strategy (bivariate sort: exclude stocks near/far from 52-week high from the momentum factor) eliminated crashes entirely: min return improved from −69.3% to −26.87%, skewness went from −1.73 to +0.48, and Sharpe ratio increased by 50% (monthly return 1.23% → 1.49% with standard deviation shrinking 7.40% → 5.08%). The mechanism: during market rebounds, speculative inflows concentrate on stocks far from their 52-week peaks (anchoring bias), driving short-squeeze-like price action on the momentum short book. During crash periods the near-high return spread was −7.12% per month (top vs bottom decile). Robust across Japan, UK, Europe.
**Action**: Add `near_52w_high` feature = price / max(close, past 252 bars) to equities feature extractor. In `CrossSectionalStrategy` or the equities plugin's signal scoring, apply a neutralization filter: when scoring momentum (12M-1M return), group stocks into near-high quintiles and rank momentum within each quintile separately (neutralizing the near-high exposure). Also add `near_52w_high` as a feature in `EquitiesPredictionModel` since it may improve out-of-sample accuracy.
**Files**: `src/sibyl/domains/equities/extractor.py`, `src/sibyl/domains/equities/cross_sectional.py`
**Effort**: ~1.5 hrs (add feature computation + neutralization step in cross-sectional ranking)

---

### 4. Factor Robustness Checklist: 5-Criteria Test Before Trusting Any Signal
**Source**: "Alternative Beta: But Beware of Data-Mining!" + "Factor Investing in Sovereign Bond Markets" — Berkin & Swedroe framework; https://alphaarchitect.com/beware-of-backtest-overfitting/
**Finding**: Median Sharpe ratio deterioration between backtest and live performance is 73% across 215 alternative beta strategies from 17 global investment banks (backtest SR median 1.20, live SR median 0.31). Complexity compounds this: the most complex strategies suffered >30 additional percentage points of SR reduction vs the simplest. The factor robustness 5-criteria framework (from "Your Complete Guide to Factor-Based Investing," Berkin & Swedroe): A factor must be (1) persistent across long time periods and economic regimes; (2) pervasive across asset classes and geographies; (3) robust to various definitions; (4) implementable after transaction costs; (5) supported by a risk-based or behavioral explanation. Factors passing all five are worth implementation.
**Action**: Create `research/factor_robustness_checklist.md` as a gate for all new features added to any domain model. Before adding a new feature/signal to any domain extractor, require a short brief covering all 5 criteria. This is a process/governance item, not a code change. Also add a `meta_robustness_score` field (1–5) to all research registry items in `research/categories/`.
**Files**: `research/categories/*.json` (add `robustness_score` field), new `research/factor_robustness_checklist.md`
**Effort**: ~1 hr (template creation + retroactive scoring of existing research items)

---

### 5. Gaussian Mixture Model (GMM) 4-Regime Macro Detector
**Source**: "Data-driven Approach to Clustering Similar Macroeconomic Regimes" — Verdad Capital (via Alpha Architect 2024); https://alphaarchitect.com/clustering-macroeconomic-regimes/
**Finding**: GMM applied to macro signals (high-yield spreads, inflation, stock-bond correlation, yield curve shape, volatility, GDP growth) from 1962–2024 reveals 4 robust economic regimes: Regime 1 (Growth — moderate rates, upward yield curve, low vol → equities/corp bonds/small-cap/value all outperform), Regime 2 (Inflation — high inflation, high rates, high bond vol → oil excels, equity factors don't work well), Regime 3 (Precarious — compressed HY spreads, flat/inverted curve, rising stock-bond correlation → corporate bonds/gold best), Regime 4 (Crisis — high risk aversion, extreme vol → Treasuries/gold, large-cap high-profitability low-investment equities within equity). Distance metric: Euclidean distance between current macro vector and all historical macro vectors. The GMM approach beats ad-hoc thresholds by fitting full distributional clusters.
**Action**: Sibyl's `HMMRegimeDetector` currently uses 2–3 states with return/vol features. Extend to a GMM-based detector in `CorrelationRegimeDetector` or new `MacroRegimeDetector` that ingests the FRED macro features already used in `MacroDataProvider`: fed_funds_rate, yield_curve_slope (10Y-2Y), HY spread (from FRED BAMLH0A0HYM2), CPI YoY, and VIX. Map detected regime to asset-class allocation tilts in `PortfolioOrchestrator`. In Regime 4 (Crisis), reduce equity-correlated domains (crypto, equities) and increase allocation to economics domain (interest rate contracts) and weather (uncorrelated).
**Files**: `src/sibyl/learning/regime_detector.py`, `src/sibyl/domains/shared/macro_provider.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~3 hrs (GMM implementation + FRED feature wiring + orchestrator regime tilts)

---

## Tier 2: High Impact, Medium Effort

### 6. Value × Momentum Intersectional Portfolio Construction (Separate not Combined)
**Source**: "Value and Momentum Factor Portfolio Construction: Combine, Intersect, or Sequence?" — Rabener (FactorResearch via Alpha Architect 2018); https://alphaarchitect.com/value-momentum-factor-portfolios/ and "Value and Momentum Investing: Combine or Separate?" — Alpha Architect white paper; https://alphaarchitect.com/wp-content/uploads/2021/08/Value_and_momentum_Investing.pdf
**Finding**: Three construction methods: (a) Combination — build separate value/momentum portfolios and blend them; (b) Intersectional — select stocks simultaneously ranked well on both factors; (c) Sequential — rank on one factor then re-rank survivors on second. Intersectional outperforms combination in terms of Sharpe (highest risk-return ratio for 2000–2017), with lower drawdowns than standalone value. Sequential produces very concentrated portfolios with similar profile to intersectional but higher tracking error. Combination creates conflicting positions (a stock can be long in value but short in momentum). The negative value-momentum correlation (avg −0.49 globally, −0.60 for US equities) means the intersectional filter naturally selects the most mis-priced + recovering stocks. Using EBIT/TEV as value metric (preferred by Alpha Architect over B/M or P/E) produces similar results. Value+momentum overlap portfolio outperforms static-weight by 2.66%/yr, higher Sharpe, reduced max drawdown; momentum scaling alone (+1.55%) contributes nearly twice as much as valuation scaling alone (+0.86%).
**Action**: Sibyl's equities model uses value/momentum features independently (they are weighted by XGBoost). Add an explicit `intersectional_score` feature = z_score(value_rank) × z_score(momentum_rank) that is only positive when both are positive (the combined z-score effectively implements the intersection). This single compound feature better captures the intuition than letting the model discover the interaction. Add `ebit_to_tev` feature to equities extractor (EBIT = `operating_income`; TEV = `market_cap` + `total_debt` - `cash`).
**Files**: `src/sibyl/domains/equities/extractor.py`, `src/sibyl/domains/equities/trainer.py`
**Effort**: ~2 hrs (feature engineering: EBIT/TEV + intersectional compound score)

---

### 7. Quality Factor: Profitability (Gross Profit/Assets) as Standalone Signal
**Source**: "The Quality Factor — What Exactly Is It?" + "Profitability Impacts Investor Returns More Than You Think!" + "Intangible-Adjusted Profitability Factor"; https://alphaarchitect.com/the-quality-factor-what-exactly-is-it-2/ and https://alphaarchitect.com/profitability/
**Finding**: Among all quality proxies (low leverage, high ROE, high gross profit margin, low accruals, low operating leverage, high asset turnover), gross profits-to-assets (GP/A = (Revenue − COGS) / Total Assets) has roughly equal predictive power for cross-sectional returns as book-to-market (Novy-Marx 2013). Profitability subsumes all other quality factors — none of the other quality metrics generate significant alpha once GP/A is controlled for. Intangible-adjusted GP/A (adding R&D and SG&A back to gross profit to capture investment in intangible assets) is even stronger for modern tech-heavy universes. Trend of profits (is GP/A improving?) adds further incremental signal over the level.
**Action**: Sibyl's equities extractor includes `gross_profit_margin` but may not compute `gross_profit_to_assets` = (revenue − cogs) / total_assets separately. Add this ratio. Also add the year-over-year change in GP/A (`gpoa_change_1y`) as a second feature. For the intangibles adjustment: add `intangible_adj_gpoa` = (revenue − cogs + rdex + sga_marketing_only) / total_assets using Compustat/FMP fields. These are among the highest-IC features in academic literature and currently underrepresented in the 123-feature equities set.
**Files**: `src/sibyl/domains/equities/extractor.py`
**Effort**: ~1.5 hrs (3 new ratio computations using already-fetched FMP data)

---

### 8. Non-Standard Errors: Team-Based Research Replication Protocol
**Source**: "You Thought P-Hacking Was Bad? Let's Talk About Non-Standard Errors" — Menkveld et al. (via Alpha Architect); https://alphaarchitect.com/you-thought-p-hacking-was-bad-lets-talk-about-non-standard-errors/
**Finding**: 164 research teams given identical dataset and hypotheses produced results with enormous dispersion — basic questions about market efficiency yielded huge variation from researcher choices in data pre-processing, outlier handling, rolling window length, clustering of standard errors, and programming language. "Non-standard errors" (systematic variation from researcher degrees of freedom) are as large as standard statistical errors. Key sources: (a) variable construction choices (e.g., winsorize at 1% vs 5%); (b) lookback window selection; (c) stock universe filters (e.g., $5 minimum price vs $1 vs no filter); (d) return aggregation (equal vs value-weighted). The implication for practitioners: a result that holds across multiple construction choices is far more trustworthy than one that holds for a single specification.
**Action**: For all new Sibyl features and model retrain, add a `robustness_grid` function that runs the feature extraction and model scoring across a 2D grid of specification choices: (1) lookback periods ±25% of base; (2) winsorization thresholds {1%, 2.5%, 5%}; (3) universe filters {$1, $5, $10 price floor}. Report IC mean/std across grid. A feature only graduates to production if IC is significantly positive (>0.02) in >75% of grid cells. This is analogous to sensitivity analysis.
**Files**: `src/sibyl/domains/equities/trainer.py`, `src/sibyl/domains/crypto/trainer.py` (add `--robustness-grid` flag)
**Effort**: ~4 hrs (grid search wrapper + reporting in trainer CLI)

---

### 9. Momentum Speed Mixing: Intermediate (3–6M) Outperforms Pure Fast or Slow
**Source**: "Trend Following and Momentum Turning Points" + "Combining Volatility, Momentum, and Trend in Asset Allocation"; https://alphaarchitect.com/trendfollowing-momentum-turning-points/
**Finding**: Four market cycle states — Bull (positive slow+fast momentum), Correction (negative slow, positive fast), Bear (negative slow+fast), Rebound (positive slow, negative fast). Intermediate-speed momentum strategies (blending 1-month and 12-month signals) achieve higher Sharpe ratios, less severe drawdowns, and more positive skewness than pure slow (12M) or pure fast (1M) strategies. Dynamic strategies that vary lookback based on the regime (longer lookback in Bull/low-vol states, shorter in Correction/high-vol states) outperform static-speed strategies. In high-vol states (Correction/Rebound), shorter lookbacks reduce false signals. Slow signal predicts better in low-vol regimes; fast signal better in high-vol.
**Action**: Sibyl's crypto feature extractor uses `_bars()` for interval-aware lookbacks but uses fixed periods per feature. Add an intermediate momentum composite: `momentum_blend` = 0.5 × z_score(ret_3m) + 0.5 × z_score(ret_12m_skip_1m). For the directional strategy, wire the regime state (from `HMMRegimeDetector`) to dynamically adjust the momentum lookback: in Bull regime use 12M lookback; in Bear/Rebound regimes use 1M; in Correction use the blend. This is the dynamic momentum framework.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/directional.py`, `src/sibyl/trading/regime_tactics.py`
**Effort**: ~2 hrs (new composite feature + regime-conditional lookback in directional strategy)

---

### 10. EBIT/TEV: Replace Book-to-Market as Primary Value Metric
**Source**: "EBIT/TEV: What's the Story Behind It?" + "Which Value Investing Metrics Should You Trust?" + "Quantitative Value Investing Philosophy"; https://alphaarchitect.com/whats-the-story-behind-ebit-tev/ and https://alphaarchitect.com/which-value-investing-metrics-should-you-trust/
**Finding**: EBIT/TEV (Total Enterprise Value = market cap + debt + minority interest + preferred equity − cash) is preferred over B/M, P/E, and EV/EBITDA because: (a) EBIT represents steady-state free cash flow better than EBITDA (D&A approximates maintenance capex); (b) TEV is capital-structure neutral — can compare levered vs unlevered companies; (c) EV/EBITDA is "single most successful valuation measure in historical track record" across international markets (Enterprise Multiples paper). Alpha Architect's firm-level backtests show EBIT/TEV produces similar factor premiums to E/P and outperforms B/M on a risk-adjusted basis, especially outside financials (which are excluded due to capital structure differences). For international application, EBITDA/EV wins consistently as it avoids D&A policy variation across accounting standards.
**Action**: Sibyl's equities extractor currently uses `pe_ratio`, `price_to_book`, `price_to_sales` as value metrics. Add `ebit_to_tev` as a primary feature: EBIT = FMP `operatingIncome`; TEV = `marketCap` + `totalDebt` + `minorityInterest` + `preferredStock` − `cashAndShortTermInvestments`. Also add `ebitda_to_ev` for international-robustness. These FMP fields are available in the balance sheet + income statement fetchers already queried.
**Files**: `src/sibyl/domains/equities/extractor.py`
**Effort**: ~1 hr (2 new computed ratios using existing FMP data)

---

## Tier 3: Medium Impact, Higher Effort

### 11. Factor Momentum: Rotate Across Factors Based on Their Own Momentum
**Source**: "The Explanatory Power of Factor Momentum" + "Momentum Everywhere, Including in Factors"; https://alphaarchitect.com/2021/05/the-explanatory-power-of-factor-momentum/ and https://alphaarchitect.com/2022/07/momentum-everywhere-including-in-factors/
**Finding**: Time-series factor momentum (buy recent top-performing factors, reduce exposure to poor-performing factors) generates significant alpha above and beyond individual stock momentum. Crucially: stock momentum strategies indirectly time factors — they profit when factor autocorrelations persist and crash when those autocorrelations break down. This explains why momentum crashes in 2009 occurred: cross-factor correlations broke down. Factor-level momentum timing (varying allocation between value, momentum, quality, low-vol based on each factor's own recent returns relative to its history) is more effective than economic regime timing. The most effective timing tool: factor discount × factor momentum (valuation spread of the factor combined with factor-level time-series momentum).
**Action**: In Sibyl's `SignalEnsemble` or `PortfolioOrchestrator`, add a factor-momentum layer: track the rolling 12-month return of each domain's predictions (not the raw returns, but prediction accuracy / edge realized). Allocate more capital to domains whose signals have been accurate recently (factor-level momentum). This is a meta-level signal analogous to Thompson sampling but momentum-weighted. The `ContextualSelector` or `ThompsonSelector` should incorporate a 12M trailing average return per domain, not just recent accuracy.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/contextual_selector.py`, `src/sibyl/trading/thompson_selector.py`
**Effort**: ~3 hrs (trailing-performance-weighted domain allocation layer)

---

### 12. Boosting for Tabular Factor Classification: XGBoost with Walk-Forward
**Source**: "Machine Learning Classification Methods and Factor Investing" — multi-part series; https://alphaarchitect.com/machine-learning-classification-methods-and-factor-investing/
**Finding**: Boosting (specifically XGBoost/gradient boosting) is the state-of-the-art for classification of tabular financial data — confirms Sibyl's existing model choice. Key implementation details from the article: (a) Classify stocks into quintile buckets (5-class) rather than binary or continuous regression — reduces noise-fitting because bucketing acts like regularization; (b) Walk-forward one month at a time with 10-year rolling training window; (c) Predict quintile probabilities → compute weighted-average quintile prediction → build portfolios on top/bottom quintile; (d) XGBoost classification and regression both tested — classification slightly better for portfolio construction because the objective (bucket rank) matches portfolio selection directly; (e) Ensemble multiple classifiers via voting: logistic regression + random forest + XGBoost achieves ~85.9% accuracy, AUC ~0.924 (slightly above pure XGBoost at 84.4% / 0.916); (f) Feature importance: 80% of real-world ML work is feature engineering and data cleaning, not model architecture.
**Action**: Sibyl's trainers currently use binary outcome labels (up/down). Add a `--quintile-mode` flag to equities and crypto trainers that (a) labels returns into 5 quintile buckets, (b) uses multi-class XGBoost with `objective=multi:softprob`, (c) computes expected quintile as weighted average for signal strength, (d) evaluates on top-quintile vs bottom-quintile separation (5-class information coefficient). This may improve equities v7+ performance on long/short signal generation.
**Files**: `src/sibyl/domains/equities/trainer.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~4 hrs (quintile labeling + multi-class XGBoost + new evaluation metrics)

---

### 13. Backtesting Protocol: Complexity Penalty and Mandatory Live-OOS Tracking
**Source**: "A Protocol to Prevent Quants Gone Wild" + "Looking at Alternatives? Avoid Complexity and Magical Backtests"; https://alphaarchitect.com/2018/12/protocol-to-prevent-quants-gone-wild/ and https://alphaarchitect.com/looking-at-alternatives-avoid-complexity-and-magical-backtests/
**Finding**: Empirical evidence on 215 alternative beta strategies: median Sharpe ratio 1.20 in backtest → 0.31 in live (−73%). Complexity compounds the decay: most complex strategies experience >30 percentage points more Sharpe deterioration than simplest. Two key biases: (a) Selection bias — researcher reports only the best-performing signal out of many tested; (b) Overfitting bias — multi-signal optimization is overfit to historical data; the combination of both biases compounds in power-law fashion. The gold standard for validating a factor is true out-of-sample data: published results from a different time period, geography, or asset class that the researcher did not have access to during development.
**Action**: Add a `BacktestQuality` enum to the research registry schema (LOW/MEDIUM/HIGH) based on: (a) single specification vs grid-tested (HIGH); (b) international/cross-asset validation present (HIGH); (c) published post-development OOS data present (HIGH). Track live paper-trading performance vs backtest for all strategies in `src/sibyl/supervisor/` — the Watcher already collects PnL, so add a `backtest_vs_live_sr_ratio` metric to the `InterventionTracker`. Alert if live SR < 0.5 × backtest SR (i.e., >50% deterioration).
**Files**: `src/sibyl/supervisor/intervention_tracker.py`, `src/sibyl/supervisor/analyst.py`, `research/categories/*.json`
**Effort**: ~3 hrs (add SR deterioration tracking to supervisor + research schema update)

---

### 14. Equal-Weight vs Cap-Weight: Use Equal-Weight for Factor Portfolios
**Source**: "Outperforming Cap- and Equal-Weighted Portfolios" + "What Drives the S&P 500 Equal-Weight Return Premium?"; https://alphaarchitect.com/equally-weighted-portfolios/ and https://alphaarchitect.com/what-drives-the-sp-500-equal-weight-premium-size-and-value/
**Finding**: Equal-weight S&P 500 outperforms cap-weight by 2.25–2.70% annually (1963–2015) due to higher exposure to size and value factors. The source of the equal-weight premium is systematic: equal-weighting mechanically overweights smaller/cheaper stocks relative to the market, capturing size and value premiums. For concentrated factor portfolios (50 stocks), equal-weighting outperforms cap-weighting more dramatically because cap-weighting in a concentrated portfolio introduces excessive single-stock concentration. Higher concentration (50 stocks) with equal-weighting outperforms lower concentration (150+ stocks) before transaction costs, but tracking error increases substantially.
**Action**: Sibyl's `HRPAllocator` and `EntropyPoolingAllocator` use risk-based weighting. For the equities domain specifically, when generating cross-sectional factor portfolios (e.g., long top-quintile value+momentum stocks), ensure equal-weighting is the default. The `CrossSectionalStrategy` in equities should default to equal-weight (already likely the case) and the comparison baseline should explicitly be equal-weight, not cap-weight, when evaluating alpha.
**Files**: `src/sibyl/domains/equities/cross_sectional.py`, `src/sibyl/trading/hrp_allocator.py`
**Effort**: ~1 hr (confirm/enforce equal-weighting in equities cross-sectional + add weighting toggle for benchmarking)

---

### 15. Index Rebalancing Exploitation: Pre-Announce Arbitrage
**Source**: "Index Rebalancing: What It Really Costs Investors" + "The Hidden Cost of Index Replication"; https://alphaarchitect.com/cost-of-index-rebalancing/ and https://alphaarchitect.com/index-replication-cost/
**Finding**: Hidden costs of index construction and rebalancing are approximately 10× the stated expense ratios for many index funds. Index reconstitution (adds/drops) is predictable because index rules are public. Sophisticated funds trade 1 month ahead of the scheduled reconstitution to capture the premium that index funds must pay. For large-cap indices (S&P 500, Russell), stocks added to the index experience abnormal returns in the days before the official add date as index trackers must buy. The opportunity: front-run known reconstitution events using public index addition/deletion screening.
**Action**: For the equities scanner, add a quarterly `IndexReconstitutionScanner` that monitors Russell 1000/2000 reconstitution candidates (publicly available from FTSE Russell via band thresholds). Generate signals for likely additions (buy) and deletions (sell) in the 4–8 week window before the June reconstitution. S&P 500 reconstitution candidates can be identified from the S&P 500 inclusion criteria (index committee-driven but rules-based). This is a pure alpha source with event-driven edge.
**Files**: `src/sibyl/domains/equities/scanner.py` (add `scan_reconstitution_candidates()` method)
**Effort**: ~4 hrs (public Russell band tracker + pre-announcement signal + test harness)

---

## Tier 4: Research / Future Investigation

### A. Valuation Spreads for Factor Timing
**Source**: "Timing Value and Momentum with Valuation-Spreads"; https://alphaarchitect.com/do-valuation-spreads-matter-for-market-timing/
**Finding**: When the spread between value and growth stock valuations is at historical extremes (very wide), value outperforms in subsequent periods. Valuation spread = median P/B of bottom quintile divided by median P/B of top quintile. This is a macro-level timing signal for factor exposure, not individual stock selection.
**Sibyl Relevance**: Could be used as a regime signal in `RegimeExecutionTactics` to increase/decrease value-factor weight in equities domain allocation. Low priority until equities model is in production.

### B. Low-Volatility / Low-Beta: Not an Independent Factor
**Source**: "A Deep Dive into the Low Beta Premium" + "Can We Explain the Low Volatility Anomaly?"; https://alphaarchitect.com/a-deep-dive-into-the-low-beta-premium/
**Finding**: Low-vol/low-beta anomaly is explained by profitability and investment factors once controlled for — it is not an independent premium in Fama-French 5-factor models. Low-vol outperformance in equity portfolios is due to low-vol stocks being cheap and profitable (i.e., overlapping with value+quality), not low-vol per se. However, low-beta (beta vs market rather than idiosyncratic vol) maintains some standalone significance.
**Sibyl Relevance**: Do not add a standalone low-vol factor to equities model — instead ensure profitability (GP/A) and value (EBIT/TEV) are well-represented, which captures the low-vol premium without the conceptual confusion.

### C. Trend-Following for Tail Risk Management (10-Month SMA Rule)
**Source**: "Avoiding the Big Drawdown with Trend-Following Investment Strategies"; https://alphaarchitect.com/avoiding-the-big-drawdown-with-trend-following-investment-strategies/
**Finding**: A simple trend-following rule (time-series momentum: if 12M return > 0 or price > 10-month SMA, hold; otherwise, move to cash/Treasuries) achieves ~12.1%/yr average net return on a global diversified portfolio (1925–2013) with 11% vol and 1.1 Sharpe. The rule avoids most of the large drawdowns (>30%) while sacrificing modest upside during early recovery. The 10-month SMA rule is the simplest form; the 12M-1M momentum signal is slightly stronger.
**Sibyl Relevance**: The VRP harvest strategy already uses similar regime-conditioning. This validates the framework but doesn't add net-new capability.

### D. HRP vs Equal-Weight vs Risk Parity for Multi-Domain Allocation
**Source**: "Which Asset Allocation Weights Work the Best?"; https://alphaarchitect.com/2015/10/27/which-asset-allocation-weights-work-the-best/
**Finding**: Across multiple allocation methods (equal-weight, minimum variance, max diversification, risk parity, HRP), equal-weight and risk parity produce similar out-of-sample results — the estimation error from covariance matrix estimation under minimum-variance tends to negate theoretical gains. Simple risk parity (volatility-weighting each position by target/ewma_vol) is competitive with full covariance-aware HRP out of sample.
**Sibyl Relevance**: Sibyl already has `HRPAllocator` (Lopez de Prado 2016). This finding justifies also keeping a simpler vol-parity fallback when there are insufficient observations for reliable covariance estimation (e.g., when fewer than 5 domains are active).

---

## Not Relevant (Excluded)

- **ETF structure mechanics** (creation/redemption, tracking error, lending fees): Not applicable to Sibyl's prediction market trading or current equities implementation.
- **Mutual fund performance analysis** (survivorship bias, fee structures, 401k allocation): Retail product performance — not actionable for a systematic signal system.
- **Specific ETF product recommendations** (QVAL, QMOM, IMOM): Marketing content for Alpha Architect's own products.
- **Behavioral finance for retail advisors** (overconfidence, disposition effect, mental accounting for individual investors): Human psychology in retail context, not relevant to algorithmic system.
- **Private credit bubble / structured notes / leveraged single-stock ETFs**: Macro commentary and product warnings, not actionable.
- **Political economy of factor investing** (ESG, fiduciary duty, fee regulation): Regulatory/policy topics outside Sibyl's scope.
- **Congressional trading / insider trading detection for retail**: Already partially covered in Sibyl's `insider_cluster.py`; Alpha Architect's treatment is introductory.
- **International equity factor investing (EM markets)**: Sibyl's equities universe is S&P 500 (US only). Low priority.

---

## Key Observation

Alpha Architect occupies a unique position in quant finance content: it is the only major blog that systematically applies academic factor investing research with a practitioner's obsession for robustness testing, implementation costs, and out-of-sample validation. Their core editorial standard — that no factor deserves implementation unless it is persistent, pervasive, robust, implementable, and theoretically grounded — is directly mirrored in Sibyl's `ConsensusFeatureSelector` philosophy of multi-model rank-based feature voting. The most actionable single pattern from surveying 10+ years of Alpha Architect content is the "priority-best" principle (item 2 above): when execution budgets are constrained, always prioritize the highest-signal trades first, not random or proportional allocation. This principle applies not just to rebalancing but to any multi-contract Sibyl session where position changes compete for the same capital — the `SignalEnsemble` should always execute its highest-conviction edges first. Their empirical finding that backtest-to-live Sharpe deterioration is 73% (SR 1.20 → 0.31) and that complexity amplifies this by 30+ percentage points is the single most important calibration datum for setting realistic expectations on Sibyl's modeled edge: treat any backtested Sharpe > 1.0 as likely overstated by at least 50–75% until validated with 12+ months of live paper trading data.
