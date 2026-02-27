# Sibyl-DX Phase 5: Vol Arb + VPIN + Almgren-Chriss

**Date**: 2026-02-26
**Scope**: ~500 LOC, 3 new files, 5 modified files, ~45 new tests (total: ~250)
**Dependencies**: Phase 4 complete (kill switch, IPC bridge, position limits)

## Overview

Phase 5 builds a complete strategy→risk→execution pipeline in OCaml:
- **Vol arb strategy**: trade IV mispricing relative to fitted SVI surface
- **VPIN risk gate**: suppress entries during toxic order flow
- **Almgren-Chriss scheduler**: optimally slice large orders across multiple cycles

Together these give the OCaml arm its first alpha-generating strategy (beyond hedging), a microstructure risk layer, and intelligent execution.

## Architecture

```
Options chain orderbooks
        │
        ▼
   Fit SVI surface (Nelder-Mead)
        │
        ▼
   Vol arb: z-score each option vs fair IV
        │
        ▼
   Generate signals (buy underpriced, sell overpriced)
   + delta hedge per signal
        │
        ▼
   VPIN gate: check order flow toxicity
   (block if VPIN > 0.7, scale if > 0.5)
        │
        ▼
   Almgren-Chriss: slice large orders into N steps
        │
        ▼
   Execute (per-cycle slice from queue)
```

## Batch 5a: SVI Fitter + Vol Arb Strategy

### SVI Fitter (addition to `lib/pricing/vol_surface.ml`, ~80 LOC)

Nelder-Mead simplex minimizer for fitting 5-parameter SVI to market observations.

**Nelder-Mead algorithm**: Derivative-free simplex optimizer. Maintains 6 points (N+1 for N=5 params), iteratively reflects/expands/contracts the worst point. Standard coefficients: alpha=1 (reflection), gamma=2 (expansion), rho=0.5 (contraction), sigma=0.5 (shrink).

**Objective**:
```
L(a,b,rho,m,sigma) = (1/N) * sum_i (w_market_i - w_svi(k_i; params))^2
                     + 1e6 * max(0, -b)
                     + 1e6 * max(0, |rho| - 0.999)
                     + 1e6 * max(0, -sigma)
```

Where `w_market_i = iv_i^2 * tte_i` and `k_i = ln(strike_i / spot)`.

**Initial guess**: `a = median(w)`, `b = 0.1`, `rho = -0.3`, `m = 0.0`, `sigma = 0.1`.

**Interface**:
```ocaml
val minimize
  :  f:(float array -> float)
  -> x0:float array
  -> ?max_iter:int        (* default 1000 *)
  -> ?tol:float           (* default 1e-8 *)
  -> unit
  -> float array

val fit : vol_point list -> spot:float -> params option
(* Returns None if < 6 points or fit residual > 0.1 *)
```

### Vol Arb Strategy (`lib/trading/vol_arb.ml`, rewrite ~150 LOC)

Implements the `STRATEGY` module type (like delta_hedge).

**State**:
```ocaml
type state =
  { surface : Vol_surface.params option
  ; positions : (instrument * int) list
  ; ticks_since_fit : int
  ; spot_price : float
  }
```

**Config** (added to schema):
```
[vol_arb]
entry_z = 2.0               # z-score threshold to open position
exit_z = 0.5                # z-score threshold to close position
max_lots = 5                # max signals per tick
refit_ticks = 10            # refit SVI every N ticks
```

**`on_tick` logic**:
1. Increment refit counter. If >= `refit_ticks`, fit new SVI from current option IVs
2. For each option: compute `z = (market_iv - fair_iv) / fair_iv`
3. Entry: if `|z| > entry_z` and no position → buy (z < 0) or sell (z > 0)
4. Exit: if `|z| < exit_z` and have position → close
5. For each vol signal, compute option delta and attach hedge signal on underlying perp
6. Cap total signals at `max_lots`

