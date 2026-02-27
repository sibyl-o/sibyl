# Phase 9: Production Hardening + Observability — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add order lifecycle tracking, execution quality metrics (slippage + Greeks validation), margin caching, and graceful position flattening to make Sibyl-DX production-safe.

**Architecture:** Four new modules add safety layers around the existing trading loop: (1) Order tracker monitors in-flight orders and detects stale/stuck orders, (2) Slippage tracker compares signal price to fill price for execution quality measurement, (3) Greeks validator catches nonsensical BS outputs before they flow through the risk pipeline, (4) Margin cache eliminates per-signal balance queries and position flattening enables clean shutdown.

**Tech Stack:** OCaml 5.1+, Core/Async, Alcotest. Follows existing patterns from `feed_metrics.ml` (ring buffer metrics) and `kill_switch.ml` (snapshot/restore).

---

## Batch 9a: Order Lifecycle Tracker

### Task 1: Create `order_tracker.ml` — Types, tracking, stale detection, snapshot/restore

**Files:**
- Create: `lib/trading/order_tracker.ml`
- Reference: `lib/trading/feed_metrics.ml` (Queue ring buffer pattern), `lib/risk/kill_switch.ml` (snapshot/restore pattern)

**What to build (~150 LOC):**

The order tracker monitors orders from submission through fill/cancel/stale timeout.
It uses a `Hashtbl` keyed by order ID, with each entry recording the order state
and timestamps. A `sweep_stale` function runs each cycle to detect stuck orders.

**Types:**

```ocaml
(** Order lifecycle tracker — monitors in-flight orders, detects stale/stuck orders.

    Every order goes through: Submitted → Filled | Cancelled | Stale.
    Stale orders are those that remain in Submitted state beyond the
    configurable threshold (default 30s).

    Uses Hashtbl keyed by order ID for O(1) lookup. *)

open! Core
open Sibyl_contract.Instrument

type order_state =
  | Submitted of { at : Time_ns.t; signal_reason : string }
  | Filled of { at : Time_ns.t; fill_price_cents : int; fill_quantity : int }
  | Cancelled of { at : Time_ns.t; reason : string }
  | Stale of { submitted_at : Time_ns.t; detected_at : Time_ns.t }
[@@deriving sexp]

type tracked_order =
  { order_id : string
  ; instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; mutable state : order_state
  }

type stale_order =
  { order_id : string
  ; instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; age_s : float
  }

type config =
  { stale_threshold_s : float    (** Default 30.0 — orders older than this are stale *)
  ; max_tracked : int            (** Default 500 — evict oldest completed entries beyond this *)
  }
[@@deriving sexp]

let default_config = { stale_threshold_s = 30.0; max_tracked = 500 }
```

**Core type:**

```ocaml
type t =
  { config : config
  ; orders : (string, tracked_order) Hashtbl.t    (* keyed by order_id *)
  ; mutable total_submitted : int
  ; mutable total_filled : int
  ; mutable total_cancelled : int
  ; mutable total_stale : int
  }
```

**Functions:**

```ocaml
(** Create a new tracker. *)
val create : ?config:config -> unit -> t

(** Record an order submission. Called right after E.place_order returns Ok. *)
val submit : t -> order_id:string -> instrument:instrument -> side:side
  -> price_cents:int -> quantity:int -> reason:string -> unit

(** Confirm a fill for a tracked order. Transitions Submitted → Filled. *)
val confirm_fill : t -> order_id:string -> fill_price_cents:int
  -> fill_quantity:int -> unit

(** Mark an order as cancelled. *)
val mark_cancelled : t -> order_id:string -> reason:string -> unit

(** Sweep all orders that have been in Submitted state beyond stale_threshold_s.
    Returns list of stale orders for the caller to log/cancel.
    Transitions each from Submitted → Stale. *)
val sweep_stale : t -> stale_order list

(** Number of orders currently in Submitted state. *)
val in_flight_count : t -> int

(** Evict completed (Filled/Cancelled/Stale) entries beyond max_tracked.
    Keeps most recent entries. Called internally after each submit. *)
val evict_old : t -> unit

(** Fill rate = total_filled / total_submitted. *)
val fill_rate : t -> float

(** JSON snapshot for checkpoint. *)
val snapshot : t -> Yojson.Safe.t

(** Restore from checkpoint JSON. Silently ignores malformed entries. *)
val restore : t -> Yojson.Safe.t -> unit
```

