# Quant StackExchange Research Digest — Actionable Items for Sibyl

**Source**: quant.stackexchange.com (Q&A format, highest-voted answers; 40+ threads surveyed)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented
**Note**: Direct page fetches are Cloudflare-blocked; content extracted via Brave search snippets and Tavily extraction of selected threads. Formulas reproduced from rendered MathJax in search snippets.

---

## Tier 1: High Impact, Low Effort

### 1. Log-Odds as the Correct Invariant for Prediction Market Price Modeling
**Source**: "Finding an invariant/stationary quantity in prediction markets?" — https://quant.stackexchange.com/questions/85179
**Finding**: Prediction market prices `p_t ∈ (0, 1)` are **non-stationary** by construction (they converge to 0 or 1 at settlement). The correct invariant — the quantity whose innovations are approximately i.i.d. — is the log-odds transform:
```
L_t = ln(p_t / (1 - p_t))
```
`L_t ∈ (-∞, +∞)` and removes the boundary-compression effects that break stationarity assumptions. Changes `ΔL_t` are the analogue of log-returns in equities or implied-vol changes in options. The answer explicitly references the Kalshi structure (`yes + no = 1`, no shorting constraint) and frames modeling as "innovations in the log-odds process." This is the exact structure of Kalshi contracts.
**Action**: Replace raw price `p_t` with `L_t = logit(p_t)` everywhere features are built in the crypto/economics/NFL prediction domains. Specifically: (1) feature extractors that compute rolling mean/std of market prices should operate on `logit(p_t)`, not `p_t` directly; (2) `SettlementBus` subscribers that learn from price paths should use `ΔL_t` as the signal; (3) the `DriftGate` and `CUSUMDetector` that monitor market price drift should apply CUSUM to `L_t` increments.
**Files**: `src/sibyl/domains/crypto/features/extractor.py`, `src/sibyl/risk/drift_gate.py`, `src/sibyl/monitoring/cusum_detector.py`, `src/sibyl/learning/settlement_bus.py`
**Effort**: ~1 hr (logit wrapper, propagate through feature pipeline)

---

### 2. VRP Formula: Correct Sign Convention and Volatility Conversion
**Source**: "Computing the Variance Risk Premium" + "What is the variance risk premium?" — https://quant.stackexchange.com/questions/66323 + https://quant.stackexchange.com/questions/21029
**Finding**: The canonical VRP definition used by practitioners is:
```
VRP(t, t+Δt) ≡ RV(t, t+Δt)² − IV_t(t, t+Δt)²
```
where `RV²` is realized variance and `IV_t²` is implied variance at time `t` for the same forward window. **VRP is negative on average** (mean ≈ −0.005 in the example data, median ≈ −0.012), confirming IV > RV most of the time — which is why option-selling strategies profit. To convert to *volatility* risk premium (linear, not quadratic): take `sign(VRP) × √|VRP|`. The sign matters: the VRP is negative when implied overstates realized (option sellers profit) and positive during crises. IV exceeds RV approximately **85% of the time historically** across equity indices since 1990.

The thread distinguishes two VRP concepts: (a) variance swap payoff `RV² − IV²`, and (b) the physical-vs-risk-neutral drift difference `E^P[σ²] − E^Q[σ²]`. The Sibyl VRP strategy implicitly uses (a); the economics domain's Bayesian expert uses something closer to (b).
**Action**: Audit `paper_vrp.py` and `vrp_harvest.py` to confirm sign convention matches the formula above. Verify VIX-derived `_vix_to_market_mid()` is computing `IV²` (annualized variance), not `IV`. Add a daily diagnostic log line: `VRP_daily = RV_realized_1m² − VIX_prev_1m²` to confirm the strategy is entering when VRP is negative (profitable short-vol regime). Add a regime flag: if VRP has been positive for 3+ consecutive sessions (crisis), pause new entries.
**Files**: `scripts/paper_vrp.py`, `src/sibyl/trading/vrp_harvest.py`, `src/sibyl/monitoring/pnl_attributor.py`
**Effort**: ~30 min (sign audit + diagnostic logging)

