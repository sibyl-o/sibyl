# Phase 6 Design: STRATEGY Refactor + Execution Slicing

## Goal

Make the Phase 5 code (vol arb, VPIN, Almgren-Chriss) actually usable end-to-end by refactoring the strategy interface, adding runtime strategy dispatch, and wiring Almgren-Chriss execution slicing into the trader loop.

## Architecture

### Current State (Phase 5)

The trader loop uses ad-hoc callbacks:
```
main.ml builds closures → on_tick/on_fill/portfolio_greeks → trader.ml calls them
```
- Delta hedge is hardcoded as the only strategy
- Vol arb is fully implemented but never instantiated
- Almgren-Chriss is accepted but unused (`_execution_config`)
- `STRATEGY` module type exists but nothing implements it

### Target State (Phase 6)

Formalized strategy record with runtime dispatch:
```
config.strategy.name → match → create_strategy → strategy record → trader.ml
```
- Any strategy selectable via TOML config
- Trader accepts a single `strategy` record (no more scattered callbacks)
- Large orders auto-sliced via Almgren-Chriss schedule
- Strategy state fully encapsulated

## Component Design

### 1. Strategy Interface (`strategy_intf.ml`)

Replace the unused `STRATEGY` module type with a concrete strategy record:

```ocaml
type strategy =
  { name : string
  ; on_tick : orderbook list -> signal list
  ; on_fill : fill -> unit
  ; portfolio_greeks : unit -> Sibyl_contract.Greeks.t
  }
```

State is hidden inside closures — each strategy's `create_strategy` captures its mutable state in the returned closures. This matches the existing pattern but formalizes it.

Keep the `signal` type as-is.

### 2. Delta Hedge Adapter (`delta_hedge.ml`)

Add:
```ocaml
val create_strategy :
  config:config -> positions:position list -> spot_price:float -> Strategy_intf.strategy
```

Internally creates a `ref state`, returns a strategy record with closures that read/write the ref. The existing `on_tick`, `on_fill`, `create` functions stay (backward compat for tests).

### 3. Vol Arb Adapter (`vol_arb.ml`)

Add:
```ocaml
val create_strategy :
  config:config -> spot_price:float -> Strategy_intf.strategy
```

Same pattern — `ref state`, closures. The `on_tick` closure receives `orderbook list` (needed for multi-instrument fitting). Portfolio greeks returns zero (vol arb doesn't track portfolio Greeks the same way — it tracks vol positions).

### 4. Trader Refactor (`trader.ml`)

**`run_strategy_cycle`** simplifies from 8+ labeled params to:
```ocaml
val run_strategy_cycle :
  state
  -> instruments:instrument list
  -> strategy:Strategy_intf.strategy
  -> kill_switch:Kill_switch.t
  -> risk_limits:Greeks_risk.limits
  -> ?bridge:Bridge.t
  -> ?position_limits:Position_limits.config
  -> ?get_margin:(unit -> int)
  -> ?vpin:Vpin.t
  -> ?execution_config:Almgren_chriss.config
  -> unit
  -> cycle_result Deferred.t
```

The `~on_tick`, `~on_fill`, `~portfolio_greeks` params collapse into `~strategy`.

**Execution slicing** — new logic in run_strategy_cycle:
- Trader state gains `mutable pending_slices : pending_slice list`
- Each cycle: first execute pending slices, then generate new signals
- If `execution_config` present and signal qty > `slice_threshold`: compute A-C schedule, push slices to queue
- Otherwise: execute immediately (current behavior)

```ocaml
type pending_slice =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; remaining : int list   (* quantities for future cycles *)
  ; reason : string
  }
```

Edge cases:
- Kill switch mid-queue → clear pending_slices
- VPIN toxic mid-queue → skip this cycle's slices (they stay in queue)
- New signal for same instrument → replace existing pending slices

### 5. Strategy Dispatch (`main.ml`)

```ocaml
let strategy = match config.strategy.name with
  | "delta_hedge" -> Delta_hedge.create_strategy ~config:dh_config ~positions ~spot_price:0.0
  | "vol_arb" -> Vol_arb.create_strategy ~config:va_config ~spot_price:0.0
  | name -> failwithf "Unknown strategy: %s" name ()
```

Remove the 80+ lines of closure-building boilerplate from paper_command.

### 6. Vol Arb Config (`paper_vol_arb.toml`)

New TOML config file for paper trading with vol arb strategy.

### 7. Orderbook Collection Change

Current: trader iterates instruments sequentially, calling `on_tick` per orderbook.
New: trader collects ALL orderbooks first, then calls `strategy.on_tick` once with the full list.

This is critical for vol arb which needs the full options chain + perp in one call.

## Files Modified/Created

| File | Action | Purpose |
|------|--------|---------|
| `lib/trading/strategy_intf.ml` | Rewrite | strategy record type |
| `lib/trading/delta_hedge.ml` | Modify | add create_strategy |
| `lib/trading/vol_arb.ml` | Modify | add create_strategy |
| `lib/trading/trader.ml` | Rewrite core | strategy param, slicing queue, OB collection |
| `bin/main.ml` | Rewrite paper_command | strategy dispatch, simplify |
| `configs/paper_vol_arb.toml` | New | vol arb config |
| `lib/config/schema.ml` | Modify | add slice_threshold to execution_config |
| `test/test_trader_strategy.ml` | Rewrite | strategy record tests |
| `test/test_delta_hedge.ml` | Modify | add create_strategy tests |
| `test/test_vol_arb.ml` | Modify | add create_strategy + signal generation tests |
| `test/test_almgren_chriss.ml` | Modify | add slicing integration tests |

## Test Plan

~26 new tests across existing + new test files:
- Strategy record creation (delta_hedge, vol_arb): 6 tests
- Trader with strategy record: 5 tests
- Execution slicing queue: 10 tests
- Vol arb e2e signal generation: 5 tests

## Risk

- **High**: Trader refactor touches the core loop. All existing 7 trader tests must still pass.
- **Medium**: Orderbook collection change (sequential → batch) could surface timing issues.
- **Low**: Strategy adapters are additive.

Mitigation: batch the work as strategy_intf + adapters first (low risk), then trader refactor (high risk), then slicing (medium risk).