**Implementation notes:**

- `submit`: Creates entry with `Submitted { at = Time_ns.now (); signal_reason }`, increments `total_submitted`, calls `evict_old`
- `confirm_fill`: Looks up by order_id. If found and `Submitted`, transitions to `Filled`. Increments `total_filled`. If not found, silently ignores (order may have been evicted).
- `sweep_stale`: Iterates `orders` hashtbl, checks each `Submitted` entry's age against `Time_ns.now ()`. Any exceeding `stale_threshold_s` gets transitioned to `Stale` and appended to result list. Increments `total_stale` per detection.
- `evict_old`: If `Hashtbl.length orders > max_tracked`, collect all completed entries sorted by timestamp, remove oldest until under limit.
- `snapshot`: Serialize `total_submitted`, `total_filled`, `total_cancelled`, `total_stale`, and current in-flight orders as JSON.
- `restore`: Parse JSON, rebuild counters and any persisted in-flight entries.

### Task 2: Create `test_order_tracker.ml` — 25 tests + wire tracker into trader.ml

**Files:**
- Create: `test/test_order_tracker.ml`
- Modify: `lib/trading/trader.ml` (add tracker integration)
- Modify: `lib/trading/checkpoint.ml` (add order_tracker_state field)
- Modify: `test/dune` (add test_order_tracker)

**Tests (25):**

```
order_tracker_basics (8 tests):
  1. test_create_defaults          — default config values correct
  2. test_submit_tracks            — submit adds entry, in_flight_count = 1
  3. test_confirm_fill             — fill transitions state, in_flight drops to 0
  4. test_mark_cancelled           — cancel transitions state correctly
  5. test_fill_unknown_id          — confirm_fill on unknown ID doesn't crash
  6. test_cancel_unknown_id        — mark_cancelled on unknown ID doesn't crash
  7. test_double_fill              — second fill on same ID is idempotent
  8. test_counters                 — total_submitted/filled/cancelled track correctly

stale_detection (7 tests):
  9.  test_sweep_no_stale          — fresh orders not detected as stale
  10. test_sweep_finds_stale       — order older than threshold detected
  11. test_sweep_transitions_state — stale order moves from Submitted to Stale
  12. test_sweep_returns_details   — stale_order has correct instrument/side/price
  13. test_sweep_age_calculation   — age_s is approximately correct
  14. test_custom_threshold        — non-default threshold respected
  15. test_sweep_idempotent        — second sweep on same stale order returns empty

eviction (4 tests):
  16. test_evict_under_limit       — no eviction when under max_tracked
  17. test_evict_over_limit        — oldest completed entries removed
  18. test_evict_keeps_in_flight   — submitted orders never evicted
  19. test_evict_custom_limit      — non-default max_tracked respected

fill_rate (3 tests):
  20. test_fill_rate_zero_orders   — returns 0.0 when no orders
  21. test_fill_rate_all_filled    — returns 1.0 when all filled
  22. test_fill_rate_partial       — returns correct ratio

snapshot_restore (3 tests):
  23. test_snapshot_restore_roundtrip  — counters survive serialization
  24. test_snapshot_restore_in_flight  — in-flight orders preserved
  25. test_restore_empty_json          — empty JSON doesn't crash
```

**Trader.ml wiring (~30 LOC changes):**

Add optional `?order_tracker:(Order_tracker.t option)` parameter to `run_strategy_cycle`.

In `execute_signal`, after `E.place_order` returns:
```ocaml
| Ok filled ->
  (* Track order lifecycle *)
  (match order_tracker with
   | Some ot ->
     Order_tracker.submit ot ~order_id:filled.id
       ~instrument:filled.instrument ~side:filled.side
       ~price_cents:filled.price_cents ~quantity:filled.quantity
       ~reason:sig_.reason;
     Order_tracker.confirm_fill ot ~order_id:filled.id
       ~fill_price_cents:filled.price_cents
       ~fill_quantity:filled.filled_quantity
   | None -> ());
```