---

### 3. Delta-Hedging P&L: Expected P&L is Frequency-Independent, Variance is Not
**Source**: "Gamma PnL vs Vega PnL" + "What really is Gamma scalping?" — https://quant.stackexchange.com/questions/39619 + https://quant.stackexchange.com/questions/37406
**Finding**: For a delta-hedged option position with implied vol `σ_impl` and realized vol `σ_real`:
```
P&L = δΔS + ½γ(ΔS)² + νΔσ

Gamma P&L per step = ½ × Γ × S² × (σ_real² − σ_impl²) × Δt
```
The **expected** gamma P&L over the full life T is:
```
E[P&L] = ½ × Γ₀ × S₀² × (σ_real² − σ_impl²) × T
```
This is **path-independent and frequency-independent** — only the terminal realized variance matters. The variance of P&L *is* frequency-dependent: higher rehedge frequency reduces variance. At each rehedge the gamma P&L is `½γ(ΔS)²` and the theta cost is `θΔt`, and these exactly cancel **only when σ_real = σ_impl**. When IV > RV (typical): gamma costs exceed theta recovery, net loss on short-vol. Key practical implication: for VRP strategy (short vol), the expected profit is locked in by the IV−RV spread at entry; rehedge frequency controls P&L smoothness and transaction costs, not expected value.

Additionally: "every 1bp of transaction cost results in approx 13bps wider effective vol" (Leland result), which quantifies the cost drag on VRP.
**Action**: This confirms the VRP entry criterion: enter when `σ_impl − σ_real > 2 × effective_cost_vol`. The "13bps per 1bp transaction cost" rule should be wired into `VRPHarvestStrategy.min_edge` calculation. The path-independence of expected P&L means VRP attribution in `PnLAttributor` can use a single-term formula rather than path integration — major simplification.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `src/sibyl/monitoring/pnl_attributor.py`
**Effort**: ~1 hr (min_edge recalibration, attribution simplification)

---

### 4. Avellaneda-Stoikov Lambda Calibration via Fill-Rate Regression
**Source**: "Avellaneda-Stoikov empirical estimation verification" + "Avellaneda-Stoikov market making model" — https://quant.stackexchange.com/questions/44867 + https://quant.stackexchange.com/questions/36400
**Finding**: The AS order arrival intensity `λ(δ) = A·exp(−k·δ)` requires empirical calibration of `A` and `k` from historical data. The canonical method:
1. Bucket historical fills by price distance `δP` from mid: e.g., `[0, 0.5]`, `[0.5, 1.0]`, `[1.0, 1.5]` cents.
2. For each bucket, fit an exponential to inter-arrival times: `P[X > t] = exp(−λt)`, yielding `λ(δ)` per bucket.
3. Fit the log-linear regression:
```
k = (log(λ(δ₂)/λ(δ₁))) / (δ₂ − δ₁)
A = λ(δ₁) · exp(k·δ₁)
```
**Pitfalls cited**: (1) If you record a fill when the next price level is hit, you're recording jump rates not fill rates — they are different. (2) Fill rates must be decreasing with δ; if not, the regression is corrupt. (3) k must be positive — negate it in log-level regression. (4) This is *historical* alpha and may not predict future fills.

The full A-S spread formula is:
```
spread = γσ²(T−t) + (2/γ)·ln(1 + γ/k)
reservation_price = s − q·γ·σ²·(T−t)
```
where `γ` = risk aversion, `σ²` = price variance, `q` = inventory, `k` = fill intensity parameter.
**Action**: The Sibyl OCaml `AvellanedaStoikov` market maker currently has `A` and `k` as config parameters. Replace with a calibration routine that runs the fill-rate regression on the last N hours of Kalshi trade data. Add a staleness check: recalibrate when fill rate distribution shifts by >20% (detectable via KS test). Critical for the OCaml `market_maker.ml` spread computation.
**Files**: `ocaml/lib/strategy/market_maker.ml`, `src/sibyl/execution/avellaneda_stoikov.py`
**Effort**: ~2 hrs (Python calibration script + OCaml parameter ingestion)

