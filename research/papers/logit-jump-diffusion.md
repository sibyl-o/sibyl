# Logit Jump-Diffusion Kernel for Prediction Markets

## Summary
The first principled pricing framework for prediction markets — analogous to what Black-Scholes did for options. Models the log-odds of event probability as correlated jump-diffusions, enabling: belief-volatility surfaces, variance/correlation/corridor instruments, and first-passage probabilities for binary contracts on Kalshi/Polymarket.

## Key Paper
- **"Toward Black-Scholes for Prediction Markets: A Unified Kernel and Market Maker's Handbook"** — arXiv:2510.15205, Oct 2025
  - Transform: p → logit(p) = ln(p/(1-p)), model logit as jump-diffusion
  - EM algorithm separates diffusion (smooth belief evolution) from jumps (news events)
  - Belief-volatility: σ_logit maps to implied probability uncertainty (analogous to implied vol)
  - First-passage: probability that p crosses a threshold before expiry (barrier-like)
  - Corridor instruments: pay if p stays within [a,b] through [t₁,t₂]
  - Correlation structure: multi-event portfolios via correlated logit processes

## Why It Works for Sibyl
This is the highest-ROI item for Sibyl because it applies to ALL 6 domains (not just crypto derivatives). Every Kalshi and Polymarket contract is a binary event. Currently, Sibyl prices these via ML model probability → Kelly sizing. The logit jump-diffusion adds:

1. **Implied belief-volatility**: analogous to options IV — tells you how uncertain the market is about the event, not just the point estimate
2. **Fair value from dynamics**: price contracts based on how rapidly beliefs are diffusing, not just current probability
3. **Cross-contract relative value**: correlation structure between events enables portfolio-level hedging
4. **First-passage signals**: probability of hitting a price target before expiry → timing decisions
5. **Jump detection**: EM separates news-driven jumps from noise — trades immediately after jumps have different expected returns than during smooth diffusion

## OCaml Implementation Notes
The logit-space Black-Scholes formula is:
```
C_logit(p, K, σ, τ) = p·Φ(d₁) - K·Φ(d₂)
where d₁ = [logit(p) - logit(K) + σ²τ/2] / (σ√τ)
      d₂ = d₁ - σ√τ
```

This is structurally identical to BS but in logit space. The OCaml `black_scholes.ml` can be extended with a `Logit` module that wraps the same arithmetic with the logit transform.

For jump-diffusion:
```
dX(t) = μ dt + σ dW(t) + J dN(t)
where X = logit(p), J ~ N(μ_J, σ_J²), N(t) ~ Poisson(λ)
```
The EM algorithm alternates:
- E-step: classify each price change as jump or diffusion (Bayesian posterior)
- M-step: re-estimate (σ, λ, μ_J, σ_J) from classified changes

## Implementation Sketch
```ocaml
(* Logit-space pricing *)
let logit p = Float.log (p /. (1.0 -. p))
let inv_logit x = 1.0 /. (1.0 +. Float.exp (-.x))

type logit_params = {
  sigma: float;    (* belief volatility in logit space *)
  lambda: float;   (* jump arrival rate *)
  mu_j: float;     (* mean jump size *)
  sigma_j: float;  (* jump size volatility *)
}

(* Belief-vol implied from market prices *)
let implied_belief_vol ~market_price ~fair_prob ~tau =
  (* Newton-Raphson on logit-space BS formula *)
  let target = market_price in
  let rec newton sigma iter =
    if iter > 50 then sigma
    else
      let price = logit_bs_price ~p:fair_prob ~k:0.5 ~sigma ~tau in
      let vega = logit_bs_vega ~p:fair_prob ~k:0.5 ~sigma ~tau in
      let sigma' = sigma -. (price -. target) /. vega in
      if Float.abs (sigma' -. sigma) < 1e-8 then sigma'
      else newton sigma' (iter + 1)
  in
  newton 0.5 0

(* EM jump-diffusion calibration *)
let em_calibrate ~price_changes ~dt ~n_iter =
  (* Initialize: all changes are diffusion *)
  let sigma = ref (stddev price_changes) in
  let lambda = ref 0.1 in
  let mu_j = ref 0.0 in
  let sigma_j = ref (2.0 *. !sigma) in
  for _ = 1 to n_iter do
    (* E-step: posterior probability each change is a jump *)
    let jump_probs = Array.map (fun dx ->
      let p_diff = normal_pdf dx ~mu:0.0 ~sigma:!sigma in
      let p_jump = normal_pdf dx ~mu:!mu_j ~sigma:(Float.sqrt (!sigma *. !sigma +. !sigma_j *. !sigma_j)) in
      let p_j = !lambda *. dt *. p_jump in
      let p_d = (1.0 -. !lambda *. dt) *. p_diff in
      p_j /. (p_j +. p_d)
    ) price_changes in
    (* M-step: re-estimate parameters *)
    ...
  done;
  { sigma = !sigma; lambda = !lambda; mu_j = !mu_j; sigma_j = !sigma_j }
```

## Effort: Medium
- New files: `ocaml/lib/pricing/logit_diffusion.ml` (~200 lines), `src/sibyl/domains/shared/logit_diffusion.py` (~300 lines for EM calibration)
- Modify: `src/sibyl/trading/directional.py` — use belief-vol as additional edge signal
- Cross-domain: applies to ALL 6 domains on Kalshi, not just crypto

## Expected Impact
- First principled pricing framework for Sibyl's primary market (Kalshi binary contracts)
- Belief-volatility surface: cross-contract relative value across strikes and expiries
- Jump detection: filter signal-driven moves from noise for better entry timing
- Foundation for prediction market derivatives (variance swaps on belief-vol, correlation products)
- Cross-domain: NFL, economics, weather, MLB, NHL all benefit equally

## Why This Is #1 Priority
This paper was written specifically for prediction markets. Sibyl's entire business is prediction markets. Every other item in the registry improves one domain or one component. This item improves the fundamental pricing framework for ALL contracts across ALL domains.
