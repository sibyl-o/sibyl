# Reading List — Quantitative Finance Textbooks × Sibyl Codebase

This document maps 10 quantitative finance textbooks (plus honorable mentions) to
specific modules, classes, and methods in the Sibyl prediction market trading system.
Use it as a study guide: read the theory, then trace it into production code.

---

## How to Use This Document

Each book section contains:
- **Core connection** — why this book matters for Sibyl
- **Concept → Code table** — specific file paths, classes, methods, and what they implement
- **Registry items** — research registry entries that trace back to this book's ideas

File paths are relative to `src/sibyl/` unless otherwise noted.

---

## 1. Hull — "Options, Futures, and Other Derivatives"

**Level**: Beginner to Intermediate
**Core connection**: Sibyl's derivatives pricing layer — adapted from vanilla options to binary prediction contracts.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| Black-Scholes digital option | `domains/crypto/model.py:662-738` | `_predict_baseline()` | P(S>K) = N(d2), binary contract variant |
| Normal CDF via erfc | `domains/crypto/model.py:38-40` | `_normal_cdf()` | `math.erfc` avoids scipy dependency |
| SVI vol surface (Gatheral 2004) | `domains/crypto/vol_surface.py:92-235` | `VolSurfaceFitter` | 5-param SVI: `w(k) = a + b(rho(k-m) + sqrt((k-m)^2 + sigma^2))` |
| Vol smile/skew features | `domains/crypto/vol_surface.py:225-234` | `extract_features()` | atm_level, skew (`b*rho`), curvature (`b*sqrt(1-rho^2)`), smile_width |
| Implied vol extraction | `domains/crypto/options_implied.py:118-147` | `zscore_prob()` | `Z = ln(K/S) / (IV*sqrt(T/365))` |
| Risk-neutral ensemble | `domains/crypto/options_implied.py:172-244` | `implied_prob()` | 3 methods: Z-score (wt 1.0), vertical spread (0.8), touch prob (0.5) |
| Touch probability (barrier) | `domains/crypto/options_implied.py:149-170` | `touch_prob()` | `P(touch) ~ 2|delta|` — Brownian reflection principle |
| Gamma exposure near expiry | `risk/expiry_scaler.py:46-88` | `ExpiryGammaScaler` | Linear ramp, hard block below 1hr TTE |
| GPD tail risk (EVT) | `risk/tail_risk.py:118-185` | `TailRiskEstimator.fit()` | Peaks Over Threshold, EWMA-weighted refit |
| CVaR / Expected Shortfall | `risk/tail_risk.py:337-364` | `cvar()` | 95% confidence, GPD-based |
| Monte Carlo futures | `domains/nfl/futures/simulator.py:143-194` | `SeasonSimulator.simulate()` | 10K Elo-based season simulations |
| Default vols (BTC/ETH) | `domains/crypto/model.py:31-35` | Constants | BTC=65%, ETH=75% annualized |

**Registry items** (7, all implemented): Options-Implied-Calculator, SVI-Vol-Surface, Dynamic-POT-EVT, Propagator-Impact-Model, Options-Divergence-Signal, VPIN-Estimator, TailGAN

**Key insight**: Sibyl implements the *digital option* variant of Black-Scholes (evaluating N(d2) directly) rather than standard call/put pricing, because prediction markets are binary contracts (0-100 cents). The system extracts risk-neutral probabilities FROM options chains (reverse problem) rather than pricing options themselves.

---

## 2. Joshi — "The Concepts and Practice of Mathematical Finance"

