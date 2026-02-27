# Phase 10: Backtesting Engine — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add an event-driven backtesting engine that replays historical orderbook snapshots through the existing strategy+risk+execution pipeline, using the EXCHANGE functor for zero code duplication.

**Architecture:** A new `Backtest` EXCHANGE implementation serves orderbooks from a pre-loaded timeline. The same `Trader.Make(Backtest)` functor produces a trading loop identical to live/paper mode. A thin engine orchestrator loads data, advances the timeline cursor, collects equity snapshots, and computes performance metrics (PnL, Sharpe, drawdown, trade stats).

**Tech Stack:** OCaml 5.1+, Core/Async, Alcotest. New `sibyl_backtesting` library depends on `sibyl_exchange`, `sibyl_trading`, `sibyl_risk`.

---

## Batch 10a: Backtest Exchange + Data Loader

### Task 1: Create `exchange/backtest.ml` — Timeline-backed EXCHANGE + `backtesting/data_loader.ml`

**Files:**
- Create: `lib/exchange/backtest.ml`
- Create: `lib/backtesting/data_loader.ml`
- Create: `lib/backtesting/dune`
- Modify: `lib/exchange/dune` (if needed for new deps)
- Reference: `lib/exchange/paper.ml` (fill logic pattern), `lib/exchange/exchange_intf.ml` (EXCHANGE signature)

**What to build:**

#### Part A: `lib/exchange/backtest.ml` (~200 LOC)

A new EXCHANGE implementation that serves data from a pre-loaded timeline of orderbook snapshots. The timeline is an array of snapshots sorted chronologically. A mutable cursor tracks the current position.

**Types:**

```ocaml
(** Backtest exchange — replays historical orderbook snapshots.

    Implements EXCHANGE by serving orderbooks from a pre-loaded timeline.
    Orders fill immediately against the current snapshot (IOC, same as Paper).
    Time is simulated: each cursor advance moves to the next snapshot.

    Usage:
      let timeline = Data_loader.synthetic_timeline ... in
      let conn = create_connection ~timeline ~initial_balance_cents:100000 () in
      (* each call to advance returns the next snapshot's time *)
      while not (is_exhausted conn) do
        advance conn;
        (* run strategy cycle here *)
      done *)

open! Core
open! Async
open Sibyl_contract.Instrument

(** A single point in time with orderbook data. *)
type snapshot =
  { time : Time_ns.t
  ; orderbooks : orderbook list
  ; spot_price : float
  }

(** A chronologically ordered sequence of snapshots. *)
type timeline = snapshot array

type connection =
  { timeline : timeline
  ; mutable cursor : int
  ; mutable positions : (string, position) Hashtbl.t
  ; mutable balance : balance
  ; mutable orders : order list
  ; mutable next_id : int
  ; orderbooks : (string, orderbook) Hashtbl.t
  ; initial_balance_cents : int
  ; mutable current_time : Time_ns.t
  ; mutable trade_log : trade_entry list    (** reverse-chronological *)
  }

and trade_entry =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; at : Time_ns.t
  }
```

**Functions:**

```ocaml
(** Create a connection pre-loaded with a timeline. Does NOT implement EXCHANGE.connect
    since we need the timeline parameter. Instead, wrap in a module. *)
val create_connection : timeline:timeline -> initial_balance_cents:int -> unit -> connection

(** Advance to the next snapshot. Updates orderbooks and current_time.
    Returns false when timeline is exhausted. *)
val advance : connection -> bool

(** True when cursor >= Array.length timeline. *)
val is_exhausted : connection -> bool

(** Current simulated time. *)
val current_time : connection -> Time_ns.t

(** Current spot price from the active snapshot. *)
val spot_price : connection -> float

(** Trade log for result computation. *)
val trade_log : connection -> trade_entry list

(** Number of snapshots remaining. *)
val remaining : connection -> int
```

**EXCHANGE implementation:**

The module must satisfy `EXCHANGE`. Since `connect` can't take a timeline parameter (signature is `unit -> ...`), use a wrapper pattern:

```ocaml
(** Create an EXCHANGE module backed by a specific connection.
    The connection must be created first via create_connection. *)
val make_exchange : connection -> (module Exchange_intf.EXCHANGE)
```

