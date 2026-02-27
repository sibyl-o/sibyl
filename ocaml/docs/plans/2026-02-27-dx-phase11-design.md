# Phase 11 Design: Risk Gates (Layers 3-5)

## Goal

Add three risk gates to the OCaml trader loop, completing the risk hierarchy:
- **LiquidityGate**: Block/scale on wide spread or thin orderbook depth
- **DataQualityGate**: Catch stale IPC signals, corrupt orderbooks, price jumps
- **CVaRGate**: Scale/block based on GPD tail risk from daily equity returns

## Architecture

### Current risk sequence

```
IPC Halt → Kill Switch → VPIN → Fetch OBs → Strategy → Greeks → PosLimits → VPIN Scale → Execute
```

### Phase 11 risk sequence

```
IPC Halt → Kill Switch → VPIN → Fetch OBs → [LiquidityGate] → Strategy → Greeks → PosLimits →
  VPIN Scale → [DataQualityGate] → [CVaRGate] → Execute
```

**Placement rationale:**
- **LiquidityGate** after orderbook fetch, before strategy — don't generate signals for illiquid instruments
- **DataQualityGate** after position limits, before execution — final sanity check on all inputs
- **CVaRGate** after data quality, before execution — scale quantity based on tail risk

All gates share a common result type:
```ocaml
type check_result = { approved : bool; scale : float; reason : string }
```

Scale factors multiply: `final_qty = qty * liq_scale * dq_scale * cvar_scale`.

## Component Design

### LiquidityGate (`lib/risk/liquidity_gate.ml`, ~100 LOC)

**Stateless** — pure function on config + orderbook.

```ocaml
type config =
  { max_spread_pct : float          (* Hard block above. Default 0.15 *)
  ; min_depth_contracts : int       (* Hard block below. Default 10 *)
  ; scale_threshold_pct : float     (* Soft scale above. Default 0.08 *)
  ; min_scale : float               (* Floor for soft scaling. Default 0.5 *)
  ; enforce : bool                  (* Master toggle. Default true *)
  }

type check_result =
  { approved : bool; scale : float
  ; spread_pct : float; bid_depth : int; ask_depth : int
  ; reason : string }

val check : config -> orderbook -> check_result
```

**Logic:**
1. `enforce = false` → pass-through
2. Empty bids/asks → pass-through (pre-market)
3. `spread_pct = (best_ask - best_bid) / mid`
4. `best_depth = min(best_bid_qty, best_ask_qty)`
5. `spread > max_spread_pct` OR `depth < min_depth_contracts` → hard block
6. `spread > scale_threshold_pct` → linear interpolation 1.0 → min_scale
7. Otherwise → approved, scale=1.0

### DataQualityGate (`lib/risk/data_quality_gate.ml`, ~130 LOC)

**Lightly stateful** — tracks last known prices for jump detection.

```ocaml
type config =
  { max_signal_age_s : float        (* Default 300.0 = 5 min *)
  ; max_orderbook_age_s : float     (* Default 60.0 *)
  ; max_price_change_pct : float    (* Default 0.50 = 50% *)
  ; enforce : bool                  (* Default true *)
  }

type t  (* mutable: last known prices per instrument *)

val create : config -> t
val check : t -> orderbook:orderbook -> signal_age_s:float -> confidence:float -> check_result
val update_price : t -> instrument:string -> mid_cents:int -> unit
```

**5 sub-checks:**

| Check | Threshold | Decision |
|-------|-----------|----------|
| Signal staleness (created_at vs now) | > 300s | Hard block |
| Orderbook freshness (timestamp vs now) | > 60s | Hard block |
| Empty orderbook (bids=[] or asks=[]) | - | Scale 0.5 |
| Confidence bounds (< 0 or > 1) | - | Hard block |
| Price jump (mid vs last known) | > 50% | Scale 0.5 |

### CVaRGate (`lib/risk/cvar_gate.ml`, ~200 LOC)

**Stateful** — daily returns ring buffer + fitted GPD parameters.

```ocaml
type config =
  { confidence : float              (* Default 0.95 *)
  ; threshold_quantile : float      (* POT threshold. Default 0.90 *)
  ; min_observations : int          (* Cold start pass-through. Default 30 *)
  ; elevated_cvar_cents : int       (* Scale to 0.5x above. Default 5000 *)
  ; extreme_cvar_cents : int        (* Hard block above. Default 10000 *)
  ; window_days : int               (* Rolling window. Default 60 *)
  ; refit_interval : int            (* Refit every N checks. Default 50 *)
  ; equity_cents : int              (* Portfolio size. Default 100_000 *)
  }

type t  (* mutable: returns buffer, GPD shape/scale, check count *)

val create : config -> t
val update : t -> daily_return:float -> unit
val check : t -> check_result
val cvar_cents : t -> int
val summary : t -> (string * string) list
```