**Level**: Intermediate to Advanced
**Core connection**: No-arbitrage arguments, calibration rigor, and numerical validation methods.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| No-arbitrage (YES+NO < $1) | `trading/microarb.py` | `IntraMarketMicroArbStrategy` | Detects arbitrage when YES+NO prices sum below 100 |
| Cross-exchange no-arb | `trading/cross_exchange_arb.py` | `CrossExchangeArbStrategy` | Same contract, different price on Kalshi vs Polymarket |
| Calibration validation | `monitoring/calibration_audit.py:104-156` | `CalibrationAuditor.audit()` | Murphy Brier decomposition |
| ECE metric | `monitoring/calibration_audit.py:209-218` | `_compute_ece()` | Expected Calibration Error across bins |
| Brier decomposition | `monitoring/calibration_audit.py:224-266` | `_brier_decomposition()` | `Brier = Reliability - Resolution + Uncertainty` |
| Regime classification | `monitoring/calibration_audit.py:272-303` | `_identify_regimes()` | well_calibrated / overconfident / underconfident |
| CPCV temporal purge | `domains/shared/cpcv.py:117-180` | `CPCVSplitter.split()` | Embargo buffers prevent lookahead bias |
| Vertical spread pricing | `domains/crypto/options_implied.py:59-116` | `vertical_spread_prob()` | `P = spread_price / strike_distance` |

**Registry items** (8): CPCVSplitter, CPCV-Backtest, Multi-Domain-Backtest (proposed), DrawdownPredictor, Polymarket-Wash-Discount, Bootstrap-Sample-Weights, Marchenko-Pastur-Denoising, NFLFuturesModel

**Key insight**: Joshi's no-arbitrage framework appears twice in Sibyl: intra-market (YES+NO must sum to $1) and cross-exchange (same event must have same price on Kalshi and Polymarket). The `IntraMarketMicroArbStrategy` is the purest implementation of no-arbitrage pricing in the codebase.

---

## 3. Davison — "Quantitative Finance: A Simulation-Based Introduction Using Excel"

**Level**: Beginner to Intermediate
**Core connection**: Hands-on simulation methodology — Sibyl's Monte Carlo and scenario generation pipelines.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| Season Monte Carlo | `domains/nfl/futures/simulator.py:143-194` | `SeasonSimulator.simulate()` | Seeded RNG, N=10K sims |
| Game probability model | `domains/nfl/futures/simulator.py:195-230` | `_simulate_regular_season()` | Elo ratings → P(win) per game |
| Playoff bracket sim | `domains/nfl/futures/simulator.py:258-290` | `_simulate_bracket()` | Single-elimination bracket MC |
| Win distribution histogram | `domains/nfl/futures/simulator.py:103-106` | `win_total_distribution()` | Empirical CDF from 10K sims |
| Over/under pricing | `domains/nfl/futures/simulator.py:108-114` | `win_total_over_prob()` | `P(wins > line)` with push handling |
| Tail scenario generation | `domains/shared/tail_gan.py:51-312` | `TailGAN` | WGAN-GP synthetic tail augmentation |
| Stress testing (GPD) | `risk/tail_tail.py:218-310` | `fit_weighted()` | EWMA refit captures regime shifts |
| Weather GFS simulation | `domains/weather/model.py` | `WeatherPredictionModel` | Normal CDF from GFS ensemble |

**Registry items** (7): TailGAN-Synthetic-Augmentation, DrawdownPredictor, CVaRGate, Regime-Conditional-Kelly, MeanReversionStrategy, Scenario-Based-Stress-Testing (proposed), Expected-Shortfall-Optimization (proposed)

**Key insight**: The NFL futures module is the cleanest Monte Carlo implementation in the codebase — seeded RNG, N iterations, histogram aggregation. It maps directly to Davison's simulation-first pedagogy. TailGAN extends this with adversarial generation of tail scenarios where historical data is scarce.

---

## 4. Wilmott — "Paul Wilmott Introduces Quantitative Finance"

**Level**: Intermediate
**Core connection**: Practical Greeks management, numerical methods, and the trader's perspective on risk.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| Gamma scaling near expiry | `risk/expiry_scaler.py:46-88` | `ExpiryGammaScaler.scale()` | Linear interpolation `[min_tte, ramp_start]` |
| Gamma config | `risk/expiry_scaler.py:22-43` | `ExpiryScalerConfig` | min_tte_hours=1, ramp_start=24h, min_scale=0.25 |
| VaR from GPD | `risk/tail_risk.py:312-335` | `TailRiskEstimator.var()` | Quantile of fitted GPD |
| CVaR gate (risk layer 5) | `risk/tail_risk.py:480-536` | `CVaRGate.check()` | Block/reduce if CVaR elevated |
| Drawdown prediction | `risk/drawdown_predictor.py` | `DrawdownPredictor` | XGBClassifier on 9 daily metrics |
| Kill switch (circuit breaker) | `risk/kill_switch.py` | `KillSwitch.check()` | Zero-equity guard, manual override |
| Stale order sweep | `execution/trade_executor.py` | `TradeExecutor._sweep_stale()` | Cancel orders beyond age threshold |
| Maker positioning | `execution/trade_executor.py` | `_execute_signal()` | Passive fill optimization |