Implementation approach — use a first-class module with the connection captured in a closure:

```ocaml
let make_exchange conn =
  (module struct
    type connection_ = unit  (* phantom — real state is in the captured conn *)
    let exchange_id = Deribit  (* backtest simulates Deribit *)
    let connect () = return (Ok ())
    let disconnect () = return ()
    let place_order () order = (* fill against conn.orderbooks, same as Paper *)
    let cancel_order () order_id = (* same as Paper *)
    let get_positions () = return (Ok (Hashtbl.data conn.positions))
    let get_orderbook () instrument = (* read from conn.orderbooks *)
    let get_balance () = return (Ok conn.balance)
  end : Exchange_intf.EXCHANGE)
```

**Actually, the functor approach requires a module, not a first-class module.** The trader is `module Make(E: EXCHANGE)`. So instead, define Backtest as a module with a global ref:

```ocaml
(** Global connection ref — set before creating the trader module.
    This is the standard pattern for parameterizing OCaml functors that
    have a fixed signature (EXCHANGE.connect takes unit, not config). *)
let active_connection : connection option ref = ref None

let set_active_connection conn = active_connection := Some conn

(* Then the EXCHANGE implementation reads from !active_connection *)
let connect () =
  match !active_connection with
  | Some conn -> return (Ok conn)  (* but type is connection, matches the module's type *)
  | None -> return (Error "No active backtest connection")
```

Wait — this is cleaner: since `type connection` is defined by the module itself, we can define it as the real connection type and have `connect` return the pre-configured connection:

```ocaml
(* The actual approach: define the backtest connection type as the EXCHANGE connection type *)
type nonrec connection = connection

let exchange_id = Deribit

let active : connection option ref = ref None

let connect () =
  match !active with
  | Some c -> return (Ok c)
  | None -> return (Error "No backtest connection configured — call set_active first")

let set_active conn = active := Some conn
```

This is the same pattern that `Deribit_client` uses (it has global config that must be set before `connect`).

**Fill logic (same as Paper):**
- Buy fills at best ask, sell fills at best bid
- Falls back to order price if no orderbook
- Positions tracked in Hashtbl, balance updated

**PnL tracking:**
After each fill, compute unrealized PnL for all positions at current prices and update `balance.total_equity_cents`. This is important for accurate equity curve.

#### Part B: `lib/backtesting/data_loader.ml` (~100 LOC)

```ocaml
(** Load a timeline from a JSON file.

    Expected format:
    [
      { "time_ns": 1234567890000000000,
        "spot_price": 50000.0,
        "orderbooks": [
          { "instrument": "BTC-PERPETUAL",
            "bids": [[49990, 10], [49980, 20]],
            "asks": [[50010, 10], [50020, 20]] }
        ]
      },
      ...
    ]
*)
val load_json : string -> (Sibyl_exchange.Backtest.timeline, string) Result.t

(** Create a synthetic timeline for testing.

    Generates n_snapshots of orderbook data using a random walk:
    - Mid price follows GBM: mid(t+1) = mid(t) * exp(vol * Z)
    - 5-level orderbook with configurable spread
    - Timestamps spaced 1 second apart

    Deterministic when Random.init is called with a fixed seed before. *)
val synthetic_timeline :
  instrument:instrument
  -> n_snapshots:int
  -> start_price_cents:int
  -> vol_per_step:float
  -> spread_cents:int
  -> Sibyl_exchange.Backtest.timeline
```

**synthetic_timeline implementation:**
- For each step: `new_mid = old_mid + round(old_mid * vol * gaussian())` where gaussian is Box-Muller
- Generate 5 bid levels: `mid - spread/2`, `mid - spread/2 - tick`, ... (quantities = 10 each)
- Generate 5 ask levels: `mid + spread/2`, `mid + spread/2 + tick`, ...
- `spot_price = Float.of_int mid / 100.0`
- Timestamps: `Time_ns.epoch + i seconds`

For the Gaussian random, use Box-Muller: `sqrt(-2 * ln(u1)) * cos(2π * u2)` with `Random.float 1.0`.

#### Part C: `lib/backtesting/dune`