At the start of `run_strategy_cycle`, before kill switch check:
```ocaml
(* Sweep stale orders *)
let stale_orders = match order_tracker with
  | Some ot -> Order_tracker.sweep_stale ot
  | None -> []
in
(* Attempt to cancel stale orders *)
let%bind () = Deferred.List.iter ~how:`Sequential stale_orders ~f:(fun so ->
  let%bind _ = E.cancel_order state.conn so.order_id in
  return ())
in
```

**Checkpoint.ml changes:**
Add `order_tracker_state : json_blob option [@yojson.option]` to the `t` type, same pattern as `kill_switch_state`.

**Dune changes:**
Add `test_order_tracker` to the test names in `test/dune`.

**Verification:**
```bash
cd ocaml && dune build && dune test
# Expect: 395 existing + 25 new = ~420 tests
```

---

## Batch 9b: Execution Quality (Slippage + Greeks Validation)

### Task 3: Create `slippage.ml` — Execution quality metrics

**Files:**
- Create: `lib/trading/slippage.ml`
- Reference: `lib/trading/feed_metrics.ml` (Queue ring buffer pattern)

**What to build (~100 LOC):**

Slippage tracker compares the signal price (what we intended) to the fill price
(what we actually got). Uses a Queue ring buffer matching the `feed_metrics.ml` pattern.

**Types:**

```ocaml
(** Execution slippage tracker — measures signal price vs fill price.

    Records each fill's slippage in both cents and basis points.
    Maintains a rolling window for aggregate statistics.

    Slippage convention:
    - BUY: slippage = fill_price - signal_price (positive = overpaid)
    - SELL: slippage = signal_price - fill_price (positive = undersold)
    So positive slippage always means worse execution. *)

open! Core
open Sibyl_contract.Instrument

type slip_record =
  { instrument : string
  ; side : side
  ; expected_cents : int
  ; actual_cents : int
  ; slippage_cents : int     (** Signed: positive = worse execution *)
  ; slippage_bps : float     (** |slippage_cents| / expected_cents * 10000 *)
  ; at : Time_ns.t
  }

type t =
  { window : int
  ; records : slip_record Queue.t
  ; mutable total_records : int
  ; mutable total_slippage_cents : int    (** Cumulative signed slippage *)
  }
```

**Functions:**

```ocaml
val create : ?window:int -> unit -> t    (** Default window = 200 *)

(** Record slippage from a signal/fill pair. *)
val record : t -> signal:Strategy_intf.signal -> fill:fill -> unit

(** Mean slippage in BPS over the window. *)
val mean_slippage_bps : t -> float

(** Worst (max) single-fill slippage in BPS. *)
val worst_slippage_bps : t -> float

(** Mean slippage filtered by side. *)
val mean_by_side : t -> side -> float

(** Count of records in the window. *)
val count : t -> int

(** JSON snapshot for checkpoint/reporting. *)
val snapshot : t -> Yojson.Safe.t
```

**Implementation notes:**
- `record`: Computes `slippage_cents` based on side convention (BUY: actual - expected, SELL: expected - actual). Computes `slippage_bps`. Enqueues, evicts if over window.
- `mean_slippage_bps`: Average of `slippage_bps` over queue. Returns 0.0 if empty.
- `worst_slippage_bps`: Max `slippage_bps` in queue. Returns 0.0 if empty.
- `mean_by_side`: Filter queue by side, then average. Returns 0.0 if no matching records.
- `snapshot`: JSON with mean/worst/count/total, plus per-side breakdown.

### Task 4: Create `greeks_validator.ml` — Input/output bounds checking

**Files:**
- Create: `lib/risk/greeks_validator.ml`
- Reference: `lib/trading/portfolio.ml` (where Greeks are computed), `lib/risk/greeks_risk.ml` (existing risk checks)

**What to build (~120 LOC):**

Pre-computation input validation and post-computation output bounds checking for
Black-Scholes Greeks. Catches nonsensical parameters before they produce garbage.

**Types:**

```ocaml
(** Greeks validator — bounds checking for Black-Scholes inputs and outputs.

    Two layers:
    1. Input validation: catches bad spot/vol/tte before BS computation
    2. Output validation: catches unreasonable per-unit Greeks after computation

    Violations are diagnostic (logged, not kill-switch triggers).
    Optional clamping provides graceful degradation. *)

