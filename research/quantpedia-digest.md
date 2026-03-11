# Quantpedia Research Digest — Actionable Items for Sibyl

**Source**: quantpedia.com (strategy database with 1000+ strategies + active blog, bi-weekly updates)
**Date**: 2026-03-11
**Searches conducted**: variance risk premium, volatility selling, FOMC cycle momentum, HMM regime switching, crypto seasonality/intraday/Bitcoin, Kelly criterion, mean reversion filters, cross-asset momentum, tail risk hedging, crisis alpha, HRP/risk parity, factor momentum, CPI/inflation macro trading, prediction market edges, options expiration, VIX term structure, calendar anomalies, alternative risk premia diversification
**Status**: Cataloged, not yet implemented

---

## Tier 1: High Impact, Low Effort

### 1. Bitcoin 22:00–24:00 UTC Intraday Seasonality
**Source**: [Overnight Seasonality in Bitcoin](https://quantpedia.com/strategies/intraday-seasonality-in-bitcoin)
**Finding**: BTC returns 22:00–24:00 UTC are highly significant (5% level); annualized return 33%, Sharpe 1.58, max DD -34%, vol 20.93%, backtest 2015–2021 (Gemini data). Rationale: NYSE closes 21:00 UTC; BTC becomes one of few liquid tradeable assets, creating a sustained demand window. Negative returns during this window are statistically insignificant. Strategy is long-only, simple, rated "Strong" confidence.
**Action**: Add `hour_utc_22_to_24` binary feature to crypto feature extractor. Use as signal weighting modifier: upscale directional long signals when current UTC hour is 22 or 23, reduce short signals. Can also add as a standalone seasonality regime flag.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py` — add `_extract_seasonality()` UTC hour bins
**Effort**: ~30 min (new feature column in existing seasonality block)

### 2. FOMC Pre-Announcement Drift (2-Day Trade)
**Source**: [Federal Open Market Committee Meeting Effect in Stocks](https://quantpedia.com/strategies/federal-open-market-committee-meeting-effect-in-stocks)
**Finding**: Enter long S&P 500 at close 1 day before FOMC meeting, exit at close after meeting ends. Average daily return on FOMC days: 0.2734% — more than 5× regular days. Annualized return 6.19%, max DD -8.74%, only ~4.42% of trading days generate >13% of cumulative returns. Backtest 1980–2000, rated Simple.
**Action**: Add `days_to_fomc` as a feature to the economics extractor — already partially present but strengthen as a directional signal (positive within [-1, 0] window). The existing `KXFEDDECISION` contract strategy can bias toward equity-linked contracts going into FOMC dates. Also use as a timing signal for the VRP harvest strategy (reduce VRP short positions 1 day before FOMC).
**Files**: `src/sibyl/domains/economics/feature_extractor.py` (days_to_fomc feature), `src/sibyl/domains/shared/fomc_calendar.py` (already exists)
**Effort**: ~30 min (verify feature wiring is complete, check FOMC window coverage)

### 3. Volatility Targeting — 20-Day Realized Vol + Weekly Rebalance
**Source**: [An Introduction to Volatility Targeting](https://quantpedia.com/an-introduction-to-volatility-targeting/)
**Finding**: Leverage = target_vol / realized_20d_vol, capped at 2×. Weekly rebalancing. EWMA variant (lambda-weighted) superior: Sharpe 1.34 vs baseline 0.79 (+0.55), max DD -19.48% vs -31.39% (-11.9pp). Returns +10.85% vs 8.86% baseline. Formula: `leverage_t = target_vol / vol_20d_ewma_t`, apply to full portfolio. LIBOR rate adjustment when under/over-invested.
**Action**: The `VolatilityTracker` (EWMA vol) already exists in Sibyl. Wire it into `PortfolioOrchestrator` as a leverage scalar. Current HRP allocations are unlevered; add a vol-target overlay that scales the final weights by `target_vol / portfolio_realized_vol`. Target 15% annualized vol for the overall portfolio.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~1 hr (add vol-target multiplier in orchestrator output, respect max_leverage cap)

### 4. Inflation Regime → Gold/Treasury Rotation (2-Month Signal)
**Source**: [Using Inflation Data for Systematic Gold and Treasury Investment Strategies](https://quantpedia.com/using-inflation-data-for-systematic-gold-and-treasury-investment-strategies/)
**Finding**: Inflation UP regime = 2 consecutive months of positive MoM CPI change. Inflation DOWN = 2 consecutive months of negative MoM CPI. Signals: hold GLD during Inflation UP + positive gold 1M momentum; hold IEF (7–10Y treasury) during Inflation DOWN + positive bond momentum; else hold SHY (cash). Backtested 1981–2024, materially outperforms equal-weight GLD/IEF. Strategy is robust across 40+ years and multiple rate cycles.
**Action**: Add `inflation_regime` (UP/DOWN/NEUTRAL based on 2-consecutive-month CPI MoM rule) as a feature to the economics extractor. Use as a cross-domain signal in the crypto domain (crypto often correlates with gold during inflation spikes). The `MacroDataProvider` already reads FRED CPI series — add a 2-month acceleration detector.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/domains/shared/macro_data_provider.py`, `src/sibyl/domains/crypto/feature_extractor.py` (cross-domain econ block)
**Effort**: ~1 hr (FRED CPI MoM calculation + regime label + cross-domain wiring)

### 5. VIX/VXV Term Structure as VRP Activation Gate
**Source**: [Hedging Tail Risk with Robust VIXY Models](https://quantpedia.com/hedging-tail-risk-with-robust-vixy-models/) + [Forecasting the VIX to Improve VIX-Derivatives Trading](https://quantpedia.com/forecasting-the-vix-to-improve-vix-derivatives-trading/)
**Finding**: The expected VRP (eVRP) = implied vol expectation - realized vol. VRP harvest is most reliable when `eVRP > 0` AND `VIX < 10-day MA of VIX` (contango condition). VIX forecasting model: `VIXret(h) = a0 + a1*VIX(t) + a2*VXV(t) + a3*IVTS(t)` where IVTS = VIX/VXV. R² is low (0.01) for 1-day but "highly significant over longer horizons." When VIX is above its short MA (backwardation), hedge activates — 80% SPY + up to 20% VIXY/VXX. Dynamic sizing: allocate VIX% of portfolio to hedge. Performance: 17.38% CAR, Sharpe 1.13 vs 10.52%/0.56 for 100% SPY.
**Action**: Add `ivts` (VIX/VXV ratio, i.e., spot/3M vol) and `vix_vs_10d_ma` flag as features to the VRP harvest strategy's signal input and to the crypto feature extractor's macro block. `VRPHarvestStrategy` should pause or reduce position sizing when `VIX > 10d_MA` (backwardation = hedge mode, not harvest mode). IVTS < 1.0 is contango (harvest); IVTS > 1.0 is backwardation (reduce/hedge).
**Files**: `src/sibyl/trading/strategies/vrp_harvest.py`, `src/sibyl/domains/crypto/feature_extractor.py` (macro block — FOMC/VIX features)
**Effort**: ~1 hr (IVTS calculation + VRP gate condition in harvest strategy)

---

## Tier 2: High Impact, Moderate Effort

### 6. Bitcoin Pre-Holiday Drift with N-Day High Filter
**Source**: [Surprisingly Profitable Pre-Holiday Drift Signal for Bitcoin](https://quantpedia.com/surprisingly-profitable-pre-holiday-drift-signal-for-bitcoin/)
**Finding**: Buy BTC at D-1 close before US public holidays, sell at D+1 close. Add N-day high filter: only enter if BTC price breaks N-day max. Best variant (5-day high): CAR 18.74%, vol 31.80%, Sharpe 0.62, max DD -25.28%. 10-day variant: 13.65%/26.21%/0.63/−18.43%. Holiday calendar = US federal holidays (consensus). Data: Jan 2018–Jun 2025, BITO proxy. Signal is "heightened market attention" proxy.
**Action**: Add `days_to_us_holiday` (0..5 rolling distance) and `btc_at_5d_max` binary flag to crypto feature extractor. When `days_to_us_holiday == 1` AND `btc_at_5d_max == 1`, upweight the directional long probability by ~5–10%. Wire US holiday calendar via `pandas.tseries.holiday.USFederalHolidayCalendar`.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py` (seasonality block), `src/sibyl/domains/crypto/data/price_service.py`
**Effort**: ~2 hr (holiday calendar integration + rolling N-day max feature + feature wiring)

### 7. FOMC Hawkish/Dovish NLP — RoBERTa-Large Signal
**Source**: [Language Analysis of Federal Open Market Committee Minutes](https://quantpedia.com/language-analysis-of-federal-open-market-committee-minutes/)
**Finding**: RoBERTa-large fine-tuned on FOMC sentences (1,070 minutes + 315 press conf + 994 speeches) classifies each sentence as hawkish/dovish/neutral. Outperforms LSTM and rule-based by wide margin. Strategy: Long QQQ when dovish (measure < 0), Short QQQ when hawkish (measure > 0). Excess return: 163.4% above buy-and-hold (673% vs 510%) from 2011 to Sep 2022. Model + code public: HuggingFace `gtfintechlab/FOMC-RoBERTa`, GitHub `gtfintechlab/fomc-hawkish-dovish`.
**Action**: Sibyl already has `FOMCMinutesAnalyzer` using keyword hawkish/dovish scoring. Upgrade it to use the `gtfintechlab/FOMC-RoBERTa` model (via `transformers` library — already present as a dependency for other DL modules). Replace the keyword score with per-sentence RoBERTa logits aggregated to a portfolio-level score. This is a direct improvement to the economics domain's FOMC feature.
**Files**: `src/sibyl/domains/shared/fomc_calendar.py`, potentially new `src/sibyl/domains/economics/fomc_sentiment.py`
**Effort**: ~3 hr (transformers pipeline integration, batch inference on minutes text, score aggregation)

### 8. Niche Alternative ETF N-Day Reversal (N=5, Sharpe 1.81)
**Source**: [Evaluating Reversal Potential in Niche Alternative ETFs](https://quantpedia.com/evaluating-reversal-potential-in-niche-alternative-etfs/)
**Finding**: Strategy: short when ETF hits N-day max, long when hits N-day min, hold 1 day. N=5 optimal. ETFs: DBMF (managed futures), WTMF (managed futures), MNA (merger arb), PBP (buywrite). Performance N=5 combined: CAR 19.37%, vol 10.04%, Sharpe 1.81, max DD -19.91%, Calmar 0.97 vs benchmark 2.48%. The reversal effect is specific to alternative strategy ETFs that experience forced or mechanical rebalancing flows at extremes.
**Action**: This is a standalone equities mean-reversion signal. Add N=5 high/low flags for alternative ETFs (DBMF, MNA, PBP) to the equities domain feature extractor as `altETF_at_5d_max` / `altETF_at_5d_min`. The `MeanReversionStrategy` in Sibyl can use these as entry triggers. Position held for 1 day only.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/trading/strategies/mean_reversion.py`
**Effort**: ~2 hr (ETF price feed + N-day window + feature wiring + strategy condition)

### 9. Turn-of-Month Calendar Effect (Sharpe 1.04 over 109 years)
**Source**: [Turn of the Month in Equity Indexes](https://quantpedia.com/strategies/turn-of-the-month-in-equity-indexes)
**Finding**: Enter long at close of last trading day of month, exit at close of 3rd trading day of next month (4-day window). Annualized return 7.2%, Sharpe 1.04, vol 6.9%, max DD -20.79%, backtest 1926–2005. Effect holds across 30+ global markets. "All excess market return in the 109-year period 1897-2005 occurred during this 4-day interval." Rated Simple, Strong confidence, 1 instrument.
**Action**: Add `days_to_turn_of_month` feature to both equities and crypto extractors. Within [-1, +3] days of month end/start, apply a directional long bias multiplier. This stacks with the existing FOMC effect and pre-holiday effect in the calendar anomaly composite. Also pair with the crypto pre-holiday drift logic for January (New Year's Eve effect).
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/domains/crypto/feature_extractor.py` (seasonality block — existing 6 features)
**Effort**: ~1.5 hr (calendar calculation + feature integration into both extractors)

### 10. Cross-Asset Correlated Stress Reversal (Sharpe 0.81)
**Source**: [Short-Term Correlated Stress Reversal Trading](https://quantpedia.com/short-term-correlated-stress-reversal-trading/)
**Finding**: Identify stress events where 2+ risk-on assets decline simultaneously OR risk-on falls while IEF (treasuries) rises. Six parameterized pair signals (SPY+GLD, SPY+USO, USO+GLD, IEF+SPY, IEF+USO, IEF+GLD). Enter long at stress-day close, exit next day's close (1-day hold). Best composite (3 IEF-based signals): CAR 4.80%, Sharpe 0.81, max DD -11.91%, win rate 53.72%, profit factor 1.29. Data 2004–2025.
**Action**: Add a `cross_asset_stress_flag` to the crypto and economics feature extractors. When SPY + GLD both decline >0% in same day, OR IEF rises + SPY declines, activate mean-reversion long bias for the next session. This directly informs `MeanReversionStrategy`'s entry conditions. The crypto domain already has macro feature imports — add SPY/GLD/IEF 1-day returns.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py` (cross-domain econ block), `src/sibyl/trading/strategies/mean_reversion.py`
**Effort**: ~2 hr (multi-asset daily returns fetch + stress detection logic + feature wiring)

---

## Tier 3: Moderate Impact, Higher Effort

### 11. Bitcoin Futures Expiration Effect (Last Friday CME Expiry)
**Source**: [Cryptocurrency Market Dynamics Around Bitcoin Futures Expiration Events](https://quantpedia.com/cryptocurrency-market-dynamics-around-bitcoin-futures-expiration-events/)
**Finding**: CME BTC futures expire last Friday of each month at 16:00 London time. Pattern: negative returns on day before expiration (D-1), significant gains ON expiration day, "first Monday after expiration is the best day return-wise." Volume increases before expiry, increasing volatility. Window analyzed: D-3 to D+3. Post-BITO (Oct 2021) pattern may have shifted.
**Action**: Add `days_to_btc_futures_expiry` (CME last-Friday calendar) to crypto feature extractor. Use as a volatility and direction modifier near expiry: reduce position sizing D-1 (negative return bias), increase directional long on expiry day. This complements the existing options-implied vol features.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py` (seasonality block), crypto contract lifecycle module
**Effort**: ~2 hr (CME expiry calendar + feature + backtest validation on 1h data)

### 12. Sector ETF Momentum with Selective Short Hedge (Sharpe 0.60–0.70)
**Source**: [How to Improve ETF Sector Momentum](https://quantpedia.com/how-to-improve-etf-sector-momentum/)
**Finding**: 9 S&P 500 sector ETFs (XLB, XLE, XLF, XLI, XLK, XLP, XLU, XLV, XLY). Long top 5 sectors by 12M momentum, short bottom 1 sector at 25% weight — but ONLY when the equally-weighted benchmark is below its 12M moving average (bear regime). Monthly rebalancing. Sharpe 0.60–0.70 range, significantly outperforms S&P 500 over 1999–2023. Pure long-short without the regime filter underperforms.
**Action**: The equities domain already has sector ETF v1 model (XLU 75% per-ETF accuracy, Sharpe 0.5258). Add the selective short regime filter: compute equally-weighted sector ETF benchmark vs its 12M MA; only activate short legs when in bear regime. This should improve the sector ETF model's live Sharpe. Wire into `PortfolioOrchestrator` as a sector overlay.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~3 hr (regime filter implementation + sector model retraining)

### 13. Prediction Market Longshot Bias Exploitation
**Source**: [Systematic Edges in Prediction Markets](https://quantpedia.com/systematic-edges-in-prediction-markets/)
**Finding**: Longshot bias = traders overpay for low-probability outcomes. Empirical data (12,084 sports matches, Feb–May 2017): average profit betting favorites = -3.64% vs outsiders = -26.08%. The spread (22.4pp) represents the exploitable edge. Additional edges: intra-market arb (sum of all contracts ≠ $1) and inter-market arb (same event priced differently on Kalshi vs Polymarket). Polymarket typically leads Kalshi in price discovery due to higher liquidity. Arb windows: seconds to minutes.
**Action**: Add a `longshot_bias_filter` to `DirectionalStrategy`: when model probability > 0.70 (i.e., we are the "favorite" side), apply a signal confidence boost. When model probability < 0.15 (longshot territory), apply a confidence penalty — the market systematically overprices low-prob outcomes. Also expand `ArbOrchestrator`'s inter-exchange arb detection to explicitly compare Kalshi vs Polymarket for identical events.
**Files**: `src/sibyl/trading/strategies/directional.py`, `src/sibyl/execution/arb_orchestrator.py`
**Effort**: ~2 hr (probability range filter in directional strategy + arb detection expansion)

### 14. Calendar Anomaly Composite (7 Effects, Near-Zero Correlation)
**Source**: [Combining Calendar Strategies into the Trading Portfolio](https://quantpedia.com/combining-calendar-strategies-into-the-trading-portfolio/) + [Case Study: Composite Seasonal/Calendar Strategy](https://quantpedia.com/quantpedias-composite-seasonalcalendar-strategy-case-study/)
**Finding**: 7 calendar effects: Turn-of-Month, Tax Day, Payday Anomaly, Pre-Election Drift, Pre-Holiday (Commodities), Pre-ECB Drift, Cultural Gold Drift. Individual strategies have low returns but near-zero inter-correlations (activate at different times). Combined equally-weighted portfolio shows "smooth equity curve, improved diversification, stronger risk-adjusted performance." Option-Expiration Week Effect has highest standalone performance (4.93% annual). Calendar strategies should not be standalone — value emerges only from combination.
**Action**: The `PortfolioOrchestrator` currently handles HRP + entropy pooling. Add a "calendar overlay" module that applies directional tilts based on active calendar effects: FOMC (already implemented), Turn-of-Month (item 9 above), Option-Expiration Week (enter long SPY-proxy at close of Friday before 3rd Saturday, hold 1 week), and Pre-Holiday. The overlay applies a fixed boost (e.g., +5–10% equity weight) during active calendar windows, independent of the model signals.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, new `src/sibyl/trading/calendar_overlay.py`
**Effort**: ~4 hr (calendar overlay module + 4 effect implementations + orchestrator wiring)

### 15. HRP with Tail-Dependence Clustering (Lower Tail Dependence Coefficient)
**Source**: [Hierarchical Risk Parity](https://quantpedia.com/hierarchical-risk-parity/)
**Finding**: Replacing Pearson correlation with Lower Tail Dependence Coefficient (LTDC) in the HRP clustering step produces portfolios with superior tail risk management. LTDC-based HRP achieves max DD -1.20% to -1.29% (vs -1.44% for min variance portfolio and larger for other methods). Backtest Jan 2012–Dec 2017. ERC variant within clusters (not inverse vol) with Ward linkage preferred. Key tradeoff: LTDC-HRP has higher turnover (higher costs) but better downside protection.
**Action**: Sibyl's `HRPAllocator` (Lopez de Prado 2016) uses Pearson correlation. Add an optional `distance_metric='ltdc'` mode. The LTDC between assets i and j can be estimated non-parametrically from the lower tail of the copula. For prediction market portfolios where tail events (black swan events, sudden contract resolutions) dominate, LTDC clustering may group contracts more appropriately than Pearson. Add as a configurable option in `AllocationConfig`.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/config/schema.py` (AllocationConfig), `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~4 hr (LTDC estimation + HRP integration + config wiring + tests)

---

## Not Relevant (Excluded)

| Topic | Reason Excluded |
|-------|----------------|
| FX Carry Trade | Sibyl does not trade currencies; no Forex domain |
| Pairs Trading stocks | Equity pairs require short-selling; Sibyl is prediction market focused |
| Long/short factor equity portfolios | Pure equity long-short requires different infrastructure |
| Momentum Asset Allocation (5-asset ETF rotation) | Sibyl already has multi-domain portfolio allocation; adding 5-ETF rotation adds little |
| VIX Futures Term Structure (19.67% but "slightly negative OOS") | Out-of-sample degradation makes it unsuitable for live trading |
| 100-Year Market Cycles analysis | Too macro/qualitative; already implemented via HMM regime detector |
| Crypto Rebalancing Premium (Sharpe 2.93 but max DD -99.99%) | Max drawdown reported as -99.99% — data artifact or very specific leverage assumption |
| Dollar Carry Trade / Currency value PPP | No FX trading in Sibyl |
| Art as alternative asset | Not tradeable via any Sibyl exchange |
| Congressional trading signals | FMP API tier required (403 currently) |

---

## Key Observation

Quantpedia occupies a unique position in the quantitative research ecosystem: it is the only source among those surveyed (Quantocracy, Wilmott, NuclearPhynance, r/algotrading) that systematically catalogs academic strategies with exact performance metrics, standardized backtests, and confidence ratings. Where forum-based sources (Wilmott, r/algotrading) provide raw theoretical insight and implementation war stories, Quantpedia filters out the noise and presents only strategies with empirical academic backing — with performance tables, rebalancing frequencies, instrument lists, and complexity ratings. For Sibyl specifically, Quantpedia's unique value is its database of calendar and seasonality anomalies (Turn-of-Month, FOMC drift, Option Expiry, Pre-Holiday) that are individually weak but collectively powerful due to their near-zero temporal correlations. The VIX/VXV term structure gate for VRP harvest (Item 5) is immediately applicable to the existing `VRPHarvestStrategy` and represents the single highest-ROI item in this digest: one feature (IVTS = VIX/VXV) acts as a regime filter that prevents harvesting in backwardation environments where short-vol strategies historically blow up. The prediction market longshot bias documentation (Item 13) is especially relevant because it provides academic validation for a signal that Sibyl can implement purely from model output probability distributions — no additional data sources required.
