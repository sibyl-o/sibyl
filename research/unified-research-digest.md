# Unified Research Digest — Actionable Items for Sibyl

**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented
**Total unique items**: ~100 (deduplicated from ~159 across 11 sources)

## Sources Surveyed

| # | Source | Items | Unique Value |
|---|--------|-------|-------------|
| 1 | Quantocracy | 15 | Empirical blog signals, LLM sentiment, CEM allocator |
| 2 | Elite Trader | 15 | Practitioner VRP numbers, IBS strategy, IS Zero execution |
| 3 | Wilmott Forums | 15 | Mathematical foundations (Ahmad-Wilmott, Whalley-Wilmott) |
| 4 | Nuclear Phynance | 4 | Cross-gamma, correlation consensus (site dead, inferred) |
| 5 | Quant StackExchange | 15 | Documented failure modes, calibration pitfalls |
| 6 | SSRN | 15 | Primary academic research on Kalshi/Polymarket |
| 7 | Quantpedia | 15 | Standardized strategy backtests with performance tables |
| 8 | Ernie Chan | 15 | Empirical debunking of heuristics with specific numbers |
| 9 | Alpha Architect | 15 | Factor robustness testing, implementation cost awareness |
| 10 | r/algotrading | 15 | Practitioner failure documentation, live-vs-paper gaps |
| 11 | Seeking Alpha | 15 | Practitioner thresholds, VRP calibration, sector rotation |

Per-source digest files: `research/{quantocracy,elitetrader,wilmott,nuclearphynance,quant-stackexchange,ssrn,quantpedia,ernie-chan,alpha-architect,r-algotrading,seeking-alpha}-digest.md`

---

## Category 1: Volatility Risk Premium (VRP)

### 1.1 VRP Regime Conditioning by VIX Level [Tier 1]
**Sources**: Elite Trader #1, Seeking Alpha #7, Quantpedia #5
**Finding**: VRP (IV-RV spread) segments by VIX regime: VIX<20 = 27.75% avg spread; VIX 20-30 = 19.78%; VIX 30-40 = 13.73%; VIX 40-50 = 9.26%; VIX>50 = **-11.52% (VRP inverts)**. Tiered entry: allocate at VIX=20/30/40 with 20% profit-close. IVTS (VIX/VXV ratio) < 1.0 = contango (harvest); > 1.0 = backwardation (exit). Only 4 backwardation events since 2005.
**Action**: Add VIX-regime-conditional entry thresholds + IVTS gate to `VRPHarvestStrategy`. Refuse entry when VIX>50 or IVTS>1.0 (backwardation). Tiered sizing at VIX tiers.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `scripts/paper_vrp.py`
**Effort**: ~2 hrs

### 1.2 VRP Sign Convention Audit & Historical Calibration [Tier 1]
**Sources**: Quant SE #2, Seeking Alpha #2, Ernie Chan #2
**Finding**: Canonical VRP = RV² - IV² (negative on average, ~-0.005 mean, -0.012 median). IV exceeds RV 85-86.8% of time; 4.4 vol-point structural edge. VRP bands should use **90-day moving quartiles, not std-dev** (VRP is non-normal). Asset direction matters: S&P positive coefficient, crude oil negative.
**Action**: Audit `paper_vrp.py` sign convention. Replace Bollinger bands with quartile bands. Add `vrp_historical_win_rate=0.868` and `vrp_avg_spread_pct=4.4` as Kelly sizing anchors.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `scripts/paper_vrp.py`, `src/sibyl/config/schema.py`
**Effort**: ~1.5 hrs

### 1.3 VRP Mean-Reversion Correction (+42% Signal Improvement) [Tier 1]
**Sources**: SSRN #3 (Eksi & Roy 2025)
**Finding**: Naive VRP suffers from stale RV estimates. Mean-reversion correction: `RV_adj = 0.7 × RV_realized + 0.3 × RV_longrun` improves trading returns by 42%. Abnormal turnover (volume/historical avg) is an orthogonal signal — high VRP + high turnover = strongest entry.
**Action**: Replace raw RV with corrected RV in VRP computation. Add SPY abnormal-turnover gate (>1.2x 30-day avg).
**Files**: `src/sibyl/trading/vrp_harvest.py`, `scripts/paper_vrp.py`
**Effort**: ~1.5 hrs

### 1.4 Delta-Hedging P&L Decomposition (Ahmad-Wilmott) [Tier 1]
**Sources**: Wilmott #1, Quant SE #3
**Finding**: `P&L = Σ (σ_imp² - σ_real²) × 0.5 × Γ × S² × δt`. Expected P&L is **path-independent and hedging-frequency-independent**. Variance of P&L is frequency-dependent. Leland result: 1bp transaction cost = ~13bps wider effective vol. Entry criterion: σ_imp - σ_real > 2 × effective_cost_vol.
**Action**: Wire formula into `ImplementationShortfallTracker` and `PnLAttributor` for VRP P&L decomposition. Calibrate min_edge using 13bp/bp cost rule.
**Files**: `src/sibyl/monitoring/implementation_shortfall.py`, `src/sibyl/monitoring/pnl_attributor.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~1.5 hrs

### 1.5 Optimal Hedging Frequency & Whalley-Wilmott Bandwidth [Tier 1]
**Sources**: Wilmott #2, Wilmott #3
**Finding**: Whalley-Wilmott bandwidth: `w = (3cΓ²S / 2a)^(1/3)`. Only rehedge when delta deviation exceeds w. Achieves same risk with 10 rehedges as 25 equal-interval ones. Sepp: optimal Sharpe of hedged vol trade is a humped function of frequency — unique optimum balancing risk reduction vs √f cost scaling.
**Action**: Replace fixed-interval rebalancing in OCaml delta hedger with bandwidth trigger. Add `optimal_hedge_frequency()` to VRP strategy.
**Files**: `src/sibyl/execution/algo_execution.py`, `ocaml/lib/strategy/delta_hedge.ml`
**Effort**: ~3 hrs

### 1.6 GARCH Vol Direction for VRP Timing [Tier 2]
**Sources**: Ernie Chan #14
**Finding**: GARCH predicting directional sign of next-day RV change: 58% accuracy on SPY. Short VXX when GARCH predicts increased RV during positive SPX days. CAGR 78%, Sharpe 1.3.
**Action**: Add GARCH(1,1) binary `vol_will_increase` signal to `VolatilityTracker`. Gate VRP entries.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~3 hrs

### 1.7 Volatility Targeting Overlay (10-15% Annual Vol) [Tier 1]
**Sources**: Quantpedia #3, Alpha Architect #1
**Finding**: Leverage = target_vol / realized_20d_ewma_vol, capped at 2×. Sharpe +0.55 improvement. Implicitly creates momentum (cuts in drawdowns, increases in recoveries). EWMA variant: Sharpe 1.34 vs baseline 0.79.
**Action**: Wire `VolatilityTracker` into `PortfolioOrchestrator` as a vol-target leverage scalar. Target 10-15% annualized portfolio vol.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~1 hr

### 1.8 VRP Stop-Loss Gap Risk on Levered Vol Products [Tier 3]
**Sources**: r/algotrading #15
**Finding**: Stop-loss orders on VIX ETPs (UVIX, SVIX) fill at 30-50% worse than stated level due to gap openings. ML-based vol transition predictors and VIX scaling both failed to improve risk-adjusted performance.
**Action**: Model stop-loss fills at 30-50% slippage in VRP paper trader. Add gap scenario test.
**Files**: `scripts/paper_vrp.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~1 hr

### 1.9 Vol Term Structure Carry Signal [Tier 3]
**Sources**: Elite Trader #11
**Finding**: Carry = (Front - Back) / Time. Steep contango = VRP harvesting more attractive. Bergomi: `ATMvol(t) - ATMvol(t-1) ≈ 1.5 × Skew₁% × (S(t)/S(t-1) - 1)`.
**Action**: Add vol term structure carry as VRP feature. Bergomi skew-spot relationship for `VolatilityTracker`.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~2 hrs

---

## Category 2: Regime Detection

