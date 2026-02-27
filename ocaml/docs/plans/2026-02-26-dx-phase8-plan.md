# Phase 8: Avellaneda-Stoikov Market Making — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add a third trading strategy — Avellaneda-Stoikov optimal market making with inventory risk management, PIN-based informed trader detection, and adverse selection spread widening.

**Architecture:** Market maker generates two-sided quotes (bid + ask) using A-S reservation price and optimal spread. Inventory penalization via 3 mechanisms: A-S reservation shift, linear skew, and hard position limits. PIN model pauses quoting when informed trading probability exceeds threshold. Adverse selection tracker widens spreads after unfavorable fills.

**Tech Stack:** OCaml 5.1+, Core, Alcotest. Follows existing closure-based strategy pattern from `strategy_intf.ml`.

---

## Batch 8a: Core Market Maker + Tests

### Task 1: Create `market_maker.ml` — Types, A-S formula, signal generation, create_strategy

**Files:**
- Create: `lib/trading/market_maker.ml`
- Reference: `lib/trading/strategy_intf.ml`, `lib/trading/vol_arb.ml`, `lib/trading/delta_hedge.ml`

**What to build (~250 LOC):**

The market maker module implements Avellaneda-Stoikov (2008) optimal market making.
It follows the exact same closure-based pattern as `delta_hedge.ml` and `vol_arb.ml`.

**Types:**

```ocaml
(** Avellaneda-Stoikov market maker — two-sided quoting with inventory risk.

    Reservation price:  r(s,q,t) = s - q·γ·σ²·(T-t)
    Optimal spread:     δ(t)     = γ·σ²·(T-t) + (2/γ)·ln(1 + γ/k)
    Bid = r - δ/2       Ask = r + δ/2

    Reference: Avellaneda & Stoikov (2008), "High-frequency trading in a
    limit order book", Quantitative Finance. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { gamma : float               (** Risk aversion coefficient, default 0.001 *)
  ; sigma : float               (** Volatility estimate (annualized), default 0.50 *)
  ; k : float                   (** Order arrival intensity, default 0.10 *)
  ; horizon_s : float           (** Session horizon in seconds, default 3600.0 *)
  ; max_position : int          (** Hard inventory limit (absolute), default 10 *)
  ; min_spread_cents : int      (** Minimum spread floor in cents, default 1 *)
  ; skew_factor : float         (** Linear inventory skew multiplier, default 0.50 *)
  ; instrument : instrument     (** Which instrument to quote *)
  ; refresh_threshold_pct : float  (** Requote if mid moves > this %, default 0.005 *)
  ; adverse_threshold_bps : float  (** Adverse fill threshold in BPS, default 30.0 *)
  ; adverse_eval_delay_s : float   (** Seconds to wait before evaluating fill, default 5.0 *)
  ; adverse_spread_mult : float    (** Spread multiplier when adverse ratio > 0.30, default 1.5 *)
  }
[@@deriving sexp]

let default_config_for_instrument inst =
  { gamma = 0.001
  ; sigma = 0.50
  ; k = 0.10
  ; horizon_s = 3600.0
  ; max_position = 10
  ; min_spread_cents = 1
  ; skew_factor = 0.50
  ; instrument = inst
  ; refresh_threshold_pct = 0.005
  ; adverse_threshold_bps = 30.0
  ; adverse_eval_delay_s = 5.0
  ; adverse_spread_mult = 1.5
  }

(** Record of a recent fill for adverse selection tracking. *)
type fill_record =
  { timestamp : Time_ns.t
  ; side : side
  ; mid_at_fill_cents : int  (** Mid-price when fill occurred *)
  ; evaluated : bool          (** Whether adverse movement has been checked *)
  }

(** Mutable strategy state — captured inside closures. *)
type state =
  { config : config
  ; mutable inventory : int            (** Net position: + = long, - = short *)
  ; mutable mid_price_cents : int      (** Last observed mid-price *)
  ; mutable session_start : Time_ns.t  (** When this session began *)
  ; mutable recent_fills : fill_record list  (** For adverse selection eval *)
  ; mutable adverse_count : int        (** Fills with adverse movement *)
  ; mutable total_evaluated : int      (** Fills evaluated for adverse *)
  ; mutable paused : bool              (** Externally paused (e.g., by PIN) *)
  }
```