```
(library
 (name sibyl_backtesting)
 (public_name sibyl_dx.backtesting)
 (libraries core core_unix async yojson ppx_yojson_conv_lib sibyl_contract sibyl_exchange sibyl_trading sibyl_risk sibyl_config)
 (preprocess
  (pps ppx_jane ppx_yojson_conv)))
```

### Task 2: Create `test/test_backtest_exchange.ml` — 25 tests

**Files:**
- Create: `test/test_backtest_exchange.ml`
- Modify: `test/dune` (add test_backtest_exchange, add sibyl_backtesting to libraries)

**Tests (25):**

```
backtest_exchange (12 tests):
  1.  test_create_connection       — creates with correct initial state
  2.  test_advance_cursor          — advance moves cursor, returns true
  3.  test_advance_exhausted       — advance past end returns false
  4.  test_is_exhausted_false      — fresh connection not exhausted
  5.  test_is_exhausted_true       — after advancing past all snapshots
  6.  test_current_time            — matches timeline snapshot time
  7.  test_spot_price              — matches timeline snapshot spot_price
  8.  test_get_orderbook           — returns current snapshot's orderbook
  9.  test_place_order_buy         — buy fills at best ask, position updated
  10. test_place_order_sell        — sell fills at best bid, position updated
  11. test_get_balance             — returns current balance
  12. test_trade_log               — fill recorded in trade_log

data_loader (8 tests):
  13. test_synthetic_count         — synthetic_timeline produces n_snapshots entries
  14. test_synthetic_start_price   — first snapshot mid ~= start_price_cents
  15. test_synthetic_has_bids_asks — each snapshot has non-empty bids and asks
  16. test_synthetic_spread        — ask > bid by approximately spread_cents
  17. test_synthetic_timestamps    — timestamps are 1s apart
  18. test_synthetic_spot_price    — spot_price matches mid
  19. test_load_json_valid         — load a small valid JSON file
  20. test_load_json_missing_file  — missing file returns Error

functor_integration (5 tests):
  21. test_trader_functor_creates  — Trader.Make(Backtest) compiles and creates state
  22. test_run_cycle_through       — run_strategy_cycle with backtest exchange works
  23. test_strategy_gets_orderbook — strategy.on_tick receives correct orderbook
  24. test_fill_updates_position   — after fill, get_positions shows updated position
  25. test_remaining_count         — remaining decrements as cursor advances
```

For the functor integration tests, use `Async.Thread_safe.block_on_async_exn` (same pattern as `test/test_trader_strategy.ml`). Create a simple test strategy that always buys 1 unit if bid exists:

```ocaml
let always_buy_strategy instrument =
  { Strategy_intf.name = "test_always_buy"
  ; on_tick = (fun obs ->
      match List.find obs ~f:(fun ob ->
        [%compare.equal: instrument] ob.instrument instrument) with
      | Some ob ->
        (match ob.bids with
         | b :: _ ->
           [{ Strategy_intf.instrument; side = Buy; price_cents = b.price_cents
            ; quantity = 1; reason = "test" }]
         | [] -> [])
      | None -> [])
  ; on_fill = (fun _ -> ())
  ; portfolio_greeks = (fun () -> Sibyl_contract.Greeks.zero)
  }
```

**Verification:**
```bash
cd ocaml && dune build && dune test
# Expect: 460 existing + 25 new = ~485 tests
```

---

## Batch 10b: Result Metrics + Engine

### Task 3: Create `backtesting/result.ml` — Performance metrics

**Files:**
- Create: `lib/backtesting/result.ml`

**What to build (~150 LOC):**