**Registry items** (6): ExpiryGammaScaler, Stale-Order-Sweep, Microarb-YES-NO-Spread, Delta-Hedging-Strategy (proposed), Gamma-Hedging-Optimization (proposed), Vega-Sensitivity-Monitoring (proposed)

**Key insight**: Wilmott's practical trader perspective shows up in the execution layer — stale order sweeps, maker positioning, and the ExpiryGammaScaler. The gamma scaler is essentially Wilmott's gamma exposure discussion applied to prediction markets: as expiry approaches, gamma explodes, so position sizes must shrink.

---

## 5. Shreve — "Stochastic Calculus for Finance I & II"

**Level**: Advanced
**Core connection**: Mathematical foundations — measure theory, SDEs, and martingale arguments underlying pricing and regime models.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| Risk-neutral digital option | `domains/crypto/model.py:662-738` | `_predict_baseline()` | N(d2) under Q-measure: `dS = rS dt + sigma*S dW` |
| Log-returns (Ito's lemma) | `domains/crypto/model.py:740-762` | `_realized_vol_from_context()` | `dln(S) = (r - sigma^2/2)dt + sigma dW` |
| Annualization (sqrt scaling) | `domains/crypto/model.py:760` | `daily_vol * sqrt(365)` | From dW_t properties |
| Girsanov theorem (drift swap) | `domains/crypto/model.py:31-35` | `DEFAULT_RISK_FREE=0.045` | Under Q: drift = r, not observed mu |
| Fractional differencing | `domains/crypto/features/frac_diff.py:217-298` | `FractionalDifferentiator.fit()` | Memory-preserving stationarity (AFML Ch.5) |
| Frac-diff weights | `domains/crypto/features/frac_diff.py:337-361` | `get_weights()` | `w_k = -w_{k-1} * (d-k+1)/k` |
| HMM regime detection | `learning/hmm_regime.py` | `HMMRegimeDetector` | 3-state Markov chain on returns |
| Regime-MOE stacking | `learning/regime_moe_stacker.py` | `RegimeMOEStacker` | Per-regime CatBoost experts |
| CUSUM structural breaks | `monitoring/cusum_detector.py` | `CUSUMDetector` | Page's two-sided with Welford online mean |
| Wasserstein DRO (measure theory) | `trading/wasserstein_kelly.py` | `compute_wasserstein_kelly_size()` | Worst-case Kelly over L1 Wasserstein ball |
| LaSCal Bayesian measure change | `learning/lascal.py` | `LaSCalRecalibrator` | `P_t(Y|X) = P_s(Y|X) * (pi_t/pi_s) / Z` |
| PCA drift detection | `learning/autoencoder_drift.py` | `AutoencoderDriftDetector` | Reconstruction error as OOD signal |

**Registry items** (9): HMM-Regime-Detector, Regime-MOE-Stacking, Regime-Weighted-Conformal, Regime-Conditional-Kelly, Fractional-Differencing, CUSUM-Structural-Breaks, Drift-Detection-Kalman, PCA-Drift, Volatility-Term-Structure (proposed)

**Key insight**: Shreve's framework is "invisible infrastructure" in Sibyl. There is no class called `GirsanovTheorem`, but every time the code uses `risk_free_rate` instead of observed drift in the BS formula, that is a change-of-measure. When `LaSCalRecalibrator` adjusts posteriors by prior ratios, that is a discrete analogue of the Radon-Nikodym derivative. The stochastic calculus is embedded in the *assumptions*, not the class names.

---

## 6. Franke & Runggaldier — "Quantitative Finance: A New Introduction"

**Level**: Intermediate to Advanced
**Core connection**: Calibration-first philosophy and portfolio optimization with modern validation.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| Black-Litterman allocation | `trading/portfolio_allocator.py:75-329` | `BlackLittermanAllocator` | 6-domain cross-domain capital allocation |
| BL posterior formula | `trading/portfolio_allocator.py:173-250` | `allocate()` | `E[R] = [(tau*Sigma)^-1 + P'Omega^-1 P]^-1 [...]` |
| Equilibrium returns | `trading/portfolio_allocator.py:305-329` | `_equilibrium_weights()` | `pi = delta * Sigma * w_eq` |
| Marchenko-Pastur denoising | `trading/covariance_denoising.py:92-115` | `denoise_covariance()` | RMT eigenvalue cleaning |
| Detoning (market factor removal) | `trading/covariance_denoising.py:129-168` | `detone_covariance()` | Remove top eigenvalue |
| Beta calibration | `learning/beta_calibrator.py` | `BetaCalibrator` | 3-parameter beta transform |
| Venn-ABERS calibration | `learning/venn_abers.py` | `VennAbersPredictor` | PAVA isotonic regression |
| Split conformal prediction | `learning/conformal_prediction.py` | `SplitConformalPredictor` | Finite-sample coverage guarantee |
| Adaptive conformal prediction | `learning/conformal_prediction.py` | `AdaptiveConformalPredictor` | Online alpha adjustment |
| Regime conformal | `learning/conformal_prediction.py` | `RegimeConformalPredictor` | Per-regime alpha: bear=0.15, neutral=0.10, bull=0.05 |
| LaSCal label shift | `learning/lascal.py` | `LaSCalRecalibrator` | Bayesian prior shift correction |

**Registry items** (8): Beta-Calibration, Venn-ABERS, Brier-Optimized-Selection, Per-Model-Tracker, LaSCal, Conformal-Prediction-Sets, Calibration-Model-Selection, Uncertainty-Decomposition (proposed)

**Key insight**: Franke & Runggaldier's emphasis on model validation maps to Sibyl's calibration stack — five independent calibration methods (Beta, Venn-ABERS, Split Conformal, Adaptive Conformal, Regime Conformal) plus LaSCal recalibration under distribution shift. The portfolio optimization chapter maps to Black-Litterman with Marchenko-Pastur denoising.

---

## 7. Blyth — "An Introduction to Quantitative Finance"

**Level**: Beginner to Intermediate
**Core connection**: Foundational monitoring — measuring the gap between theoretical pricing and real execution.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| Monte Carlo pricing | `domains/nfl/futures/simulator.py` | `SeasonSimulator` | Basic MC for binary contract pricing |
| Implementation shortfall | `monitoring/implementation_shortfall.py:120-159` | `ImplementationShortfallTracker.record_fill()` | Perold/Bacidore decomposition |
| Delay cost | `monitoring/implementation_shortfall.py:146` | — | `half_spread_bps = (spread/2) / mid * 10000` |
| Market impact | `monitoring/implementation_shortfall.py:148` | — | `impact_bps = total_bps - delay_bps` |
| Alpha decay half-life | `monitoring/alpha_decay.py` | `AlphaDecayAnalyzer` | Exponential fit: `edge(t) = edge_0 * exp(-lambda*t)` |
| Adverse selection | `monitoring/adverse_selection.py` | `AdverseSelectionAnalyzer` | Post-fill mid-price movement |
| Price tracking | `execution/price_history.py` | `PriceHistoryTracker` | Per-contract ring buffer, PriceStats |
| Cost model | `execution/trade_executor.py` | `CostModel` / `DynamicCostModel` | Fee + spread estimation |
| Signal ensemble voting | `trading/signal_ensemble.py:84-132` | `SignalEnsembleStrategy.on_market_data()` | Confidence-weighted majority (>50% agreement) |

**Registry items** (7): Alpha-Decay-Monitor, Implementation-Shortfall, Adverse-Selection-Analyzer, Cost-Model-Refinement, Price-History-Tracker, Signal-Ensemble, Simple-Moving-Average-Rebalance (proposed)

**Key insight**: Blyth's introductory perspective maps to Sibyl's monitoring layer — the modules that answer "how far is reality from theory?" Implementation shortfall decomposes the gap between signal-time price and fill price. Alpha decay measures how quickly an edge disappears. These are the feedback loops that close the theory-practice gap.

---

## 8. Tirole — "The Theory of Corporate Finance"

**Level**: Intermediate to Advanced
**Core connection**: Information economics applied to trading — adverse selection, moral hazard, and mechanism design in the monitoring/governance layer.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| **Adverse selection** | `monitoring/adverse_selection.py` | `AdverseSelectionAnalyzer` | Measures post-fill mid movement (informed counterparties) |
| **Adverse selection (flow)** | `risk/vpin_gate.py` | `VPINGate` | VPIN order flow toxicity — detects informed flow |
| **Moral hazard** (model trust) | `monitoring/calibration_audit.py` | `CalibrationAuditor` | Brier decomposition — is the model "lying"? |
| **Moral hazard** (checkpoints) | `monitoring/pnl_tracker.py` | `PnLTracker.save_checkpoint()` | Immutable PnL snapshots prevent manipulation |
| **Principal-agent** (allocation) | `trading/contextual_selector.py` | `ContextualStrategySelector` | LinUCB bandit — allocates capital based on strategy performance |
| **Principal-agent** (explore/exploit) | `trading/thompson_selector.py` | `ThompsonStrategySelector` | Beta-Bernoulli exploration/exploitation |
| **Mechanism design** (voting) | `trading/signal_ensemble.py` | `SignalEnsembleStrategy` | Confidence-weighted majority — aggregates diverse signals |
| **Mechanism design** (truth revelation) | `learning/settlement_bus.py` | `SettlementBus` | Pub/sub: settlements reveal ground truth |
| **Information asymmetry** (drift) | `monitoring/psi_monitor.py` | `FeaturePSIMonitor` | Detects when market regime shifts |
| **Information asymmetry** (features) | `risk/feature_health.py` | `FeatureHealthChecker` | Stale/missing features = information decay |
| **Capital structure** | `trading/portfolio_allocator.py` | `BlackLittermanAllocator` | Dynamic domain-level capital allocation |
| **Governance** (risk audit) | `risk/manager.py` | `RiskManager.check_signal()` | 6-layer hierarchical oversight |
| **Governance** (reconciliation) | `execution/reconciler.py` | `Reconciler` | Verify fills match intended signals |

**Registry items** (6): Adverse-Selection-Analyzer, LaSCal-Label-Shift, Meta-Labeler-Ensemble, InfoAsymmetry-Signal (proposed), Insider-Transaction-Signal (proposed), Earnings-Surprise-Decomposition (proposed)

**Key insight**: Tirole's book is about *why* institutions need monitoring, not *how* to build monitors. The mapping here is conceptual rather than formulaic — `VPINGate` does not cite Tirole, but it solves exactly the adverse selection problem he formalizes: detecting when your counterparty knows more than you. The 6-layer risk hierarchy is essentially a corporate governance structure for an automated trader.

---

## 9. Black — "Financial Engineering: Derivatives and Risk Management"

**Level**: Intermediate to Advanced
**Core connection**: The complete risk management framework — layered defenses, execution cost modeling, and cross-exchange product engineering.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| 6-layer risk hierarchy | `risk/manager.py` | `RiskManager.check_signal()` | KillSwitch -> PositionLimits -> LiquidityGate -> FeatureHealth -> CVaRGate -> DriftGate |
| Position limits (5%/25%/10%) | `risk/position_limits.py:120-164` | `PositionLimitChecker.check()` | Per-contract, per-domain, total exposure |
| Liquidity gate | `risk/liquidity_gate.py` | `LiquidityGate.check()` | Orderbook depth check, Polymarket wash discount |
| Propagator impact model | `execution/propagator_model.py:94-116` | `PropagatorModel.predict_impact_bps()` | Bouchaud transient: `eta * v^delta * t^(-gamma)` |
| PropagatorCostModel | `execution/propagator_model.py:286-315` | `estimate_slippage()` | Impact + fees |
| DynamicCostModel | `execution/trade_executor.py` | `DynamicCostModel` | Orderbook-based spread estimation |
| Cross-exchange arb | `trading/cross_exchange_arb.py` | `CrossExchangeArbStrategy` | Kalshi vs Polymarket price differential |
| Dual exchange executor | `execution/dual_executor.py` | `DualExchangeExecutor` | Coordinated execution on two exchanges |
| Arb orchestrator | `execution/arb_orchestrator.py` | `ArbOrchestrator` | Pair risk-check, abort_pair unwind |
| Mean reversion hedging | `trading/mean_reversion.py` | `MeanReversionStrategy` | Bollinger Z-score, velocity filter |

**Registry items** (7): Cross-Exchange-Arb, DualExchange-Executor, Polymarket-Scanner-Parser, Gamma-Normalized-Position (proposed), Multi-Leg-Strategy-Decomposition (proposed), Structured-Product-Pricer (proposed), Collar-Strategy-Optimizer (proposed)

**Key insight**: Black's financial engineering perspective covers product identification and risk layering. The 6-layer risk hierarchy is the most direct implementation of his framework — each layer addresses a different risk dimension (catastrophic, concentration, liquidity, data quality, tail, drift) in decreasing severity order.

---

## 10. Lopez de Prado — "Machine Learning for Asset Managers" + AFML

**Level**: Advanced
**Core connection**: The dominant influence. Sibyl's entire ML pipeline — from feature engineering through backtesting validation — follows De Prado's methodology.

| Concept | File | Class/Method | Detail |
|---------|------|-------------|--------|
| CPCV + purge/embargo | `domains/shared/cpcv.py:71-388` | `CPCVSplitter` | C(n,k) combinatorial splits with temporal buffers |
| PBO | `domains/shared/cpcv.py:235-289` | `probability_of_backtest_overfit()` | Pairwise comparison across CPCV folds |
| Deflated Sharpe | `domains/shared/cpcv.py:291-340` | `deflated_sharpe_ratio()` | Euler-Mascheroni correction for multiple trials |
| Fractional differencing | `domains/crypto/features/frac_diff.py:217-298` | `FractionalDifferentiator.fit()` | AFML Ch.5: d-search via ADF stationarity |
| Frac-diff weights | `domains/crypto/features/frac_diff.py:337-361` | `get_weights()` | `w_k = -w_{k-1} * (d-k+1)/k` |
| Sample uniqueness | `learning/sample_weights.py:25-86` | `compute_uniqueness()` | AFML Ch.4 Eq.4.2: inverse concurrency |
| Sequential bootstrap | `learning/sample_weights.py:89-139` | `sequential_bootstrap()` | AFML Ch.4 Eq.4.5: uniqueness-weighted draws |
| Meta-labeling | `learning/meta_labeler.py:93-223` | `MetaLabeler` | AFML Ch.3: 2nd-level XGBoost, 12 meta-features |
| Boruta-SHAP selection | `learning/boruta_shap.py:83-219` | `BorutaSHAPSelector.run()` | Shadow features, 60% confirmed / 40% tentative |
| Target permutation test | `domains/shared/feature_testing.py:42-116` | `target_permutation_test()` | Null distribution from shuffled y |
| Marchenko-Pastur denoising | `trading/covariance_denoising.py:92-115` | `denoise_covariance()` | MLAM Ch.2: eigenvalue replacement below lambda+ |
| Detoning | `trading/covariance_denoising.py:129-168` | `detone_covariance()` | Remove market factor eigenvector |
| Dirichlet stacking | `learning/dirichlet_stacker.py` | `DirichletStacker` | Responsibility-weighted expert combination |
| CatBoost meta-stacker | `learning/catboost_stacker.py` | `CatBoostMetaStacker` | Non-linear 8-feature meta-level |
| Regime-MOE | `learning/regime_moe_stacker.py` | `RegimeMOEStacker` | Per-regime CatBoost specialists |
| Wasserstein-Kelly | `trading/wasserstein_kelly.py` | `compute_wasserstein_kelly_size()` | DRO worst-case over L1 ball |
| SHAP drift monitor | `monitoring/shap_monitor.py` | `SHAPMonitor` | Per-feature KS test on SHAP distributions |
| PSI drift monitor | `monitoring/psi_monitor.py` | `FeaturePSIMonitor` | Percentile-binned Population Stability Index |
| Autoencoder OOD | `learning/autoencoder_drift.py` | `AutoencoderDriftDetector` | Pure-numpy reconstruction error |
| PPO strategy tuner | `trading/ppo_tuner.py` | `PPOStrategyTuner` | RL parameter tuning (Gymnasium + SB3) |

**Registry items** (20 — largest by far): BorutaSHAP, Target-Permutation, Sample-Uniqueness, Sequential-Bootstrap, Deflated-Sharpe, PBO, BlackLitterman, MetaLabeler, DirichletStacker, CatBoostMetaStacker, Wasserstein-Kelly, ContextualSelector, PPOTuner, FeaturePSI, SHAPDrift, AutoencoderDrift, CryptoSentiment, ImplementationShortfall, SavitzkyGolay, Per-Model-Tracker

**Key insight**: De Prado's influence is pervasive. The entire crypto training pipeline follows his methodology:
```
Raw Data
  -> Fractional Differencing (stationarity + memory)
  -> Feature Engineering (97 features)
  -> Boruta-SHAP (feature selection -> 36 confirmed)
  -> 4-Way Validation Split (CPCV temporal purge/embargo)
  -> Sample Uniqueness Weights x Exponential Decay
  -> XGBoost Training (early stopping on held-out set)
  -> Meta-Labeling (2nd-level trade quality filter)
  -> Ensemble (5 seeds, XGB/LGB/CB)
  -> Dirichlet Stacking (ML + BS + Options experts)
  -> Venn-ABERS + Regime-Conformal intervals
  -> Kelly Sizing (Wasserstein-robust + regime caps)
  -> CPCV PBO + Deflated Sharpe validation
```

---

## Honorable Mentions

| Book | Strongest Connection | File |
|------|---------------------|------|
| **Chriss** — "Black-Scholes and Beyond" | SVI vol surface fitting, exotic payoff intuition | `domains/crypto/vol_surface.py` |
| **Oppenländer** — "Pricing and Hedging of Derivatives" | Practitioner hedging via cross-exchange arb | `trading/cross_exchange_arb.py`, `execution/dual_executor.py` |
| **Hosking** — "Financial Mathematics" | Broad coverage: Kelly sizing, time-value decay, settlement mechanics | `trading/directional.py`, `domains/crypto/settlement_rules.py` |

---

## Coverage Heat Map

| Book | Impl. Items | Proposed | Primary Codebase Layer |
|------|:-----------:|:--------:|----------------------|
| **Lopez de Prado** | 20 | 2 | `learning/`, `domains/shared/`, `trading/` |
| **Shreve** | 9 | 1 | `domains/crypto/model.py`, `learning/` |
| **Franke & Runggaldier** | 8 | 1 | `learning/`, `trading/portfolio_allocator` |
| **Joshi** | 7 | 1 | `monitoring/`, `domains/shared/` |
| **Hull** | 7 | 0 | `domains/crypto/`, `risk/tail_risk` |
| **Davison** | 6 | 1 | `domains/nfl/futures/`, `risk/` |
| **Black** | 7 | 3 | `risk/`, `execution/` |
| **Blyth** | 6 | 1 | `monitoring/`, `execution/` |
| **Wilmott** | 6 | 3 | `risk/`, `execution/` |
| **Tirole** | 5 | 2 | `monitoring/`, `trading/` (governance) |

---

## Recommended Reading Order (for Sibyl)

If studying these books specifically to understand Sibyl's architecture:

1. **Lopez de Prado** (AFML + MLAM) — covers ~80% of the ML pipeline
2. **Hull** — derivatives pricing fundamentals (crypto BS baseline, vol surface)
3. **Shreve Vol I** — stochastic foundations (measure theory, SDEs)
4. **Wilmott** — practical Greeks and trader risk management
5. **Black** — risk management frameworks (6-layer hierarchy)
6. **Franke & Runggaldier** — calibration methods (conformal, Venn-ABERS)
7. **Joshi** — no-arbitrage and numerical validation
8. **Blyth** — monitoring and execution analysis
9. **Tirole** — information economics (conceptual governance)
10. **Davison** — simulation methodology (NFL futures)

---

*Generated 2026-02-25. File paths relative to `src/sibyl/` unless noted. Line numbers may drift as code evolves — use class/method names as stable anchors.*