open! Core

type bounds =
  { max_abs_delta_per_unit : float   (** Default 1.5 — delta should be in [-1,1] normally *)
  ; max_abs_gamma_per_unit : float   (** Default 0.10 — gamma rarely exceeds this *)
  ; max_abs_vega_per_unit : float    (** Default 100.0 *)
  ; max_abs_theta_per_unit : float   (** Default 50.0 *)
  ; min_spot : float                 (** Default 0.01 — reject spot ≤ 0 *)
  ; max_vol : float                  (** Default 5.0 = 500% annualized *)
  ; min_tte_years : float            (** Default 0.001 ≈ 8 hours *)
  }
[@@deriving sexp]

let default_bounds =
  { max_abs_delta_per_unit = 1.5
  ; max_abs_gamma_per_unit = 0.10
  ; max_abs_vega_per_unit = 100.0
  ; max_abs_theta_per_unit = 50.0
  ; min_spot = 0.01
  ; max_vol = 5.0
  ; min_tte_years = 0.001
  }

type violation =
  { field : string         (** "delta" | "gamma" | "spot" | "vol" | "tte" *)
  ; value : float          (** The actual value *)
  ; bound : float          (** The bound it exceeded *)
  ; instrument : string    (** Which instrument this is for *)
  }
[@@deriving sexp]
```

**Functions:**

```ocaml
(** Validate Black-Scholes inputs before computation. *)
val validate_inputs : bounds -> spot:float -> vol:float -> tte:float
  -> instrument:string -> violation list

(** Validate per-unit Greeks after computation (divide by |quantity| before checking). *)
val validate_greeks : bounds -> greeks:Sibyl_contract.Greeks.t -> quantity:int
  -> instrument:string -> violation list

(** Clamp Greeks to within bounds. Returns clamped Greeks.
    For each Greek g: clamp to [-bound*|qty|, +bound*|qty|]. *)
val clamp_greeks : bounds -> greeks:Sibyl_contract.Greeks.t -> quantity:int
  -> Sibyl_contract.Greeks.t

(** Convenience: validate inputs + compute + validate output + optionally clamp.
    Returns (greeks, violations). If violations non-empty and clamp=true, greeks
    are clamped; if clamp=false, greeks are returned as-is with violations logged. *)
val validated_greeks : bounds -> greeks:Sibyl_contract.Greeks.t -> quantity:int
  -> instrument:string -> clamp:bool
  -> Sibyl_contract.Greeks.t * violation list
```

**Implementation notes:**
- `validate_inputs`: Check `spot >= min_spot`, `vol > 0 && vol <= max_vol`, `tte >= min_tte_years`. Return list of violations (empty if all ok).
- `validate_greeks`: Compute `abs_qty = max 1 (abs quantity)`. For each Greek, check `|value / abs_qty| <= bound`. Violations for any that exceed.
- `clamp_greeks`: For each Greek field, clamp to `[-bound * abs_qty, +bound * abs_qty]`.
- `validated_greeks`: Run `validate_greeks`, optionally `clamp_greeks`, return both.

### Task 5: Create `test_execution_quality.ml` — 20 tests + wire into trader/portfolio

**Files:**
- Create: `test/test_execution_quality.ml`
- Modify: `lib/trading/trader.ml` (add slippage recording)
- Modify: `lib/trading/portfolio.ml` (add Greeks validation)
- Modify: `lib/config/schema.ml` (add greeks_bounds config)
- Modify: `lib/trading/checkpoint.ml` (add slippage_state field)
- Modify: `test/dune` (add test_execution_quality)

**Tests (20):**

```
slippage_tests (10 tests):
  1.  test_create_defaults         — default window = 200
  2.  test_record_buy_slippage     — buy: actual > expected → positive slippage
  3.  test_record_sell_slippage    — sell: actual < expected → positive slippage
  4.  test_record_zero_slippage    — exact fill → 0 slippage
  5.  test_mean_slippage_bps       — average across multiple records
  6.  test_worst_slippage_bps      — max single-fill slippage
  7.  test_mean_by_side_buy        — filter to buy side only
  8.  test_mean_by_side_sell       — filter to sell side only
  9.  test_window_eviction         — old records evicted at window limit
  10. test_snapshot_json            — snapshot has expected keys