---

### 5. HMM Regime Detection: Markov Model Outperforms Simple Threshold by 13× at Misidentification
**Source**: "Is HMM of Volatility any different from a simple filter?" — https://quant.stackexchange.com/questions/8726
**Finding**: A 2-state HMM on realized volatility vs. a simple threshold rule (e.g., if vol > 10% → high regime). The Kritzman, Page & Turkington paper (cited in the thread) provides quantitative comparison: simple threshold misidentifies regime **40 times out of 200 observations**; a well-calibrated Markov-switching model misidentifies only **3 times out of 200** — a 13× improvement. The HMM advantage is structural: it models regime persistence (via transition matrix) and handles short excursions (brief low-vol spikes inside a high-vol regime) that threshold rules misclassify as full regime switches.

Additional insight: using `RHmm` (R package), the "panic" state in VIX is identified as vol > ~24 but with *high variance* within that state, explaining the >40 spikes. A threshold at the midpoint (e.g., vol > 10%) would produce a completely different and biased transition matrix.
**Action**: Validate that Sibyl's `HMMRegimeDetector` (2-state on crypto volatility) is avoiding the "threshold equivalence" trap. Specifically: confirm the HMM is being fit with Baum-Welch EM (not a manual threshold disguised as HMM), and that the transition matrix `P(high→low)` and `P(low→high)` are asymmetric (high-vol regime has low exit probability). Add a test: compare HMM state sequence to a simple vol-percentile threshold and verify the misidentification rate is ≤5%.
**Files**: `src/sibyl/learning/hmm_regime_detector.py`, `src/sibyl/learning/vol_percentile_regime.py`
**Effort**: ~1 hr (add comparison test, validate transition matrix asymmetry)

---

## Tier 2: Medium Impact, Medium Effort

### 6. SVI Calibration in Total Variance Space: Why and How
**Source**: "How to calibrate a volatility surface using SVI" + "Why is the SVI parameterization in terms of variance?" — https://quant.stackexchange.com/questions/19344 + https://quant.stackexchange.com/questions/49034
**Finding**: The SVI parameterization operates on *total implied variance* `w(k,t) = σ_BS²(k,t)·t`, not raw implied vol `σ_BS`. This is intentional for three reasons: (1) calendar spread arbitrage condition simplifies to `∂_t w ≥ 0` (monotone in total variance); (2) Roger Lee's tail formula (wing behavior) is natural in `w`; (3) variance is additive. The SVI raw parameterization:
```
w(k) = a + b·(ρ(k−m) + √((k−m)² + σ²))
```
5 free parameters: `a` (overall level), `b` (wings width), `ρ` (skew/tilt), `m` (min-variance strike), `σ` (ATM curvature). Arbitrage-free conditions (Gatheral & Jacquier 2012): butterfly arb requires checking a quartic polynomial has no real roots; calendar arb requires penalty term when slices cross.

SSVI (Surface SVI) trades fitting quality for guaranteed arb-freeness via:
```
w(k, θ_t) = (θ_t/2) · {1 + ρ·φ(θ_t)·k + √((φ(θ_t)·k + ρ)² + (1−ρ²))}
```
where `θ_t = σ_BS²(0,t)·t` is the ATM total variance. SSVI guarantees arb-free surface but fits ATM and ATM skew exactly (2 constraints), with worse wing fit than raw SVI. The eSSVI extension (cited in thread as "Extending the SSVI model with arbitrage-free conditions") restores better fits while preserving arb-free conditions.
**Action**: The OCaml `svi_surface.ml` and Python `crypto/features/svi_calibrator.py` currently use raw SVI. Audit whether the butterfly arbitrage check (quartic root test) is implemented; if not, add it. For the eSSVI implementation (used in crypto domain for options-implied probability), verify the slice-recalibration recipe from Gatheral & Jacquier p.21 is followed: (1) calibrate each slice to market prices, (2) apply cross-slice penalty to prevent calendar arbitrage, (3) recheck butterfly condition.
**Files**: `ocaml/lib/pricing/svi_surface.ml`, `src/sibyl/domains/crypto/features/svi_calibrator.py`
**Effort**: ~3 hrs (butterfly arb check + cross-slice penalty implementation)

