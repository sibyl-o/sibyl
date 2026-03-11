# Seeking Alpha Research Digest — Actionable Items for Sibyl

**Source**: seekingalpha.com (practitioner equity/macro analysis)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented

---

## Tier 1: High Impact, Low Effort

### 1. Pre-FOMC Drift — 80% of Annual Equity Premium in 8 Days

**Source**: [FOMC: Alpha In Only 8 Trading Days A Year](https://seekingalpha.com/article/777841-fomc-alpha-in-only-8-trading-days-a-year) / [Profiting From The Pre-FOMC Drift](https://seekingalpha.com/article/748911-profiting-from-the-pre-fomc-drift)

**Finding**: Since 1994, more than 80% of the annual equity premium on U.S. stocks has been earned over the 24 hours preceding each scheduled FOMC announcement. The effect occurs ahead of the announcement (not after), so it is not a reaction to the decision itself. A broader version — being long during the 20 trading days pre-FOMC window — beats buy-and-hold while being invested only ~75% of the time. The effect is also observed in FTSE 100, DAX, CAC 40, and other international indices when their exchanges are open during those windows.

**Action**: Add a `fomc_pre_drift_days` feature to `EconomicsFeatureExtractor` (currently at 57 features). Flag: is the current date within [−24h, 0h] of a scheduled FOMC meeting? Binary and continuous (hours_to_fomc) variants. Also usable as a regime multiplier in `RegimeExecutionTactics` to increase aggression on FOMC-adjacent days. Already have the FOMC calendar in `src/sibyl/domains/shared/fomc_calendar.py`.

**Files**:
- `src/sibyl/domains/economics/features.py` — add 2 FOMC-window features
- `src/sibyl/domains/shared/fomc_calendar.py` — already has calendar, expose `hours_to_next_fomc()`
- `src/sibyl/trading/regime_execution_tactics.py` — FOMC window as regime multiplier

**Effort**: 2–3 hours

---

### 2. VRP Historical Statistics — 86.8% Positive, 4.4 Vol-Points Premium

**Source**: [Incorporating The Volatility Risk Premium Into Portfolios](https://seekingalpha.com/article/3823876-incorporating-volatility-risk-premium-portfolios) / [Understanding The Sources Of The Volatility Risk Premium](https://seekingalpha.com/article/3815336-understanding-the-sources-of-the-volatility-risk-premium) / [Options Are Persistently Overpriced](https://seekingalpha.com/article/4296822-options-are-persistently-overpriced-heres-how-to-profit-from-the-volatility-risk-premium)

**Finding**: Across 1990–2014, SPX implied volatility exceeded subsequent realized volatility 85–86.8% of the time (336/387 measured occurrences). The average spread is 4.4 percentage points (IV − RV). VRP produces returns with low correlation to both equities and fixed income — genuine diversification. Optimal harvest vehicle is SPX index options or VIX futures; delta-hedged straddles and cash-secured put writes are the two cleanest implementations. Returns are high-variance short-term but converge to the structural edge over long horizons.

**Action**: Calibrate `VRPHarvestStrategy` threshold using the 4.4pp mean and 86.8% win-rate as priors. The current VIX-derived synthetic contract in `scripts/paper_vrp.py` uses `_vix_to_market_mid`; document that the historical edge justifies staying in the trade even during extended drawdowns. Add a `vrp_historical_win_rate` constant (0.868) and `vrp_avg_spread_pct` (4.4) to the strategy config for Kelly sizing calibration.

**Files**:
- `src/sibyl/trading/vrp_harvest.py` — add documented constants, Kelly sizing anchor
- `scripts/paper_vrp.py` — reference these priors in position sizing logic
- `src/sibyl/config/schema.py` — expose `vrp_win_rate_prior` in `TraderConfig`

**Effort**: 1–2 hours

---

### 3. VIX Term Structure Signal — Contango/Backwardation as Regime Gate

**Source**: [M1:M2 VIX Futures Explained — Contango, Backwardation, VXX](https://seekingalpha.com/article/4258619-m1-m2-vix-futures-explained-contango-backwardation-vxx) / [M1:VIX Roll Yield Metric For Volatility ETP Trading](https://seekingalpha.com/article/4268999-m1-vix-roll-yield-metric-for-volatility-etp-trading) / [Taking Advantage Of Discrepancies In VIX Futures Term Structure](https://seekingalpha.com/article/4357509-taking-advantage-of-discrepancies-in-vix-futures-term-structure)

**Finding**: VIX backwardation has occurred only four times since 2005 with roll-yield wider than 1% (2008–09, 2011, Feb 2018, Mar 2020). When the curve inverts, it is a reliable kill-switch signal for short-vol strategies. The M1:VIX roll yield — (M1 futures price − spot VIX) / spot VIX — is the cleanest metric: positive = contango (safe to be short vol), negative = backwardation (exit). One mean-reversion strategy buys VIX futures spreads when they turn to backwardation and are tighter than 90th percentile of history, targeting reversion to contango within 5+ months. Win ratio historically very high; main risk is a sustained crisis extends the backwardation window.

**Action**: Add `vix_term_structure_slope` feature to `CryptoFeatureExtractor` (for cross-domain macro signal) and as a gate in `VRPHarvestStrategy`. When M1 VIX futures price > spot VIX (contango), VRP harvesting is enabled. When slope inverts beyond a threshold (e.g., M1 < spot by >1%), trip the kill switch or halve position size. Fetch M1 VIX futures daily via `yfinance` (`VX=F` proxy) or CBOE API.

**Files**:
- `src/sibyl/trading/vrp_harvest.py` — add term structure gate
- `src/sibyl/domains/crypto/features/supplementary.py` — add `vix_term_slope` feature (already has VIX features)
- `src/sibyl/domains/crypto/data/derivatives_fetcher.py` — fetch M1/M2 VIX futures

**Effort**: 3–4 hours

---

### 4. Sector Rotation via LEI + HY Spread — 17% Annual Since 1991

**Source**: [Sector Rotation Strategy Using The High-Yield Spread](https://seekingalpha.com/article/4434713-sector-rotation-strategy-using-the-high-yield-spread) / [Business Cycle And Sector Rotation](https://seekingalpha.com/article/4211826-business-cycle-and-sector-rotation-big-and-important-picture) / [This Sector Rotation Strategy Made 17% Each Year Since 1991](https://seekingalpha.com/article/4394646-this-sector-rotation-strategy-made-17-percent-each-year-since-1991) / [PMI As A Tool For Sector Rotation](https://seekingalpha.com/article/4635534-pmi-as-a-tool-for-sector-rotation-investment-strategies)

**Finding**: A sector rotation strategy using LEI year-over-year change + Fed funds rate evolution as signals (not raw HY spread, which produces false signals) backtested at +17% per year since 1991. The Conference Board LEI is superior to HY spread alone. Three-month momentum as scoring filter outperforms six-month. The best model uses equal-weight growth + momentum signals with the most stringent scoring threshold. Business cycle mapping: Early expansion → Financials, Materials, Industrials; Mid expansion → Technology, Energy; Late expansion → Energy, Consumer Staples, Healthcare; Contraction → Consumer Staples, Healthcare, Utilities. Current (Feb 2026): Industrials, Energy, Materials leading; Tech and Financials lagging.

**Action**: Integrate LEI YoY signal into `EconomicsFeatureExtractor` alongside existing FRED series. Add a `SectorRotationSignal` sub-extractor to `EquitiesFeatureExtractor` that computes: (1) FRED LEI YoY pct_change, (2) HY OAS spread level from FRED BAMLH0A0HYM2, (3) inferred cycle phase (4-state). Use these as cross-domain signals in `CrossDomainSignalProvider` (economics → equities). Map cycle phase to sector weights in `PortfolioOrchestrator`.

**Files**:
- `src/sibyl/domains/economics/features.py` — add LEI YoY, HY OAS features
- `src/sibyl/domains/equities/features/` — add `sector_rotation_signal.py` sub-extractor
- `src/sibyl/domains/shared/cross_domain_signals.py` — expose cycle phase signal
- `src/sibyl/trading/portfolio_orchestrator.py` — consume cycle phase for sector tilts

**Effort**: 4–6 hours

---

## Tier 2: High Impact, Medium Effort

### 5. PEAD (Post-Earnings Announcement Drift) — 35% Gross Annual Return Signal

**Source**: [Trading PEAD: 16 Stocks With Earnings Surprises Over 50%](https://seekingalpha.com/article/268083-trading-pead-16-stocks-with-earnings-surprises-over-50-percent) / [Market-Beating Ideas: Earnings Surprises](https://seekingalpha.com/article/4028556-market-beating-ideas-earnings-surprises-december-2016-edition)

**Finding**: A historical backtest (Jan 1999 – Dec 2016) of a simple earnings-surprise strategy yielded 35.3% gross annual performance. Small-cap stocks with low analyst coverage and large earnings surprises (>50% beat) show extraordinary returns for at least 4 weeks post-announcement. The first-day price move prices in most of the surprise, so the trade is entered after the initial gap, not before. The drift is strongest in small caps and stocks with thin analyst coverage (fewer than 4 analysts). The effect decays significantly for stocks with >10 analysts.

**Action**: Add PEAD as a signal in `EquitiesFeatureExtractor`: (1) `earnings_surprise_magnitude` — actual vs. consensus EPS normalized by price, (2) `analyst_coverage_count` from FMP/Polygon, (3) `days_since_earnings` (0–30d drift window). XGBoost model already handles these nonlinearly. Also add as a filter in the equities market scanner to prioritize low-coverage, high-surprise names.

**Files**:
- `src/sibyl/domains/equities/features/fundamental_extractor.py` — add earnings surprise features
- `src/sibyl/domains/equities/data/fmp_fetcher.py` — fetch analyst count and earnings surprise
- `src/sibyl/domains/equities/scanner.py` — add PEAD filter criterion

**Effort**: 6–8 hours

---

### 6. Credit Spread (HY OAS) as Equity Regime Indicator

**Source**: [Credit Spreads May Be Flashing Warning Signs For The Stock Market](https://seekingalpha.com/article/4829134-credit-spreads-may-be-flashing-warning-signs-for-the-stock-market) / [Credit Spreads: The Markets' Early Warning Indicators](https://seekingalpha.com/article/4740350-credit-spreads-markets-early-warning-indicators) / [Corporate Credit Spread Complacency](https://seekingalpha.com/article/4819436-corporate-credit-spread-complacency-neutral-igsb-bearish-hyg-bullish-ief)

**Finding**: HY OAS near decade-low at 262bps (mid-Feb 2025) was a caution signal; spreads since widened ~200bps to ~450bps range. Historically, spreads above 500bps indicate recession-risk pricing and support defensive rotation (shift from cyclicals to staples/utilities). Below 350bps indicates complacency and often precedes spread widening. IG spread below 0.75pp above Treasuries (seen in 2025) was historically uncommon and a warning sign for P/E compression. Credit spreads lead equity market turns by 2–6 weeks.

**Action**: Add `hy_oas_spread` and `hy_oas_spread_zscore_1yr` to `EconomicsFeatureExtractor` (FRED series: `BAMLH0A0HYM2`, `BAMLC0A0CM`). Already partially present via `MacroDataProvider`. Create a `CreditRegimeDetector` using HY OAS thresholds: <350bps = risk-on, 350–500bps = caution, >500bps = risk-off. Feed into `RegimeExecutionTactics` as a macro regime override alongside HMM regime.

**Files**:
- `src/sibyl/domains/economics/features.py` — expose HY OAS z-score
- `src/sibyl/domains/shared/macro_data_provider.py` — verify FRED series fetched
- `src/sibyl/risk/regime_execution_tactics.py` — add credit regime gate

**Effort**: 4–5 hours

---

### 7. VIX Level-Gated Short-Vol Entry Rules — Tiered Allocation at 20/30/40

**Source**: [VIX Sub 20: The Short Volatility Trade Is Back](https://seekingalpha.com/article/4417803-vix-sub-20-short-volatility-trade-is-back) / [SVOL: The Carry Trade Of Volatility That Few Know](https://seekingalpha.com/article/4839578-svol-the-carry-trade-of-volatility-that-few-know) / [Composing Your Own Short Volatility Strategy With ETFs](https://seekingalpha.com/article/4653867-composing-your-own-short-volatility-strategy-with-etfs)

**Finding**: Systematic tiered entry rules: allocate incremental capital to short-vol at VIX = 20, 30, and 40, with a 20% profit-close rule. VIX below 20 = stable regime, steady roll yield. VIX 20–30 = elevated, size down. VIX >30 = crisis mode, flat or hedged. The SVOL approach (Simplify Volatility Premium ETF) limits short exposure to 20–30% of the short-term VIX futures index, holds T-bills as collateral, and buys OTM VIX calls as tail hedge — achieving 15%+ distribution yield with NAV stability.

**Action**: Formalize VRP entry/exit rules in `VRPHarvestStrategy` as `vix_entry_tiers`: [(20, 0.33), (30, 0.33), (40, 0.34)]. Add OTM call hedge logic when VIX > 25 (buy 1.5x strike VIX calls to cap downside). Current `paper_vrp.py` uses fixed sizing; this adds the conditional layer the SVOL model demonstrates. Integrate into `RegimeExecutionTactics` VIX percentile scaling (already present via `VolatilityTracker`).

**Files**:
- `src/sibyl/trading/vrp_harvest.py` — tiered VIX allocation rules
- `scripts/paper_vrp.py` — implement tiered position sizing
- `src/sibyl/trading/volatility_tracker.py` — expose vix_regime_tier()

**Effort**: 3–4 hours

---

### 8. Factor Momentum — Factor-Level Time-Series Momentum Outperforms Stock Momentum

**Source**: [How Recent Factor Performance Can Predict Future Performance](https://seekingalpha.com/article/4516611-factor-momentum-how-recent-factor-performance-predict-future) / [Is Momentum Really Factor Momentum?](https://seekingalpha.com/article/4368936-is-momentum-really-factor-momentum)

**Finding**: Factor momentum (time-series momentum applied to factor returns rather than individual stocks) outperforms cross-sectional stock momentum on Sharpe ratio basis. It explains all forms of individual stock momentum: stock momentum strategies indirectly time factors. Signal: rank the 6 standard factors (value, momentum, size, quality, low-vol, profitability) by their trailing 1-month and 12-month returns; overweight the top 2–3. Momentum itself is the dominant driver, but factor-level signals provide higher signal-to-noise than individual names. Three-month factor momentum outperforms six-month.

**Action**: Add a `FactorMomentumSignal` to `EquitiesFeatureExtractor` computing rolling 1M and 3M returns for 6 sector ETFs (XLK, XLF, XLE, XLV, XLU, XLI) as factor proxies. Use these as features in the `EquitiesPredictionModel` XGBoost model. Also wire into `PortfolioOrchestrator` as a factor-tilt signal alongside existing HRP + entropy pooling weights.

**Files**:
- `src/sibyl/domains/equities/features/technical_extractor.py` — add factor momentum features
- `src/sibyl/domains/equities/data/polygon_fetcher.py` — ensure sector ETF OHLCV available
- `src/sibyl/trading/portfolio_orchestrator.py` — factor momentum overlay weight

**Effort**: 4–5 hours

---

### 9. Systematic Covered Call Strike Selection — 0.50 Sigma OTM Optimal

**Source**: [Selling OTM Covered Calls Systematically: A 30-Year Backtest](https://seekingalpha.com/article/4353418-selling-otm-covered-calls-systematically-a-30-year-backtest)

**Finding**: A 30-year backtest found that the highest expected return from covered call writing comes from selling calls at 0.50 standard deviations above the current stock price. This is much tighter than typical retail practice (often 1–2 sigma OTM). The key constraint is that very large moves exercise the call, creating a substantial payout; the 0.50 sigma level balances premium collected vs. capped upside. Put-write (PUTW) strategy sells ATM puts on SPX twice monthly — achieves ~11.84% yield (WTPI) but underperforms buy-and-hold in bull markets; outperforms in sideways/modest-decline environments.

**Action**: Add `optimal_strike_sigma` parameter (default 0.50) to OCaml `sibyl-dx` options market maker (AvellanedaStoikov module). The existing OCaml options pricing stack (SVI, SABR, BS) can compute the 0.50σ strike directly from the vol surface. For Python-side `OptionsSignalGenerator` in equities domain, use 0.50σ call as the default signal strike for covered call screening rather than nearest ATM.

**Files**:
- `ocaml/lib/market_maker.ml` — expose `optimal_cc_strike` parameter
- `src/sibyl/domains/equities/options_signal_generator.py` — add sigma-based strike selection
- `src/sibyl/domains/crypto/options_calculator.py` — document optimal strike logic

**Effort**: 3–4 hours (Python side only; OCaml optional)

---

## Tier 3: Medium Impact, Higher Effort

### 10. Option-Implied Skewness as Market Bottom Predictor

**Source**: [Option-Implied Skewness Can Predict Market And Individual Stock Bottoms](https://seekingalpha.com/article/4390628-option-implied-skewness-can-predict-market-and-individual-stock-bottoms) / [The Impact Of Skewness On Returns](https://seekingalpha.com/article/4370533-the-impact-of-skewness-on-returns)

**Finding**: Strong negative relationship between realized skewness and future stock returns: stocks with high positive (right) skewness subsequently underperform; stocks with high negative skewness outperform. Option-implied skewness — derived from the put/call implied vol smile — can predict individual stock bottoms. High negative implied skewness (expensive downside puts vs. calls) often precedes a reversal. The effect is cross-sectional: sort by implied skewness, go long the most negatively skewed decile.

**Action**: Add `implied_skewness` feature to `CryptoFeatureExtractor` (put IV at 25Δ minus call IV at 25Δ, normalized by ATM vol). The SVI vol surface is already fitted in the crypto domain; skewness = SVI slope parameter (ρ × σ term). For equities, compute from Polygon options chain 25Δ smile. Add as a feature to both models.

**Files**:
- `src/sibyl/domains/crypto/features/vol_surface.py` — extract skewness from SVI ρ param
- `src/sibyl/domains/equities/options_signal_generator.py` — add implied skewness signal
- `src/sibyl/domains/crypto/features/supplementary.py` — expose `iv_skew_25d` feature

**Effort**: 5–7 hours

---

### 11. Regime-Aware Dynamic Allocation — Static 60/40 Worst Year Since 1937 in 2022

**Source**: [Why Static Portfolios Fail When Risk Regimes Change](https://seekingalpha.com/article/4872923-static-portfolios-fail-risk-regimes-change) / [The Total Portfolio Approach In 2026](https://seekingalpha.com/article/4866173-total-portfolio-approach-2026-construction-risk-role-kmlm)

**Finding**: The classic 60/40 lost 16.7% in 2022, its worst calendar-year performance since 1937, due to simultaneous stock-bond decline when inflation was the dominant regime. Three failure modes for static portfolios: (1) liquidity collapse (2020), (2) dual-asset inflation drawdown (2022), (3) rapid macro regime change (2025 tariff shock). The 2026 total portfolio approach advocates adding trend-following managed futures (KMLM) as a diversifier specifically for these regime transitions — managed futures gain in prolonged trend environments and are uncorrelated to both stocks and bonds.

**Action**: The `PortfolioOrchestrator` and `EntropyPoolingAllocator` already implement regime-conditional allocation. Formalize the three failure modes as named regimes in `HMMRegimeDetector`: add `inflation_regime` (stock-bond correlation > 0.3 over 60d) detection. When in inflation regime, reduce bond allocation and increase real-asset/commodity tilt. Add a macro correlation tracker to `CorrelationRegimeDetector`.

**Files**:
- `src/sibyl/learning/regime_detector.py` — add inflation regime (stock-bond correlation) detection
- `src/sibyl/trading/portfolio_orchestrator.py` — inflation regime → reduce bond, add commodity/energy tilt
- `src/sibyl/learning/correlation_regime_detector.py` — stock-bond 60d rolling correlation feature

**Effort**: 6–8 hours

---

### 12. Seasonal Equity Patterns — November–April Outperformance, 9.2% vs. 5.5% CAGR

**Source**: [A Winning Strategy To Profit From The Seasonal Effect In Equities](https://seekingalpha.com/article/4265011-winning-strategy-to-profit-from-seasonal-effect-in-equities) / [Seasonal Patterns In Stock Markets: 319 Years Of Evidence](https://seekingalpha.com/article/1183461-seasonal-patterns-in-stock-markets-319-years-of-evidence) / [GBTC: Seasonality Says Buy](https://seekingalpha.com/article/4702197-grayscale-bitcoin-trust-seasonality-says-buy)

**Finding**: November–April systematic overweight vs. May–October underweight: $5,000 grew to $27,465 (9.2% CAGR) vs. $14,000 (5.5% CAGR) buy-and-hold over 19 years, with 319 years of cross-country evidence. Bitcoin seasonality: October and July are historically the two strongest months; seasonal surge around June also documented. The effect persists even after adjustment for transaction costs when implemented via ETFs. Combining seasonality with trend confirmation (e.g., 200-day MA filter) strengthens the signal.

**Action**: Add monthly seasonality features to both `EquitiesFeatureExtractor` (already has `month_of_year`) and `CryptoFeatureExtractor` (already has 6 seasonality features). Specifically add: `is_nov_apr_window` binary, `month_seasonal_return_hist_mean` (per-month historical average return), `btc_oct_july_flag`. For equities, incorporate into `PortfolioOrchestrator` as a risk-on/off tilt: reduce equity allocation in May–October by 20–30%.

**Files**:
- `src/sibyl/domains/equities/features/technical_extractor.py` — add seasonal window features
- `src/sibyl/domains/crypto/features/seasonality_extractor.py` — already exists, add stronger month-weight signal
- `src/sibyl/trading/portfolio_orchestrator.py` — seasonal tilt in allocation weights

**Effort**: 2–3 hours (features) + 4–5 hours (orchestrator integration)

---

### 13. Bitcoin Quantitative Return Model — 4 Significant Factors

**Source**: [A Quantitative Return Model For Bitcoin](https://seekingalpha.com/article/4279522-quantitative-return-model-for-bitcoin) / [Bitcoin: Fundamental And Quantitative Analysis, Long-Term Potential Is Present](https://seekingalpha.com/article/4868646-bitcoin-fundamental-and-quantitative-analysis-long-term-potential-is-present)

**Finding**: A monthly quantitative BTC return model identifies 4 statistically significant factors: (1) supply growth rate (inflation schedule / halving proximity), (2) short-term interest rate change, (3) return momentum (3–12 month), (4) long-term mean reversion (price vs. 4yr moving average). Quant models using these inputs forecast BTC at $182K–$215K by early 2027, with current prices below the lowest estimate. On-chain data: whale movements for profit-taking mirror past bearish cycle patterns. Bearish divergence on monthly chart + MACD crossover has historically signaled year-long bear starts.

**Action**: The 4 model factors map well to existing crypto features: supply_growth_rate (already have halving_proximity), short_rate_change (already have macro_short_rate via FRED), momentum features (already present), and mean reversion to 4yr MA (add `btc_4yr_ma_deviation`). Add `btc_4yr_ma_deviation` to `CryptoFeatureExtractor` supplementary features. The on-chain whale metric maps to existing exchange flow and network health features.

**Files**:
- `src/sibyl/domains/crypto/features/supplementary.py` — add `btc_4yr_ma_deviation` feature
- `src/sibyl/domains/crypto/data/on_chain_fetcher.py` — verify supply growth rate is fetched

**Effort**: 2–3 hours

---

## Tier 4: Useful Context, Lower Priority

### 14. Credit Spread HY OAS Sector Rotation — 300bps Threshold for Defensive Pivot

**Source**: [Sector Rotation Strategy Using The High-Yield Spread](https://seekingalpha.com/article/4434713-sector-rotation-strategy-using-the-high-yield-spread) / [IAT: Tight Credit Spreads Near Decade-Low Signal Caution](https://seekingalpha.com/article/4770799-iat-tight-credit-spreads-near-decade-low-late-cycle-signal-caution-rating-downgrade)

**Finding**: When HY OAS is below ~350bps, the market is pricing minimal default risk and cyclicals tend to outperform. When HY OAS expands through 500bps, market is pricing recession risk and defensive sectors (Consumer Staples, Healthcare, Utilities) systematically outperform by 3–7% annually. The LEI-based rule is cleaner than HY spread alone for sector rotation timing, but HY OAS is a superior standalone signal for risk-on/risk-off binary decisions.

**Action**: Already partially captured in item #6 above (credit regime gate). The specific threshold (350bps risk-on, 500bps risk-off) becomes the production parameter in `CreditRegimeDetector`. No separate effort needed beyond item #6.

**Files**: Same as item #6.

**Effort**: Included in item #6

---

### 15. FOMC Blackout Periods and Buyback Impact on Equity Returns

**Source**: [Big Buyback Year, But Blackout Periods Start This Week](https://seekingalpha.com/article/4181577-big-buyback-year-blackout-periods-start-this-week)

**Finding**: S&P 500 companies are prohibited from repurchasing stock during a ~5-week blackout period ahead of earnings. When this blackout coincides with FOMC meeting dates, a liquidity vacuum can temporarily amplify volatility. Buyback support returns immediately after earnings season, providing a systematic bid. In high-buyback years (>$1T), the post-blackout resumption period (typically 2 weeks post-earnings) shows statistically elevated returns.

**Action**: Add a `buyback_blackout_window` binary feature to `EconomicsFeatureExtractor`. FOMC calendar is already present; add a parallel earnings-season blackout calendar (roughly 5 weeks before quarterly earnings peak, Jan/Apr/Jul/Oct). This interaction feature (FOMC window AND NOT buyback blackout) is potentially informative for the pre-FOMC drift signal from item #1.

**Files**:
- `src/sibyl/domains/economics/features.py` — add buyback blackout interaction feature
- `src/sibyl/domains/shared/fomc_calendar.py` — add `is_buyback_blackout()` function

**Effort**: 2 hours

---

## Not Relevant (Excluded)

| Topic | Reason Excluded |
|-------|----------------|
| Individual stock picks (AAPL, NVDA, etc.) | Sibyl uses a 445-ticker universe with XGBoost ranking, not discretionary single-stock selection |
| GBTC/IBIT ETF analysis | Sibyl trades prediction market contracts (Kalshi/Polymarket), not spot BTC ETFs |
| Covered calls on individual retirement portfolios | Relevant only to IBKR-side options; too portfolio-specific; OCaml sibyl-dx handles this already |
| Iron condor strategy for retail accounts | Negative expected value per the backtest (31% × 6.7% + 69% × −13% = −6.89%); confirmed not suitable |
| Risk parity with leverage (Ray Dalio style) | Sibyl uses HRP (Lopez de Prado) which is already implemented; additional leverage unsuitable for prediction market capital |
| Prediction market coverage (Kalshi/Polymarket articles) | No relevant Seeking Alpha content found; SA does not cover prediction markets |
| FDMO/momentum ETF analysis | ETF-level analysis not actionable; factor momentum at the feature level (item #8) is the relevant form |
| 60/40 vs. alternatives for retirement portfolios | Too generic; Sibyl uses cross-domain allocation already |
| Crypto narrative/cycle opinion pieces | Not quantitative; the 4-factor BTC model (item #13) captures the signal content |

---

## Key Observation

Seeking Alpha's distinctive value for Sibyl is the practitioner-to-practitioner quantitative content that bridges academic finance (the pre-FOMC drift paper, Fama-French factor momentum literature, PEAD research) and implementation-level detail (specific thresholds, ETF products as proxies, VIX level filters). Unlike SSRN or academic journals, SA articles include the "failure modes" practitioners have actually experienced — the 2022 60/40 drawdown discussion, the backwardation blowup stories from Vol XIV in 2018, the iron condor negative expected value reality — which is exactly the kind of calibrating evidence useful for setting risk gates and kill-switch thresholds in a live trading system. The highest-density actionable content clusters around three Sibyl modules: `VRPHarvestStrategy` (items 2, 3, 7, 9), `EconomicsFeatureExtractor` (items 1, 4, 6, 15), and `PortfolioOrchestrator` (items 4, 8, 11, 12). These 15 items are uniformly achievable without new data sources — they primarily reorganize or extend signals already flowing through the system.