```ocaml
(** Backtest result metrics — PnL, Sharpe, drawdown, trade statistics.

    Computed from the equity curve and trade log after a backtest completes.
    All monetary values in cents. *)

open! Core
open Sibyl_contract.Instrument

type trade_record =
  { instrument : string
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; at : Time_ns.t
  }

(** Equity curve point. *)
type equity_point =
  { time : Time_ns.t
  ; equity_cents : int
  }

(** Complete backtest result. *)
type t =
  { initial_equity_cents : int
  ; final_equity_cents : int
  ; pnl_cents : int                 (** final - initial *)
  ; pnl_pct : float                 (** pnl / initial * 100 *)
  ; max_drawdown_pct : float        (** peak-to-trough as percentage *)
  ; sharpe : float                  (** annualized: mean/std * sqrt(252) *)
  ; total_trades : int
  ; win_count : int
  ; loss_count : int
  ; win_rate : float
  ; avg_trade_pnl_cents : float
  ; profit_factor : float           (** gross_profit / gross_loss *)
  ; equity_curve : equity_point list
  ; trades : trade_record list
  ; n_snapshots : int               (** timeline length *)
  ; duration_ms : float             (** wall-clock backtest time *)
  }
```

**Functions:**

```ocaml
(** Compute result from raw data. *)
val compute :
  initial_equity_cents:int
  -> equity_curve:equity_point list
  -> trades:trade_record list
  -> n_snapshots:int
  -> duration_ms:float
  -> t

(** JSON export for analysis/visualization. *)
val to_json : t -> Yojson.Safe.t

(** Human-readable summary string. *)
val summary_string : t -> string
```

**Implementation notes:**

- `pnl_cents = final - initial` where final is last equity_curve point
- `max_drawdown_pct`: track running peak, compute `(peak - current) / peak * 100`, take max
- `sharpe`: compute returns from equity curve points as `(e(t) - e(t-1)) / e(t-1)`, then `mean(returns) / std(returns) * sqrt(252)`. If std = 0, sharpe = 0.
- `win_rate`: For win/loss, pair trades by instrument (buy then sell = one round-trip). Simpler approach: just count fills where the position's unrealized PnL was positive at the next snapshot. **Actually simplest:** Use the trade_record pairs. A "winning trade" is when sell_price > buy_price (for longs). But this requires pairing. **Simplest valid approach:** `win_count` = number of snapshots where equity increased from previous. `loss_count` = decreased. This is a snapshot-level metric, not trade-level.
- **Better approach for trade-level:** Track PnL per round-trip. When a position goes from nonzero back to zero (or changes sign), compute PnL = sum(sell_proceeds) - sum(buy_costs). This is what the Python `MultiDomainBacktester` does.
- For now, keep it simple: `win_count / loss_count` = snapshots where equity went up vs down. `profit_factor = sum(positive_returns) / abs(sum(negative_returns))`.
- `summary_string`: One-paragraph format like "Backtest: 1000 snapshots, $500.00 PnL (+5.0%), Sharpe 1.23, MaxDD -3.2%, 47 trades, 58% win rate, 12.3ms runtime"

### Task 4: Create `backtesting/engine.ml` — Orchestrator

**Files:**
- Create: `lib/backtesting/engine.ml`

**What to build (~200 LOC):**

The engine orchestrates a complete backtest run. It creates the backtest exchange, instantiates the trader functor, runs the strategy through every snapshot, and collects results.

```ocaml
(** Backtest engine — orchestrates strategy execution over historical data.

    Creates a Backtest EXCHANGE, runs the Trader functor against the timeline,
    collects equity curve and trade log, computes Result metrics. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type config =
  { timeline : Sibyl_exchange.Backtest.timeline
  ; instruments : instrument list
  ; strategy_factory : unit -> Sibyl_trading.Strategy_intf.strategy
      (** Creates a fresh strategy instance *)
  ; initial_equity_cents : int
  ; risk_limits : Sibyl_risk.Greeks_risk.limits
  ; kill_switch_config : Sibyl_risk.Kill_switch.config
  ; position_limits : Sibyl_risk.Position_limits.config option
  ; rate : float
  }

(** Run a complete backtest. Returns result metrics.
    This is synchronous despite using Async internally —
    all exchange operations resolve immediately. *)
val run : config -> Result.t
```

**Implementation:**