**`on_fill`**: update `positions` list.

**Delta neutrality**: every option trade generates an offsetting perp hedge. P&L comes from IV mean-reverting to SVI fair value, not directional exposure.

## Batch 5b: VPIN Estimator + Risk Gate

### VPIN (`lib/risk/vpin.ml`, ~150 LOC)

**Algorithm**: Accumulate trades into fixed-volume buckets. Each bucket's imbalance = `|buy - sell| / total`. VPIN = rolling mean of last N bucket imbalances.

**Volume classification**:
- Tick rule: side tagged directly from exchange data
- BVC (Bulk Volume Classification): `buy_fraction = Phi(dP / sigma)` where `Phi` is normal CDF (via `erfc`), `sigma` is rolling volatility of price changes

**Types**:
```ocaml
type config =
  { bucket_volume : int        (* default 100 *)
  ; n_buckets : int            (* default 50 *)
  ; toxicity_threshold : float (* block above, default 0.7 *)
  ; scale_threshold : float    (* scale above, default 0.5 *)
  ; min_scale : float          (* minimum scale, default 0.3 *)
  }

type check_result =
  { approved : bool
  ; vpin : float
  ; reason : string
  ; scale : float
  }
```

**Ring buffer**: `float array` of length `n_buckets` with write index + count. No deque needed.

**BVC module**: rolling sigma from price changes (circular buffer), classify using `0.5 * erfc(-dP / (sigma * sqrt(2)))`.

**Interface**:
```ocaml
type t
val create : ?config:config -> ?classification:[`Tick | `Bvc of int] -> unit -> t
val update : t -> price_cents:int -> volume:int -> side:side option -> unit
val check : t -> check_result
val vpin : t -> float
val reset : t -> unit
```

### Integration into trader loop

- Optional `~vpin:(Vpin.t option)` on `run_strategy_cycle`
- After kill switch check, before strategy: call `Vpin.check`
- If not approved: skip all signals, log reason
- If scaled: multiply signal quantities by `scale`
- Feed VPIN from fills: each executed fill calls `Vpin.update`

## Batch 5c: Almgren-Chriss Execution Scheduler

### Scheduler (`lib/trading/almgren_chriss.ml`, ~120 LOC)

**Core formula** (Almgren & Chriss 2000):
```
x_k = Q * sinh(kappa * (N-k) * tau) / sinh(kappa * N * tau)
```
where `kappa = sqrt(lambda * sigma^2 / eta)`, `tau = 1/N`.

Trade at step k: `n_k = x_{k-1} - x_k`. Rounded to integers with residual correction on last step.

When `kappa -> 0` (risk-neutral), degenerates to TWAP (equal slices).

**Types**:
```ocaml
type config =
  { risk_aversion : float      (* lambda, default 1e-6 *)
  ; temporary_impact : float   (* eta, default 0.1 *)
  ; permanent_impact : float   (* gamma, default 0.01 *)
  ; volatility : float         (* sigma, daily, default 0.02 *)
  ; n_steps : int              (* default 10 *)
  }

type trade_slice =
  { step : int
  ; time_fraction : float
  ; quantity : int
  ; cumulative : int
  ; remaining : int
  }
```

**Interface**:
```ocaml
val default_config : config
val schedule : config -> total_quantity:int -> ?n_steps:int -> unit -> trade_slice list
val expected_cost : config -> total_quantity:int -> float
val cost_variance : config -> total_quantity:int -> float
```

### Integration into trader loop

- Optional `~execution_scheduler:(Almgren_chriss.config option)` on `run_strategy_cycle`
- Configurable `slice_threshold` (default 10) — orders below this execute immediately
- Trader state gains `pending_slices : (signal * trade_slice list) list`
- Each cycle: pop next slice from pending, execute before processing new signals
- New signals above threshold → `schedule()` → push to pending queue

## Config Additions (`schema.ml` + `config.ml`)

