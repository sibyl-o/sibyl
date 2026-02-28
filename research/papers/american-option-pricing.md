# American Option Pricing (BAW / Crank-Nicolson / Longstaff-Schwartz)

## Summary
The current OCaml derivatives engine (`black_scholes.ml`) prices European options only. American options (exercisable any time before expiry) require solving a free-boundary problem. Three complementary approaches cover the speed-accuracy spectrum: BAW analytical approximation (fastest), Crank-Nicolson finite differences (most accurate for vanilla), Longstaff-Schwartz Monte Carlo (most flexible for path-dependent).

## Key Papers
- **Barone-Adesi & Whaley 1987** — "The American Put Option Valued Analytically" — https://doi.org/10.1111/j.1540-6261.1987.tb02569.x
  - Quadratic approximation: decompose American = European + early exercise premium
  - Early exercise premium satisfies a simplified PDE with known solution
  - Fast (~10μs per option), accuracy within ~0.1% for most strikes/maturities
  - Breaks down for very deep ITM or very long-dated options

- **Longstaff & Schwartz 2001** — "Valuing American Options by Simulation" — https://doi.org/10.1093/rfs/14.1.113
  - Least-squares Monte Carlo (LSM): simulate paths, then backward regression
  - At each exercise date: regress continuation value on basis functions of state
  - Exercise if intrinsic > estimated continuation value
  - Handles arbitrary payoffs, multiple underlyings, path dependence

- **Tavella & Randall 2000** — *Pricing Financial Instruments: The Finite Difference Method*
  - Crank-Nicolson: θ=0.5 implicit scheme, O(Δx² + Δt²) convergence
  - Early exercise: max(V_continuation, V_intrinsic) at each grid point (Brennan-Schwartz)
  - Handles dividends, barriers, local vol — very general PDE framework

## Why It Works for Sibyl-DX
Deribit offers both European-style options (BTC/ETH options settle at expiry) and some products with early exercise features. More importantly, American pricing is a prerequisite for the exotic option framework — barrier options, Bermudans, and autocallables all require solving optimal stopping problems that generalize American exercise.

## OCaml Implementation Notes
- **BAW**: ~30 lines of pure math. The critical early exercise boundary S* is found by Newton iteration on a 1D equation. This is the fastest option for real-time Greeks.
- **Crank-Nicolson**: Maps to a tridiagonal system solve (Thomas algorithm). OCaml's `Float.Array` gives cache-friendly, zero-copy grid operations. The grid is a 2D array `Array.init n_time (fun _ -> Array.make n_space 0.0)`.
- **Longstaff-Schwartz**: Embarrassingly parallel across paths. With `parany`, each chunk of paths runs on a separate core. The backward regression uses Laguerre polynomial basis (3-5 terms suffice for single-asset).

## Implementation Sketch (BAW)
```ocaml
(* Barone-Adesi-Whaley approximation *)
let price_american_put ~s ~k ~r ~q ~sigma ~tau =
  let european = BlackScholes.price ~s ~k ~r ~sigma ~tau ~option_type:Put in
  if tau <= 1e-10 then Float.max (k -. s) 0.0
  else
    let m = 2.0 *. r /. (sigma *. sigma) in
    let n = 2.0 *. (r -. q) /. (sigma *. sigma) in
    let q2 = (-.(n -. 1.0) -. Float.sqrt ((n -. 1.0) ** 2.0 +. 4.0 *. m /. (1.0 -. exp (-. r *. tau)))) /. 2.0 in
    (* Newton iteration to find critical price S* *)
    let s_star = find_critical_price ~k ~r ~q ~sigma ~tau ~q2 in
    if s >= s_star then european
    else european +. (s_star -. k -. BlackScholes.price ~s:s_star ~k ~r ~sigma ~tau ~option_type:Put) *. Float.pow (s /. s_star) q2
```

## Implementation Sketch (Crank-Nicolson)
```ocaml
(* Thomas algorithm for tridiagonal solve *)
let solve_tridiagonal ~a ~b ~c ~d =
  let n = Array.length d in
  let c' = Array.make n 0.0 and d' = Array.make n 0.0 in
  c'.(0) <- c.(0) /. b.(0);
  d'.(0) <- d.(0) /. b.(0);
  for i = 1 to n - 1 do
    let m = b.(i) -. a.(i) *. c'.(i-1) in
    c'.(i) <- c.(i) /. m;
    d'.(i) <- (d.(i) -. a.(i) *. d'.(i-1)) /. m
  done;
  let x = Array.make n 0.0 in
  x.(n-1) <- d'.(n-1);
  for i = n - 2 downto 0 do
    x.(i) <- d'.(i) -. c'.(i) *. x.(i+1)
  done;
  x

(* Crank-Nicolson with early exercise *)
let price_american_fd ~s ~k ~r ~sigma ~tau ~n_space ~n_time ~option_type =
  let ds = 3.0 *. k /. Float.of_int n_space in
  let dt = tau /. Float.of_int n_time in
  let grid = Array.init n_space (fun i -> Float.of_int i *. ds) in
  (* Terminal payoff *)
  let v = Array.map (fun si -> intrinsic ~si ~k ~option_type) grid in
  (* Backward time-stepping with Brennan-Schwartz constraint *)
  for _ = n_time - 1 downto 0 do
    let v_new = crank_nicolson_step ~v ~grid ~r ~sigma ~dt ~ds in
    (* American constraint: max(continuation, intrinsic) *)
    Array.iteri (fun i vi ->
      v.(i) <- Float.max vi (intrinsic ~si:grid.(i) ~k ~option_type)
    ) v_new
  done;
  interpolate_at ~grid ~values:v ~target:s
```

## Effort: Medium
- New files: `ocaml/lib/pricing/american.ml` (~200 lines for BAW + C-N), `ocaml/lib/pricing/longstaff_schwartz.ml` (~150 lines)
- Modify: `black_scholes.ml` — add `exercise_type = European | American` variant
- Test: Validate against Broadie-Detemple test cases (known accurate prices)

## Expected Impact
- Expands tradeable instrument universe on Deribit and other exchanges
- Prerequisite for exotic option framework (barriers = American with knock conditions)
- Greeks for American options via finite differences (bump-and-reprice)
- Real-time pricing: BAW for quotes, C-N for settlement/valuation