greeks_validator_tests (10 tests):
  11. test_default_bounds           — default values correct
  12. test_valid_inputs_pass        — good spot/vol/tte produces no violations
  13. test_zero_spot_violation      — spot = 0 produces "spot" violation
  14. test_negative_spot_violation  — spot < 0 produces "spot" violation
  15. test_excessive_vol_violation  — vol = 10.0 produces "vol" violation
  16. test_tiny_tte_violation       — tte = 0.0001 produces "tte" violation
  17. test_valid_greeks_pass        — normal Greeks produce no violations
  18. test_excessive_delta_violation — |delta/qty| > 1.5 produces violation
  19. test_clamp_greeks             — clamp brings delta within bounds
  20. test_validated_greeks_clamp   — validated_greeks with clamp=true clamps and returns violations
```

**Trader.ml wiring (~15 LOC):**

Add optional `?slippage:(Slippage.t option)` parameter to `run_strategy_cycle`.

After fill confirmation (right after `strategy.on_fill fill`):
```ocaml
(* Record execution slippage *)
(match slippage with
 | Some sl ->
   Slippage.record sl ~signal:sig_ ~fill
 | None -> ());
```

**Portfolio.ml wiring (~20 LOC):**

In `position_greeks_of`, after BS computation:
```ocaml
| Option o ->
  (* ... existing BS computation ... *)
  let per_unit_greeks = match Sibyl_pricing.Black_scholes.greeks params with
    | Ok g -> g | Error _ -> Sibyl_contract.Greeks.zero
  in
  (* Validate and optionally clamp *)
  let per_unit_greeks, _violations =
    Sibyl_risk.Greeks_validator.validated_greeks
      Sibyl_risk.Greeks_validator.default_bounds
      ~greeks:per_unit_greeks ~quantity:1
      ~instrument:(instrument_to_string pos.instrument)
      ~clamp:true
  in
  let greeks = Sibyl_contract.Greeks.scale per_unit_greeks qty in
  { position = pos; greeks }
```

**Schema.ml changes (~10 LOC):**
Add optional `greeks_bounds` field to `risk_config`:
```ocaml
; max_abs_delta_per_unit : float    (* default 1.5 *)
; max_abs_gamma_per_unit : float    (* default 0.10 *)
; max_vol : float                   (* default 5.0 *)
```

**Checkpoint.ml changes:**
Add `slippage_state : json_blob option [@yojson.option]` to the `t` type.

**Verification:**
```bash
cd ocaml && dune build && dune test
# Expect: ~420 + 20 = ~440 tests
```

---

## Batch 9c: Margin Cache + Position Flattening

### Task 6: Create `margin_cache.ml` — Cached balance with TTL

**Files:**
- Create: `lib/trading/margin_cache.ml`
- Reference: `lib/trading/feed_metrics.ml` (simple mutable state pattern)

**What to build (~80 LOC):**

Caches the most recent balance from the exchange, refreshed once per cycle
instead of once per signal. Position limits reads from the cache.

```ocaml
(** Margin cache — TTL-based balance caching to avoid per-signal exchange calls.

    The trader refreshes the cache once per cycle by calling [refresh].
    Position limits and other consumers read via [get].
    The [is_stale] check allows callers to force a refresh if needed. *)

open! Core
open Sibyl_contract.Instrument

type t =
  { mutable balance : balance
  ; mutable fetched_at : Time_ns.t
  ; ttl_s : float
  }

(** Create with an initial balance and TTL (default 5.0s). *)
val create : initial_balance:balance -> ?ttl_s:float -> unit -> t

(** Get the cached balance. *)
val get : t -> balance

(** Refresh the cache with a new balance. Updates fetched_at. *)
val refresh : t -> balance -> unit

(** True if the cache is older than TTL. *)
val is_stale : t -> bool

(** Age in seconds since last refresh. *)
val age_s : t -> float