**Core functions to implement:**

1. `create : config -> state` — Initialize state with zero inventory, epoch session start.

2. `reservation_price : state -> float` — A-S reservation price:
   ```
   r = mid - q * γ * σ² * τ
   where τ = max((horizon_s - elapsed) / horizon_s, 0.001)
   ```
   Note: τ is normalized to [0,1] as fraction of session remaining.

3. `optimal_half_spread : state -> float` — A-S optimal half-spread:
   ```
   δ/2 = (γ * σ² * τ + (2/γ) * ln(1 + γ/k)) / 2
   ```
   Clamped: result >= min_spread_cents / 2.

4. `adverse_ratio : state -> float` — Returns `adverse_count / total_evaluated` or 0.0 if none evaluated yet.

5. `spread_multiplier : state -> float` — Returns `adverse_spread_mult` if `adverse_ratio > 0.30`, else `1.0`.

6. `evaluate_adverse : state -> now:Time_ns.t -> unit` — For each unevaluated fill older than `adverse_eval_delay_s`:
   - Compare current `mid_price_cents` to `mid_at_fill_cents`
   - If fill was Buy and mid dropped by > `adverse_threshold_bps` BPS → adverse
   - If fill was Sell and mid rose by > `adverse_threshold_bps` BPS → adverse
   - Mark fill as evaluated, update counts.

7. `on_tick : state -> orderbook -> Strategy_intf.signal list` — Main signal generation:
   - Extract mid-price from orderbook. Update `state.mid_price_cents`.
   - Call `evaluate_adverse` to process stale fills.
   - If `state.paused` → return `[]`.
   - If inventory at `+max_position` → only quote ask (reducing side).
   - If inventory at `-max_position` → only quote bid (reducing side).
   - Compute `r = reservation_price state`.
   - Compute `half_spread = optimal_half_spread state * spread_multiplier state`.
   - Apply linear skew: `bid_skew = skew_factor * float inventory * tick`, `ask_skew = -bid_skew`.
   - `bid_cents = int_of_float (r - half_spread + bid_skew)`, similarly for ask.
   - Ensure `bid_cents < ask_cents` (if crossed, skip).
   - Return 0, 1, or 2 signals (bid, ask, or both).

8. `on_fill : state -> fill -> unit` — Process fill:
   - Update `inventory`: `+quantity` for Buy, `-quantity` for Sell.
   - Clamp to `[-max_position, max_position]`.
   - Record `fill_record` with current mid and timestamp.

9. `set_paused : state -> bool -> unit` — External pause control (used by PIN model).

10. `snapshot : state -> Yojson.Safe.t` — Serialize inventory + session state for checkpoint.

11. `restore : state -> Yojson.Safe.t -> unit` — Restore from checkpoint JSON.

12. `name : string` = `"market_maker"`.

13. `create_strategy : config:config -> Strategy_intf.strategy` — Following the exact closure pattern from `delta_hedge.ml` and `vol_arb.ml`:
    - Create `ref (create config)`.
    - Return `{ name; on_tick; on_fill; portfolio_greeks }` where:
      - `on_tick` finds the configured instrument's orderbook, calls internal `on_tick`.
      - `on_fill` calls internal `on_fill`.
      - `portfolio_greeks` returns `Greeks.zero` (like vol_arb).