### 2.1 VIX × COR1M Regime Matrix (Character, Not Direction) [Tier 1]
**Sources**: r/algotrading #1
**Finding**: Directional accuracy 25-54% (random); character accuracy 75% weighted avg. VIX × CBOE COR1M matrix: High VIX + low COR = idiosyncratic (directional signals valid 66-71%); High VIX + high COR = systemic panic (directional fails); Low VIX + rising COR = early herding warning. Hurst diverging from VIX/COR precedes transitions by 1-2 days.
**Action**: Add COR1M as feature to `CorrelationRegimeDetector`. Gate regime on VIX×COR1M quadrant. Compute rolling Hurst on BTC/ETH.
**Files**: `src/sibyl/learning/correlation_regime_detector.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~4 hrs

### 2.2 Hurst Exponent Regime Detection [Tier 1]
**Sources**: Ernie Chan #1, r/algotrading #1 (commenter)
**Finding**: H via log-log variance regression (not autocorrelation shortcut). SPY daily H=0.469 (mean-reverting), USO daily H=0.56 (trending). Significant = >2 SDs from 0.5. GLD transitions at 16-32 days.
**Action**: Add `HurstRegimeDetector` to learning module. H<0.45 = mean-reversion, H>0.55 = momentum. Feed into strategy allocation.
**Files**: `src/sibyl/learning/regime_detector.py`, `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~2 hrs

### 2.3 HMM Validation: 13× Better Than Simple Threshold [Tier 1]
**Sources**: Quant SE #5
**Finding**: HMM misidentifies regime 3/200 observations; threshold rule misidentifies 40/200 (13× worse). HMM advantage: models regime persistence via transition matrix; handles short excursions.
**Action**: Validate `HMMRegimeDetector` uses Baum-Welch EM (not disguised threshold). Add comparison test: HMM vs vol-percentile threshold, verify ≤5% misidentification.
**Files**: `src/sibyl/learning/hmm_regime_detector.py`, `src/sibyl/learning/vol_percentile_regime.py`
**Effort**: ~1 hr

### 2.4 GMM 4-Regime Macro Detector [Tier 2]
**Sources**: Alpha Architect #5
**Finding**: GMM on macro signals (HY spreads, inflation, stock-bond correlation, yield curve, vol, GDP) reveals 4 regimes: Growth (equities outperform), Inflation (oil, not equity factors), Precarious (corp bonds, gold), Crisis (Treasuries, gold). Beats ad-hoc thresholds.
**Action**: Add `MacroRegimeDetector` using FRED features from `MacroDataProvider`. Map regime to domain allocation tilts in `PortfolioOrchestrator`.
**Files**: `src/sibyl/learning/regime_detector.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~3 hrs

### 2.5 Crypto RV Ratio Regime (Short/Long RV) [Tier 1]
**Sources**: SSRN #4 (Banerjee 2025)
**Finding**: rv_ratio = rv_5d/rv_30d; norm_momentum = return_5d/rv_5d. Expansion (>1.2 + positive momentum), Neutral, Contraction (<0.8). Strategy-agnostic meta-signal. Stable distributions per regime.
**Action**: Add `rv_regime_signal` feature (2 derived features + integer regime state).
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/regime_execution_tactics.py`
**Effort**: ~1 hr

### 2.6 Inflation Regime Detection (2-Month CPI MoM) [Tier 1]
**Sources**: Quantpedia #4, Seeking Alpha #11
**Finding**: 2 consecutive months positive CPI MoM = UP; 2 negative = DOWN. Gold during UP + positive gold momentum; bonds during DOWN + positive bond momentum. Stock-bond correlation >0.3 over 60d = inflation regime (2022 60/40 failure mode).
**Action**: Add `inflation_regime` from CPI MoM + stock-bond correlation detection. Use as cross-domain signal.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/domains/shared/macro_data_provider.py`
**Effort**: ~1 hr

### 2.7 Credit Spread (HY OAS) as Regime Gate [Tier 2]
**Sources**: Seeking Alpha #6
**Finding**: HY OAS <350bps = risk-on; 350-500bps = caution; >500bps = risk-off/recession. Credit spreads lead equity turns by 2-6 weeks. IG spread <0.75pp above Treasuries = complacency warning.
**Action**: Add `hy_oas_spread_zscore_1yr` to economics features. Create `CreditRegimeDetector` with threshold gates for `RegimeExecutionTactics`.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/trading/regime_execution_tactics.py`
**Effort**: ~4 hrs

### 2.8 HMM for Crypto: 4H Bars + Volume-Weighted Confirmation [Tier 3]
**Sources**: r/algotrading #9, SSRN #8
**Finding**: Hourly HMM too slow for crypto. Use 4H OHLCV + volume-confirmation (require 2-3 bars + volume > 20-bar median). SSRN: asymmetric transition matrices (bull→bear ≠ bear→bull) + OFI (order flow imbalance) as emission variable.
**Action**: Modify `NeuralRegimeDetector` to 4H + volume gate. Add asymmetric transition to HMM.
**Files**: `src/sibyl/learning/neural_regime_detector.py`, `src/sibyl/learning/hmm_regime_detector.py`
**Effort**: ~4 hrs

---

## Category 3: Options & Volatility Surface

### 3.1 SVI/SABR Arbitrage Checks & SLSQP Calibration [Tier 1]
**Sources**: Wilmott #4, Wilmott #8, Quant SE #6, SSRN #7
**Finding**: SABR Hagan formula breaks in wings (negative densities, butterfly arb). SVI butterfly arb check: verify quartic polynomial has no real roots. For crypto: SLSQP with explicit no-arbitrage constraints + bid-ask-spread weighting. SSVI/SVI failing for liquid equity names for 10+ years per Klassen (Wilmott).
**Action**: Add `sabr_arb_check()` + butterfly spread non-negativity check to SVI fitting. Add SVI fit quality diagnostic (MAE across strikes); if MAE > 1 vol point, flag. Replace gradient descent init with matrix-decomposition rough calibration.
**Files**: `ocaml/lib/pricing/vol_surface.ml`, `src/sibyl/domains/crypto/svi_surface.py`
**Effort**: ~4 hrs

### 3.2 Heston Calibration: Little Trap + Rho Instability + Kahl-Jackel Fix [Tier 2]
**Sources**: Wilmott #9, Quant SE #7
**Finding**: Standard Heston 2-integral form has branch cuts causing wrong local minima ("Little Heston Trap"). Fix: Lewis/Attari single-integral form. Rho gradient instability: ∂C/∂ρ much smaller than other params → optimizer pushes ρ to boundary. Fix: pin ρ at -0.65 initially, optimize 4 params, then release. Kahl-Jackel rotation-count algorithm for numerical stability at long maturities.
**Action**: Switch OCaml `heston_pricer.ml` to single-integral form. Add ρ boundary guard. Add Kahl-Jackel branch-cut correction.
**Files**: `ocaml/lib/pricing/heston.ml`, `ocaml/lib/pricing/heston_pricer.ml`
**Effort**: ~4 hrs

### 3.3 Uncertain Volatility Model (Worst-Case Bounds) [Tier 2]
**Sources**: Wilmott #5
**Finding**: When vol bounded in [σ_min, σ_max], BSB equation gives [V_low, V_high]. Width = model risk measure. Use standard options as static hedges to tighten bounds.
**Action**: Add `UncertainVolPricer` for model risk diagnostic. When uncertainty band >5%, flag signal low-confidence. If band spans implied vol, skip VRP trade.
**Files**: New `src/sibyl/domains/crypto/uncertain_vol.py`, `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~4 hrs

### 3.4 Three-Volatility Framework (Hedge Vol Selection) [Tier 2]
**Sources**: Wilmott #6
**Finding**: Three vols: true (unknown), implied (market), hedge (trader's choice). Hedge with implied → locked P&L, high variance. Hedge with model forecast → lower variance, path-dependent. Optimal: diversify across strikes/maturities.
**Action**: Add hedge vol selection to OCaml delta hedger: BS implied (default) vs model vol (EWMA forecast).
**Files**: `ocaml/lib/strategy/delta_hedge.ml`, `ocaml/lib/strategy/vol_arb.ml`
**Effort**: ~4 hrs

### 3.5 Binary Expected Move (BEM) for Event-Driven Pricing [Tier 1]
**Sources**: Elite Trader #3
**Finding**: `BEM = ATM_straddle × 0.6 + First_OTM_strangle × 0.3 + Second_OTM_strangle × 0.1`. Captures event-driven IV spikes better than standard expected move. ATM straddle = MAD (~58% prob), not 1 SD (~68%). VRP signal: when BEM >> realized move, VRP is rich.
**Action**: Add BEM as 6th method in `OptionsImpliedCalculator`. Use for FOMC/CPI event pricing and as VRP entry signal.
**Files**: `src/sibyl/domains/crypto/options_implied.py`, `src/sibyl/domains/economics/model.py`
**Effort**: ~1 hr

### 3.6 Breeden-Litzenberger Option-to-Price Sampling [Tier 2]
**Sources**: Quantocracy #11, Quant SE #8
**Finding**: Model-free risk-neutral PDF: `f_Q(K) = ∂²C/∂K²`. Finite differences: `F_i = 1 + e^(rT) × (C_{i+1} - C_i) / (K_{i+1} - K_i)`. Non-monotonic F_i = arb in option chain. Warning: these are Q-probabilities (risk-neutral), not P-probabilities. BTC: widen ΔK to ~1% of spot to avoid instability.
**Action**: Add as 5th options-implied method. Cross-check with existing methods. Add Q→P bias correction wrapper.
**Files**: `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~1.5 hrs