---

### 7. Heston Calibration: "Little Heston Trap" and Rho Gradient Instability
**Source**: "What is a canonical reference on calibrating the Heston Model?" + "Calibration of ρ in the Heston model" — https://quant.stackexchange.com/questions/30885 + https://quant.stackexchange.com/questions/77346
**Finding**: Two critical practical issues for Heston calibration:

**Issue 1 — The Little Heston Trap**: The standard Heston characteristic function has branch cuts in the complex plane that cause discontinuities during numerical integration. The fix: use the Attari/Lewis/Joshi single-integral formulation instead of the standard 2-integral Heston form. Cache characteristic function evaluations. This can cause calibrations to appear to converge but to a wrong local minimum.

**Issue 2 — Rho gradient instability**: `∂C/∂ρ` is much smaller than gradients for other parameters (`v_0`, `v̄`). Gradient-based optimizers (including Levenberg-Marquardt) push `ρ` to the boundary `{-1, 0}` before finding the true optimum. Mitigation: (a) fix `ρ` to a reasonable value (typically −0.5 to −0.8 for equity, FX more variable) during initial calibration, optimize remaining 4 params, then release `ρ`; (b) use differential evolution for global search before LM refinement.

Typical Heston parameter ranges for FX (from Bloomberg OVML benchmarks): mean reversion `κ` is often *fixed* due to collinearity with vol-of-vol `η`. Calibrate to ATM + 25-delta options with T between 3m–1yr.
**Action**: The OCaml `heston_pricer.ml` uses the standard 2-integral Heston formulation. Switch to the Lewis/Attari single-integral form to avoid branch-cut issues. For the Python `CryptoPredictionModel`'s Heston-based options calculator, add the `ρ`-boundary check: if optimizer pushes `ρ < −0.95` or `ρ > 0.1`, flag as suspicious and retry with `ρ` fixed at `−0.65`.
**Files**: `ocaml/lib/pricing/heston_pricer.ml`, `src/sibyl/domains/crypto/models/options_calculator.py`
**Effort**: ~3 hrs (single-integral refactor + rho boundary guard)

---

### 8. Breeden-Litzenberger: Risk-Neutral PDF from Option Prices (and Its Limitations for Prediction Markets)
**Source**: "Convert implied probability into real probability" + "How to compute implied probability of Bitcoin price" — https://quant.stackexchange.com/questions/71747 + https://quant.stackexchange.com/questions/81773
**Finding**: The Breeden-Litzenberger formula extracts the risk-neutral PDF:
```
f_Q(K) = ∂²C(K,T) / ∂K²    (discounted call price, second derivative w.r.t. strike)
```
In practice: compute `C(K+ΔK) − 2C(K) + C(K−ΔK)` / `ΔK²` for small `ΔK`, using interpolated prices from an arb-free vol surface (SVI recommended over polynomial). The implied probabilities extracted are **risk-neutral** (Q-measure), not physical (P-measure).

**Key warning from practitioners**: "If you could reliably convert Q-probabilities to P-probabilities, you would have a money-printing machine." The conversion requires knowing the market's risk premium, which is unobservable. For Bitcoin options (5–15% bid-ask spreads), practitioners recommend: use mid prices for B-L, but apply smoothing (kernel methods or SVI interpolation) before differentiating; avoid finite-difference instabilities by widening `ΔK` to ~1% of spot.