**Key implementation notes:**
- All prices in integer cents. The A-S formula works in floats internally, then rounds to cents for signals.
- `τ` (time remaining) uses `Time_ns.diff (Time_ns.now ()) state.session_start` to compute elapsed seconds.
- `adverse_threshold_bps` of 30.0 means 0.30% movement (30 basis points).
- Keep `recent_fills` list bounded — drop fills older than `2 * adverse_eval_delay_s` to prevent unbounded growth.
- The `instrument` field determines which orderbook to quote — market maker is single-instrument (like delta_hedge), unlike vol_arb which processes the full chain.

**Step 1:** Create `lib/trading/market_maker.ml` with all the above.

**Step 2:** Verify build:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build
```
Expected: builds cleanly (no tests yet).

---

### Task 2: Create `test_market_maker.ml` — Full test suite (~35 tests)

**Files:**
- Create: `test/test_market_maker.ml`
- Modify: `test/dune` — add `test_market_maker` to names list

**Test helper setup** (follow pattern from `test/test_vol_arb.ml`):

```ocaml
open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let make_ob ?(inst = btc_perp) ~bid ~ask () =
  { instrument = inst
  ; bids = [ { price_cents = bid; quantity = 100 } ]
  ; asks = [ { price_cents = ask; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

let default_config =
  Sibyl_trading.Market_maker.default_config_for_instrument btc_perp
```

**Tests (35 total):**

**Group: "reservation_price" (5 tests)**

| # | Name | What |
|---|------|------|
| 1 | `test_reservation_at_zero_inventory` | `q=0` → reservation = mid (no shift) |
| 2 | `test_reservation_long_shifts_down` | `q=5` → reservation < mid (incentivize selling) |
| 3 | `test_reservation_short_shifts_up` | `q=-5` → reservation > mid (incentivize buying) |
| 4 | `test_reservation_symmetry` | `|shift(q=5)| = |shift(q=-5)|` |
| 5 | `test_reservation_gamma_sensitivity` | Higher γ → larger shift for same q |

**Group: "optimal_spread" (5 tests)**

| # | Name | What |
|---|------|------|
| 6 | `test_spread_positive` | Spread is always > 0 |
| 7 | `test_spread_wider_with_higher_gamma` | Higher γ → wider spread |
| 8 | `test_spread_wider_with_higher_sigma` | Higher σ → wider spread |
| 9 | `test_spread_floor` | Spread >= min_spread_cents |
| 10 | `test_spread_narrows_near_horizon` | As τ→0, spread approaches `(2/γ)*ln(1+γ/k)` floor |

**Group: "signal_generation" (10 tests)**

| # | Name | What |
|---|------|------|
| 11 | `test_two_sided_quotes` | Zero inventory → 2 signals (buy + sell) |
| 12 | `test_bid_below_ask` | bid_cents < ask_cents always |
| 13 | `test_signals_reference_correct_instrument` | Signals use configured instrument |
| 14 | `test_signals_reason_string` | Reason includes "market_maker" |
| 15 | `test_quantity_is_one` | Each signal quantity = 1 (single lot quoting) |
| 16 | `test_empty_orderbook_no_signals` | No bids/asks → no signals |
| 17 | `test_mid_price_updated` | After on_tick, state.mid_price_cents reflects orderbook |
| 18 | `test_paused_no_signals` | `state.paused = true` → empty signal list |
| 19 | `test_wrong_instrument_no_signals` | Orderbook for different instrument → no signals |
| 20 | `test_bid_ask_symmetric_at_zero_inventory` | `|mid - bid| ≈ |ask - mid|` when q=0 |

**Group: "inventory_management" (8 tests)**

| # | Name | What |
|---|------|------|
| 21 | `test_fill_updates_inventory` | Buy fill → inventory +1 |
| 22 | `test_sell_fill_decrements` | Sell fill → inventory -1 |
| 23 | `test_inventory_clamped_at_max` | Beyond max_position → clamped |
| 24 | `test_at_max_long_only_ask` | At +max_position → only sell signal |
| 25 | `test_at_max_short_only_bid` | At -max_position → only buy signal |
| 26 | `test_skew_shifts_quotes` | Long inventory → bid moves down, ask moves down |
| 27 | `test_zero_inventory_no_skew` | q=0 → symmetric quotes (no skew) |
| 28 | `test_inventory_from_multiple_fills` | 3 buys + 1 sell → inventory = 2 |

**Group: "adverse_selection" (4 tests)**

| # | Name | What |
|---|------|------|
| 29 | `test_no_adverse_initially` | adverse_ratio = 0.0 at start |
| 30 | `test_adverse_detected` | Buy fill + mid drops > threshold → adverse_count increments |
| 31 | `test_non_adverse_fill` | Buy fill + mid rises → not counted as adverse |
| 32 | `test_spread_widens_on_high_adverse` | adverse_ratio > 0.30 → spread multiplied |

**Group: "snapshot_restore" (3 tests)**

| # | Name | What |
|---|------|------|
| 33 | `test_snapshot_roundtrip` | snapshot → restore preserves inventory + counts |
| 34 | `test_restore_empty_json` | Empty/null JSON doesn't crash |
| 35 | `test_create_strategy_interface` | create_strategy returns valid strategy record |

**Step 1:** Add `test_market_maker` to `test/dune` names list (after `test_feed_metrics`).

**Step 2:** Create `test/test_market_maker.ml` with all 35 tests.

**Step 3:** Verify:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build && dune test
```
Expected: all existing 325 tests + 35 new = 360 tests passing.

**Step 4:** Commit batch 8a:
```bash
cd /home/dro/rice/sibyl/ocaml && git add lib/trading/market_maker.ml test/test_market_maker.ml test/dune && git commit -m "$(cat <<'EOF'
Sibyl-DX Phase 8a: Avellaneda-Stoikov market maker core

A-S reservation price + optimal spread, inventory management (3 mechanisms:
A-S reservation shift, linear skew, hard position limits), adverse selection
tracking. 35 new tests (360 total).
EOF
)"
```

---

## Batch 8b: PIN Model + Market Maker Integration

### Task 3: Create `pin_model.ml` — PIN estimator

**Files:**
- Create: `lib/risk/pin_model.ml`

**What to build (~150 LOC):**

PIN (Probability of INformed trading) estimator — Easley & O'Hara (1996).
Uses VPIN-inspired approximation: `PIN ≈ |V_buy - V_sell| / (V_buy + V_sell)`.

```ocaml
(** PIN estimator — Probability of Informed Trading.

    Tracks buyer/seller-initiated trades in rolling buckets and estimates
    the probability of informed order flow. When PIN > threshold, market
    makers should pause quoting to avoid adverse selection.

    Uses VPIN approximation: PIN ≈ |V_buy - V_sell| / (V_buy + V_sell)
    with Lee-Ready trade classification.

    Reference: Easley, Kiefer, O'Hara, Paperman (1996),
    "Liquidity, Information, and Infrequently Traded Stocks". *)

open! Core
open Sibyl_contract.Instrument

type config =
  { window : int                (** Rolling window size in buckets, default 50 *)
  ; bucket_size : int           (** Trades per bucket, default 20 *)
  ; pin_threshold : float       (** Pause threshold, default 0.30 *)
  ; min_observations : int      (** Min trades before estimating, default 100 *)
  }
[@@deriving sexp]

let default_config =
  { window = 50; bucket_size = 20; pin_threshold = 0.30; min_observations = 100 }

(** A completed bucket of classified trades. *)
type bucket =
  { buys : int
  ; sells : int
  }

type t =
  { config : config
  ; buckets : bucket Queue.t           (** Rolling window of completed buckets *)
  ; mutable current_buys : int         (** Current bucket buy count *)
  ; mutable current_sells : int        (** Current bucket sell count *)
  ; mutable current_bucket_trades : int  (** Trades in current bucket *)
  ; mutable total_trades : int         (** Total trades seen *)
  ; mutable pin : float option         (** Latest PIN estimate *)
  ; mutable last_price_cents : int option  (** For tick-rule classification *)
  }
```

**Functions to implement:**

1. `create : ?config:config -> unit -> t` — Initialize empty estimator.

2. `classify_trade : t -> fill:fill -> mid_cents:int -> [`Buy | `Sell]` — Lee-Ready classification:
   - If `fill.price_cents > mid_cents` → Buy (aggressor bought from ask)
   - If `fill.price_cents < mid_cents` → Sell (aggressor sold to bid)
   - If equal → use tick rule: compare to `last_price_cents` (up-tick = Buy, down-tick = Sell, default Buy)
   - Update `last_price_cents`.

3. `update : t -> fill:fill -> mid_cents:int -> unit` — Record classified trade:
   - Classify via Lee-Ready.
   - Increment `current_buys` or `current_sells`.
   - Increment `current_bucket_trades` and `total_trades`.
   - If `current_bucket_trades >= bucket_size`:
     - Finalize bucket: enqueue `{ buys = current_buys; sells = current_sells }`.
     - Reset current counters.
     - Evict oldest bucket if `Queue.length > window`.
     - Recompute PIN.

4. `compute_pin : t -> float option` — VPIN approximation:
   - If `total_trades < min_observations` → None.
   - Sum `buys` and `sells` across all buckets.
   - `PIN = |total_buys - total_sells| / (total_buys + total_sells)`.
   - Return `Some PIN` (clamped to [0, 1]).

5. `pin : t -> float option` — Current cached PIN.

6. `should_pause : t -> bool` — `pin >= Some threshold`.

7. `n_trades : t -> int` — Total trades observed.

8. `n_buckets : t -> int` — Completed buckets in window.

9. `snapshot : t -> Yojson.Safe.t` — Serialize for checkpoint.

10. `restore : t -> Yojson.Safe.t -> unit` — Restore from checkpoint.

**Step 1:** Create `lib/risk/pin_model.ml` with all the above.

**Step 2:** Verify build:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build
```

---

### Task 4: Create `test_pin_model.ml` + wire PIN into market maker

**Files:**
- Create: `test/test_pin_model.ml`
- Modify: `test/dune` — add `test_pin_model` to names list
- Modify: `lib/trading/market_maker.ml` — add optional `~pin_model` to `create_strategy`

**PIN model tests (20 total):**

**Group: "classification" (5 tests)**

| # | Name | What |
|---|------|------|
| 1 | `test_buy_above_mid` | Fill price > mid → Buy |
| 2 | `test_sell_below_mid` | Fill price < mid → Sell |
| 3 | `test_tick_rule_up` | At mid, last price lower → Buy |
| 4 | `test_tick_rule_down` | At mid, last price higher → Sell |
| 5 | `test_default_buy` | First trade at mid → Buy (default) |

**Group: "pin_estimation" (8 tests)**

| # | Name | What |
|---|------|------|
| 6 | `test_pin_none_below_min_obs` | < min_observations → None |
| 7 | `test_pin_balanced_near_zero` | Equal buys/sells → PIN ≈ 0.0 |
| 8 | `test_pin_all_buys_equals_one` | All buys, no sells → PIN = 1.0 |
| 9 | `test_pin_mixed_flow` | 70 buys, 30 sells → PIN ≈ 0.40 |
| 10 | `test_bucket_finalization` | After bucket_size trades, bucket created |
| 11 | `test_window_eviction` | Buckets evicted when window exceeded |
| 12 | `test_pin_clamped_0_1` | PIN always in [0, 1] |
| 13 | `test_rolling_pin_changes` | PIN updates as new buckets arrive |

**Group: "should_pause" (4 tests)**

| # | Name | What |
|---|------|------|
| 14 | `test_pause_below_threshold` | PIN < 0.30 → false |
| 15 | `test_pause_above_threshold` | PIN > 0.30 → true |
| 16 | `test_pause_insufficient_data` | No PIN → false |
| 17 | `test_pause_at_threshold` | PIN = 0.30 → true (>=) |

**Group: "snapshot_restore" (3 tests)**

| # | Name | What |
|---|------|------|
| 18 | `test_snapshot_roundtrip` | Snapshot → restore preserves PIN + counts |
| 19 | `test_restore_empty_json` | Empty JSON doesn't crash |
| 20 | `test_n_trades_counter` | Total trades count is accurate |

**Wire PIN into market maker:**

Modify `market_maker.ml`:
- Add `?pin_model:(Sibyl_risk.Pin_model.t option)` parameter to `create_strategy`.
- In the `on_tick` closure: if `pin_model` is `Some pm` and `Pin_model.should_pause pm`, set `state.paused <- true`. Otherwise `state.paused <- false`.
- In the `on_fill` closure: if `pin_model` is `Some pm`, call `Pin_model.update pm ~fill ~mid_cents:state.mid_price_cents`.

This keeps the PIN model optional — market maker works without it, but activates pause behavior when provided.

**Step 1:** Add `test_pin_model` to `test/dune` names list.

**Step 2:** Create `test/test_pin_model.ml` with all 20 tests.

**Step 3:** Modify `lib/trading/market_maker.ml` to accept optional `~pin_model` in `create_strategy` and wire it into on_tick/on_fill closures.

**Step 4:** Verify:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build && dune test
```
Expected: 360 + 20 = 380 tests passing.

**Step 5:** Commit batch 8b:
```bash
cd /home/dro/rice/sibyl/ocaml && git add lib/risk/pin_model.ml test/test_pin_model.ml test/dune lib/trading/market_maker.ml && git commit -m "$(cat <<'EOF'
Sibyl-DX Phase 8b: PIN model + market maker integration

PIN estimator (VPIN approximation, Lee-Ready classification, rolling
buckets). Wired into market maker on_tick (pause guard) and on_fill
(trade feed). 20 new tests (380 total).
EOF
)"
```

---

## Batch 8c: Config + Wiring + Integration

### Task 5: Config schema, TOML parsing, main.ml wiring

**Files:**
- Modify: `lib/config/schema.ml`
- Modify: `lib/config/config.ml`
- Modify: `bin/main.ml`

**Schema changes (`lib/config/schema.ml`):**

Add after `feed_metrics_config`:

```ocaml
type market_maker_config =
  { gamma : float
  ; sigma : float
  ; k : float
  ; horizon_s : float
  ; max_position : int
  ; min_spread_cents : int
  ; skew_factor : float
  ; mm_instrument : string      (** Instrument to quote, e.g. "BTC-PERPETUAL" *)
  ; refresh_threshold_pct : float
  ; adverse_threshold_bps : float
  ; adverse_eval_delay_s : float
  ; adverse_spread_mult : float
  }
[@@deriving sexp]

type pin_model_config =
  { window : int
  ; bucket_size : int
  ; pin_threshold : float
  ; min_observations : int
  }
[@@deriving sexp]
```

Add defaults:
```ocaml
let default_market_maker =
  { gamma = 0.001; sigma = 0.50; k = 0.10; horizon_s = 3600.0
  ; max_position = 10; min_spread_cents = 1; skew_factor = 0.50
  ; mm_instrument = "BTC-PERPETUAL"
  ; refresh_threshold_pct = 0.005
  ; adverse_threshold_bps = 30.0; adverse_eval_delay_s = 5.0
  ; adverse_spread_mult = 1.5 }

let default_pin_model =
  { window = 50; bucket_size = 20; pin_threshold = 0.30
  ; min_observations = 100 }
```

Add to `strategy_config`:
```ocaml
type strategy_config =
  { name : string
  ; params : (string * string) list
  ; delta_hedge : delta_hedge_config option
  ; vol_arb : vol_arb_config option
  ; market_maker : market_maker_config option   (* NEW *)
  }
```

Add to `type t`:
```ocaml
  ; pin_model : pin_model_config option         (* NEW *)
```

Update `default` to include `; market_maker = None` in strategy and `; pin_model = None` at top level.

**Config parsing (`lib/config/config.ml`):**

Add `[market_maker]` section parsing (follow exact pattern of existing `[vol_arb]` parsing):
- Parse all 12 fields with appropriate defaults from `Schema.default_market_maker`.
- Only populate `strategy.market_maker` when section exists.

Add `[pin_model]` section parsing (follow `[vpin]` pattern):
- Parse 4 fields with defaults from `Schema.default_pin_model`.
- Only populate `pin_model` when section exists.

**main.ml wiring (`bin/main.ml`):**

Add a new `| "market_maker"` branch in the strategy dispatch (around line 284):

```ocaml
| "market_maker" ->
  let mm_config =
    Option.value config.strategy.market_maker
      ~default:Sibyl_config.Schema.default_market_maker
  in
  let mm_strat_config : Sibyl_trading.Market_maker.config =
    { gamma = mm_config.gamma
    ; sigma = mm_config.sigma
    ; k = mm_config.k
    ; horizon_s = mm_config.horizon_s
    ; max_position = mm_config.max_position
    ; min_spread_cents = mm_config.min_spread_cents
    ; skew_factor = mm_config.skew_factor
    ; instrument = parse_instrument_or_default mm_config.mm_instrument
    ; refresh_threshold_pct = mm_config.refresh_threshold_pct
    ; adverse_threshold_bps = mm_config.adverse_threshold_bps
    ; adverse_eval_delay_s = mm_config.adverse_eval_delay_s
    ; adverse_spread_mult = mm_config.adverse_spread_mult
    }
  in
  (* Optional PIN model *)
  let pin_model = match config.pin_model with
    | None -> None
    | Some pc ->
      Some (Sibyl_risk.Pin_model.create
        ~config:{ window = pc.window
                ; bucket_size = pc.bucket_size
                ; pin_threshold = pc.pin_threshold
                ; min_observations = pc.min_observations } ())
  in
  let strat =
    Sibyl_trading.Market_maker.create_strategy
      ~config:mm_strat_config ?pin_model ()
  in
  (* Market maker uses fast 1s tick interval *)
  (strat, Time_float.Span.of_sec 1.0)
```

**Step 1:** Apply schema.ml changes.

**Step 2:** Apply config.ml parsing changes.

**Step 3:** Apply main.ml strategy dispatch changes.

**Step 4:** Verify build:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build
```

---

### Task 6: Paper config + integration tests + README

**Files:**
- Create: `configs/paper_market_maker.toml`
- Modify: `test/test_trader_strategy.ml` — add market maker integration tests
- Modify: `README.md`

**Paper config (`configs/paper_market_maker.toml`):**

```toml
[exchange]
exchange = "deribit"
paper_mode = true
testnet = true

[risk]
max_abs_delta = 100.0
max_abs_gamma = 50.0
max_abs_vega = 10000.0
max_concentration = 0.30
initial_balance_cents = 1000000
max_daily_loss_pct = 0.10
max_drawdown_pct = 0.20
max_consecutive_errors = 10
max_position_pct = 0.15
max_exposure_pct = 0.50
max_underlying_pct = 0.30
min_margin_reserve_pct = 0.30

[strategy]
name = "market_maker"

[market_maker]
gamma = 0.001
sigma = 0.50
k = 0.10
horizon_s = 3600.0
max_position = 10
min_spread_cents = 1
skew_factor = 0.50
mm_instrument = "BTC-PERPETUAL"
refresh_threshold_pct = 0.005
adverse_threshold_bps = 30.0
adverse_eval_delay_s = 5.0
adverse_spread_mult = 1.5

[pin_model]
window = 50
bucket_size = 20
pin_threshold = 0.30
min_observations = 100

[general]
instruments = "BTC-PERPETUAL"
checkpoint_path = "/tmp/sibyl-dx-mm-checkpoint.json"
log_level = "info"
rate = 0.05
```

**Integration tests (add to `test/test_trader_strategy.ml`, ~15 tests):**

| # | Name | What |
|---|------|------|
| 1 | `test_mm_creates_two_signals` | Market maker on_tick returns 2 signals (bid+ask) |
| 2 | `test_mm_fill_updates_inventory` | Fill → inventory changes, next tick skewed |
| 3 | `test_mm_at_max_position_one_signal` | At max → only reducing side quoted |
| 4 | `test_mm_pin_pauses_quoting` | High PIN → no signals |
| 5 | `test_mm_pin_resumes` | PIN drops → signals resume |
| 6 | `test_mm_adverse_widens_spread` | Many adverse fills → spread multiplied |
| 7 | `test_mm_snapshot_restore` | Full roundtrip through checkpoint |
| 8 | `test_mm_config_parsing` | TOML config → valid market_maker_config |
| 9 | `test_pin_config_parsing` | TOML config → valid pin_model_config |
| 10 | `test_mm_bid_ask_ordering` | bid < ask always enforced |
| 11 | `test_mm_spread_floor` | Spread never below min_spread_cents |
| 12 | `test_mm_zero_inventory_symmetric` | bid and ask equidistant from mid at q=0 |
| 13 | `test_mm_strategy_name` | strategy.name = "market_maker" |
| 14 | `test_mm_wrong_instrument_ignored` | Orderbook for ETH when quoting BTC → no signals |
| 15 | `test_mm_empty_orderbook` | No levels → no signals |

**README.md updates:**

1. Module map table: add `market_maker.ml` to trading row, add PIN model to risk row.
2. LOC: update trading LOC (2,204 → ~2,454), risk LOC (838 → ~988), total lib (~5,820 → ~6,400).
3. Test counts: 29 → 31 test files, 325 → ~395 tests.
4. Phase 8 entry in phase history: `Phase 8 | <hash> | Market Making: A-S optimal quoting, PIN guard, adverse selection (395 tests)`.
5. OCaml-Native table: add `trading/market_maker.ml` and `risk/pin_model.ml`.
6. Python parity: add MarketMaker entry to "Ported" table.

**Step 1:** Create `configs/paper_market_maker.toml`.

**Step 2:** Add integration tests to `test/test_trader_strategy.ml`.

**Step 3:** Update `README.md`.

**Step 4:** Verify:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build && dune test
```
Expected: 380 + 15 = ~395 tests passing.

**Step 5:** Commit batch 8c:
```bash
cd /home/dro/rice/sibyl/ocaml && git add configs/paper_market_maker.toml test/test_trader_strategy.ml lib/config/schema.ml lib/config/config.ml bin/main.ml README.md && git commit -m "$(cat <<'EOF'
Sibyl-DX Phase 8c: market maker config, CLI wiring, integration tests

Config schema + TOML parsing for [market_maker] and [pin_model] sections,
main.ml strategy dispatch, paper config, 15 integration tests, README
update. Phase 8 complete: 395 tests total.
EOF
)"
```

---

## Summary

| Batch | Tasks | New LOC | Tests |
|-------|-------|---------|-------|
| 8a | 1-2 | ~250 (market_maker.ml) | +35 |
| 8b | 3-4 | ~150 (pin_model.ml) | +20 |
| 8c | 5-6 | ~100 (config + wiring) | +15 |
| **Total** | **6 tasks** | **~580 LOC, 3 new files** | **+70 (395 total)** |

## Dependency Graph

```
Task 1 (market_maker.ml) ──→ Task 2 (tests) ──→ Commit 8a
                                                      │
Task 3 (pin_model.ml) ──→ Task 4 (tests + wire) ─────┤
                                                      ├──→ Commit 8b
                                                      │
Task 5 (config + main.ml) ──→ Task 6 (integration) ──→ Commit 8c
```

Tasks 1+3 are independent (can be parallelized). Tasks 2+4 depend on 1+3 respectively. Tasks 5+6 depend on all prior.