### 3.7 Implied Skewness as Bottom Predictor [Tier 3]
**Sources**: Seeking Alpha #10
**Finding**: High negative implied skewness (expensive puts vs calls) precedes reversals. Cross-sectional: long most negatively skewed decile. Skewness = 25Δ put IV - 25Δ call IV, normalized by ATM vol.
**Action**: Add `iv_skew_25d` feature to crypto (extract from SVI ρ param) and equities extractors.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/domains/equities/options_signal_generator.py`
**Effort**: ~3 hrs

### 3.8 Options-Implied Correlation Adjustment (Consensus Shrinkage) [Tier 2]
**Sources**: Nuclear Phynance #2
**Finding**: Options-implied methods share common inputs (spot, IV) creating positive error correlation. When methods disagree strongly, consensus should shrink toward 0.5.
**Action**: Add shrinkage to `OptionsImpliedCalculator.implied_prob()`: `consensus = weighted_avg × (1 - shrinkage) + 0.5 × shrinkage`.
**Files**: `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~1 hr

### 3.9 Optimal Covered Call Strike: 0.50σ OTM [Tier 3]
**Sources**: Seeking Alpha #9
**Finding**: 30-year backtest: highest expected return from selling calls at 0.50σ above spot. Much tighter than typical 1-2σ.
**Action**: Add `optimal_strike_sigma=0.50` parameter to OCaml options MM and Python `OptionsSignalGenerator`.
**Files**: `ocaml/lib/strategy/market_maker.ml`, `src/sibyl/domains/equities/options_signal_generator.py`
**Effort**: ~2 hrs

### 3.10 Skew Risk in Delta Hedging (Bergomi-Style) [Tier 2]
**Sources**: Nuclear Phynance #3, Wilmott cross-reference
**Finding**: BS delta ignores skew (sticky-strike vs sticky-delta vs sticky-local-vol debate). For Deribit (BS delta default): add configurable delta convention — BS delta, skew-adjusted, or minimum-variance delta.
**Files**: `ocaml/lib/strategy/delta_hedge.ml`
**Effort**: ~3 hrs

---

## Category 4: Position Sizing & Kelly

### 4.1 Kelly Subaccount Method for Drawdown Control [Tier 1]
**Sources**: Ernie Chan #3
**Finding**: Set aside D% of equity for active trading (subaccount). Apply full Kelly K within it. Overall leverage = K×D. Reset only at new equity high watermarks. Mathematically guarantees max DD ≤ D%. Superior to fractional Kelly.
**Action**: Add `KellySubaccount` wrapper: `size = min(1.0, equity/peak_equity) × D × K`.
**Files**: `src/sibyl/execution/trade_executor.py`, `src/sibyl/risk/drawdown_monitor.py`
**Effort**: ~2 hrs

### 4.2 Prospect-Kelly for Fat-Tailed Returns [Tier 1]
**Sources**: Wilmott #7, Elite Trader #8
**Finding**: For Student-t returns (crypto: ν≈3), optimal Kelly fraction = 40-60% of Gaussian Kelly. Drawdown scales linearly with leverage but recovery scales exponentially. Betting 2× Kelly eliminates 100% of edge.
**Action**: Estimate tail index ν from kurtosis. Scale: `kelly_adj = min(1.0, (ν-2)/ν)` for ν>2. Add non-linear leverage penalty to `kelly_scale()`. Hard cap at half-Kelly.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `src/sibyl/risk/drawdown_predictor.py`
**Effort**: ~2 hrs

### 4.3 Multi-Asset Kelly: Mean-Variance First, Then Kelly for Leverage [Tier 2]
**Sources**: Quant SE #10, SSRN #10
**Finding**: Kelly is optimal leverage for a single strategy, NOT a multi-asset allocator. Correct 2-step: (1) mean-variance/HRP for weights, (2) Kelly for portfolio-level leverage. Multi-asset: direct numerical optimization of log-growth. Warning: overbetting 2× Kelly even briefly → risk of ruin.
**Action**: Confirm `PortfolioOrchestrator` uses 2-step procedure. Add numerical multi-asset Kelly when 3+ simultaneous positions. Cap at 0.25× full Kelly.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~4 hrs

### 4.4 Log Returns for Kelly, Not Arithmetic [Tier 1]
**Sources**: Ernie Chan #4
**Finding**: Continuous Kelly: F = C⁻¹ × M (leverage vector, covariance matrix, mean excess return). Use 500-day lookback. Log returns (ergodicity: maximize log return, not expected wealth). Compound growth = m - s²/2. When data sparse, assume zero correlation.
**Action**: Audit `DirectionalStrategy` and `HybridStrategy` Kelly calculations for log vs arithmetic returns. Verify 500-day lookback.
**Files**: `src/sibyl/trading/directional.py`, `src/sibyl/trading/hybrid.py`
**Effort**: ~1 hr

---

## Category 5: Execution & Microstructure

### 5.1 Avellaneda-Stoikov Lambda Calibration via Fill-Rate Regression [Tier 1]
**Sources**: Quant SE #4
**Finding**: λ(δ) = A·exp(-k·δ). Bucket fills by price distance from mid; fit exponential to inter-arrival times per bucket. Log-linear regression for k and A. Pitfalls: record fill rates not jump rates; fill rates must decrease with δ; k must be positive.
**Action**: Replace static A, k config with calibration routine on last N hours of Kalshi data. Add staleness check (KS test, recalibrate when distribution shifts >20%).
**Files**: `ocaml/lib/strategy/market_maker.ml`, `src/sibyl/trading/avellaneda_stoikov.py`
**Effort**: ~2 hrs

### 5.2 IS Zero Execution Algorithm (-37% Slippage) [Tier 2]
**Sources**: Elite Trader #6
**Finding**: IS Zero reduced slippage 37% vs VWAP in $20B experiment. Dynamically adjusts schedule based on real-time spread width and volatility. For thin prediction market books: slice more when spreads tight, pause when spreads blow out.
**Action**: Add IS-Zero-inspired 3rd mode to `AlgoExecution` (alongside TWAP/VWAP).
**Files**: `src/sibyl/execution/algo_execution.py`
**Effort**: ~3 hrs

### 5.3 Paper Trading Conservative Fill Mode [Tier 1]
**Sources**: r/algotrading #4
**Finding**: Paper limit orders fill at target even without queue depth. Live: price must trade *through* (at least 1 tick beyond). Maker orders can silently convert to takers. Even 2ms latency asymmetry determines arb profitability.
**Action**: Add `conservative_fill_mode` to `PaperMarketClient`: require price trade-through. Add configurable latency simulation (50/200/500ms).
**Files**: `src/sibyl/markets/paper_client.py`, `src/sibyl/config/schema.py`
**Effort**: ~2 hrs

### 5.4 Adverse Selection Detection for Market Making [Tier 2]
**Sources**: Elite Trader #12
**Finding**: Track fill asymmetry (buys vs sells over rolling window). When one side fills 2x+ the other = informed flow → widen spread and shift mid.
**Action**: Wire `AdverseSelectionAnalyzer` output to AS strategy as real-time skew signal.
**Files**: `src/sibyl/trading/avellaneda_stoikov.py`, `src/sibyl/monitoring/adverse_selection.py`
**Effort**: ~2 hrs

### 5.5 Bar Portion Alpha Signal for Market Making [Tier 2]
**Sources**: SSRN #15 (Stoikov 2024)
**Finding**: `BP = (close - open) / (high - low)`, range -1 to +1. By Avellaneda-Stoikov co-author. Reservation price: `r* = s - q·γ·σ²·T + α·BP`.
**Action**: Add BP feature to crypto extractor. Modify AS reservation price to include BP term.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/avellaneda_stoikov.py`
**Effort**: ~2 hrs

### 5.6 PMXT Free Orderbook Data (Kalshi + Polymarket) [Tier 1]
**Sources**: r/algotrading #3
**Finding**: `pip install pmxt` — free historical L2 orderbook snapshots for Polymarket/Kalshi/Limitless. Unified Python interface. Normalizes both sides (Kalshi API only returns bids).
**Action**: Integrate as optional dependency. Backfill LOB features. Improve `MicroArbStrategy` with real spread data.
**Files**: `src/sibyl/exchanges/kalshi/`, `src/sibyl/execution/arb_orchestrator.py`, `pyproject.toml`
**Effort**: ~2 hrs

### 5.7 Smart Rebalancing: Priority-Best Turnover Control [Tier 1]
**Sources**: Alpha Architect #2
**Finding**: Priority-best (trade strongest signals first) beats proportional and priority-worst. Threshold-triggered > calendar-based for high-turnover strategies.
**Action**: When `max_turnover_pct` set, rank pending trades by edge magnitude descending, execute top N only. Switch momentum to threshold-triggered rebalancing.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/signal_ensemble.py`
**Effort**: ~2 hrs