For prediction market binary contracts: the market price *directly* is the Q-probability of the event — no option chain needed. But VRP logic (IV > RV) implies these Q-probabilities are systematically biased away from P-probabilities in risk-averse directions (downside events overpriced, upside underpriced).
**Action**: The `OptionsSignalGenerator` in the equities domain uses implied probabilities from option chains. Add a note/guard that these are Q-probabilities and should be bias-corrected before feeding into the XGBoost model. For crypto, the existing `options_implied_calculator.py` (BAW, vertical spread, z-score methods) should cross-check against B-L when a full chain is available. Add a warning when market prices on Kalshi contracts cluster near 10% or 90% — boundary behavior makes B-L numerics unstable.
**Files**: `src/sibyl/domains/equities/signals/options_signal.py`, `src/sibyl/domains/crypto/models/options_calculator.py`
**Effort**: ~2 hrs (add Q→P bias correction wrapper + boundary warnings)

---

### 9. Hierarchical Risk Parity: The Bisection Step Does Not Respect Actual Clusters
**Source**: "Why does Hierarchical Risk Parity ignore the clusters generated?" — https://quant.stackexchange.com/questions/68690
**Finding**: The Lopez de Prado HRP algorithm's **recursive bisection step** does not respect the actual cluster boundaries from the hierarchical clustering dendrogram. Instead, it naively bisects the quasi-diagonalized correlation matrix at the midpoint of the reordered series. As shown in the cited paper (Pfitzinger & Katzke 2019), this "centered bisection yields a symmetric allocation tree, which results in well-diversified portfolio weights" but "does not respect empirical cluster boundaries and discards information about the hierarchical structure."

The alternative (HERC — Hierarchical Equal Risk Contribution) recurses into the actual clusters. Empirical result: HERC is not *consistently* better than naive HRP across returns, variance, turnover, and concentration metrics — the improvement is dataset-dependent.

For the risk-budget formulation (Spinu 2013), the optimization problem is:
```
minimize  ½w'Σw − Σᵢ bᵢ·log(wᵢ)
s.t.      1'w = 1
```
where `bᵢ` are risk budgets (equal = risk parity). This has a convex, unique solution and is implemented in `riskParityPortfolio` (Python/R).
**Action**: The Sibyl `HRPAllocator` uses standard Lopez de Prado bisection. For the `PortfolioOrchestrator`, add an option to use HERC (cluster-respecting recursion) and benchmark it vs. naive HRP on the 7-domain portfolio. Also, consider the Spinu formulation as an alternative to HRP when explicit risk budgets are needed (e.g., crypto 40%, other 10% each).
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~3 hrs (HERC implementation + benchmark)

---

### 10. Kelly for Correlated Simultaneous Bets: Use Mean-Variance First, Then Kelly
**Source**: "Kelly Criterion at the individual trade level or the broader trade rule?" + "Kelly Criterion for Multiple Simultaneous Correlated Bets" — https://quant.stackexchange.com/questions/67981 + https://quant.stackexchange.com/questions/68297
**Finding**: Kelly is an optimal **leverage** tool for a *single* strategy with log-wealth utility — it is not a tool for combining multiple strategies or allocating across assets. The correct multi-strategy approach:
1. Use mean-variance optimization (or HRP/risk-parity) to find optimal **portfolio weights** across strategies.
2. Apply Kelly to the *combined portfolio* to find optimal **leverage** for the whole.

For N correlated binary bets, the continuous Kelly fraction generalizes to:
```
f* = argmax E[log(1 + f·X)]     where X is the portfolio return distribution
```
Under multivariate normal returns: `f* = μ / σ²` per asset (with covariance adjustments). For prediction markets with binary payoffs, use the discrete Kelly formula per contract: `f* = p − q/b` where `p` = win prob, `q = 1−p`, `b` = net odds (typically `b = (100 − price)/price` for Kalshi in cents).