(** JSON snapshot. *)
val snapshot : t -> Yojson.Safe.t
```

**Implementation notes:**
- `create`: Sets `fetched_at = Time_ns.now ()`, stores initial balance.
- `get`: Returns `t.balance` directly (no staleness check — caller decides).
- `refresh`: Updates `t.balance` and `t.fetched_at`.
- `is_stale`: `age_s t > t.ttl_s`.
- `age_s`: `Time_ns.Span.to_sec (Time_ns.diff (Time_ns.now ()) t.fetched_at)`.

### Task 7: Add position flattening + wire margin cache, tests, config, README

**Files:**
- Create: `test/test_margin_cache.ml`
- Modify: `lib/trading/trader.ml` (margin cache integration, flatten_positions, stale sweep cancellation)
- Modify: `bin/main.ml` (SIGTERM handler, margin cache, order tracker, slippage creation)
- Modify: `lib/config/schema.ml` (order_tracker + margin cache config fields)
- Modify: `lib/config/config.ml` (parse new config sections)
- Modify: `test/dune` (add test_margin_cache)
- Modify: `README.md` (Phase 9 entry, updated LOC/test counts)

**Position flattening in trader.ml (~60 LOC):**

New function inside the `Make` functor:

```ocaml
(** Flatten all positions by generating closing orders.
    Called during graceful shutdown. *)