```ocaml
module BT_trader = Sibyl_trading.Trader.Make(Sibyl_exchange.Backtest)

let run config =
  let start_time = Time_ns.now () in
  (* Setup *)
  let conn = Sibyl_exchange.Backtest.create_connection
    ~timeline:config.timeline
    ~initial_balance_cents:config.initial_equity_cents () in
  Sibyl_exchange.Backtest.set_active conn;
  let strategy = config.strategy_factory () in
  let kill_switch = Sibyl_risk.Kill_switch.create
    ~initial_equity_cents:config.initial_equity_cents
    ~config:config.kill_switch_config () in
  let order_tracker = Sibyl_trading.Order_tracker.create () in
  let slippage = Sibyl_trading.Slippage.create () in
  let equity_curve = ref [] in
  (* Run through timeline *)
  Thread_safe.block_on_async_exn (fun () ->
    let%bind bt_conn_result = Sibyl_exchange.Backtest.connect () in
    let bt_conn = Result.ok_exn bt_conn_result in
    let state = BT_trader.create_state bt_conn in
    (* Loop over snapshots *)
    let rec loop () =
      if Sibyl_exchange.Backtest.is_exhausted conn then return ()
      else if not (Sibyl_risk.Kill_switch.check kill_switch |> Result.is_ok) then return ()
      else begin
        (* Record equity point *)
        let bal = conn.balance in
        equity_curve := { Result.time = conn.current_time
                        ; equity_cents = bal.total_equity_cents } :: !equity_curve;
        (* Run one strategy cycle *)
        let%bind _result =
          BT_trader.run_strategy_cycle state
            ~instruments:config.instruments
            ~strategy
            ~kill_switch
            ~risk_limits:config.risk_limits
            ?position_limits:config.position_limits
            ~order_tracker
            ~slippage
            ()
        in
        (* Advance timeline *)
        let _more = Sibyl_exchange.Backtest.advance conn in
        loop ()
      end
    in
    loop ()
  );
  (* Collect results *)
  let end_time = Time_ns.now () in
  let duration_ms = Time_ns.Span.to_ms (Time_ns.diff end_time start_time) in
  let equity_curve = List.rev !equity_curve in
  let trades = List.rev_map (Sibyl_exchange.Backtest.trade_log conn) ~f:(fun te ->
    { Result.instrument = instrument_to_string te.instrument
    ; side = te.side
    ; price_cents = te.price_cents
    ; quantity = te.quantity
    ; at = te.at
    }) in
  Result.compute
    ~initial_equity_cents:config.initial_equity_cents
    ~equity_curve
    ~trades
    ~n_snapshots:(Array.length config.timeline)
    ~duration_ms
```

**Key design decisions:**
- `strategy_factory` is a `unit -> strategy` function so the engine creates a fresh strategy instance (no leftover state)
- Uses `Thread_safe.block_on_async_exn` to run the async trader loop synchronously — all Backtest exchange operations resolve immediately so there's no actual concurrency
- Equity curve is recorded BEFORE each cycle (so we capture initial state)
- Kill switch trip terminates the backtest early (same as live)

### Task 5: Create `test/test_backtest_engine.ml` — 25 tests

**Files:**
- Create: `test/test_backtest_engine.ml`
- Modify: `test/dune` (add test_backtest_engine)

**Tests (25):**

```
result_metrics (10 tests):
  1.  test_pnl_cents              — final - initial computed correctly
  2.  test_pnl_pct                — percentage computed correctly
  3.  test_max_drawdown_flat      — flat equity → 0 drawdown
  4.  test_max_drawdown_drop      — equity 100→80→90 → drawdown = 20%
  5.  test_sharpe_positive        — uptrending equity → positive Sharpe
  6.  test_sharpe_flat            — flat equity → Sharpe = 0.0
  7.  test_win_rate               — 6 up periods, 4 down → 60% win rate
  8.  test_profit_factor          — gross profit / gross loss computed
  9.  test_to_json_keys           — JSON has all expected keys
  10. test_summary_string          — summary contains PnL and Sharpe text

engine_basic (10 tests):
  11. test_run_completes           — engine.run returns a result
  12. test_equity_curve_length     — equity_curve has n_snapshots entries
  13. test_initial_equity          — first equity point = initial_equity_cents
  14. test_trades_recorded         — strategy that buys → trades list non-empty
  15. test_no_trades_passive       — strategy that does nothing → empty trades
  16. test_kill_switch_stops       — configure tight loss limit → backtest stops early
  17. test_position_limits_block   — configure tight position limits → some signals blocked
  18. test_duration_ms_positive    — duration_ms > 0
  19. test_n_snapshots_matches     — result.n_snapshots matches timeline length
  20. test_pnl_matches_equity      — pnl_cents = last equity - first equity

engine_strategies (5 tests):
  21. test_delta_hedge_backtest    — run delta hedge strategy on synthetic BTC data
  22. test_vol_arb_backtest        — run vol arb strategy on synthetic BTC option data
  23. test_market_maker_backtest   — run market maker strategy on synthetic data
  24. test_strategy_isolation      — two runs with same data produce same result (deterministic)
  25. test_large_timeline          — 10000 snapshots runs without crash
```

