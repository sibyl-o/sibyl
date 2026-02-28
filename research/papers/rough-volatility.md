# Rough Volatility Models (rBergomi, Quintic OU)

## Summary
Empirical evidence shows that log-volatility behaves like a fractional Brownian motion with Hurst exponent H ≈ 0.1 (much rougher than Brownian motion's H = 0.5). This "rough" behavior explains the power-law ATM skew observed in option markets and has become the frontier of volatility modeling. The Quintic OU model (2024) makes rough vol practical for production calibration.

## Key Papers
- **Gatheral, Jaisson & Rosenbaum 2018** — "Volatility is Rough" — https://doi.org/10.1080/14697688.2017.1393551
  - Empirical: log realized vol increments scale as Δt^H with H ≈ 0.1 across all asset classes
  - Implies: vol has infinite variation, long memory, and rougher paths than price itself
  - ATM skew scales as τ^{H-1/2} ≈ τ^{-0.4}, matching market data far better than Heston's τ^{-1/2}

- **Bayer, Friz & Gatheral 2016** — "Pricing Under Rough Volatility" — https://doi.org/10.1080/14697688.2015.1099717
  - rBergomi model: V(t) = ξ₀(t)·exp(η·Ŵ^H(t) - η²t^{2H}/2)
  - Ŵ^H is a Volterra process (integral of fBM kernel against Brownian motion)
  - Hybrid simulation scheme: exact for small t, Euler for large t
  - 2 free parameters (η, ρ) + forward variance curve ξ₀(t)

- **Jaber, Illand & Li 2024** — "Quintic OU Model" — https://arxiv.org/abs/2212.01159
  - Polynomial drift: b(x) = Σ bᵢxⁱ (quintic, i.e., 5 terms)
  - Markovian lift of rough vol — avoids non-Markovian simulation overhead
  - Joint SPX + VIX calibration in seconds (vs hours for rBergomi)
  - Production-viable: no fractional calculus at runtime, just solve an ODE

## Why It Works for Sibyl-DX
Crypto vol is empirically rougher than equity vol (H ≈ 0.07-0.12 for BTC options on Deribit). The current SVI surface captures the snapshot but not the *dynamics* of why skew has its shape. Rough vol provides:
1. **Better skew prediction**: ATM skew ∝ τ^{H-1/2} is a single parameter, not a fitted curve
2. **Forward vol forecasting**: rough vol paths have predictable mean-reversion at short horizons
3. **Variance swap pricing**: exact under rough vol, approximate under SVI

## OCaml Implementation Notes
- **rBergomi**: The Volterra kernel K(t,s) = (t-s)^{H-1/2} requires careful numerical integration. OCaml's deterministic memory model avoids GC pauses during Monte Carlo simulation.
- **Quintic OU**: The key advantage is that it's Markovian — solve a 2D ODE system instead of a path-dependent integral. This maps to OCaml's `Array.init` + Euler stepper, no special libraries needed.
- **Hybrid scheme**: Bayer et al.'s hybrid scheme (exact kernel at short lags, truncated at long lags) balances accuracy vs speed. OCaml's `Float.Array` gives cache-friendly memory layout for the simulation grid.

## Implementation Sketch (Quintic OU)
```ocaml
type quintic_params = {
  b: float array;   (* polynomial coefficients b0..b5 *)
  sigma: float;     (* diffusion coefficient *)
  rho: float;       (* spot-vol correlation *)
  x0: float;        (* initial log-vol state *)
}

(* Quintic drift *)
let drift params x =
  let b = params.b in
  b.(0) +. b.(1) *. x +. b.(2) *. x *. x
  +. b.(3) *. x *. x *. x +. b.(4) *. x *. x *. x *. x
  +. b.(5) *. x *. x *. x *. x *. x

(* Euler step for the Markovian lift *)
let step params ~dt ~dw x =
  x +. drift params x *. dt +. params.sigma *. Float.sqrt dt *. dw
```

## Effort: High
- Depends on: `stoch-vol-calibration` (Heston), `vol-surface-dynamics` (SSVI)
- New files: `ocaml/lib/pricing/rough_vol.ml`, `ocaml/lib/pricing/quintic_ou.ml`
- Research step: Estimate H from BTC/ETH realized vol (requires tick data analysis)
- Calibration: Quintic OU params from Deribit option chain → Levenberg-Marquardt

## Expected Impact
- State-of-the-art vol modeling for crypto derivatives
- Improved vol arb signals via rough vol fair values
- Forward vol forecasting for regime detection
- Foundation for variance swap and VIX-like product pricing

## Recommended Reading Path
1. Gatheral — *The Volatility Surface* (background on smile dynamics)
2. Gatheral, Jaisson & Rosenbaum 2018 (the empirical evidence paper)
3. Bayer, Friz & Gatheral 2016 (rBergomi model definition)
4. Jaber, Illand & Li 2024 (Quintic OU — production implementation target)
