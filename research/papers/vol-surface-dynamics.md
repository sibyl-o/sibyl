# Volatility Surface Dynamics (SSVI/eSSVI)

## Summary
The current SVI implementation fits per-expiry slices independently. SSVI (Surface SVI) parameterizes the *entire* volatility surface jointly, guaranteeing no calendar spread arbitrage by construction. eSSVI extends this with better wing behavior. This upgrades vol arb from "per-slice mispricing detection" to "full surface arbitrage-free fair value."

## Key Papers
- **Gatheral & Jacquier 2014** — "Arbitrage-Free SVI Volatility Surfaces" — https://doi.org/10.1080/14697688.2013.819986
  - SSVI total variance: w(k,θ) = (θ/2)·[1 + ρ·φ(θ)·k + √((φ(θ)·k + ρ)² + (1-ρ²))]
  - φ(θ) = η / (θ^γ · (1+θ)^(1-γ)) — power-law linking ATM variance to wing slope
  - Arbitrage-free conditions: ∂w/∂θ ≥ 0, butterfly condition on second derivative
  - 3 global params (η, ρ, γ) fit entire surface, not 5 params per slice

- **Hendriks & Martini 2019** — "A New Parameterization (eSSVI)" — https://ssrn.com/abstract=3377437
  - Extended SSVI: θ-dependent ρ(θ) for better short-dated smile fitting
  - Improved wing behavior at extreme strikes
  - Maintains global arbitrage-free guarantee

- **Guyon 2020** — "Joint SPX/VIX Calibration"
  - Calibrating surface to both spot options and vol-of-vol options simultaneously
  - Consistency test for any vol surface model

## Why It Works for Sibyl-DX
The vol arb strategy in `ocaml/lib/trading/vol_arb.ml` scores options by z = (market_iv - fair_iv) / fair_iv. Currently, fair_iv comes from per-slice SVI, which can have calendar spread inconsistencies between expiries. SSVI eliminates this by construction — a single 3-parameter fit produces the entire surface. This means: (1) more reliable fair values, (2) detection of *cross-expiry* mispricing, (3) surface dynamics prediction via tracking (η, ρ, γ) evolution.

## OCaml Implementation Notes
- **3 params vs 5×N**: Instead of fitting 5 SVI params per slice (N slices), fit 3 global SSVI params. Much faster calibration.
- **Arbitrage-free by construction**: The butterfly condition is built into the parameterization — no need for post-hoc arbitrage checking.
- **Surface interpolation**: Given SSVI params, interpolate IV at *any* (strike, expiry) without refitting.

## Implementation Sketch
```ocaml
type ssvi_params = {
  eta: float;    (* ATM skew scaling *)
  rho: float;    (* global correlation *)
  gamma: float;  (* power-law exponent, typically 0.3-0.7 *)
}

(* Power-law phi function *)
let phi params theta =
  params.eta /. (Float.pow theta params.gamma
                 *. Float.pow (1.0 +. theta) (1.0 -. params.gamma))

(* SSVI total variance at log-moneyness k, ATM total variance theta *)
let total_variance params ~k ~theta =
  let p = phi params theta in
  let rho = params.rho in
  (theta /. 2.0) *.
  (1.0 +. rho *. p *. k
   +. Float.sqrt ((p *. k +. rho) ** 2.0 +. (1.0 -. rho *. rho)))

(* Implied vol from total variance *)
let implied_vol params ~k ~theta ~tau =
  Float.sqrt (total_variance params ~k ~theta /. tau)
```

## Effort: Medium
- New file: `ocaml/lib/pricing/ssvi.ml` (~150 lines)
- Modify: `vol_arb.ml` to use SSVI surface as alternative fair value source
- Calibration: Nelder-Mead on 3 params (reuse existing simplex minimizer from `vol_surface.ml`)

## Expected Impact
- Eliminates calendar spread arbitrage in fair value surface
- Enables cross-expiry vol arb signals (currently only intra-expiry)
- 3-param tracking (η, ρ, γ) gives vol surface dynamics prediction
- Foundation for term structure trading strategies