For tests 21-23, create simple synthetic timelines and use the actual strategy `create_strategy` functions from `delta_hedge.ml`, `vol_arb.ml`, `market_maker.ml`.

For the delta_hedge test, the synthetic data needs an option + underlying:
```ocaml
let btc_perp = Future { underlying = "BTC"; expiry = Perpetual; multiplier = 1; tick_size_cents = 50; exchange = Deribit }
```

For vol_arb and market_maker, just use the perpetual (they work with any instrument that has an orderbook).

**Verification:**
```bash
cd ocaml && dune build && dune test
# Expect: ~485 + 25 = ~510 tests
```

---

## Batch 10c: CLI Wiring + Integration + README

### Task 6: CLI `backtest` subcommand + integration tests + README

**Files:**
- Create: `test/test_backtest_cli.ml`
- Modify: `bin/main.ml` (add `backtest` subcommand)
- Modify: `test/dune` (add test_backtest_cli)
- Modify: `README.md` (Phase 10 entry, updated LOC/test counts, backtest CLI docs)

#### CLI in main.ml (~80 LOC)

Add a new `backtest_command` function, similar to `paper_command` but using the backtest engine:

```ocaml
let backtest_command config =
  (* Determine data source *)
  let timeline =
    match config.general.backtest_data_path with
    | Some path ->
      (match Sibyl_backtesting.Data_loader.load_json path with
       | Ok tl -> tl
       | Error e -> failwith (sprintf "Failed to load backtest data: %s" e))
    | None ->
      (* Synthetic data — use config params *)
      let inst = (* parse instrument from config *) in
      Sibyl_backtesting.Data_loader.synthetic_timeline
        ~instrument:inst
        ~n_snapshots:(Option.value config.general.backtest_snapshots ~default:1000)
        ~start_price_cents:(Option.value config.general.backtest_start_price ~default:5000000)
        ~vol_per_step:0.001
        ~spread_cents:100
  in
  let engine_config = Sibyl_backtesting.Engine.{
    timeline;
    instruments = (* parsed instruments *);
    strategy_factory = (fun () -> (* create strategy from config, same dispatch as paper *));
    initial_equity_cents = config.risk.initial_balance_cents;
    risk_limits = (* same as paper_command *);
    kill_switch_config = (* same as paper_command *);
    position_limits = (* from config *);
    rate = config.general.rate;
  } in
  let result = Sibyl_backtesting.Engine.run engine_config in
  printf "%s\n" (Sibyl_backtesting.Result.summary_string result);
  (* Optionally write full results to JSON *)
  match config.general.backtest_output_path with
  | Some path ->
    let json = Sibyl_backtesting.Result.to_json result in
    Out_channel.write_all path ~data:(Yojson.Safe.pretty_to_string json ^ "\n");
    printf "Full results written to %s\n" path
  | None -> ()
```

Add to the CLI dispatch (alongside "paper" and "status"):
```ocaml
| "backtest" -> backtest_command config
```

#### Config additions

In `schema.ml`, add optional backtest fields to `general_config`:
```ocaml
; backtest_data_path : string option    (* None = synthetic *)
; backtest_snapshots : int option       (* default 1000 for synthetic *)
; backtest_start_price : int option     (* default 5000000 = $50,000 for BTC *)
; backtest_output_path : string option  (* None = stdout only *)
```

In `config.ml`, parse from `[general]` section:
```ocaml
let backtest_data_path = string_opt tbl "backtest_data_path" in
let backtest_snapshots = int_opt tbl "backtest_snapshots" in
let backtest_start_price = int_opt tbl "backtest_start_price" in
let backtest_output_path = string_opt tbl "backtest_output_path" in
```