**Math (Peaks Over Threshold + GPD):**
1. Collect losses = `max(0, -return)` for each daily return
2. Threshold u = quantile(losses, 0.90)
3. Exceedances = losses > u
4. Fit GPD(ξ, σ) via MLE Newton-Raphson
5. `VaR = u + (σ/ξ) * ((n/k * (1-α))^(-ξ) - 1)` for ξ ≠ 0
6. `CVaR = VaR/(1-ξ) + (σ - ξ*u)/(1-ξ)` for ξ < 1
7. `cvar_cents = CVaR * equity_cents`

**Decision logic:**
- Cold start (< 30 obs) → pass-through
- GPD shape ≥ 1.0 (infinite mean) → hard block
- `cvar_cents ≥ extreme_cvar_cents` → hard block
- `cvar_cents ≥ elevated_cvar_cents` → scale 0.5
- Otherwise → approved, scale 1.0

## Wiring

### trader.ml (~50 LOC changes)

Add optional parameters:
```ocaml
?(liquidity_config : Liquidity_gate.config option)
?(data_quality_gate : Data_quality_gate.t option)
?(cvar_gate : Cvar_gate.t option)
```

Insert at three points:
1. After orderbook fetch: `Liquidity_gate.check` per instrument
2. After position limits: `Data_quality_gate.check` with signal metadata
3. After data quality: `Cvar_gate.check` for tail risk scaling

### config/schema.ml (~20 LOC)

Add optional sections: `[liquidity]`, `[data_quality]`, `[cvar]`.

### bin/main.ml (~30 LOC)

Create gates from parsed config, pass to trader loop.

## Tests

### test_liquidity_gate.ml (15 tests)

| # | Test |
|---|------|
| 1 | Normal spread and depth passes |
| 2 | Wide spread hard blocks |
| 3 | Thin depth hard blocks |
| 4 | Spread at exact threshold passes |
| 5 | Spread just above threshold blocks |
| 6 | Soft scaling linear interpolation |
| 7 | Scale floor respected |
| 8 | Empty bids passes (pre-market) |
| 9 | Empty asks passes (pre-market) |
| 10 | Zero mid price hard blocks |
| 11 | Single-level book depth check |
| 12 | Deep book passes easily |
| 13 | Enforce=false always passes |
| 14 | Both spread and depth bad (spread reason wins) |
| 15 | Custom config thresholds |

### test_data_quality_gate.ml (15 tests)

| # | Test |
|---|------|
| 1 | Fresh signal and orderbook passes |
| 2 | Stale signal (> 300s) blocks |
| 3 | Stale orderbook (> 60s) blocks |
| 4 | Signal at exact threshold passes |
| 5 | Negative confidence blocks |
| 6 | Confidence > 1 blocks |
| 7 | Empty orderbook scales to 0.5 |
| 8 | Price jump > 50% scales to 0.5 |
| 9 | Price jump at threshold passes |
| 10 | First check (no history) passes price jump |
| 11 | update_price tracks correctly |
| 12 | Multiple instruments tracked independently |
| 13 | Enforce=false always passes |
| 14 | Zero mid price treated as empty |
| 15 | Custom config thresholds |

### test_cvar_gate.ml (15 tests)

| # | Test |
|---|------|
| 1 | Cold start (< 30 obs) passes |
| 2 | Flat returns → CVaR ≈ 0 → passes |
| 3 | Moderate losses → elevated zone → scale 0.5 |
| 4 | Extreme losses → hard block |
| 5 | GPD shape ≥ 1 (infinite mean) → block |
| 6 | update accumulates returns |
| 7 | Window trimming (> 60 days) |
| 8 | Refit interval respected (N checks between refits) |
| 9 | VaR < CVaR always |
| 10 | cvar_cents matches manual calculation |
| 11 | summary returns expected keys |
| 12 | All positive returns → no exceedances → pass |
| 13 | Single large loss → threshold detection |
| 14 | Custom config (different thresholds) |
| 15 | GPD shape near 0 (exponential tail) |

## Estimates

| Component | LOC | Tests |
|-----------|-----|-------|
| liquidity_gate.ml | 100 | 15 |
| data_quality_gate.ml | 130 | 15 |
| cvar_gate.ml | 200 | 15 |
| trader.ml changes | 50 | - |
| config/schema.ml changes | 20 | - |
| config/config.ml changes | 20 | - |
| bin/main.ml changes | 30 | - |
| **Total** | **~550** | **45** |

Post-phase: ~8,250 lib LOC, ~565 tests across 40 test files.