Critical warning: "overbetting by more than 2× Kelly even briefly introduces risk of ruin and may turn a positive edge negative."
**Action**: Sibyl's `VolatilityTracker` EWMA Kelly scaling is per-strategy. Confirm the `PortfolioOrchestrator` correctly implements a 2-step procedure: (1) HRP/entropy-pooling for weights, (2) then a portfolio-level Kelly multiplier for total leverage, not individual Kelly per strategy summed. Cap the portfolio-level Kelly at 0.25× full Kelly (fractional Kelly) given the inherent estimation error in prediction probabilities.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`, `src/sibyl/trading/volatility_tracker.py`
**Effort**: ~2 hrs (audit 2-step procedure, add 0.25× cap documentation)

---

## Tier 3: Lower Priority, Higher Effort

### 11. Deep Calibration: NN as Fast Pricer, Not Magic Arbitrage
**Source**: "Deep vs shallow calibration of option pricing models" + "Practical Applications of Deep Hedging" — https://quant.stackexchange.com/questions/78134 + https://quant.stackexchange.com/questions/81498
**Finding**: Deep calibration (neural net as fast Heston/rBergomi pricer) works in two stages: (1) train NN offline on 80,000+ parameter-to-IV-grid mappings; (2) invert the NN online to find parameters fitting market IVs. Major caveat from practitioners at large banks: applying deep learning to automate hedging resulted in "~20–30% lower PnL than traditional hedging methods" in live deployment. The issue: NN hedges are only optimal for the *training distribution*; market regime shifts degrade performance catastrophically.

For deep hedging (Bühler 2019), the loss function is:
```
minimize E[Φ(S_T, Z_T) − V_T]    (hedging error minimization)
```
with Adam optimization. The learned policy `ℳ(θ)` lacks Heston-style interpretable parameters — cannot assess stability or perform parameter recalibration. Alternative: use NN for fast *pricing* (fixed Heston parameters → IV grid), keep traditional hedging for risk management.
**Action**: The OCaml `deep_hedger.ml` uses the Bühler framework (CVaR loss, NN policy). Add a regime robustness test: retrain on perturbed vol surfaces (+20% vol-of-vol) and compare hedge performance. The Python `DeepHedgeTrainer` should emit a "regime coverage" metric: fraction of training scenarios that cover the current market vol-of-vol level. Flag if current vol-of-vol is outside training range — fall back to analytical delta hedge.
**Files**: `ocaml/lib/strategy/deep_hedger.ml`, `src/sibyl/domains/crypto/models/deep_hedge_trainer.py`
**Effort**: ~4 hrs (regime coverage metric + fallback logic)

---

### 12. Ledoit-Wolf Covariance Shrinkage for HRP and Portfolio Optimization
**Source**: "Why shrink the covariance matrix?" + "Ledoit/Wolf covariance shrinkage in risk-parity optimisation" — https://quant.stackexchange.com/questions/11564 + https://quant.stackexchange.com/questions/55332
**Finding**: The Ledoit-Wolf shrinkage estimator (2003/2004) addresses the problem that sample covariance matrices are unstable when `T < N` (observations < assets). The shrinkage formula blends sample covariance `S` with a structured target `F`:
```
Σ_shrunk = (1−α)·S + α·F
```
where `α` is the optimal shrinkage intensity (≈ `K/T`, decreasing as T grows). Common targets: (a) identity matrix, (b) single-index factor model, (c) constant-correlation matrix ("Honey, I Shrunk the Covariance Matrix").

**Key finding for risk parity**: "The Risk Parity portfolio will be equal weighted if the assets have uniform correlation and equal variance. This would be the case for the shrunk covariance matrix if the shrinkage coefficient equals unity." This means excessive shrinkage collapses risk parity to equal weighting — a useful sanity check. In sklearn: access `LedoitWolf().fit(X).shrinkage_` to inspect the coefficient.