```toml
[vol_arb]
entry_z = 2.0
exit_z = 0.5
max_lots = 5
refit_ticks = 10

[vpin]
bucket_volume = 100
n_buckets = 50
toxicity_threshold = 0.7
scale_threshold = 0.5
min_scale = 0.3

[execution]
slice_threshold = 10
risk_aversion = 1e-6
temporary_impact = 0.1
permanent_impact = 0.01
volatility = 0.02
n_steps = 10
```

## Files Modified/Created

| File | Action | Batch |
|------|--------|-------|
| `lib/pricing/vol_surface.ml` | Modify: add `minimize`, `fit` | 5a |
| `lib/trading/vol_arb.ml` | Rewrite: stub → full strategy | 5a |
| `lib/risk/vpin.ml` | New: ~150 LOC | 5b |
| `lib/trading/almgren_chriss.ml` | New: ~120 LOC | 5c |
| `lib/config/schema.ml` | Modify: vol_arb, vpin, execution config | 5a-5c |
| `lib/config/config.ml` | Modify: TOML parsing for new sections | 5a-5c |
| `lib/trading/trader.ml` | Modify: VPIN gate, execution queue | 5b-5c |
| `bin/main.ml` | Modify: create VPIN, scheduler, pass to trader | 5b-5c |
| `test/test_vol_surface_fit.ml` | New: ~8 tests | 5a |
| `test/test_vol_arb.ml` | New: ~12 tests | 5a |
| `test/test_vpin.ml` | New: ~12 tests | 5b |
| `test/test_almgren_chriss.ml` | New: ~10 tests | 5c |
| `test/dune` | Modify: add 4 new test executables | 5a-5c |

## Test Plan (~45 tests)

### test_vol_surface_fit.ml (~8 tests)
1. Recover known SVI params from synthetic data
2. Too few points returns None
3. Constraint violation (b < 0) penalized
4. ATM variance matches input
5. Residual check (bad data returns None)
6. Nelder-Mead convergence on simple quadratic
7. Simplex with large initial error still converges
8. Monotone wing (b > 0 enforced)

### test_vol_arb.ml (~12 tests)
1. No surface → no signals
2. Entry signal when z > entry_z
3. Entry signal when z < -entry_z
4. No signal when |z| < entry_z
5. Exit signal when |z| < exit_z with position
6. No exit without position
7. Delta hedge attached to each vol signal
8. Max lots cap respected
9. Refit cadence (surface updates every N ticks)
10. Position tracking through on_fill
11. Multiple options scored simultaneously
12. Spot price update propagates

### test_vpin.ml (~12 tests)
1. Empty estimator returns NaN
2. Single bucket accumulation
3. Multi-bucket rolling mean
4. Toxicity threshold blocks
5. Scale threshold scales
6. Below scale threshold → approved, scale 1.0
7. BVC classification (known price change)
8. Tick rule classification
9. Reset clears state
10. Ring buffer wraps correctly
11. Partial bucket (not yet full)
12. Zero volume trade ignored

### test_almgren_chriss.ml (~10 tests)
1. TWAP degeneracy (risk_aversion = 0)
2. sinh schedule shape (front-loaded)
3. Total quantity preserved after rounding
4. Single step → full quantity
5. Expected cost positive
6. Cost variance positive
7. Large risk aversion → more front-loading
8. Default config values
9. N_steps override
10. Residual correction on last step

## Dependency Graph

```
5a (SVI fitter + vol arb) ──→ 5b (VPIN gate) ──→ 5c (Almgren-Chriss)
         │                           │
         └── vol_surface.ml ─────────┘
                                     │
                              trader.ml (wiring)
```

5a can be tested independently. 5b and 5c modify the trader loop and are best done sequentially.

## Verification

```bash
cd ocaml && eval $(opam env) && dune build && dune test
# Expect: 204 existing + ~45 new = ~250 tests, all passing
```