let flatten_positions state ~kill_switch =
  let%bind pos_result = E.get_positions state.conn in
  match pos_result with
  | Error e ->
    (* Log error but don't crash shutdown *)
    ignore (e : string);
    return ()
  | Ok positions ->
    let%bind () =
      Deferred.List.iter ~how:`Sequential positions ~f:(fun (pos : position) ->
        if pos.quantity = 0 then return ()
        else
          let close_side = if pos.quantity > 0 then Sell else Buy in
          let close_qty = Int.abs pos.quantity in
          let sig_ : Strategy_intf.signal =
            { instrument = pos.instrument
            ; side = close_side
            ; price_cents = pos.avg_price_cents
            ; quantity = close_qty
            ; reason = "flatten: graceful shutdown"
            }
          in
          let%bind result = execute_signal state sig_ in
          (match result with
           | Ok _filled ->
             Sibyl_risk.Kill_switch.record_success kill_switch
           | Error _e ->
             ignore (Sibyl_risk.Kill_switch.record_error kill_switch
               : Sibyl_risk.Kill_switch.event option));
          return ())
    in
    return ()
```

**Margin cache wiring in trader.ml (~20 LOC):**

Add optional `?margin_cache:(Margin_cache.t option)` parameter to `run_strategy_cycle`.

At the start of each cycle, refresh the cache:
```ocaml
(* Refresh margin cache once per cycle *)
let%bind () = match margin_cache with
  | Some mc when Margin_cache.is_stale mc ->
    let%bind bal_res = E.get_balance state.conn in
    (match bal_res with
     | Ok bal -> Margin_cache.refresh mc bal
     | Error _ -> ());
    return ()
  | _ -> return ()
in
```

In the position limits check, use cached balance instead of per-signal fetch:
```ocaml
| Some plc ->
  let%bind pos_res = E.get_positions state.conn in
  let positions = match pos_res with Ok p -> p | Error _ -> [] in
  let bal = match margin_cache with
    | Some mc -> Margin_cache.get mc
    | None ->
      (* Fallback: fetch directly *)
      match%bind E.get_balance state.conn with
      | Ok b -> b
      | Error _ -> { available_cents = 0; total_equity_cents = 0 }
  in
  (* ... use bal instead of bal_res ... *)
```

Note: This changes the `pos_limit_result` section from async balance fetch to sync cache read when margin_cache is provided, but falls back to the current async fetch when not.

**Main.ml wiring (~40 LOC):**

In `paper_command`:
- Create `Order_tracker.create ()`, `Slippage.create ()`, `Margin_cache.create ~initial_balance:...`
- Pass all three to `run_with_strategy` via the new optional parameters
- In `on_checkpoint`: include `Order_tracker.snapshot`, `Slippage.snapshot`, `Margin_cache.snapshot`
- On SIGTERM (or when kill switch trips): call `flatten_positions` before stopping

**Config schema additions:**

In `schema.ml`, add to `risk_config` or add new top-level sections:
```ocaml
(* In risk_config or general_config *)
; stale_order_threshold_s : float     (* default 30.0 *)
; margin_cache_ttl_s : float          (* default 5.0 *)
; flatten_on_shutdown : bool          (* default true *)
```

In `config.ml`, parse from `[general]` section:
```ocaml
let stale_order_threshold_s = float_opt "stale_order_threshold_s" |> Option.value ~default:30.0 in
let margin_cache_ttl_s = float_opt "margin_cache_ttl_s" |> Option.value ~default:5.0 in
let flatten_on_shutdown = bool_opt "flatten_on_shutdown" |> Option.value ~default:true in
```

**Tests (20):**

```
margin_cache_tests (10 tests):
  1.  test_create_defaults         — default TTL = 5.0
  2.  test_get_returns_initial     — initial balance accessible
  3.  test_refresh_updates         — refresh changes balance
  4.  test_is_stale_fresh          — just-created cache is not stale
  5.  test_is_stale_after_ttl      — cache becomes stale (use Time_ns override)
  6.  test_age_s_calculation       — age matches expected elapsed time
  7.  test_custom_ttl              — non-default TTL respected
  8.  test_refresh_resets_staleness — refresh makes stale cache fresh
  9.  test_snapshot_json            — snapshot has expected keys
  10. test_zero_ttl_always_stale   — TTL=0 means always stale

flatten_and_integration (10 tests):
  11. test_flatten_closes_long      — long position generates sell order
  12. test_flatten_closes_short     — short position generates buy order
  13. test_flatten_skips_zero       — zero-quantity position skipped
  14. test_flatten_multiple         — multiple positions all closed
  15. test_flatten_error_continues  — exchange error doesn't crash flatten
  16. test_flatten_empty_positions  — no positions → no orders
  17. test_margin_cache_in_cycle    — position limits uses cached balance
  18. test_order_tracker_in_cycle   — orders tracked through cycle
  19. test_slippage_in_cycle        — slippage recorded after fill
  20. test_checkpoint_includes_all  — checkpoint has order_tracker + slippage + margin snapshots
```

**README.md updates:**
- Add Phase 9 row to Phase History table
- Update Module Map LOC: trading ~2,800 (was 2,522), risk ~1,140 (was 1,020)
- Update test counts: ~34 test files, ~460 tests
- Add order_tracker, slippage, greeks_validator, margin_cache to module table

**Verification:**
```bash
cd ocaml && dune build && dune test
# Expect: ~440 + 20 = ~460 tests, all passing
```

---

## Files Modified/Created Summary

| File | Action | Batch |
|------|--------|-------|
| `lib/trading/order_tracker.ml` | **New**: ~150 LOC | 9a |
| `lib/trading/slippage.ml` | **New**: ~100 LOC | 9b |
| `lib/risk/greeks_validator.ml` | **New**: ~120 LOC | 9b |
| `lib/trading/margin_cache.ml` | **New**: ~80 LOC | 9c |
| `lib/trading/trader.ml` | Modify: tracker, slippage, cache, flatten | 9a, 9b, 9c |
| `lib/trading/portfolio.ml` | Modify: Greeks validation | 9b |
| `lib/trading/checkpoint.ml` | Modify: add order_tracker + slippage state | 9a, 9b |
| `lib/config/schema.ml` | Modify: greeks bounds, tracker, cache config | 9b, 9c |
| `lib/config/config.ml` | Modify: parse new config fields | 9c |
| `bin/main.ml` | Modify: create modules, SIGTERM handler, flatten | 9c |
| `README.md` | Modify: Phase 9 entry, LOC/test updates | 9c |
| `test/test_order_tracker.ml` | **New**: 25 tests | 9a |
| `test/test_execution_quality.ml` | **New**: 20 tests | 9b |
| `test/test_margin_cache.ml` | **New**: 20 tests | 9c |
| `test/dune` | Modify: add 3 new test executables | 9a, 9b, 9c |

## Dependency Graph

```
9a (order tracker) → 9b (slippage + Greeks) → 9c (margin cache + flatten)
     │                      │                        │
     └── checkpoint.ml ─────┘                        └── main.ml, config
```

9a first: order tracker provides signal→fill mapping that slippage needs.
9b second: slippage + Greeks validation are self-contained metrics.
9c last: margin cache + flatten wire everything together with config and main.

## Scope

~450 new LOC, 4 new files, 11 modified files, ~65 new tests (total: ~460 tests).
