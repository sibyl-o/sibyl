# Hawkes Process Market Making (Self-Exciting Order Arrivals)

## Summary
The Avellaneda-Stoikov market maker in `ocaml/lib/trading/market_maker.ml` assumes order arrivals follow a Poisson process (constant intensity λ). In reality, crypto order flow is heavily clustered — a burst of fills triggers more fills (self-excitation). Hawkes processes model this clustering with a time-varying intensity λ(t) = μ + Σ α·exp(-β·(t-tᵢ)), which changes the optimal spread formula and fill probability estimates.

## Key Papers
- **Fodra & Labadie 2012** — "High Frequency Market Making with Inventory Constraints and Directional Bets" — https://arxiv.org/abs/1206.4218
  - Extends Avellaneda-Stoikov to Hawkes arrivals
  - Optimal spread widens during high-intensity bursts (more adverse selection)
  - Inventory skew remains but adapts to arrival clustering
  - Closed-form spread correction: δ_Hawkes = δ_AS + f(λ(t), α, β)

- **Guéant, Lehalle & Fernandez-Tapia 2013** — "Dealing with the Inventory Risk" — https://doi.org/10.1287/moor.2013.0619
  - Practical multi-asset A-S extension with asymmetric fill rates
  - Bid and ask fill rates modeled separately (crucial for crypto where buy/sell pressure is asymmetric)
  - Solution involves solving a system of ODEs (one per inventory level)

- **Bacry, Mastromatteo & Muzy 2015** — "Hawkes Processes in Finance" — https://doi.org/10.1142/S2382626615500057
  - Comprehensive survey: order flow, price impact, volatility clustering
  - MLE estimation of (μ, α, β) from timestamped trade data
  - Branching ratio α/β measures endogeneity (typically 0.6-0.8 in crypto)
  - Connection to VPIN: high Hawkes intensity ≈ high flow toxicity

## Why It Works for Sibyl-DX
The current market maker computes reservation price and optimal spread assuming constant arrival rate:
```
r(s,q,t) = s - q·γ·σ²·τ
δ/2 = (γ·σ²·τ + (2/γ)·ln(1 + γ/k)) / 2
```

The parameter `k` (arrival rate) is fixed. Under Hawkes, `k` becomes time-varying:
```
k(t) = μ + Σᵢ α·exp(-β·(t - tᵢ))
```

This means:
1. **After a burst of fills**: k(t) spikes → optimal spread *widens* (more adverse selection risk)
2. **During quiet periods**: k(t) decays to μ → spread *narrows* (safe to provide liquidity)
3. **Asymmetric**: bid-side and ask-side can have different (μ, α, β) — buy and sell pressure decouple

## OCaml Implementation Notes
- **Kernel computation**: The sum Σ α·exp(-β·(t-tᵢ)) is a fold over the event history. With exponential kernel, there's a recursive shortcut: λ_{n+1} = μ + (λ_n - μ)·exp(-β·(t_{n+1} - t_n)) + α. This avoids recomputing the full history and runs in O(1) per event.
- **MLE estimation**: The log-likelihood is ℓ = Σ log(λ(tᵢ)) - ∫₀ᵀ λ(t)dt. The integral has a closed form for exponential kernels. Nelder-Mead (reuse from `vol_surface.ml`) fits (μ, α, β) in <100ms.
- **No new deps**: Pure OCaml math. The recursive intensity computation is ~10 lines.

## Implementation Sketch
```ocaml
type hawkes_params = {
  mu: float;      (* baseline intensity *)
  alpha: float;   (* excitation magnitude *)
  beta: float;    (* decay rate *)
}

type hawkes_state = {
  intensity: float;  (* current λ(t) *)
  last_time: float;  (* time of last update *)
}

let initial_state params = { intensity = params.mu; last_time = 0.0 }

(* O(1) intensity update per event — exponential kernel recursion *)
let update_intensity params state ~event_time =
  let dt = event_time -. state.last_time in
  let decayed = params.mu +. (state.intensity -. params.mu) *. Float.exp (-. params.beta *. dt) in
  (* Add excitation from new event *)
  { intensity = decayed +. params.alpha; last_time = event_time }

(* Decay without new event (for quoting between fills) *)
let current_intensity params state ~now =
  let dt = now -. state.last_time in
  params.mu +. (state.intensity -. params.mu) *. Float.exp (-. params.beta *. dt)

(* Hawkes-corrected optimal half-spread *)
let hawkes_spread ~gamma ~sigma ~tau ~hawkes_intensity =
  let base = (gamma *. sigma *. sigma *. tau
              +. (2.0 /. gamma) *. Float.log (1.0 +. gamma /. hawkes_intensity)) /. 2.0 in
  base

(* Branching ratio: fraction of activity that is endogenous *)
let branching_ratio params = params.alpha /. params.beta
  (* Typical crypto: 0.6-0.8. If > 1.0, process is explosive → stop quoting *)
```

## Integration with Existing Market Maker
```ocaml
(* In market_maker.ml, replace fixed k with Hawkes intensity *)
let on_fill state ~fill_time ~side =
  let hawkes = match side with
    | Buy -> update_intensity state.hawkes_bid state.hawkes_params ~event_time:fill_time
    | Sell -> update_intensity state.hawkes_ask state.hawkes_params ~event_time:fill_time
  in
  { state with hawkes_bid = (if side = Buy then hawkes else state.hawkes_bid);
               hawkes_ask = (if side = Sell then hawkes else state.hawkes_ask) }

let compute_quotes state ~now =
  let k_bid = current_intensity state.hawkes_params state.hawkes_bid ~now in
  let k_ask = current_intensity state.hawkes_params state.hawkes_ask ~now in
  let half_spread_bid = hawkes_spread ~gamma ~sigma ~tau ~hawkes_intensity:k_bid in
  let half_spread_ask = hawkes_spread ~gamma ~sigma ~tau ~hawkes_intensity:k_ask in
  let mid = reservation_price state in
  { bid = mid -. half_spread_bid; ask = mid +. half_spread_ask }
```

## Effort: Medium
- New file: `ocaml/lib/trading/hawkes.ml` (~100 lines for kernel + MLE + state)
- Modify: `market_maker.ml` — replace fixed `k` with `HawkesIntensity.current_intensity`
- New file: `ocaml/lib/execution/fill_probability.ml` — Hawkes-informed fill rate estimation
- Depends on: `market-making-v2` (existing A-S implementation)

## Expected Impact
- More accurate spread sizing: wider during bursts, tighter during calm (improves Sharpe)
- Better fill probability estimation (Hawkes intensity → expected fills per second)
- Safety: branching ratio > 1.0 detection → auto-pause quoting (self-exciting cascade protection)
- Connects to existing flash crash detector (high Hawkes intensity ≈ high VPIN)
- Empirically: Fodra & Labadie show 15-30% improvement in fill rate prediction vs Poisson

## Recommended Reading
- Bacry, Mastromatteo & Muzy 2015 (comprehensive survey, start here)
- Fodra & Labadie 2012 (the A-S + Hawkes extension)
- Hawkes 1971 (the original point process paper, short and elegant)
- Abergel et al. — *Limit Order Books* (Chapter 5 on Hawkes processes in LOB modeling)