### 5.8 IBKR Decision Price Logging [Tier 3]
**Sources**: r/algotrading #12
**Finding**: Log decision price separately from fill price. Gap = true realized slippage. IBKR paper trading models fees but not fill behavior accurately.
**Action**: Add `decision_price` logging at order creation in `IBKRClient` and `LiveTrader`.
**Files**: `src/sibyl/exchanges/ibkr/client.py`, `src/sibyl/monitoring/implementation_shortfall.py`
**Effort**: ~2 hrs

---

## Category 6: Features & Calendar Signals

### 6.1 IBS Mean Reversion Entry Filter [Tier 1]
**Sources**: Elite Trader #2, r/algotrading #5
**Finding**: IBS = (Close-Low)/(High-Low). Entry: IBS<0.3 AND price < lower band. SPY: 75% win rate, 240 trades, PF 2.02, 7.75% CAGR, only 21% time invested. QQQ: 70.74% win, PF 2.15, 9.18% CAGR.
**Action**: Add `ibs` feature to crypto/equities extractors. Use IBS<0.3 as confirmation filter in `MeanReversionStrategy`.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/mean_reversion.py`
**Effort**: ~1 hr

### 6.2 FOMC Pre-Announcement Drift [Tier 1]
**Sources**: Quantpedia #2, Seeking Alpha #1
**Finding**: 80% of annual equity premium earned in 24 hours before 8 FOMC meetings. Average FOMC-day return 0.2734% (>5× regular days). Annualized 6.19%, max DD -8.74%.
**Action**: Add `hours_to_fomc` continuous feature + binary FOMC window flag. Bias toward equity-linked contracts in [-24h, 0h] window.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/domains/shared/fomc_calendar.py`
**Effort**: ~30 min

### 6.3 BTC Intraday Seasonality (22:00-24:00 UTC + Asia Open) [Tier 1]
**Sources**: Quantpedia #1, Quantocracy #3
**Finding**: BTC 22:00-24:00 UTC: Sharpe 1.58, 33% annualized. Strongest trend-following from Sun 19:00 ET (Monday Asia open), pronounced post-2020. Ensemble trend Sharpe ~1.6 vs buy-hold 0.8.
**Action**: Add `hour_utc_22_to_24` binary + hour-of-week encoding to crypto extractor. Weight trend signals higher during Asia open window.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~1 hr

### 6.4 2Y Treasury Momentum as Economics Feature [Tier 1]
**Sources**: Quantocracy #2
**Finding**: 12M ROC on 2Y Treasury captures Fed policy persistence. Sharpe >0.5 over 35 years. When ROC_12M > 0, Fed easing cycle.
**Action**: Add `tnote_2y_roc_12m` from FRED DGS2. Use as KXFEDDECISION regime signal.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`
**Effort**: ~1 hr

### 6.5 Log-Odds as Prediction Market Invariant [Tier 1]
**Sources**: Quant SE #1
**Finding**: `L_t = ln(p_t / (1-p_t))` is the correct stationary quantity for prediction market prices (prices converge to 0/1 at settlement, breaking stationarity). ΔL_t is the analogue of log-returns for equities.
**Action**: Replace raw `p_t` with `logit(p_t)` in feature extraction for all prediction domains. CUSUM and DriftGate should operate on L_t increments.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/risk/drift_gate.py`, `src/sibyl/monitoring/cusum_detector.py`
**Effort**: ~1 hr

### 6.6 Turn-of-Month Calendar Effect [Tier 2]
**Sources**: Quantpedia #9
**Finding**: Long at close of last trading day → exit close of 3rd day next month. Sharpe 1.04 over 109 years. "All excess market return in 1897-2005 occurred during this 4-day interval."
**Action**: Add `days_to_turn_of_month` feature to equities and crypto extractors. Directional long bias within [-1, +3] window.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~1.5 hrs

### 6.7 BTC Pre-Holiday Drift + Futures Expiry Effect [Tier 2]
**Sources**: Quantpedia #6, Quantpedia #11
**Finding**: Pre-holiday (5-day high filter): CAR 18.74%, Sharpe 0.62. CME BTC futures last Friday expiry: negative D-1, gains on expiry day, best day = first Monday after.
**Action**: Add `days_to_us_holiday` + `btc_at_5d_max` + `days_to_btc_futures_expiry` to crypto extractor.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~2 hrs

### 6.8 Sector Rotation via LEI + HY Spread [Tier 2]
**Sources**: Seeking Alpha #4
**Finding**: LEI YoY + 3-month momentum: 17% annual since 1991. Business cycle → sector mapping: Early expansion (Financials, Materials), Mid (Technology, Energy), Late (Staples, Healthcare), Contraction (Staples, Utilities).
**Action**: Add LEI YoY + HY OAS + inferred cycle phase to `EconomicsFeatureExtractor`. Map to sector weights via `CrossDomainSignalProvider`.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/domains/shared/cross_domain_signal_provider.py`
**Effort**: ~4 hrs

### 6.9 PEAD (Post-Earnings Announcement Drift) [Tier 2]
**Sources**: Seeking Alpha #5
**Finding**: 35.3% gross annual for small-cap stocks with >50% earnings surprise and <4 analyst coverage. Drift strongest in first 4 weeks post-announcement.
**Action**: Add `earnings_surprise_magnitude`, `analyst_coverage_count`, `days_since_earnings` to equities extractor.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/domains/equities/data/fmp_fetcher.py`
**Effort**: ~6 hrs

### 6.10 Cross-Asset Stress Reversal [Tier 2]
**Sources**: Quantpedia #10
**Finding**: When 2+ risk-on assets decline simultaneously or IEF rises + SPY falls, enter long. 1-day hold. Best composite: Sharpe 0.81, win rate 53.72%.
**Action**: Add `cross_asset_stress_flag` using SPY/GLD/IEF daily returns as entry signal for `MeanReversionStrategy`.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/mean_reversion.py`
**Effort**: ~2 hrs

### 6.11 Seasonal Equity Patterns (Nov-Apr + Monthly) [Tier 3]
**Sources**: Seeking Alpha #12
**Finding**: Nov-Apr: 9.2% CAGR vs 5.5% full-year buy-hold. BTC: Oct and Jul strongest. 319 years of evidence.
**Action**: Add `is_nov_apr_window`, `month_seasonal_return_hist_mean`. Reduce equity allocation 20-30% in May-Oct.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~2 hrs

### 6.12 Calendar Anomaly Composite (7 Effects) [Tier 3]
**Sources**: Quantpedia #14
**Finding**: FOMC + Turn-of-Month + Option-Expiry + Pre-Holiday + Tax Day + Payday + Pre-ECB. Near-zero inter-correlations. Value emerges only from combination.
**Action**: Add calendar overlay module applying directional tilts during active windows.
**Files**: New `src/sibyl/trading/calendar_overlay.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~4 hrs

### 6.13 Market Price of Risk from Yield Curve [Tier 3]
**Sources**: Wilmott #11
**Finding**: MPR estimated from Nelson-Siegel decomposition. Time-varying, correlates with fear/greed. When MPR spikes, term premium high → increase Fed cut probability.
**Action**: Extract implied MPR from DGS2/DGS10/DGS30. Add as economics feature.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`
**Effort**: ~2 hrs

---

## Category 7: Portfolio & Allocation

### 7.1 CEM Allocator (Cross-Entropy Method) [Tier 1]
**Sources**: Quantocracy #4
**Finding**: CEM (344 params, single linear layer) beats PPO for portfolio allocation. Sharpe 1.02 vs equal-weight 0.78. "Substantially more stable than gradient-based methods." Diagnostic: train/val Sharpe >2.5× = overfit.
**Action**: Add `CEMAllocator` (~30 lines numpy). Complement or replace `PPOStrategyTuner`.
**Files**: New `src/sibyl/trading/cem_allocator.py`
**Effort**: ~2 hrs

### 7.2 IV-Enhanced Covariance Matrix (HAR-X Model) [Tier 2]
**Sources**: Elite Trader #5
**Finding**: Replace diagonal of historical covariance with implied vols: extract correlation C from historical, create diagonal D from IVs, reconstruct NCV = D×C×D. Better: HAR-X model (RV_daily, RV_weekly, RV_monthly + IV).
**Action**: Add IV-enhanced covariance to `HRPAllocator` and `EntropyPoolingAllocator`. HAR-X for `VolatilityTracker`.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/trading/entropy_pool.py`
**Effort**: ~3 hrs

