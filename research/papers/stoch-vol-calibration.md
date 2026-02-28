# Stochastic Volatility Model Calibration (Heston/SABR/rBergomi)

## Summary
The current SVI vol surface in `ocaml/lib/pricing/vol_surface.ml` fits a static snapshot of the implied volatility smile per expiry. Stochastic volatility models (Heston, SABR) explain *why* the smile has its shape by modeling vol as a random process correlated with the underlying. This enables: (1) better vol arb scoring via model-implied fair IVs, (2) Greeks that account for vol-of-vol (vanna, volga), (3) forward-starting option pricing.

## Key Papers
- **Heston 1993** — "A Closed-Form Solution for Options with Stochastic Volatility" — https://doi.org/10.1093/rfs/6.2.327
  - dS = μS dt + √v S dW₁, dv = κ(θ-v) dt + σ√v dW₂, corr(dW₁,dW₂) = ρ
  - Closed-form characteristic function → FFT/COS method for option prices
  - 5 parameters: v₀, κ (mean reversion speed), θ (long-run variance), σ (vol of vol), ρ (correlation)

- **Hagan et al. 2002** — "Managing Smile Risk" (SABR model)
  - σ_BS(K) ≈ α·z/x(z) · [1 + correction terms]
  - Direct implied vol formula (no numerical integration), fast calibration
  - Natural parameterization: α (ATM vol), β (backbone), ρ (skew), ν (vol of vol)

- **Gatheral, Jaisson & Rosenbaum 2018** — "Volatility is Rough"
  - Log-vol is a fractional Brownian motion with Hurst exponent H ≈ 0.1
  - Explains power-law ATM skew: ψ(τ) ~ τ^{H-1/2}
  - rBergomi model: σ(t) = exp(η·W^H(t) - η²t^{2H}/2) where W^H is fBM

## Why It Works for Sibyl-DX
The OCaml derivatives engine currently uses SVI for vol surface fitting. SVI is a *static* parameterization — it describes the smile shape but says nothing about dynamics. Heston adds dynamics (how the smile evolves), SABR adds backbone modeling (how vol changes with spot), and rough vol explains the microstructure of vol itself. Each level adds predictive power for the vol arb strategy.

## OCaml Implementation Notes
- **Heston**: The characteristic function involves complex arithmetic. OCaml's `Complex` module handles this natively. Gauss-Laguerre quadrature (15-32 points) for the Fourier integral is fast and deterministic — no Monte Carlo variance.
- **SABR**: The Hagan formula is ~20 lines of OCaml. Calibration fits 3 free params (α, ρ, ν) given β=1 for lognormal or β=0 for normal backbone.
- **No new deps**: All computation is pure OCaml math. No external libraries needed.

## Implementation Sketch (Heston)
```ocaml
type heston_params = {
  v0: float;       (* initial variance *)
  kappa: float;    (* mean reversion speed *)
  theta: float;    (* long-run variance *)
  sigma: float;    (* vol of vol *)
  rho: float;      (* spot-vol correlation *)
}

(* Characteristic function for log-price *)
let char_func params ~r ~tau ~u =
  let open Complex in
  let d = sqrt (((rho*sigma*u*i - kappa)^2) - sigma^2*(-u*i - u*u)) in
  let g = (kappa - rho*sigma*u*i - d) / (kappa - rho*sigma*u*i + d) in
  (* ... Heston closed-form *)

(* Price via COS method (Fang & Oosterlee 2008) — faster than FFT *)
let price params ~s ~k ~r ~tau ~option_type =
  let n_terms = 128 in
  (* Cosine expansion of the density from characteristic function *)
  ...
```

## Effort: High
- New files: `ocaml/lib/pricing/heston.ml`, `ocaml/lib/pricing/sabr.ml`
- Modify: `ocaml/lib/pricing/vol_surface.ml` to support Heston-calibrated surfaces
- Testing: Validate against known Heston prices (Albrecher et al. test cases)
- Calibration: Levenberg-Marquardt on market IVs → Heston params

## Expected Impact
- More accurate fair values for vol arb (model-implied vs market IV gap)
- Vol-of-vol Greeks (vanna, volga) for better delta hedging under smile moves
- Foundation for rough vol (rBergomi builds on Heston's mean-reverting variance)
- Forward-starting option support (variance swap pricing)

## Recommended Textbooks
- Gatheral — *The Volatility Surface* (Chapters 3-5: SVI → Heston → dynamics)
- Bergomi — *Stochastic Volatility Modeling* (the practitioner's reference)
- Rouah — *The Heston Model and Its Extensions in VBA* (portable to OCaml)