#### Test file: `test/test_backtest_cli.ml` (10 tests)

```
cli_integration (10 tests):
  1.  test_synthetic_backtest_runs        — backtest with synthetic data completes
  2.  test_delta_hedge_synthetic          — delta hedge on 500 synthetic snapshots produces result
  3.  test_market_maker_synthetic         — market maker on 500 synthetic snapshots
  4.  test_result_json_roundtrip          — to_json output is valid JSON, has all keys
  5.  test_summary_string_format          — summary contains "PnL", "Sharpe", "trades"
  6.  test_short_timeline                 — 10 snapshots produces valid result
  7.  test_very_long_timeline             — 50000 snapshots runs in < 5 seconds
  8.  test_zero_vol_timeline              — flat prices → ~0 PnL
  9.  test_high_vol_timeline              — high vol → larger |PnL| and drawdown
  10. test_kill_switch_early_stop         — tight loss limits → backtest stops early, result shows partial equity curve
```

#### README.md updates

- Phase 10 row: `10 | <commit> | Backtesting engine: backtest exchange, data loader, result metrics, engine, CLI (520 tests)`
- Add backtest CLI usage examples
- Update Module Map: add `backtesting/` library description
- Update lib total LOC to ~7,700
- Update test count: ~37 test files, ~520 tests
- Add backtest modules to OCaml-Native table

#### Create `configs/backtest_delta_hedge.toml`

A sample backtest config:
```toml
[exchange]
exchange = "deribit"
paper_mode = true

[risk]
max_abs_delta = 100.0
max_abs_gamma = 50.0
max_abs_vega = 10000.0
max_concentration = 0.30
initial_balance_cents = 1000000
max_daily_loss_pct = 0.10
max_drawdown_pct = 0.20
max_consecutive_errors = 10

[strategy]
name = "delta_hedge"

[general]
instruments = "BTC-PERPETUAL"
checkpoint_path = "/tmp/sibyl-dx-bt-checkpoint.json"
log_level = "info"
rate = 0.05
backtest_snapshots = 5000
backtest_start_price = 5000000
```

**Verification:**
```bash
cd ocaml && dune build && dune test
# Expect: ~510 + 10 = ~520 tests
```

---

## Files Modified/Created Summary

| File | Action | Batch |
|------|--------|-------|
| `lib/exchange/backtest.ml` | **New**: ~200 LOC | 10a |
| `lib/backtesting/data_loader.ml` | **New**: ~100 LOC | 10a |
| `lib/backtesting/result.ml` | **New**: ~150 LOC | 10b |
| `lib/backtesting/engine.ml` | **New**: ~200 LOC | 10b |
| `lib/backtesting/dune` | **New**: library config | 10a |
| `lib/exchange/dune` | May need minor update | 10a |
| `lib/config/schema.ml` | Modify: backtest config fields | 10c |
| `lib/config/config.ml` | Modify: parse backtest fields | 10c |
| `bin/main.ml` | Modify: `backtest` subcommand | 10c |
| `configs/backtest_delta_hedge.toml` | **New**: sample config | 10c |
| `README.md` | Modify: Phase 10 entry, LOC/test updates | 10c |
| `test/test_backtest_exchange.ml` | **New**: 25 tests | 10a |
| `test/test_backtest_engine.ml` | **New**: 25 tests | 10b |
| `test/test_backtest_cli.ml` | **New**: 10 tests | 10c |
| `test/dune` | Modify: add 3 test executables + sibyl_backtesting dep | 10a, 10b, 10c |

## Dependency Graph

```
10a (backtest exchange + loader) → 10b (result + engine) → 10c (CLI + integration)
       │                                  │
       └── lib/exchange/ ─────────────────┘
             (backtest.ml provides EXCHANGE
              for Trader.Make functor)
```

10a first: exchange + loader are the foundation.
10b second: engine uses the exchange, result formats output.
10c last: CLI wires everything together.

## Scope

~650 new LOC (lib) + ~80 CLI/config, 5 new source files, 3 test files, ~60 new tests (total: ~520 tests).