### 7.3 HRP Improvements: HERC + RA-HRP + Tail-Dependence Clustering [Tier 2]
**Sources**: Quant SE #9, SSRN #9, Quantpedia #15
**Finding**: Standard HRP bisection ignores actual cluster boundaries. HERC recurses into actual clusters. RA-HRP (Schur decomposition return-tilt): Sharpe 1.336 vs 1.270 (+5.31% annual excess). LTDC-based clustering: max DD -1.20% vs -1.44% for min-variance. Ledoit-Wolf shrinkage for small samples (QSE #12).
**Action**: Add HERC option, RA-HRP return-tilt, LTDC distance metric, and Ledoit-Wolf shrinkage to `HRPAllocator`. Benchmark against naive HRP.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~6 hrs (combined)

### 7.4 Marchenko-Pastur Denoising in HRP [Tier 2]
**Sources**: Quant SE #13
**Finding**: Eigenvalues below λ+ = σ²(1+√(N/T))² are noise. HRP clustering should use denoised covariance. Threshold must be recomputed each call.
**Action**: Wire `MarchenkoPasturDenoising` (already exists) into HRP correlation distance matrix.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/learning/covariance_denoising.py`
**Effort**: ~1 hr

### 7.5 Spread Momentum for Cross-Domain Allocation [Tier 3]
**Sources**: Quantocracy #9
**Finding**: 12-24M ROC on spread between asset classes as allocation signal. 56-year evidence. SMA 24M smoothest equity curves.
**Action**: Add pairwise ROC(12M) across domains for rotation tilts.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~2 hrs

### 7.6 Factor Momentum: Rotate Across Domains by Recent Performance [Tier 2]
**Sources**: Alpha Architect #11, Seeking Alpha #8
**Finding**: Factor-level momentum (overweight recent top-performing factors) generates alpha above individual stock momentum. 3-month factor momentum outperforms 6-month. Factor discount × momentum is the best timing signal.
**Action**: Track rolling 12M return per domain signal. Allocate more to domains with accurate recent signals (momentum-weighted Thompson sampling).
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/thompson_selector.py`
**Effort**: ~3 hrs

### 7.7 Multi-Strategy Correlation Monitor (Max |0.4|) [Tier 2]
**Sources**: r/algotrading #10
**Finding**: Primary value of multi-strategy = drawdown reduction. Keep pairwise strategy correlation <|0.4|. Strategy matching SPY with 33% less DD is genuinely valuable for leveraged accounts.
**Action**: Compute and log pairwise strategy correlations after each reallocation. Warn if any pair >0.4.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/monitoring/ops_dashboard.py`
**Effort**: ~2 hrs

### 7.8 Dispersion Trading as Cross-Domain Risk Signal [Tier 3]
**Sources**: Elite Trader #7
**Finding**: Index vol systematically overpriced vs single-stock. When implied correlation spikes → dispersion shrinks → risk-off. SPX implied correlation via CBOE COR index.
**Action**: Track SPX implied correlation as cross-domain risk signal. Spike → reduce all allocations.
**Files**: `src/sibyl/domains/shared/cross_domain_signal_provider.py`
**Effort**: ~3 hrs

---

## Category 8: Calibration, Validation & Anti-Overfitting

### 8.1 Backtest-to-Live Sharpe Decay: 73% Median [Tier 1]
**Sources**: Alpha Architect #4, Alpha Architect #13
**Finding**: 215 alternative beta strategies: median backtest SR 1.20 → live SR 0.31 (73% decay). Complexity compounds: most complex lose >30pp more. Factor robustness 5-criteria: persistent, pervasive, robust, implementable, theoretically grounded.
**Action**: Create `research/factor_robustness_checklist.md`. Add `backtest_vs_live_sr_ratio` metric to `InterventionTracker`. Alert if live SR < 0.5× backtest.
**Files**: `src/sibyl/supervisor/intervention_tracker.py`, research schema
**Effort**: ~2 hrs

### 8.2 Parameter Plateau Test + Reversed Time Series + Permutation Tests [Tier 1]
**Sources**: Elite Trader #9, r/algotrading #6
**Finding**: Profitable params should form a plateau (wide range of similar results), not isolated peak. Perturb ±10-20%: if >20% Sharpe drop, overfit. Reversed time series: results should be materially worse. Shuffled trade order: equity curve should converge near zero. Look-ahead bias: perturb features at time k, results should match pre-k.
**Action**: Add `BacktestValidator` module with reversed time series, shuffled trade order, and parameter sensitivity sweeps. Add `parameter_plateau_score` (Laplacian of Sharpe over parameter grid).
**Files**: `src/sibyl/backtesting/`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~4 hrs

### 8.3 Walk-Forward Window Sizing & Trade Count Anti-Correlation [Tier 1]
**Sources**: Elite Trader #10, r/algotrading #8
**Finding**: OOS window ≥ retraining window. For crypto (1h, 60-day halflife): OOS ≥ 60 days. WFA efficiency = OOS Sharpe / IS Sharpe; <0.5 flags concern. If performance inversely correlates with trade count across windows, the strategy is overfit to volume/regime filters.
**Action**: Audit trainer WFA. Add `spearman_corr(oos_trade_count, oos_sharpe)` diagnostic. If <-0.3, emit warning.
**Files**: `src/sibyl/backtesting/multi_domain_backtest.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~2 hrs

### 8.4 Point-in-Time FRED Data (ALFRED Vintage API) [Tier 2]
**Sources**: Quantocracy #5
**Finding**: Revised FRED data creates hindsight false positives and false negatives. Average IP revision = ~60% of actual growth rate. CPI may be robust (low revisions).
**Action**: Switch economics FRED fetcher to ALFRED vintage API. Store vintage parquets. Retrain.
**Files**: `src/sibyl/domains/economics/data/fred_fetcher.py`
**Effort**: ~4 hrs

### 8.5 Cluster-Based Feature Selection (cMDA) [Tier 1]
**Sources**: Ernie Chan #7
**Finding**: Standard MDA/SHAP unstable across random seeds. cMDA: hierarchical clustering → permute cluster block → measure AUC drop. S&P 500: cMDA AUC 0.779 vs MDA 0.716 vs Full 0.467. Rankings "almost never change" under 100 seeds.
**Action**: Add `ClusterMDASelector` using sklearn `AgglomerativeClustering`. Apply to crypto v15 (129 features).
**Files**: `src/sibyl/learning/feature_selector.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~4 hrs

### 8.6 Calibration Beats Accuracy for Model Selection [Tier 1]
**Sources**: SSRN #5 (Walsh & Joshi 2024)
**Finding**: Selecting models by Brier score / ECE produces better betting profits than selecting by accuracy. Betting P&L is a proper scoring rule rewarding calibration.
**Action**: Change sports trainers' model selection from accuracy/AUC to Brier score. Add ECE metric.
**Files**: `src/sibyl/domains/nfl/trainer.py`, `src/sibyl/domains/mlb/trainer.py`, `src/sibyl/domains/nhl/trainer.py`
**Effort**: ~1 hr

### 8.7 Non-Standard Errors: Robustness Grid [Tier 2]
**Sources**: Alpha Architect #8
**Finding**: 164 teams, identical data → enormous result dispersion from researcher choices. Feature only graduates if IC > 0.02 in >75% of specification grid.
**Action**: Add `--robustness-grid` flag to trainers: sweep lookback ±25%, winsorization {1%, 2.5%, 5%}, universe filters.
**Files**: `src/sibyl/domains/equities/trainer.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~4 hrs

### 8.8 Bonferroni-Corrected Feature Pre-Screening [Tier 2]
**Sources**: r/algotrading #11
**Finding**: Univariate significance per feature, then Bonferroni correction (p < 0.05/N). Features must also show consistent directional predictiveness across time periods.
**Action**: Add Bonferroni pre-screening step before Boruta/Consensus selector. Compute MFE distribution as profit target diagnostic.
**Files**: `src/sibyl/domains/crypto/trainer.py`, `src/sibyl/learning/consensus_feature_selector.py`
**Effort**: ~3 hrs

### 8.9 BIC Stepwise Selection [Tier 3]
**Sources**: Ernie Chan #13
**Finding**: BIC selected 2 of 27 features → 19.1% CAGR (+30% over full model). Aggressive pruning outperforms ensemble selection for small-data regimes.
**Action**: Add BIC-based stepwise for economics (57 features, ~20 events) and equities (123 features).
**Files**: `src/sibyl/learning/feature_selector.py`
**Effort**: ~3 hrs

---

## Category 9: LLM & Sentiment

### 9.1 Base-Rate Anchoring in LLM Prompts [Tier 1]
**Sources**: Quantocracy #1
**Finding**: Adding "~80% of financial headlines are NEUTRAL" + 8 enumerated neutral categories to prompts dramatically reduces false positives. Claude Hybrid achieves symmetric +1.26%/-1.26% next-day return spread.
**Action**: Add base-rate anchoring to `ClaudeNewsAnalyzer` and `NarrativeRegimeDetector` prompts.
**Files**: `src/sibyl/domains/crypto/llm_signals.py`
**Effort**: ~30 min

### 9.2 FOMC RoBERTa-Large NLP Upgrade [Tier 2]
**Sources**: Quantpedia #7
**Finding**: `gtfintechlab/FOMC-RoBERTa` outperforms keyword scoring by wide margin. Excess return 163.4% above buy-hold (2011-2022). Public model on HuggingFace.
**Action**: Replace keyword-based `FOMCMinutesAnalyzer` with RoBERTa per-sentence scoring.
**Files**: `src/sibyl/domains/shared/fomc_calendar.py`, new `src/sibyl/domains/economics/fomc_sentiment.py`
**Effort**: ~3 hrs

### 9.3 Hybrid LLM Sentiment Pipeline (Cost Reduction) [Tier 3]
**Sources**: Quantocracy #10
**Finding**: FinBERT/local model triage → Claude escalation for non-neutral cuts API costs 65-88%. Structural ambiguity indicators trigger LLM regardless of classifier confidence.
**Action**: Add local model tier before Claude. Gemma3:4b via Ollama as fallback.
**Files**: `src/sibyl/domains/crypto/llm_signals.py`
**Effort**: ~4 hrs

### 9.4 Jaccard News Deduplication [Tier 2]
**Sources**: r/algotrading #13
**Finding**: Single event triggers 8+ reports in 2 minutes. Jaccard similarity on core nouns (>0.65 threshold, 10-min rolling cache) in ~40ms eliminates duplicates. GPT-4 added 4s latency and hallucinated.
**Action**: Add Jaccard dedup pre-filter to `ClaudeNewsAnalyzer`. Skip Claude API if event matches cached analysis.
**Files**: `src/sibyl/domains/crypto/llm_signals.py`, `src/sibyl/domains/equities/claude_analyst.py`
**Effort**: ~2 hrs

---

## Category 10: Prediction Market-Specific

### 10.1 Kalshi Favorite-Longshot Bias [Tier 1]
**Sources**: SSRN #1, Quantpedia #13
**Finding**: Contracts <10¢ lose >60% of invested capital. Contracts >50¢ earn small but significant positive returns. Bias weakens approaching close. Polymarket: NO general longshot bias, but systematic YES/default overtrade bias (SSRN #14).
**Action**: Add longshot-bias haircut: contracts <15¢ apply -0.15 to model probability before Kelly. Prefer Maker-side on sub-50¢ contracts. For Polymarket YES >55¢, apply -3¢ correction.
**Files**: `src/sibyl/risk/risk_manager.py`, `src/sibyl/exchanges/polymarket/scanner.py`
**Effort**: ~1 hr

### 10.2 Polymarket Price Discovery Leads Kalshi [Tier 2]
**Sources**: SSRN #6
**Finding**: Polymarket has higher Hasbrouck information share, especially with higher liquidity. 5-8¢ typical disparity. Both converge near expiry. Wash trading up to 60% of Polymarket volume.
**Action**: Use Polymarket mid-price as Bayesian prior for "true" probability. Widen arb threshold to >6¢ net. Add time-to-close decay weight. Treat Polymarket volume with skepticism.
**Files**: `src/sibyl/execution/arb_orchestrator.py`, `src/sibyl/domains/shared/cross_domain_signal_provider.py`
**Effort**: ~3 hrs

### 10.3 Kalshi as High-Frequency Macro Benchmark [Tier 1]
**Sources**: SSRN #2 (Fed economists, 2026)
**Finding**: Kalshi outperforms Bloomberg survey consensus for near-term Fed policy. Full distribution of contract prices carries incremental information vs point estimates. Markets react within minutes to macro releases.
**Action**: Convert Kalshi FOMC prices to implied probability distributions (distribution entropy + skewness as features). Track Kalshi update latency vs strategy signal latency.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, `src/sibyl/domains/economics/fetchers/fedwatch.py`
**Effort**: ~2 hrs

### 10.4 Prediction Market Text Baseline Model [Tier 3]
**Sources**: r/algotrading #7
**Finding**: TF-IDF on ~90K Polymarket questions: 80% accuracy. Pure text signal. Capital opportunity cost: true edge must exceed risk-free rate × lock-up period.
**Action**: Add `TextBaselineModel` as economics Dirichlet expert. Wire capital opportunity cost into `ExpiryGammaScaler`.
**Files**: `src/sibyl/domains/economics/model.py`, `src/sibyl/risk/expiry_gamma_scaler.py`
**Effort**: ~6 hrs

---

## Category 11: Signal Combination & Meta-Learning

### 11.1 Meta-Labeling: ML Filters Existing Edge, Not Generates Signals [Tier 1]
**Sources**: Ernie Chan #8, r/algotrading #2
**Finding**: Secondary ML classifier on primary signal's win/loss outcome. Binary: if P(profit) > 0.5, trade; else skip. Results: Sharpe 0.88→1.29 (+47%), max DD -3.5%→-1.9%. Use XGBoost/LightGBM, not deep learning. Need 5000+ labeled trades.
**Action**: Wire `MetaLabeler` into `TradeExecutor` as optional pre-execution filter. Train `CorrectiveAIFilter` on {vix, spy_return, regime, edge, spread_percentile} → trade_profitable.
**Files**: `src/sibyl/learning/meta_labeler.py`, `src/sibyl/execution/trade_executor.py`
**Effort**: ~5 hrs

### 11.2 CPO: Conditional Parameter Optimization via ML [Tier 2]
**Sources**: Ernie Chan #6
**Finding**: XGBoost on (regime features × parameter grid → forward Sharpe). Crypto CPO vs Markowitz: Sharpe 1.00 vs 0.26 (3.8×). More sample-efficient than RL.
**Action**: Add `ConditionalParameterOptimizer`. Train XGBoost on `MacroDataProvider` features × parameter grid → 7-day forward Sharpe.
**Files**: New `src/sibyl/trading/cpo.py`
**Effort**: ~6 hrs

### 11.3 NNLS with Sign Constraints for Macro Signals [Tier 2]
**Sources**: Quantocracy #7
**Finding**: NNLS with theoretical sign constraints: +0.2 Sharpe, +0.3 Sortino over unconstrained regression. Feature selection > model selection.
**Action**: Switch economics signal combination to `scipy.optimize.nnls` with sign constraints.
**Files**: `src/sibyl/domains/economics/model.py`
**Effort**: ~3 hrs

### 11.4 AR+GARCH Simulation for Anti-Overfit Parameter Optimization [Tier 3]
**Sources**: Ernie Chan #9
**Finding**: Fit AR(1)+GARCH(1,1), generate 1000 simulated paths, optimize across all, select modal optimal parameter. Replaces walk-forward for sparse trade histories.
**Action**: Add simulation-based optimizer for mean-reversion/VRP strategies.
**Files**: New `src/sibyl/trading/garch_param_optimizer.py`
**Effort**: ~5 hrs

### 11.5 Entropy Pooling as Bayesian View Blending [Tier 3]
**Sources**: Quant SE #15
**Finding**: Entropy Pooling works with any prior (not just Gaussian), handles non-linear views, produces full posterior. Prediction market prices are natural views.
**Action**: Validate `EntropyPoolingAllocator` incorporates market prices as views. Add test: model 60% + market 55% → posterior probability.
**Files**: `src/sibyl/trading/entropy_pooling.py`, `src/sibyl/trading/directional.py`
**Effort**: ~3 hrs

---

## Category 12: Deep Learning & Model Architecture

### 12.1 EGARCH for Asymmetric Vol Tracking [Tier 2]
**Sources**: Quantocracy #6
**Finding**: BTC γ=-0.0383 (downside asymmetry), SPY γ=-0.1654. EGARCH AIC beats GARCH for SPY (107.8 delta) and BTC (15.7 delta). Vol half-lives: TLT 38d > GLD 27d > BTC 24d > SPY 23d.
**Action**: Add EGARCH to `VolatilityTracker`. Use asymmetric vol for Kelly scaling. Vol half-lives inform VRP exit.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `pyproject.toml`
**Effort**: ~3 hrs

### 12.2 Deep Hedging with IV Surface Feedback [Tier 3]
**Sources**: SSRN #11
**Finding**: Deep hedging + full IV surface input outperforms delta hedging especially with transaction costs. Encode IV as [atm_vol_1w, atm_vol_1m, atm_vol_3m, skew_1m, term_slope].
**Action**: Add IV surface as 5-dim state augmentation to `DeepHedgeTrainer` and OCaml deep hedger.
**Files**: `src/sibyl/domains/crypto/deep_hedge_trainer.py`, `ocaml/lib/strategy/deep_hedger.ml`
**Effort**: ~5 hrs

### 12.3 Kronos Foundation Model as Ensemble Expert [Tier 3]
**Sources**: Quantocracy #12
**Finding**: Kronos-Base (102M params, open-source) uses BSQ tokenization of OHLCVA bars. 93% IC improvement over best TSFM. Pre-trained on 12B+ K-lines. HuggingFace: `NeoQuasar/Kronos-base`.
**Action**: Add `KronosExpert` to DirichletStacker. Fine-tune on crypto.
**Files**: New `src/sibyl/domains/crypto/kronos_expert.py`
**Effort**: ~8 hrs

### 12.4 qlikeHAR: QLIKE Loss for Realized Volatility Forecasting [Tier 3]
**Sources**: SSRN #13
**Finding**: QLIKE loss (scale-invariant, penalizes under-prediction) produces better RV forecasts than OLS/MSE. Largest improvement at longer horizons (5-22 day).
**Action**: Add HAR-QLIKE forecasted vol as crypto feature: `har_rv_forecast` = α + β₁×RV_1d + β₂×RV_5d/5 + β₃×RV_22d/22.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~3 hrs

---

## Category 13: Mean Reversion & Stat Arb

### 13.1 Cointegration Half-Life as Lookback — Iterative Convergence [Tier 1]
**Sources**: Ernie Chan #5
**Finding**: Set lookback = half-life of mean reversion, iterate to convergence (2-3 iterations). Use Johansen (not Engle-Granger) to avoid order-dependence. When pair breaks: expand to triplets.
**Action**: Replace fixed lookback in `StatArbStrategy` with iterative half-life procedure. Add cointegration monitor.
**Files**: `src/sibyl/trading/stat_arb.py`, `src/sibyl/monitoring/signal_correlation_monitor.py`
**Effort**: ~2 hrs

### 13.2 Stop Losses on Mean-Reversion: Loose Insurance [Tier 2]
**Sources**: Ernie Chan #12
**Finding**: Intraday stop only — prevents single-day catastrophe without affecting multi-day dynamics. Set at 2-3× daily volatility of spread.
**Action**: Add `intraday_stop_multiplier=3.0` parameter to `MeanReversionStrategy` and `StatArbStrategy`.
**Files**: `src/sibyl/trading/mean_reversion.py`, `src/sibyl/trading/stat_arb.py`
**Effort**: ~3 hrs

### 13.3 Log vs Raw Price Cointegration [Tier 3]
**Sources**: Ernie Chan #11
**Finding**: Log-price spread captures growth rate mean-reversion; requires daily rebalancing. Raw price spread needs no rebalancing but may diverge long-term. Test both; pick lower p-value.
**Action**: Add `cointegration_mode: Literal["price", "log_price", "auto"]` to stat arb.
**Files**: `src/sibyl/trading/stat_arb.py`
**Effort**: ~3 hrs

### 13.4 Niche Alternative ETF N-Day Reversal (Sharpe 1.81) [Tier 2]
**Sources**: Quantpedia #8
**Finding**: Short at N=5 day max, long at min, hold 1 day. ETFs: DBMF, MNA, PBP. Sharpe 1.81, CAR 19.37%.
**Action**: Add `altETF_at_5d_max` / `altETF_at_5d_min` flags to equities extractor. Wire to `MeanReversionStrategy`.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`, `src/sibyl/trading/mean_reversion.py`
**Effort**: ~2 hrs

---

## Category 14: Equities-Specific

### 14.1 GP/A Quality Factor + EBIT/TEV Value Metric [Tier 1]
**Sources**: Alpha Architect #7, Alpha Architect #10
**Finding**: GP/A = (Revenue-COGS)/Total Assets has equal predictive power to book-to-market. EBIT/TEV is capital-structure neutral, outperforms P/E and B/M. Intangible-adjusted GP/A even stronger for tech.
**Action**: Add `gross_profit_to_assets`, `gpoa_change_1y`, `ebit_to_tev`, `ebitda_to_ev` to equities extractor using existing FMP data.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`
**Effort**: ~2 hrs

### 14.2 Value × Momentum Intersectional Score [Tier 2]
**Sources**: Alpha Architect #6
**Finding**: Intersectional (stocks ranked well on both factors simultaneously) outperforms combination (blend separate portfolios). Negative value-momentum correlation (-0.60 US) means intersection selects most mispriced + recovering stocks.
**Action**: Add `intersectional_score = z_score(value_rank) × z_score(momentum_rank)` as compound feature.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`
**Effort**: ~1 hr

### 14.3 Momentum Crash Protection: Near-52-Week-High Filter [Tier 2]
**Sources**: Alpha Architect #3
**Finding**: Momentum crashes driven by shorts near 52-week high. Near-high-neutral: min return -69.3% → -26.87%, skewness -1.73 → +0.48, Sharpe +50%.
**Action**: Add `near_52w_high = price / max(close, 252 bars)`. Neutralize momentum ranking by near-high quintile.
**Files**: `src/sibyl/domains/equities/feature_extractor.py`
**Effort**: ~1.5 hrs

### 14.4 Momentum Speed Mixing: Intermediate (3-6M) Outperforms [Tier 2]
**Sources**: Alpha Architect #9
**Finding**: Blend 1M and 12M momentum. Dynamic: longer lookback in Bull/low-vol, shorter in Correction/high-vol. Slow signal better in low-vol; fast in high-vol.
**Action**: Add `momentum_blend = 0.5 × z_score(ret_3m) + 0.5 × z_score(ret_12m_skip_1m)`. Regime-conditional lookback.
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`, `src/sibyl/trading/directional.py`
**Effort**: ~2 hrs

### 14.5 XGBoost Quintile Classification Mode [Tier 3]
**Sources**: Alpha Architect #12
**Finding**: 5-class quintile bucketing acts as regularization. Classification → expected quintile as signal. Ensemble (LR+RF+XGB) ~85.9% accuracy.
**Action**: Add `--quintile-mode` flag to trainers: multi-class XGBoost with `multi:softprob`.
**Files**: `src/sibyl/domains/equities/trainer.py`, `src/sibyl/domains/crypto/trainer.py`
**Effort**: ~4 hrs

### 14.6 Index Rebalancing Exploitation [Tier 3]
**Sources**: Alpha Architect #15
**Finding**: Front-run reconstitution events (Russell, S&P 500) 4-8 weeks ahead. Index addition → abnormal returns.
**Action**: Add `IndexReconstitutionScanner` monitoring Russell band thresholds.
**Files**: `src/sibyl/domains/equities/scanner.py`
**Effort**: ~4 hrs

---

## Category 15: Miscellaneous

### 15.1 Volume Bars for Crypto Features [Tier 2]
**Sources**: Ernie Chan #10
**Finding**: Dollar bars produce more normally distributed returns. Add SCOF (order flow autocorrelation) and Dollar Speed features. Metalabeling improvement: Sharpe 3.1→5.6.
**Action**: Add SCOF + DollarSpeed features from existing bar aggregator.
**Files**: `src/sibyl/domains/crypto/data/bar_aggregators.py`, `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~4 hrs

### 15.2 Cross-Gamma Risk in Multi-Asset Derivatives [Tier 3]
**Sources**: Nuclear Phynance #1
**Finding**: Cross-gamma (∂²V/∂S₁∂S₂) is non-hedgeable via single-asset delta hedging. Amplifies losses in correlated selloffs.
**Action**: Add `cross_gamma_exposure()` diagnostic to `PortfolioOrchestrator`.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~2 hrs

### 15.3 Primary Exchange Close Prices for Backtesting [Tier 3]
**Sources**: Ernie Chan #15
**Finding**: Consolidated prices create phantom cointegration. Thinly-traded ETF closing at 3:55 PM paired with liquid ETF at 4:00 PM = 5 min false deviation.
**Action**: Flag pairs with different exchange sources in `DataQualityMonitor`. Deduct half-spread from stat arb backtest PnL.
**Files**: `src/sibyl/monitoring/data_quality_monitor.py`
**Effort**: ~2 hrs

### 15.4 Trading Time vs Calendar Time [Tier 3]
**Sources**: Wilmott #14
**Finding**: Options should use 252 trading days/year, not 365. Affects all options-implied probability calculations.
**Action**: Audit `OptionsImpliedCalculator` — verify days_to_expiry uses trading days.
**Files**: `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~30 min

### 15.5 AAD for Greeks (Future) [Tier 4]
**Sources**: Wilmott #10
**Finding**: Adjoint AD computes ALL Greeks in single backward pass at <4× forward cost. ~25× faster than finite-difference for 50+ risk factors.
**Action**: Future OCaml integration when vol arb book grows.
**Files**: Future: `ocaml/lib/pricing/aad.ml`
**Effort**: ~8 hrs

---

## Implementation Priority Matrix

### Quick Wins (< 2 hrs each, high impact)
| # | Item | Category | Effort |
|---|------|----------|--------|
| 1 | Base-rate anchoring in LLM prompts | 9.1 | 30 min |
| 2 | FOMC pre-drift feature | 6.2 | 30 min |
| 3 | Trading time vs calendar time audit | 15.4 | 30 min |
| 4 | IBS mean reversion filter | 6.1 | 1 hr |
| 5 | 2Y Treasury momentum | 6.4 | 1 hr |
| 6 | Log-odds invariant for prediction markets | 6.5 | 1 hr |
| 7 | BEM event-driven pricing | 3.5 | 1 hr |
| 8 | Inflation regime (2-month CPI MoM) | 2.6 | 1 hr |
| 9 | BTC intraday seasonality | 6.3 | 1 hr |
| 10 | Vol targeting overlay | 1.7 | 1 hr |
| 11 | Calibration beats accuracy (sports) | 8.6 | 1 hr |
| 12 | Log returns for Kelly audit | 4.4 | 1 hr |
| 13 | HMM validation test | 2.3 | 1 hr |
| 14 | Correlation-adjusted consensus | 3.8 | 1 hr |
| 15 | Crypto RV ratio regime | 2.5 | 1 hr |
| 16 | Kalshi longshot bias correction | 10.1 | 1 hr |
| 17 | VRP sign convention audit | 1.2 | 1.5 hr |
| 18 | VRP mean-reversion correction | 1.3 | 1.5 hr |
| 19 | B-L option sampling | 3.6 | 1.5 hr |
| 20 | Turn-of-month effect | 6.6 | 1.5 hr |

### High-Impact Medium Effort (2-4 hrs each)
| # | Item | Category | Effort |
|---|------|----------|--------|
| 21 | VRP regime conditioning + IVTS gate | 1.1 | 2 hrs |
| 22 | Hurst exponent regime | 2.2 | 2 hrs |
| 23 | Kelly subaccount method | 4.1 | 2 hrs |
| 24 | Prospect-Kelly fat tail | 4.2 | 2 hrs |
| 25 | AS lambda calibration | 5.1 | 2 hrs |
| 26 | Paper trading conservative fills | 5.3 | 2 hrs |
| 27 | PMXT orderbook data | 5.6 | 2 hrs |
| 28 | Smart rebalancing priority-best | 5.7 | 2 hrs |
| 29 | Jaccard news dedup | 9.4 | 2 hrs |
| 30 | Cointegration half-life iteration | 13.1 | 2 hrs |
| 31 | GP/A + EBIT/TEV value metrics | 14.1 | 2 hrs |
| 32 | Backtest SR decay tracking | 8.1 | 2 hrs |
| 33 | WFA window sizing + trade count diagnostic | 8.3 | 2 hrs |
| 34 | CEM allocator | 7.1 | 2 hrs |
| 35 | Kalshi macro benchmark features | 10.3 | 2 hrs |
| 36 | Whalley-Wilmott bandwidth | 1.5 | 3 hrs |
| 37 | GARCH vol direction signal | 1.6 | 3 hrs |
| 38 | FOMC RoBERTa NLP | 9.2 | 3 hrs |
| 39 | GMM 4-regime macro | 2.4 | 3 hrs |
| 40 | Meta-labeling execution filter | 11.1 | 3-5 hrs |

### Total estimated effort: ~200 hrs for all items

---

## Cross-Reference: Items by Sibyl Module

| Module | Item Numbers |
|--------|-------------|
| `vrp_harvest.py` | 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9 |
| `volatility_tracker.py` | 1.6, 1.7, 4.2, 4.4, 12.1 |
| `regime_detector.py` | 2.1, 2.2, 2.3, 2.4, 2.8 |
| `regime_execution_tactics.py` | 2.5, 2.7, 6.8 |
| `options_implied.py` | 3.5, 3.6, 3.8, 15.4 |
| `svi_surface.py` | 3.1, 3.7 |
| `heston.ml` / `heston_pricer.ml` | 3.2 |
| `delta_hedge.ml` | 1.5, 3.4, 3.10 |
| `trade_executor.py` | 4.1, 11.1 |
| `drawdown_predictor.py` | 4.2 |
| `portfolio_orchestrator.py` | 1.7, 5.7, 6.8, 6.11, 6.12, 7.3, 7.5, 7.6, 7.7, 15.2 |
| `hrp_allocator.py` | 7.2, 7.3, 7.4 |
| `algo_execution.py` | 1.5, 5.2 |
| `avellaneda_stoikov.py` | 5.1, 5.4, 5.5 |
| `paper_client.py` | 5.3 |
| `arb_orchestrator.py` | 5.6, 10.2 |
| `crypto/feature_extractor.py` | 2.2, 2.5, 6.1, 6.3, 6.5, 6.6, 6.7, 6.10, 14.4, 15.1 |
| `economics/feature_extractor.py` | 2.6, 6.2, 6.4, 6.8, 6.13, 10.3 |
| `equities/feature_extractor.py` | 6.9, 6.11, 14.1, 14.2, 14.3 |
| `llm_signals.py` | 9.1, 9.3, 9.4 |
| `crypto/trainer.py` | 8.2, 8.5, 8.7, 8.8 |
| `nfl/trainer.py` | 8.6 |
| `stat_arb.py` | 13.1, 13.2, 13.3 |
| `mean_reversion.py` | 6.1, 6.10, 13.2, 13.4 |
| `learning/feature_selector.py` | 8.5, 8.8, 8.9 |
| `meta_labeler.py` | 11.1 |
| `intervention_tracker.py` | 8.1 |
| `multi_domain_backtest.py` | 8.3 |
| `risk_manager.py` | 10.1 |
| `drift_gate.py` / `cusum_detector.py` | 6.5 |
| `economics/model.py` | 11.3 |
| `entropy_pooling.py` | 7.2, 11.5 |
| `signal_ensemble.py` | 5.7 |

---

## Source-Specific Highlights

Each source contributed unique items not found elsewhere:

| Source | Unique Contribution |
|--------|-------------------|
| **Quantocracy** | CEM allocator, ALFRED vintage API, Kronos foundation model |
| **Elite Trader** | VRP empirical numbers by VIX regime (3102 days), IS Zero ($20B experiment) |
| **Wilmott** | Ahmad-Wilmott P&L decomposition, Whalley-Wilmott bandwidth, uncertain vol bounds |
| **Nuclear Phynance** | Cross-gamma diagnostic (inferred — site dead) |
| **Quant SE** | Log-odds invariant for prediction markets, AS lambda calibration pitfalls |
| **SSRN** | Kalshi longshot bias (Fed economists), Polymarket price discovery study |
| **Quantpedia** | BTC 22:00-24:00 UTC (Sharpe 1.58), IVTS as VRP gate, calendar composite |
| **Ernie Chan** | Kelly subaccount > fractional Kelly, cMDA feature selection, CPO |
| **Alpha Architect** | 73% backtest SR decay, 5-criteria robustness checklist, GMM 4-regime macro |
| **r/algotrading** | VIX×COR1M regime matrix, PMXT free orderbook, paper fill realism |
| **Seeking Alpha** | VRP 86.8% win rate calibration, sector rotation via LEI (17% annual), PEAD |
