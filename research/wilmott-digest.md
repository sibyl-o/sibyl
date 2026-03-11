# Wilmott Forums & Articles Research Digest — Actionable Items for Sibyl

**Source**: wilmott.com + forum.wilmott.com (quant finance community since 2001; magazine articles, forum threads, and associated academic papers)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented
**Note**: wilmott.com returns 403 on direct fetches; content extracted from search snippets, cached PDFs, and referenced papers (Sepp, Ahmad-Wilmott, Whalley-Wilmott, Hagan et al.)

---

## Tier 1: High Impact, Low Effort

### 1. Discrete Delta-Hedging P&L Formula (Ahmad-Wilmott)
**Source**: Ahmad & Wilmott, "Which Free Lunch Would You Like Today, Sir?" (Wilmott Magazine 2005) + Sepp (2017)
**Finding**: The P&L of a delta-hedged option position decomposes exactly:
```
Total P&L = Σ (σ_imp² - σ_real²(n)) × 0.5 × Γ(n-1) × S(n-1)² × δt(n)
```
Expected P&L = `(σ_imp² - σ_real²) × 0.5 × Γ₀ × S₀² × T` — **independent of hedging frequency**. Risk (P&L variance) *is* frequency-dependent: `P&L_vol(f) = √(σ_returns²/f + σ_residual²)`. Transaction costs scale as `√(f)`. The three volatilities matter: true (unknown), implied (market), hedge (trader's choice). Hedging with implied vol: profit guaranteed if on right side of IV-RV spread. Hedging with realized vol: path-independent P&L but volatile intermediate marks.
**Action**: Wire this formula into `ImplementationShortfallTracker` and `TransactionCostAnalyzer` for VRP strategy P&L attribution. Use it to decompose VRP P&L into gamma scalping + theta decay + transaction cost components. The expected-P&L formula validates our VRP entry criterion: only enter when `σ_imp² - σ_real² > 2 × transaction_cost_rate`.
**Files**: `src/sibyl/monitoring/implementation_shortfall.py`, `src/sibyl/monitoring/tca.py`, `src/sibyl/trading/vrp_harvest.py`
**Effort**: ~1 hr (formula implementation, all pieces exist)

### 2. Whalley-Wilmott Hedging Bandwidth
**Source**: Whalley & Wilmott (1997, Math Finance); Sepp (2017) extensions
**Finding**: Optimal delta hedge bandwidth (no-transaction band half-width):
```
w = (3 × c × Γ² × S / (2 × a))^(1/3)
```
where `c` = transaction cost rate, `Γ` = option gamma, `S` = spot price, `a` = risk-aversion coefficient. Key properties: bandwidth is proportional to **Γ^(2/3)** — rehedge more frequently in high-gamma regions. For a fixed number of rehedges over an option's life, equal-interval rebalancing is **suboptimal** — Whalley-Wilmott bandwidth achieves same risk reduction with 10 rehedges as 25 equal-interval ones. Hedging error ∝ √(δt) × Γ (path-dependent).
**Action**: Replace fixed-interval rebalancing in `AlgoExecution` and OCaml delta hedger with Whalley-Wilmott bandwidth trigger. Only rehedge when delta deviation from target exceeds `w`. This directly reduces transaction costs for VRP and vol arb strategies. The `PFHedge` Python library has a reference implementation (`pfhedge.nn.WhalleyWilmott`).
**Files**: `src/sibyl/execution/algo_execution.py`, `ocaml/lib/strategy/delta_hedge.ml`
**Effort**: ~2 hrs

### 3. Optimal Hedging Frequency via Sharpe Maximization (Sepp)
**Source**: Sepp, "When You Hedge Discretely" (SSRN, Wilmott ecosystem)
**Finding**: Sharpe ratio of delta-hedged vol trade is a **humped function** of hedging frequency — there exists a unique optimum balancing risk reduction (↑ with frequency) against transaction costs (↑ with √frequency). Under SVJ (stochastic vol + jumps) model, optimal frequency is *lower* and optimal Sharpe is *lower* than under simple diffusion — jumps create irreducible residual variance. Break-even return for short straddle: `σ_imp × √(δt)`. Band-based triggers and time-based rebalancing have first-order equivalence — convert optimal frequency to operational bandwidth rules.
**Action**: Add `optimal_hedge_frequency()` to VRP strategy that numerically maximizes Sharpe given current IV, estimated RV, transaction costs, and gamma. Use this to set rebalancing cadence rather than fixed intervals. Particularly valuable for Kalshi/Polymarket where spreads are wide and variable.
**Files**: `src/sibyl/trading/vrp_harvest.py`, `src/sibyl/execution/algo_execution.py`
**Effort**: ~2 hrs (numerical optimization, ~20 lines)

### 4. SABR Hagan Formula Accuracy Limits
**Source**: Hagan et al., "Managing Smile Risk" (Wilmott Magazine 2002); Hagan, "Arbitrage-Free SABR" (Wilmott 2014)
**Finding**: The original SABR implied vol formula (Hagan 2002) is O(ε²) accurate but **breaks down in the wings** — can produce negative densities and butterfly arbitrage for low strikes. The β exponent controls backbone: β=0 (Gaussian) → steep downward backbone, β=1 (lognormal) → flat backbone. Omitting the higher-order correction term causes >3% relative error in extreme cases. The 2014 "Arbitrage-Free SABR" paper fixes wing behavior via absorbing boundary at zero.
**Action**: Audit Sibyl's SVI/SABR implementation in OCaml `vol_surface.ml`. If using Hagan 2002 formula, add arbitrage check: verify butterfly spreads are non-negative at all strikes. For low strikes (< 0.5 × ATM), switch to arbitrage-free SABR or verify SVI parameterization doesn't violate no-arbitrage. Add a `sabr_arb_check()` diagnostic.
**Files**: `ocaml/lib/pricing/vol_surface.ml`, `src/sibyl/domains/crypto/svi_surface.py`
**Effort**: ~1 hr (diagnostic + boundary check)

---

## Tier 2: High Impact, Medium Effort

### 5. Uncertain Volatility Model (Worst-Case Option Bounds)
**Source**: Avellaneda-Levy-Parás (1995); Wilmott-Howison-Dewynne (uncertain params)
**Finding**: When volatility is unknown but bounded in `[σ_min, σ_max]`, option prices satisfy the **Black-Scholes-Barenblatt (BSB) equation** — a nonlinear PDE where you use σ_max when gamma > 0 (worst case for short options) and σ_min when gamma < 0. This gives a certainty interval [V_low, V_high] for the option price. Width of the band = model risk measure. Key insight: use standard traded options as static hedges to reduce the residual, then apply uncertain vol only to the unhedgeable piece — this produces the **tightest** price bounds.
**Action**: Add `UncertainVolPricer` that computes [V_low, V_high] given a vol band. Use as a model risk diagnostic for options-implied probability: when the uncertainty band is wide (>5%), flag the signal as low-confidence. For VRP strategy: if uncertain vol band spans the implied vol (i.e., we can't tell if IV > RV), skip the trade.
**Files**: New `src/sibyl/domains/crypto/uncertain_vol.py`, `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~4 hrs (BSB solver + integration)

### 6. Three-Volatility Framework for Vol Arb (Ahmad-Wilmott)
**Source**: Ahmad & Wilmott (2005)
**Finding**: There are three distinct volatilities: (1) **true** σ (unknown, governs actual returns), (2) **implied** σ_imp (from market option prices), (3) **hedge** σ_h (trader's choice for delta computation). Each combination produces different P&L distributions:
- Hedge with σ_imp → P&L locked in at trade inception, no path dependency in expectation, but high variance
- Hedge with σ_h = your forecast → lower variance but path-dependent P&L, intermediate marks can be negative
- Optimal portfolio: diversify across strikes and maturities to minimize variance for given expected P&L. Optimal weights solve a mean-variance problem over the gamma profile.
**Action**: Add hedge vol selection logic to OCaml delta hedger. Currently hedges with implied — add option to hedge with "model vol" (EWMA forecast from `VolatilityTracker`). For portfolios of options (vol arb book), compute optimal weights across strikes to minimize P&L variance using the Ahmad-Wilmott covariance formula. This is the theoretical foundation for our deep hedger's objective function.
**Files**: `ocaml/lib/strategy/delta_hedge.ml`, `ocaml/lib/strategy/vol_arb.ml`
**Effort**: ~4 hrs

### 7. Prospect-Kelly for Fat-Tailed Returns
**Source**: Osorio, "Prospect-Theory Approach to Kelly Criterion for Fat-Tail Portfolios" (Wilmott Journal 2008)
**Finding**: For Student-t distributed returns (fat tails), the standard Kelly fraction is **too aggressive**. The "Prospect-Kelly" framework replaces log utility with a log-prospect function that gives increased weight to low-probability tail events via power decision weights. Traditional fractional Kelly (e.g., half-Kelly) emerges as a **special case**. The optimal fraction decreases as tail fatness increases (lower degrees of freedom ν). Key result: for ν=3 (very fat tails, typical of crypto), optimal fraction can be 40-60% of the Gaussian Kelly.
**Action**: Estimate tail index ν from recent return kurtosis. Scale Kelly fraction by a fat-tail adjustment: `kelly_adj = min(1.0, (ν - 2) / ν)` for ν > 2 (undefined for ν ≤ 2 → cap at minimum). This naturally reduces to full Kelly for normal returns (ν → ∞) and aggressively cuts for fat tails. Wire into `VolatilityTracker.kelly_scale()`.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `src/sibyl/risk/drawdown_predictor.py`
**Effort**: ~2 hrs (kurtosis estimation + scaling formula)

### 8. SSVI/SVI Failure in Modern Equity Vol Surfaces
**Source**: Timothy Klassen interview (Wilmott, "Strange News from the Volatility Surface")
**Finding**: "Simple curves like SSVI, SVI, or SABR work less and less often. Obviously, those curves have not worked for liquid equity names for 10 or almost 15 years." The influx of retail traders created "more extreme wings in vol surfaces of many underlyers, both in terms of the wider range of strikes traded and the volatilities in the wings themselves." Vol surface calibration now requires fancier models — SLVJ (stochastic local vol + jumps) or rough volatility for exotic/structured products. Rough volatility is "much easier to calibrate if one has as input a sensible vol surface that extends to all strikes."
**Action**: Sibyl uses SVI for crypto vol surface. For crypto options (Deribit), SVI may still work given thinner markets. Add a **fit quality diagnostic**: compute max absolute error across strikes after SVI calibration. If MAE > 1 vol point, flag and consider switching to a cubic spline interpolation + arbitrage correction (Roger Lee's moment formula for wing behavior). Track this diagnostic over time to detect when SVI stops fitting.
**Files**: `src/sibyl/domains/crypto/svi_surface.py`
**Effort**: ~2 hrs (diagnostic + fallback interpolator)

---

## Tier 3: Medium Impact, Low-Medium Effort

### 9. Heston Model Numerical Stability Fix
**Source**: Kahl & Jäckel, "Not-So-Complex Logarithms in the Heston Model" (Wilmott Magazine)
**Finding**: Heston's semi-analytic formula requires complex logarithms in the inverse Fourier integration, causing numerical instability for moderate-to-long maturities or strong mean reversion. The instability is from the complex **power function** (not logarithm per se). Kahl-Jäckel provide a rotation-count algorithm that makes Heston pricing robust for "practically all levels of parameters and even maturities of many decades."
**Action**: Audit OCaml `heston.ml` pricer. If using standard formulation (Heston 1993), add Kahl-Jäckel's branch-cut correction. Test with: κ=5.0, θ=0.04, ξ=1.0, ρ=-0.7, T=10yr — this breaks naive implementations. The fix is ~10 lines of rotation counting in the characteristic function evaluation.
**Files**: `ocaml/lib/pricing/heston.ml`
**Effort**: ~2 hrs

### 10. AAD (Adjoint Algorithmic Differentiation) for Greeks
**Source**: Wilmott articles on AAD; Capriotti & Giles (Wilmott 2010)
**Finding**: Adjoint AD computes ALL Greeks (delta, gamma, vega, theta, rho, vanna, vomma) in a single backward pass at < 4× the cost of a single forward pricing evaluation — **independent of the number of risk factors**. Traditional finite-difference bumping requires 2N+1 evaluations for N risk factors. For MC-based pricing with 50+ risk factors, AAD is ~25× faster. Exploits chain rule via backward propagation (same principle as neural network backprop).
**Action**: Low priority for now — Sibyl's options pricing uses analytic Greeks (BS, BAW) where AAD isn't needed. But for the Heston/Rough Heston MC pricer in OCaml, AAD would dramatically speed up Greek computation. Python implementation possible via `jax.grad` or `torch.autograd`. Flag for future OCaml integration when vol arb book grows.
**Files**: Future: `ocaml/lib/pricing/aad.ml`
**Effort**: ~8 hrs (OCaml AD library integration)

### 11. Market Price of Interest-Rate Risk (Ahmad-Wilmott)
**Source**: Ahmad & Wilmott, "The Market Price of Interest-Rate Risk" (Wilmott Magazine 2007)
**Finding**: In incomplete markets, the Market Price of Risk (MPR) quantifies how unhedgeable risk is priced. For fixed income: MPR of interest rate risk can be estimated from the yield curve using Nelson-Siegel decomposition. The MPR is time-varying and correlates with "fear and greed" regimes. When MPR is high, term premium is high — this is exploitable for FOMC cycle trading. The framework uses an affine model with Nelson-Siegel components.
**Action**: Extract implied MPR from the yield curve (using existing FRED data: DGS2, DGS10, DGS30). When MPR spikes (high term premium), economics model should increase probability of Fed cuts. This complements the 2Y ROC feature from Quantocracy digest. Add `market_price_of_risk` as a feature in economics extractor.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`
**Effort**: ~2 hrs (Nelson-Siegel fit + MPR extraction from FRED yields)

### 12. RBF Meshless Methods for Option Pricing
**Source**: Wilmott, "Option Pricing with Radial Basis Functions" (tutorial)
**Finding**: RBF methods solve BS PDE on irregular grids without mesh generation. Advantages over finite differences: (a) handles American options naturally via Newton iteration on free boundary, (b) barrier options without grid alignment to barrier, (c) higher-order accuracy with fewer nodes. Thin-plate spline and multiquadric RBFs work best. Local RBF-FD (finite difference on RBF stencils) avoids ill-conditioning of global RBF — sparse matrices, same accuracy.
**Action**: Lower priority. OCaml's Heston/BS pricing uses finite differences currently. RBF could replace for American option pricing (BAW approximation has known inaccuracies for deep ITM/long-dated). If American option pricing accuracy becomes a bottleneck for equities options signal generator, consider RBF-FD implementation.
**Files**: Future: `ocaml/lib/pricing/rbf_pricer.ml`
**Effort**: ~6 hrs

---

## Tier 4: Lower Priority / Future Reference

### 13. "Where Quants Go Wrong" — Model Risk Principles
**Source**: Wilmott (2009), Wilmott Journal
**Finding**: 12 lessons distilled: (1) models are not reality, (2) calibration ≠ correctness, (3) beware of parameter instability, (4) diversify models not just positions, (5) vol of vol matters more than vol, (6) correlation is unstable, (7) fat tails are the norm not the exception. Moving attention from complexity toward robustness is required.
**Action**: Sibyl already uses ensemble methods (DirichletStacker) for model diversification. Validate: ensure we never rely on a single model's output for position sizing. The "vol of vol" point reinforces adding EGARCH (Quantocracy item 6) — capturing asymmetric vol dynamics.

### 14. Volatility: Trading Time vs Calendar Time
**Source**: Wilmott, "Volatility: Time and Black–Scholes–Merton"
**Finding**: Options should be priced using "trading time" (business days) not calendar time. Weekend/holiday decay is uncertain — Wilmott recommends 252 trading days/year for vol scaling, not 365. This affects time-to-expiry calculations for all options-implied methods.
**Action**: Audit `OptionsImpliedCalculator` — verify `days_to_expiry` uses trading days. Currently uses `days_to_expiry / 365.0` — should be `trading_days / 252.0` for consistency with vol conventions. Simple fix but impacts all options-implied probability calculations.

### 15. Sensible SABR Sensitivities (Hedging Portfolio Selection)
**Source**: Wilmott, "Sensible Sensitivities for the SABR Model"
**Finding**: When SABR is calibrated to more market volatilities than model parameters, the hedging portfolio is non-unique. Need to choose Vegas that satisfy trader intuition — typically vega-bucketed by expiry and strike region. The SABR model's popularity for rates (swaptions, caplets) means its calibration folklore applies to any vol surface model.
**Action**: Document for reference. Sibyl's SVI calibration is strike-only (single expiry), avoiding the multi-expiry non-uniqueness issue. Relevant if expanding to full vol surface (strike × expiry) calibration.

---

## Cross-References with Other Digests

| Wilmott Item | Related Item | Synergy |
|-------------|-------------|---------|
| 1. Delta-hedge P&L (Ahmad-Wilmott) | Quantocracy #6 (EGARCH) | EGARCH asymmetric vol feeds into P&L formula's σ_real² |
| 2. Whalley-Wilmott bandwidth | Elite Trader #6 (IS Zero) | Both optimize execution to reduce transaction costs |
| 3. Optimal hedge frequency (Sepp) | Elite Trader #1 (VRP regime) | VIX-conditional optimal frequency (wider bandwidth in high VIX) |
| 5. Uncertain vol model | Quantocracy #11 (Breeden-Litzenberger) | B-L gives model-free prices; uncertain vol gives model-risk bounds |
| 7. Prospect-Kelly | Elite Trader #8 (leverage-drawdown) | Both address fat-tail risk in position sizing |
| 8. SVI failure diagnostic | Quantocracy #8 (dealer gamma) | Dealer gamma distorts vol surface → SVI fit quality degrades |
| 11. Market price of risk | Quantocracy #2 (2Y Treasury ROC) | Both capture term premium / FOMC cycle signal |

## Key Observation

Wilmott's value is **theoretical foundations with practitioner edge** — the delta-hedging P&L decomposition (item 1), Whalley-Wilmott bandwidth (item 2), and uncertain volatility framework (item 5) are rigorous results that directly improve execution and risk management. Unlike Elite Trader (operational wisdom) or Quantocracy (empirical signals), Wilmott provides the *mathematical machinery* that makes the other insights implementable correctly. The highest-value items are the ones that bridge theory to Sibyl's existing OCaml derivatives engine and Python VRP strategy.

## Not Relevant (Excluded)

- **CQF course material** — educational program, not actionable research
- **Interest rate exotic pricing** (Markov functional, BGM) — Sibyl doesn't trade IR exotics
- **Credit derivatives** (bail-in probability, CDS) — not in Sibyl's domain scope
- **Numerical methods for PDEs** (Crank-Nicolson, ADI) — Sibyl's OCaml pricer already has FD solvers
- **Paul Wilmott biographical content** — not technical
- **Most forum threads** — Wilmott forum returns 403; what's indexable in search is mostly question-level content with practitioner answers that lack the depth of the magazine articles