**Practical issue**: Ledoit-Wolf is sensitive to outliers and to missing values (pairwise correlation can produce a non-positive-definite matrix even after shrinkage). Always verify `np.linalg.matrix_rank(Σ_shrunk) == N`.
**Action**: The `HRPAllocator` and `EntropyPoolingAllocator` use sample covariance. For domains with ≤60 bars of history (short-term crypto regimes), the sample covariance is rank-deficient. Add Ledoit-Wolf shrinkage as the default estimator in `HRPAllocator` (sklearn `LedoitWolf` is a one-line drop-in). Monitor `shrinkage_` coefficient: if it exceeds 0.8, log a warning that the allocation is approaching equal-weight.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/trading/entropy_pooling.py`
**Effort**: ~2 hrs (drop-in replacement + monitoring)

---

### 13. Marchenko-Pastur Denoising via Random Matrix Theory
**Source**: "Covariance estimation: shrinkage, random matrix theory, what else?" (implied via thread references)
**Finding**: Random matrix theory provides a principled alternative to Ledoit-Wolf for denoising covariance matrices. Under the Marchenko-Pastur distribution, eigenvalues of a random covariance matrix are bounded by:
```
λ± = σ²(1 ± √(N/T))²
```
Eigenvalues below `λ+` are noise; those above contain signal. Procedure: compute eigendecomposition of sample covariance, clip eigenvalues below `λ+` to their average (or to `λ+`), reconstruct. This is implemented in `Sibyl` already (`MarchenkoPasturDenoising` in the learning module) but its interaction with HRP deserves validation — HRP's clustering step uses a correlation distance matrix, which should be built from the *denoised* covariance.
**Action**: Confirm `HRPAllocator` uses the denoised covariance from `MarchenkoPasturDenoising` (not raw sample cov) when computing the correlation distance matrix for clustering. If not, wire in. The denoising threshold `λ+ = σ²(1 + √(N/T))²` should be recomputed at each allocation call, not hardcoded.
**Files**: `src/sibyl/trading/hrp_allocator.py`, `src/sibyl/learning/covariance_denoising.py`
**Effort**: ~1 hr (wire denoising into HRP, verify threshold is dynamic)

---

### 14. Prediction Market Microstructure: Options-to-Prediction-Market Arb is Theoretically Valid but Impractical
**Source**: "How to arbitrage options prices against prediction markets?" — https://quant.stackexchange.com/questions/78971
**Finding**: A prediction market binary contract on "price > K at expiry T" has the same payoff as a cash-or-nothing binary call option. In theory, a continuous strip of prediction tokens `[K, K+ΔK)` replicates a vanilla option — confirming the Breeden-Litzenberger connection. However, practitioners confirm this is "correct but completely impractical" due to: (a) large minimum contract sizes, (b) wide bid-ask spreads, (c) limited strike granularity on prediction markets, (d) no margin/shorting on Kalshi.

The practical arb that *does* work: when Kalshi's implied probability for a crypto price target diverges from the probability implied by the listed options chain (which Sibyl already computes via `options_implied_calculator.py`). The `ArbOrchestrator` and OCaml `arb_executor.ml` should monitor this cross-venue spread.
**Action**: Wire the B-L implied probability from the crypto options chain into the `ArbOrchestrator` as a reference price for Kalshi crypto price markets. When Kalshi price `p_kalshi` diverges from options-implied `p_options` by more than bid-ask spread + transaction costs (typically >3 cents), generate an arb signal. The `DualExchangeExecutor` can route: buy on Kalshi, hedge on Deribit (or vice versa).
**Files**: `src/sibyl/execution/arb_orchestrator.py`, `ocaml/lib/strategy/arb_executor.ml`, `src/sibyl/domains/crypto/models/options_calculator.py`
**Effort**: ~4 hrs (cross-venue probability comparison + arb signal generation)

---

### 15. Entropy Pooling (Meucci 2008) as Bayesian Generalization of Black-Litterman
**Source**: "Bayesian or Frequentist in Finance?" — https://quant.stackexchange.com/questions/16031
**Finding**: The standard quant.stackexchange view: "Black-Litterman is a tool with two main purposes: (1) blending an investor's views with some distribution, (2) an alternate approach to getting a prior on market returns (reverse optimization). It is developed further into Entropy Pooling." The Entropy Pooling (Meucci 2008) method solves:
```
minimize  KL(q || p)     s.t. E_q[g(X)] = v    (view constraints)
```
The key advantage over BL: it works with *any* prior distribution (not just Gaussian), can incorporate non-linear views (e.g., "the 5th percentile of returns will be ≥ −10%"), and produces a *full posterior distribution* rather than just a mean and covariance. For prediction markets, this is directly applicable: the prior is the model's signal distribution, the views are the prediction market prices (which encode risk-neutral probabilities).

BL in continuous form: `μ_post = μ_prior + τΣP'(PτΣP' + Ω)⁻¹(v − Pμ_prior)` where `P` = view matrix, `Ω` = view uncertainty, `v` = view vector.
**Action**: The `EntropyPoolingAllocator` already exists in Sibyl. Validate that it is incorporating prediction market prices as "views" in the KL-divergence framework — currently it may only be using it for portfolio optimization, not for combining model signals with market prices. Add a test: given a model probability of 60% and a Kalshi market price of 55%, what is the posterior probability under entropy pooling with a given view confidence? This would let the `DirectionalStrategy` blend model edge with market consensus.
**Files**: `src/sibyl/trading/entropy_pooling.py`, `src/sibyl/trading/directional.py`
**Effort**: ~3 hrs (view-encoding for prediction market prices + blending test)

---

## Not Relevant (Excluded)

- **Fixed income / interest rate models** (LIBOR, HJM, Hull-White): Sibyl trades prediction markets and crypto options, not rate derivatives. Several highly-voted QSE threads on swaption calibration and SABR for rates were found but excluded.
- **High-frequency equity market making** (sub-millisecond, co-location, ITCH feed): Sibyl operates at 1-hour+ timescales; HFT-specific latency optimization is irrelevant.
- **Credit risk / CDS pricing**: No credit instruments in Sibyl's universe.
- **Statistical arbitrage pairs trading** (cointegration, mean reversion on equity pairs): Sibyl's stat arb is already implemented; the QSE threads offered no incremental signal beyond what is in Sibyl's `StatArbStrategy`.
- **Currency carry trade / FX forwards**: Not a current domain.
- **Binomial tree for American options**: Sibyl uses BAW (Barone-Adesi-Whaley) for American pricing — already superior. QSE binomial threads offered no improvement.
- **Monte Carlo variance reduction** (control variates, antithetic sampling): Sibyl's MC simulation uses these; nothing new in the threads surveyed.

---

## Key Observation

Quant StackExchange occupies a unique niche: it sits at the intersection of academic derivation and practitioner implementation, attracting both finance PhDs (who write out full mathematical proofs in MathJax) and working quants (who annotate those proofs with production gotchas). The site's unique value versus academic papers (SSRN, arXiv) is its **documented failure modes**: threads like "Calibration of ρ in the Heston model" and "Avellaneda-Stoikov empirical estimation verification" contain the kind of calibration pitfalls that papers omit but practitioners learn expensively. For Sibyl specifically, the most actionable material is concentrated in three areas: (1) the **log-odds invariant** for prediction market time series (Item 1 above — a clean, direct fix to feature engineering), (2) the **Avellaneda-Stoikov lambda calibration procedure** with its documented pitfalls around fill-vs-jump rate confusion (Item 4), and (3) the **VRP sign convention and entry criteria** derived from the gamma P&L decomposition (Items 2 and 3). These three items collectively require ≤4 hours of implementation and address structural correctness issues rather than marginal improvements.
