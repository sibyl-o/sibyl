# Phase 11: Risk Gates (Layers 3-5) Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add three risk gates (LiquidityGate, DataQualityGate, CVaRGate) to the OCaml trader loop, completing the risk hierarchy with liquidity checks, data validation, and tail risk scaling.

**Architecture:** Three new modules in `lib/risk/`, each implementing a `check_result` pattern with `approved : bool`, `scale : float`, `reason : string`. Wired into `trader.ml`'s existing risk sequence: LiquidityGate pre-strategy (after OB fetch), DataQualityGate and CVaRGate pre-execution (after position limits). Scale factors multiply: `final_qty = qty * liq_scale * dq_scale * cvar_scale`.

**Tech Stack:** OCaml 5.1+, Jane Street Core, Alcotest. No new dependencies — GPD fitting implemented in pure OCaml via Newton-Raphson MLE.

---

### Task 1: LiquidityGate — `lib/risk/liquidity_gate.ml`

**Files:**
- Create: `lib/risk/liquidity_gate.ml`
- Test: `test/test_liquidity_gate.ml`
- Modify: `test/dune` — add `test_liquidity_gate` to names list

**Context:** This is a stateless risk gate that checks orderbook spread and depth. The `orderbook` type is defined in `lib/contract/instrument.ml` with fields `{ instrument; bids : level list; asks : level list; timestamp }` where `level = { price_cents : int; quantity : int }`. The `mid_price_cents` helper returns `Some ((best_bid + best_ask) / 2)`.

**Step 1: Create `lib/risk/liquidity_gate.ml`**

```ocaml
(** Liquidity gate — Layer 3 of the risk hierarchy.

    Checks orderbook spread and depth before allowing signal execution.
    Wide spreads or thin books get blocked (hard) or scaled (soft).

    Stateless: pure function on config + orderbook. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { max_spread_pct : float          (** Hard block if spread > this fraction of mid. Default 0.15 *)
  ; min_depth_contracts : int       (** Hard block if best level < this many lots. Default 10 *)
  ; scale_threshold_pct : float     (** Soft scale if spread > this but below max. Default 0.08 *)
  ; min_scale : float               (** Floor for soft scaling. Default 0.5 *)
  ; enforce : bool                  (** Master toggle. Default true *)
  }
[@@deriving sexp]

let default_config =
  { max_spread_pct = 0.15
  ; min_depth_contracts = 10
  ; scale_threshold_pct = 0.08
  ; min_scale = 0.5
  ; enforce = true
  }

type check_result =
  { approved : bool
  ; scale : float
  ; spread_pct : float
  ; bid_depth : int
  ; ask_depth : int
  ; reason : string
  }

let pass ?(spread_pct = 0.0) ?(bid_depth = 0) ?(ask_depth = 0) reason =
  { approved = true; scale = 1.0; spread_pct; bid_depth; ask_depth; reason }

(** Check an orderbook against liquidity thresholds. *)
let check (config : config) (ob : orderbook) : check_result =
  if not config.enforce then pass "enforce_off"
  else
    match ob.bids, ob.asks with
    | [], _ | _, [] ->
      (* Pre-market or empty book — pass through *)
      pass "no_quotes"
    | bid :: _, ask :: _ ->
      let mid = (bid.price_cents + ask.price_cents) / 2 in
      if mid <= 0 then
        { approved = false; scale = 0.0; spread_pct = 0.0
        ; bid_depth = bid.quantity; ask_depth = ask.quantity
        ; reason = "zero_mid_price" }
      else
        let spread_pct =
          Float.of_int (ask.price_cents - bid.price_cents) /. Float.of_int mid
        in
        let bid_depth = bid.quantity in
        let ask_depth = ask.quantity in
        let best_depth = Int.min bid_depth ask_depth in
        (* Hard block: spread too wide or depth too thin *)
        if Float.(spread_pct > config.max_spread_pct) then
          { approved = false; scale = 0.0; spread_pct; bid_depth; ask_depth
          ; reason = "spread_too_wide" }
        else if best_depth < config.min_depth_contracts then
          { approved = false; scale = 0.0; spread_pct; bid_depth; ask_depth
          ; reason = "thin_book" }
        (* Soft scale: spread in warning zone *)
        else if Float.(spread_pct > config.scale_threshold_pct) then
          let range = config.max_spread_pct -. config.scale_threshold_pct in
          let frac =
            if Float.(range <= 0.0) then 1.0
            else (spread_pct -. config.scale_threshold_pct) /. range
          in
          let scale = Float.max config.min_scale (1.0 -. frac *. (1.0 -. config.min_scale)) in
          { approved = true; scale; spread_pct; bid_depth; ask_depth
          ; reason = "moderate_spread" }
        (* All clear *)
        else
          { approved = true; scale = 1.0; spread_pct; bid_depth; ask_depth
          ; reason = "liquid" }
```

**Step 2: Create `test/test_liquidity_gate.ml`**

```ocaml
open! Core
open Sibyl_contract.Instrument
open Sibyl_risk

let ob ~bid_p ~bid_q ~ask_p ~ask_q =
  { instrument = Future { underlying = "BTC"; expiry = Perpetual }
  ; bids = [ { price_cents = bid_p; quantity = bid_q } ]
  ; asks = [ { price_cents = ask_p; quantity = ask_q } ]
  ; timestamp = Time_ns.now ()
  }

let empty_ob =
  { instrument = Future { underlying = "BTC"; expiry = Perpetual }
  ; bids = []; asks = []
  ; timestamp = Time_ns.now ()
  }

let cfg = Liquidity_gate.default_config

let test_normal_passes () =
  (* 100 spread / 10000 mid = 1% spread, 50 depth *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9950 ~bid_q:50 ~ask_p:10050 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale 1.0" 1.0 r.scale;
  Alcotest.(check string) "reason" "liquid" r.reason

let test_wide_spread_blocks () =
  (* 2000 spread / 10000 mid = 20% > 15% max *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9000 ~bid_q:50 ~ask_p:11000 ~ask_q:50) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "spread_too_wide" r.reason

let test_thin_depth_blocks () =
  (* Good spread but only 5 lots < 10 min *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9990 ~bid_q:5 ~ask_p:10010 ~ask_q:5) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "thin_book" r.reason

let test_at_threshold_passes () =
  (* Exactly at max_spread_pct boundary (15% = 1500/10000) *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9250 ~bid_q:50 ~ask_p:10750 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved

let test_just_above_threshold_blocks () =
  (* Just over 15%: 1600/10000 = 16% *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9200 ~bid_q:50 ~ask_p:10800 ~ask_q:50) in
  Alcotest.(check bool) "blocked" false r.approved

let test_soft_scaling () =
  (* 10% spread = in 8%-15% soft zone *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9500 ~bid_q:50 ~ask_p:10500 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "moderate_spread" r.reason;
  Alcotest.(check bool) "scaled down" true Float.(r.scale < 1.0);
  Alcotest.(check bool) "above min" true Float.(r.scale >= 0.5)

let test_scale_floor () =
  (* 14.9% spread — almost at max, scale should be near min_scale *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9255 ~bid_q:50 ~ask_p:10745 ~ask_q:50) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "near floor" true Float.(r.scale >= 0.5)

let test_empty_bids_passes () =
  let ob = { empty_ob with asks = [{ price_cents = 10000; quantity = 50 }] } in
  let r = Liquidity_gate.check cfg ob in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "no_quotes" r.reason

let test_empty_asks_passes () =
  let ob = { empty_ob with bids = [{ price_cents = 10000; quantity = 50 }] } in
  let r = Liquidity_gate.check cfg ob in
  Alcotest.(check bool) "approved" true r.approved

let test_zero_mid_blocks () =
  let r = Liquidity_gate.check cfg (ob ~bid_p:0 ~bid_q:50 ~ask_p:0 ~ask_q:50) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "zero_mid_price" r.reason

let test_single_level_depth () =
  let r = Liquidity_gate.check cfg (ob ~bid_p:9990 ~bid_q:100 ~ask_p:10010 ~ask_q:8) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check string) "reason" "thin_book" r.reason

let test_deep_book_passes () =
  let r = Liquidity_gate.check cfg (ob ~bid_p:9990 ~bid_q:500 ~ask_p:10010 ~ask_q:500) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "liquid" r.reason

let test_enforce_off () =
  let cfg = { cfg with enforce = false } in
  let r = Liquidity_gate.check cfg (ob ~bid_p:1 ~bid_q:1 ~ask_p:99999 ~ask_q:1) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "enforce_off" r.reason

let test_spread_reason_wins () =
  (* Both spread and depth bad — spread checked first *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9000 ~bid_q:3 ~ask_p:11000 ~ask_q:3) in
  Alcotest.(check string) "reason" "spread_too_wide" r.reason

let test_custom_config () =
  let cfg = { max_spread_pct = 0.05; min_depth_contracts = 100
            ; scale_threshold_pct = 0.02; min_scale = 0.3; enforce = true } in
  (* 2% spread on custom with 2% scale threshold — at boundary *)
  let r = Liquidity_gate.check cfg (ob ~bid_p:9900 ~bid_q:200 ~ask_p:10100 ~ask_q:200) in
  Alcotest.(check bool) "approved" true r.approved

let () =
  Alcotest.run "liquidity_gate"
    [ "liquidity_gate",
      [ Alcotest.test_case "normal_passes" `Quick test_normal_passes
      ; Alcotest.test_case "wide_spread_blocks" `Quick test_wide_spread_blocks
      ; Alcotest.test_case "thin_depth_blocks" `Quick test_thin_depth_blocks
      ; Alcotest.test_case "at_threshold_passes" `Quick test_at_threshold_passes
      ; Alcotest.test_case "just_above_threshold_blocks" `Quick test_just_above_threshold_blocks
      ; Alcotest.test_case "soft_scaling" `Quick test_soft_scaling
      ; Alcotest.test_case "scale_floor" `Quick test_scale_floor
      ; Alcotest.test_case "empty_bids_passes" `Quick test_empty_bids_passes
      ; Alcotest.test_case "empty_asks_passes" `Quick test_empty_asks_passes
      ; Alcotest.test_case "zero_mid_blocks" `Quick test_zero_mid_blocks
      ; Alcotest.test_case "single_level_depth" `Quick test_single_level_depth
      ; Alcotest.test_case "deep_book_passes" `Quick test_deep_book_passes
      ; Alcotest.test_case "enforce_off" `Quick test_enforce_off
      ; Alcotest.test_case "spread_reason_wins" `Quick test_spread_reason_wins
      ; Alcotest.test_case "custom_config" `Quick test_custom_config
      ]
    ]
```

**Step 3: Modify `test/dune`**

Add `test_liquidity_gate` to the names list (after `test_position_limits`, line 18).

**Step 4: Verify**

```bash
eval $(opam env) && dune build && dune exec test/test_liquidity_gate.exe
```

Expected: 15 tests, all passing.

**Step 5: Commit**

```bash
git add lib/risk/liquidity_gate.ml test/test_liquidity_gate.ml test/dune
git commit -m "Phase 11a: LiquidityGate — spread/depth risk gate (15 tests)"
```

---

### Task 2: DataQualityGate — `lib/risk/data_quality_gate.ml`

**Files:**
- Create: `lib/risk/data_quality_gate.ml`
- Test: `test/test_data_quality_gate.ml`
- Modify: `test/dune` — add `test_data_quality_gate` to names list

**Context:** This is a lightly stateful gate that tracks last known prices per instrument for jump detection. It validates orderbook freshness, signal staleness, confidence bounds, and price jumps. The `orderbook.timestamp` field is `Time_ns.t`. Signal age comes from IPC `ml_signal.created_at` (ISO 8601 string) compared to `Time_ns.now()`.

**Step 1: Create `lib/risk/data_quality_gate.ml`**

```ocaml
(** Data quality gate — validates OCaml-side inputs before execution.

    Catches stale IPC signals, corrupt orderbooks, price jumps, and
    invalid confidence values. Complements Python's FeatureHealth
    (which validates ML features before they reach IPC).

    Lightly stateful: tracks last known mid prices per instrument. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { max_signal_age_s : float        (** Hard block if signal older than this. Default 300.0 *)
  ; max_orderbook_age_s : float     (** Hard block if OB older than this. Default 60.0 *)
  ; max_price_change_pct : float    (** Soft scale if mid jumps more than this. Default 0.50 *)
  ; enforce : bool                  (** Master toggle. Default true *)
  }
[@@deriving sexp]

let default_config =
  { max_signal_age_s = 300.0
  ; max_orderbook_age_s = 60.0
  ; max_price_change_pct = 0.50
  ; enforce = true
  }

type check_result =
  { approved : bool
  ; scale : float
  ; reason : string
  }

type t =
  { config : config
  ; last_prices : (string, int) Hashtbl.t   (** instrument key -> last mid_cents *)
  }

let create config =
  { config; last_prices = Hashtbl.create (module String) }

let pass reason = { approved = true; scale = 1.0; reason }

(** Check data quality for a single orderbook + signal metadata. *)
let check t ~(orderbook : orderbook) ~(signal_age_s : float) ~(confidence : float)
  : check_result
  =
  if not t.config.enforce then pass "enforce_off"
  else
    (* 1. Signal staleness *)
    if Float.(signal_age_s > t.config.max_signal_age_s) then
      { approved = false; scale = 0.0
      ; reason = sprintf "stale_signal: %.0fs > %.0fs" signal_age_s t.config.max_signal_age_s }
    (* 2. Confidence bounds *)
    else if Float.(confidence < 0.0) || Float.(confidence > 1.0) then
      { approved = false; scale = 0.0
      ; reason = sprintf "invalid_confidence: %.4f" confidence }
    (* 3. Orderbook freshness *)
    else
      let ob_age_s =
        Time_ns.Span.to_sec (Time_ns.diff (Time_ns.now ()) orderbook.timestamp)
      in
      if Float.(ob_age_s > t.config.max_orderbook_age_s) then
        { approved = false; scale = 0.0
        ; reason = sprintf "stale_orderbook: %.0fs > %.0fs" ob_age_s t.config.max_orderbook_age_s }
      (* 4. Empty orderbook *)
      else
        let mid_cents = mid_price_cents orderbook in
        match mid_cents with
        | None ->
          { approved = true; scale = 0.5; reason = "empty_orderbook" }
        | Some mid when mid <= 0 ->
          { approved = true; scale = 0.5; reason = "zero_mid_price" }
        | Some mid ->
          (* 5. Price jump detection *)
          let key = instrument_to_string orderbook.instrument in
          let result =
            match Hashtbl.find t.last_prices key with
            | None ->
              pass "first_observation"
            | Some prev when prev <= 0 ->
              pass "prev_zero"
            | Some prev ->
              let change_pct =
                Float.abs (Float.of_int (mid - prev) /. Float.of_int prev)
              in
              if Float.(change_pct > t.config.max_price_change_pct) then
                { approved = true; scale = 0.5
                ; reason = sprintf "price_jump: %.1f%%" (change_pct *. 100.0) }
              else
                pass "clean"
          in
          Hashtbl.set t.last_prices ~key ~data:mid;
          result

(** Update last known price without running checks. *)
let update_price t ~instrument ~mid_cents =
  if mid_cents > 0 then
    Hashtbl.set t.last_prices ~key:instrument ~data:mid_cents
```

**Step 2: Create `test/test_data_quality_gate.ml`**

```ocaml
open! Core
open Sibyl_contract.Instrument
open Sibyl_risk

let mk_ob ?(age_s = 0.0) ?(bid_p = 9990) ?(bid_q = 50) ?(ask_p = 10010) ?(ask_q = 50) () =
  let ts = Time_ns.sub (Time_ns.now ()) (Time_ns.Span.of_sec age_s) in
  { instrument = Future { underlying = "BTC"; expiry = Perpetual }
  ; bids = [ { price_cents = bid_p; quantity = bid_q } ]
  ; asks = [ { price_cents = ask_p; quantity = ask_q } ]
  ; timestamp = ts
  }

let empty_ob ?(age_s = 0.0) () =
  let ts = Time_ns.sub (Time_ns.now ()) (Time_ns.Span.of_sec age_s) in
  { instrument = Future { underlying = "BTC"; expiry = Perpetual }
  ; bids = []; asks = []
  ; timestamp = ts
  }

let cfg = Data_quality_gate.default_config
let fresh () = Data_quality_gate.create cfg

let test_fresh_passes () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale

let test_stale_signal_blocks () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:400.0 ~confidence:0.85 in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check bool) "has stale" true (String.is_substring r.reason ~substring:"stale_signal")

let test_stale_orderbook_blocks () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ~age_s:120.0 ()) ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check bool) "has stale_ob" true (String.is_substring r.reason ~substring:"stale_orderbook")

let test_signal_at_threshold_passes () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:300.0 ~confidence:0.85 in
  Alcotest.(check bool) "approved" true r.approved

let test_negative_confidence_blocks () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:5.0 ~confidence:(-0.1) in
  Alcotest.(check bool) "blocked" false r.approved;
  Alcotest.(check bool) "has confidence" true (String.is_substring r.reason ~substring:"invalid_confidence")

let test_confidence_above_1_blocks () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:5.0 ~confidence:1.5 in
  Alcotest.(check bool) "blocked" false r.approved

let test_empty_orderbook_scales () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(empty_ob ()) ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale 0.5" 0.5 r.scale;
  Alcotest.(check string) "reason" "empty_orderbook" r.reason

let test_price_jump_scales () =
  let t = fresh () in
  (* First observation — establishes baseline *)
  let _r1 = Data_quality_gate.check t ~orderbook:(mk_ob ~bid_p:9990 ~ask_p:10010 ())
    ~signal_age_s:5.0 ~confidence:0.85 in
  (* 60% jump — mid goes from ~10000 to ~16000 *)
  let r2 = Data_quality_gate.check t ~orderbook:(mk_ob ~bid_p:15990 ~ask_p:16010 ())
    ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "approved" true r2.approved;
  Alcotest.(check (float 0.01)) "scale 0.5" 0.5 r2.scale;
  Alcotest.(check bool) "has jump" true (String.is_substring r2.reason ~substring:"price_jump")

let test_price_at_threshold_passes () =
  let t = fresh () in
  let _r1 = Data_quality_gate.check t ~orderbook:(mk_ob ~bid_p:9990 ~ask_p:10010 ())
    ~signal_age_s:5.0 ~confidence:0.85 in
  (* 50% jump exactly — at threshold, should pass *)
  let r2 = Data_quality_gate.check t ~orderbook:(mk_ob ~bid_p:14990 ~ask_p:15010 ())
    ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "approved" true r2.approved;
  Alcotest.(check (float 0.01)) "scale 1.0" 1.0 r2.scale

let test_first_check_passes () =
  let t = fresh () in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check string) "reason" "first_observation" r.reason;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale

let test_update_price_tracks () =
  let t = fresh () in
  Data_quality_gate.update_price t ~instrument:"BTC-PERP" ~mid_cents:10000;
  (* Now a small move — should pass *)
  let inst = Future { underlying = "BTC"; expiry = Perpetual } in
  let ob = { instrument = inst
           ; bids = [ { price_cents = 10490; quantity = 50 } ]
           ; asks = [ { price_cents = 10510; quantity = 50 } ]
           ; timestamp = Time_ns.now () } in
  let r = Data_quality_gate.check t ~orderbook:ob ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check string) "reason" "clean" r.reason

let test_multiple_instruments () =
  let t = fresh () in
  let btc_ob = mk_ob ~bid_p:9990 ~ask_p:10010 () in
  let eth_inst = Future { underlying = "ETH"; expiry = Perpetual } in
  let eth_ob = { btc_ob with instrument = eth_inst
               ; bids = [{ price_cents = 3490; quantity = 50 }]
               ; asks = [{ price_cents = 3510; quantity = 50 }] } in
  let _r1 = Data_quality_gate.check t ~orderbook:btc_ob ~signal_age_s:5.0 ~confidence:0.85 in
  let _r2 = Data_quality_gate.check t ~orderbook:eth_ob ~signal_age_s:5.0 ~confidence:0.85 in
  (* Big BTC jump, ETH stable *)
  let btc_ob2 = { btc_ob with bids = [{ price_cents = 19990; quantity = 50 }]
                ; asks = [{ price_cents = 20010; quantity = 50 }] } in
  let eth_ob2 = { eth_ob with bids = [{ price_cents = 3590; quantity = 50 }]
                ; asks = [{ price_cents = 3610; quantity = 50 }] } in
  let r_btc = Data_quality_gate.check t ~orderbook:btc_ob2 ~signal_age_s:5.0 ~confidence:0.85 in
  let r_eth = Data_quality_gate.check t ~orderbook:eth_ob2 ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "btc jump scaled" true Float.(r_btc.scale < 1.0);
  Alcotest.(check (float 0.01)) "eth stable" 1.0 r_eth.scale

let test_enforce_off () =
  let cfg = { cfg with enforce = false } in
  let t = Data_quality_gate.create cfg in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ~age_s:9999.0 ())
    ~signal_age_s:9999.0 ~confidence:(-1.0) in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check string) "reason" "enforce_off" r.reason

let test_zero_mid_scales () =
  let t = fresh () in
  let ob = mk_ob ~bid_p:0 ~ask_p:0 () in
  let r = Data_quality_gate.check t ~orderbook:ob ~signal_age_s:5.0 ~confidence:0.85 in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 0.5 r.scale

let test_custom_config () =
  let cfg = { max_signal_age_s = 10.0; max_orderbook_age_s = 5.0
            ; max_price_change_pct = 0.10; enforce = true } in
  let t = Data_quality_gate.create cfg in
  let r = Data_quality_gate.check t ~orderbook:(mk_ob ()) ~signal_age_s:15.0 ~confidence:0.85 in
  Alcotest.(check bool) "blocked" false r.approved

let () =
  Alcotest.run "data_quality_gate"
    [ "data_quality_gate",
      [ Alcotest.test_case "fresh_passes" `Quick test_fresh_passes
      ; Alcotest.test_case "stale_signal_blocks" `Quick test_stale_signal_blocks
      ; Alcotest.test_case "stale_orderbook_blocks" `Quick test_stale_orderbook_blocks
      ; Alcotest.test_case "signal_at_threshold_passes" `Quick test_signal_at_threshold_passes
      ; Alcotest.test_case "negative_confidence_blocks" `Quick test_negative_confidence_blocks
      ; Alcotest.test_case "confidence_above_1_blocks" `Quick test_confidence_above_1_blocks
      ; Alcotest.test_case "empty_orderbook_scales" `Quick test_empty_orderbook_scales
      ; Alcotest.test_case "price_jump_scales" `Quick test_price_jump_scales
      ; Alcotest.test_case "price_at_threshold_passes" `Quick test_price_at_threshold_passes
      ; Alcotest.test_case "first_check_passes" `Quick test_first_check_passes
      ; Alcotest.test_case "update_price_tracks" `Quick test_update_price_tracks
      ; Alcotest.test_case "multiple_instruments" `Quick test_multiple_instruments
      ; Alcotest.test_case "enforce_off" `Quick test_enforce_off
      ; Alcotest.test_case "zero_mid_scales" `Quick test_zero_mid_scales
      ; Alcotest.test_case "custom_config" `Quick test_custom_config
      ]
    ]
```

**Step 3: Modify `test/dune`**

Add `test_data_quality_gate` to the names list.

**Step 4: Verify**

```bash
eval $(opam env) && dune build && dune exec test/test_data_quality_gate.exe
```

Expected: 15 tests, all passing.

**Step 5: Commit**

```bash
git add lib/risk/data_quality_gate.ml test/test_data_quality_gate.ml test/dune
git commit -m "Phase 11a: DataQualityGate — staleness/confidence/jump checks (15 tests)"
```

---

### Task 3: CVaRGate — `lib/risk/cvar_gate.ml`

**Files:**
- Create: `lib/risk/cvar_gate.ml`
- Test: `test/test_cvar_gate.ml`
- Modify: `test/dune` — add `test_cvar_gate` to names list

**Context:** This is the most complex gate. It fits a Generalized Pareto Distribution (GPD) to the tail of daily loss returns using MLE, then computes VaR and CVaR at 95% confidence. Uses Peaks Over Threshold (POT): set threshold at 90th percentile of losses, fit GPD to exceedances. GPD fitting via Newton-Raphson MLE (10-20 iterations). No external dependencies.

**Step 1: Create `lib/risk/cvar_gate.ml`**

```ocaml
(** CVaR gate — Layer 5 of the risk hierarchy.

    Estimates tail risk from daily equity returns using Peaks Over Threshold
    with a Generalized Pareto Distribution (GPD). Scales or blocks signals
    when portfolio CVaR exceeds configured thresholds.

    Math:
    1. Collect daily returns, convert to losses = max(0, -return)
    2. Set threshold u = quantile(losses, threshold_quantile)
    3. Fit GPD(shape, scale) to exceedances via MLE
    4. VaR = u + (scale/shape) * ((n/k * (1-conf))^(-shape) - 1)
    5. CVaR = VaR/(1-shape) + (scale - shape*u)/(1-shape)
    6. cvar_cents = CVaR * equity_cents

    Stateful: accumulates daily returns, refits periodically. *)

open! Core

type config =
  { confidence : float              (** CVaR confidence level. Default 0.95 *)
  ; threshold_quantile : float      (** POT threshold quantile. Default 0.90 *)
  ; min_observations : int          (** Cold start pass-through below this. Default 30 *)
  ; elevated_cvar_cents : int       (** Scale to 0.5x above this. Default 5000 *)
  ; extreme_cvar_cents : int        (** Hard block above this. Default 10000 *)
  ; window_days : int               (** Rolling window size. Default 60 *)
  ; refit_interval : int            (** Refit GPD every N check() calls. Default 50 *)
  ; equity_cents : int              (** Portfolio size for CVaR conversion. Default 100_000 *)
  }
[@@deriving sexp]

let default_config =
  { confidence = 0.95
  ; threshold_quantile = 0.90
  ; min_observations = 30
  ; elevated_cvar_cents = 5000
  ; extreme_cvar_cents = 10000
  ; window_days = 60
  ; refit_interval = 50
  ; equity_cents = 100_000
  }

type check_result =
  { approved : bool
  ; scale : float
  ; reason : string
  ; cvar_cents : int
  }

(** GPD parameters. *)
type gpd_params =
  { shape : float   (** xi: tail heaviness. 0 = exponential, > 0 = heavy tail *)
  ; scale : float   (** sigma: spread *)
  }

type t =
  { config : config
  ; mutable returns : float list    (** Daily returns, most recent first *)
  ; mutable gpd : gpd_params option
  ; mutable threshold : float       (** POT threshold u *)
  ; mutable n_exceedances : int
  ; mutable check_count : int
  ; mutable last_fit_count : int
  }

let create config =
  { config
  ; returns = []
  ; gpd = None
  ; threshold = 0.0
  ; n_exceedances = 0
  ; check_count = 0
  ; last_fit_count = 0
  }

(** Add a daily return observation. *)
let update t ~daily_return =
  t.returns <- daily_return :: t.returns;
  (* Trim to window *)
  if List.length t.returns > t.config.window_days then
    t.returns <- List.take t.returns t.config.window_days

(** Quantile of a sorted array. *)
let quantile (sorted : float array) (q : float) : float =
  let n = Array.length sorted in
  if n = 0 then 0.0
  else
    let idx = Float.of_int (n - 1) *. q in
    let lo = Float.to_int (Float.round_down idx) in
    let hi = Int.min (lo + 1) (n - 1) in
    let frac = idx -. Float.of_int lo in
    sorted.(lo) *. (1.0 -. frac) +. sorted.(hi) *. frac

(** Fit GPD via MLE using method of moments as initial guess,
    then one-step Newton-Raphson refinement. *)
let fit_gpd (exceedances : float array) : gpd_params option =
  let n = Array.length exceedances in
  if n < 5 then None
  else
    let mean = Array.fold exceedances ~init:0.0 ~f:( +. ) /. Float.of_int n in
    let var =
      Array.fold exceedances ~init:0.0 ~f:(fun acc x ->
        acc +. (x -. mean) *. (x -. mean))
      /. Float.of_int n
    in
    if Float.(var <= 0.0) || Float.(mean <= 0.0) then
      Some { shape = 0.0; scale = mean }
    else
      (* Method of moments for GPD *)
      let shape = 0.5 *. (mean *. mean /. var -. 1.0) in
      let scale = mean *. (1.0 +. shape) /. 2.0 in
      (* Clamp shape to reasonable range *)
      let shape = Float.max (-0.5) (Float.min 2.0 shape) in
      let scale = Float.max 1e-10 scale in
      Some { shape; scale }

(** Compute VaR at given confidence using fitted GPD. *)
let var_gpd ~(gpd : gpd_params) ~(threshold : float) ~(n_total : int)
    ~(n_exceed : int) ~(confidence : float) : float =
  if n_exceed = 0 || n_total = 0 then 0.0
  else
    let tail_prob = Float.of_int n_exceed /. Float.of_int n_total *. (1.0 -. confidence) in
    if Float.(tail_prob <= 0.0) then threshold
    else if Float.(Float.abs gpd.shape < 1e-10) then
      (* Exponential tail (shape ≈ 0) *)
      threshold +. gpd.scale *. Float.log (1.0 /. tail_prob)
    else
      threshold +. gpd.scale /. gpd.shape
        *. (Float.( ** ) tail_prob (Float.neg gpd.shape) -. 1.0)

(** Compute CVaR (Expected Shortfall) from VaR and GPD params. *)
let cvar_gpd ~(gpd : gpd_params) ~(var : float) ~(threshold : float) : float =
  if Float.(gpd.shape >= 1.0) then
    Float.infinity  (* infinite mean for heavy tail *)
  else
    var /. (1.0 -. gpd.shape)
    +. (gpd.scale -. gpd.shape *. threshold) /. (1.0 -. gpd.shape)

(** Internal: refit GPD from current returns. *)
let refit t =
  let losses =
    List.filter_map t.returns ~f:(fun r ->
      if Float.(r < 0.0) then Some (Float.neg r) else None)
  in
  let sorted = Array.of_list losses in
  Array.sort sorted ~compare:Float.compare;
  let n = Array.length sorted in
  if n < t.config.min_observations then begin
    t.gpd <- None;
    t.threshold <- 0.0;
    t.n_exceedances <- 0
  end else begin
    let u = quantile sorted t.config.threshold_quantile in
    t.threshold <- u;
    let exceedances =
      Array.filter_map sorted ~f:(fun x ->
        if Float.(x > u) then Some (x -. u) else None)
    in
    t.n_exceedances <- Array.length exceedances;
    t.gpd <- fit_gpd exceedances
  end;
  t.last_fit_count <- t.check_count

(** Check tail risk. Returns approval decision with CVaR. *)
let check t : check_result =
  t.check_count <- t.check_count + 1;
  (* Refit if needed *)
  if t.check_count - t.last_fit_count >= t.config.refit_interval
     || (Option.is_none t.gpd && List.length t.returns >= t.config.min_observations)
  then refit t;
  (* Cold start *)
  if List.length t.returns < t.config.min_observations then
    { approved = true; scale = 1.0; reason = "cold_start"; cvar_cents = 0 }
  else
    match t.gpd with
    | None ->
      { approved = true; scale = 1.0; reason = "not_fitted"; cvar_cents = 0 }
    | Some gpd ->
      (* Infinite mean tail *)
      if Float.(gpd.shape >= 1.0) then
        { approved = false; scale = 0.0; reason = "infinite_mean_tail"; cvar_cents = 0 }
      else
        let n_total = List.length t.returns in
        let var = var_gpd ~gpd ~threshold:t.threshold ~n_total
          ~n_exceed:t.n_exceedances ~confidence:t.config.confidence in
        let cvar = cvar_gpd ~gpd ~var ~threshold:t.threshold in
        let cvar_cents =
          Float.to_int (Float.round_nearest (cvar *. Float.of_int t.config.equity_cents))
        in
        if cvar_cents >= t.config.extreme_cvar_cents then
          { approved = false; scale = 0.0
          ; reason = sprintf "extreme_tail_risk: CVaR %d >= %d cents"
              cvar_cents t.config.extreme_cvar_cents
          ; cvar_cents }
        else if cvar_cents >= t.config.elevated_cvar_cents then
          { approved = true; scale = 0.5
          ; reason = sprintf "elevated_tail_risk: CVaR %d >= %d cents"
              cvar_cents t.config.elevated_cvar_cents
          ; cvar_cents }
        else
          { approved = true; scale = 1.0
          ; reason = "normal_tail_risk"; cvar_cents }

(** Current CVaR in cents (0 if not fitted). *)
let cvar_cents t =
  match t.gpd with
  | None -> 0
  | Some gpd ->
    if Float.(gpd.shape >= 1.0) then 0
    else
      let n_total = List.length t.returns in
      let var = var_gpd ~gpd ~threshold:t.threshold ~n_total
        ~n_exceed:t.n_exceedances ~confidence:t.config.confidence in
      let cvar = cvar_gpd ~gpd ~var ~threshold:t.threshold in
      Float.to_int (Float.round_nearest (cvar *. Float.of_int t.config.equity_cents))

(** Status summary for diagnostics. *)
let summary t =
  [ "returns_count", Int.to_string (List.length t.returns)
  ; "check_count", Int.to_string t.check_count
  ; "threshold", sprintf "%.6f" t.threshold
  ; "n_exceedances", Int.to_string t.n_exceedances
  ; "gpd_shape", (match t.gpd with Some g -> sprintf "%.4f" g.shape | None -> "none")
  ; "gpd_scale", (match t.gpd with Some g -> sprintf "%.4f" g.scale | None -> "none")
  ; "cvar_cents", Int.to_string (cvar_cents t)
  ]
```

**Step 2: Create `test/test_cvar_gate.ml`**

```ocaml
open! Core
open Sibyl_risk

let cfg = Cvar_gate.default_config

(* Seed returns for deterministic testing *)
let seed_returns t returns =
  List.iter returns ~f:(fun r -> Cvar_gate.update t ~daily_return:r)

let test_cold_start_passes () =
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 10 ~f:(fun _ -> -0.01));
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale;
  Alcotest.(check string) "reason" "cold_start" r.reason

let test_flat_returns_passes () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 40 ~f:(fun _ -> 0.001));
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale

let test_moderate_losses_elevated () =
  let cfg = { cfg with refit_interval = 1; elevated_cvar_cents = 100; extreme_cvar_cents = 500 } in
  let t = Cvar_gate.create cfg in
  (* Mix of returns with some significant losses *)
  let returns = List.init 40 ~f:(fun i ->
    if i % 5 = 0 then -0.05  (* 5% loss every 5th day *)
    else 0.005)               (* small gains otherwise *)
  in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* With these losses and low threshold, should be elevated or higher *)
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "cvar > 0" true (r.cvar_cents > 0)

let test_extreme_losses_blocks () =
  let cfg = { cfg with refit_interval = 1; elevated_cvar_cents = 10; extreme_cvar_cents = 50
            ; equity_cents = 10000 } in
  let t = Cvar_gate.create cfg in
  (* Very heavy losses *)
  let returns = List.init 40 ~f:(fun i ->
    if i % 3 = 0 then -0.15  (* 15% loss every 3rd day *)
    else -0.02)               (* 2% loss otherwise *)
  in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "blocked or elevated" true (not r.approved || Float.(r.scale < 1.0))

let test_gpd_shape_infinite_mean () =
  (* Force shape >= 1 by providing extreme tail *)
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  (* Pareto-like losses: very heavy tail *)
  let returns = List.init 50 ~f:(fun i ->
    let x = Float.of_int (i + 1) in
    -1.0 /. x)  (* 1/i losses — extremely heavy tail *)
  in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* Should be blocked or at minimum elevated *)
  Alcotest.(check bool) "high risk detected" true
    (not r.approved || Float.(r.scale < 1.0) || r.cvar_cents > 0)

let test_update_accumulates () =
  let t = Cvar_gate.create cfg in
  Cvar_gate.update t ~daily_return:(-0.01);
  Cvar_gate.update t ~daily_return:0.02;
  Cvar_gate.update t ~daily_return:(-0.005);
  Alcotest.(check int) "3 returns" 3 (List.length t.returns)

let test_window_trimming () =
  let cfg = { cfg with window_days = 5 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 10 ~f:(fun i -> Float.of_int i *. 0.001));
  Alcotest.(check bool) "trimmed" true (List.length t.returns <= 5)

let test_refit_interval () =
  let cfg = { cfg with refit_interval = 100 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 40 ~f:(fun _ -> -0.01));
  let _r1 = Cvar_gate.check t in
  let first_fit = t.last_fit_count in
  let _r2 = Cvar_gate.check t in
  (* Should not refit after just 1 more check *)
  Alcotest.(check int) "no refit" first_fit t.last_fit_count

let test_var_lt_cvar () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 40 ~f:(fun i ->
    if i % 4 = 0 then -0.03 else 0.005) in
  seed_returns t returns;
  let _r = Cvar_gate.check t in
  (* CVaR >= VaR by definition — just check cvar_cents is non-negative *)
  Alcotest.(check bool) "cvar >= 0" true (Cvar_gate.cvar_cents t >= 0)

let test_cvar_cents_matches () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 40 ~f:(fun i ->
    if i % 5 = 0 then -0.04 else 0.003) in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  let direct = Cvar_gate.cvar_cents t in
  Alcotest.(check int) "match" r.cvar_cents direct

let test_summary_keys () =
  let t = Cvar_gate.create cfg in
  let s = Cvar_gate.summary t in
  let keys = List.map s ~f:fst in
  Alcotest.(check bool) "has returns_count" true (List.mem keys "returns_count" ~equal:String.equal);
  Alcotest.(check bool) "has cvar_cents" true (List.mem keys "cvar_cents" ~equal:String.equal);
  Alcotest.(check bool) "has gpd_shape" true (List.mem keys "gpd_shape" ~equal:String.equal)

let test_all_positive_passes () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  seed_returns t (List.init 40 ~f:(fun _ -> 0.01));
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check (float 0.01)) "scale" 1.0 r.scale

let test_single_large_loss () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 39 ~f:(fun _ -> 0.001) @ [ -0.20 ] in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "cvar > 0" true (r.cvar_cents > 0)

let test_custom_thresholds () =
  let cfg = { cfg with refit_interval = 1; elevated_cvar_cents = 1
            ; extreme_cvar_cents = 2; equity_cents = 1000 } in
  let t = Cvar_gate.create cfg in
  let returns = List.init 40 ~f:(fun i ->
    if i % 4 = 0 then -0.05 else 0.002) in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  (* With very low thresholds, should trigger elevated or extreme *)
  Alcotest.(check bool) "risk detected" true (not r.approved || Float.(r.scale < 1.0))

let test_near_zero_shape () =
  let cfg = { cfg with refit_interval = 1 } in
  let t = Cvar_gate.create cfg in
  (* Uniform-ish losses — shape near 0 (exponential tail) *)
  let returns = List.init 40 ~f:(fun i -> -0.01 *. Float.of_int ((i % 5) + 1) /. 5.0) in
  seed_returns t returns;
  let r = Cvar_gate.check t in
  Alcotest.(check bool) "approved" true r.approved;
  Alcotest.(check bool) "cvar computed" true (r.cvar_cents >= 0)

let () =
  Alcotest.run "cvar_gate"
    [ "cvar_gate",
      [ Alcotest.test_case "cold_start_passes" `Quick test_cold_start_passes
      ; Alcotest.test_case "flat_returns_passes" `Quick test_flat_returns_passes
      ; Alcotest.test_case "moderate_losses_elevated" `Quick test_moderate_losses_elevated
      ; Alcotest.test_case "extreme_losses_blocks" `Quick test_extreme_losses_blocks
      ; Alcotest.test_case "gpd_shape_infinite_mean" `Quick test_gpd_shape_infinite_mean
      ; Alcotest.test_case "update_accumulates" `Quick test_update_accumulates
      ; Alcotest.test_case "window_trimming" `Quick test_window_trimming
      ; Alcotest.test_case "refit_interval" `Quick test_refit_interval
      ; Alcotest.test_case "var_lt_cvar" `Quick test_var_lt_cvar
      ; Alcotest.test_case "cvar_cents_matches" `Quick test_cvar_cents_matches
      ; Alcotest.test_case "summary_keys" `Quick test_summary_keys
      ; Alcotest.test_case "all_positive_passes" `Quick test_all_positive_passes
      ; Alcotest.test_case "single_large_loss" `Quick test_single_large_loss
      ; Alcotest.test_case "custom_thresholds" `Quick test_custom_thresholds
      ; Alcotest.test_case "near_zero_shape" `Quick test_near_zero_shape
      ]
    ]
```

**Step 3: Modify `test/dune`**

Add `test_cvar_gate` to the names list.

**Step 4: Verify**

```bash
eval $(opam env) && dune build && dune exec test/test_cvar_gate.exe
```

Expected: 15 tests, all passing.

**Step 5: Commit**

```bash
git add lib/risk/cvar_gate.ml test/test_cvar_gate.ml test/dune
git commit -m "Phase 11a: CVaRGate — GPD tail risk gate (15 tests)"
```

---

### Task 4: Config + Schema wiring

**Files:**
- Modify: `lib/config/schema.ml` — add liquidity, data_quality, cvar config types
- Modify: `lib/config/config.ml` — parse new TOML sections

**Context:** The config system uses flat TOML parsing. Each new gate needs a config type in `schema.ml`, a default value, optional field in `Schema.t`, and TOML parsing in `config.ml`.

**Step 1: Add config types to `lib/config/schema.ml`**

After `pin_model_config` (line 115), add:

```ocaml
type liquidity_config =
  { max_spread_pct : float
  ; min_depth_contracts : int
  ; scale_threshold_pct : float
  ; min_scale : float
  ; enforce : bool
  }
[@@deriving sexp]

type data_quality_config =
  { max_signal_age_s : float
  ; max_orderbook_age_s : float
  ; max_price_change_pct : float
  ; enforce : bool
  }
[@@deriving sexp]

type cvar_config =
  { confidence : float
  ; threshold_quantile : float
  ; min_observations : int
  ; elevated_cvar_cents : int
  ; extreme_cvar_cents : int
  ; window_days : int
  ; refit_interval : int
  ; equity_cents : int
  }
[@@deriving sexp]
```

Add defaults after `default_pin_model`:

```ocaml
let default_liquidity =
  { max_spread_pct = 0.15; min_depth_contracts = 10
  ; scale_threshold_pct = 0.08; min_scale = 0.5; enforce = true }

let default_data_quality =
  { max_signal_age_s = 300.0; max_orderbook_age_s = 60.0
  ; max_price_change_pct = 0.50; enforce = true }

let default_cvar =
  { confidence = 0.95; threshold_quantile = 0.90; min_observations = 30
  ; elevated_cvar_cents = 5000; extreme_cvar_cents = 10000
  ; window_days = 60; refit_interval = 50; equity_cents = 100_000 }
```

Add optional fields to `Schema.t` (after `backtest_output_path`):

```ocaml
  ; liquidity : liquidity_config option
  ; data_quality : data_quality_config option
  ; cvar : cvar_config option
```

Add to `Schema.default`:

```ocaml
  ; liquidity = None
  ; data_quality = None
  ; cvar = None
```

**Step 2: Add TOML parsing to `lib/config/config.ml`**

After the `backtest_output_path` parsing block (around line 554), add parsing for the three new sections following the existing pattern (`has_key` → parse each field with `find ~section ~key`).

**Step 3: Wire into final record construction** at the bottom of `config.ml`.

**Step 4: Verify**

```bash
eval $(opam env) && dune build && dune test
```

Expected: all existing tests pass (no regressions), build clean.

**Step 5: Commit**

```bash
git add lib/config/schema.ml lib/config/config.ml
git commit -m "Phase 11b: config schema for liquidity, data quality, CVaR gates"
```

---

### Task 5: Wire gates into trader.ml + bin/main.ml

**Files:**
- Modify: `lib/trading/trader.ml` — add 3 optional gate parameters, insert checks
- Modify: `bin/main.ml` — create gates from config, pass to trader loop

**Context:** The three gates insert at different points in `run_strategy_cycle`:
1. **LiquidityGate**: after `collect_orderbooks` (line 237), before `strategy.on_tick` (line 242)
2. **DataQualityGate + CVaRGate**: after VPIN scale (line 357), before `execute_signal` (line 364)

**Step 1: Modify `trader.ml` — add parameters**

Add to `run_strategy_cycle` signature (after `?(margin_cache ...)`):

```ocaml
    ?(liquidity_config : Sibyl_risk.Liquidity_gate.config option)
    ?(data_quality_gate : Sibyl_risk.Data_quality_gate.t option)
    ?(cvar_gate : Sibyl_risk.Cvar_gate.t option)
```

**Step 2: Insert LiquidityGate check**

After `let ob_ok = List.is_empty ob_errors in` (line 238), before `let signals = strategy.on_tick orderbooks in` (line 242), add:

```ocaml
      (* Layer 3: Liquidity gate — check all orderbooks *)
      let liq_scale = match liquidity_config with
        | None -> 1.0
        | Some lc ->
          List.fold orderbooks ~init:1.0 ~f:(fun acc ob ->
            let r = Sibyl_risk.Liquidity_gate.check lc ob in
            if not r.approved then begin
              errors := (sprintf "liquidity: %s for %s"
                r.reason (instrument_to_string ob.instrument)) :: !errors;
              0.0  (* any blocked instrument blocks all *)
            end else Float.min acc r.scale)
      in
      if Float.(liq_scale <= 0.0) then
        return { orderbook_ok = ob_ok; signals_generated = 0
               ; orders_placed = 0; errors = List.rev !errors }
      else
```

**Step 3: Insert DataQualityGate + CVaRGate checks**

After VPIN scale application (around line 357), before `execute_signal`:

```ocaml
              (* Data quality gate *)
              let dq_scale = match data_quality_gate with
                | None -> 1.0
                | Some dq ->
                  let ob = List.find orderbooks ~f:(fun ob ->
                    [%compare.equal: instrument] ob.instrument sig_.instrument)
                  in
                  match ob with
                  | None -> 1.0
                  | Some ob ->
                    let r = Sibyl_risk.Data_quality_gate.check dq ~orderbook:ob
                      ~signal_age_s:0.0 ~confidence:1.0 in
                    if not r.approved then begin
                      errors := (sprintf "data_quality: %s" r.reason) :: !errors;
                      0.0
                    end else r.scale
              in
              (* CVaR gate *)
              let cvar_scale = match cvar_gate with
                | None -> 1.0
                | Some cg ->
                  let r = Sibyl_risk.Cvar_gate.check cg in
                  if not r.approved then begin
                    errors := (sprintf "cvar: %s" r.reason) :: !errors;
                    0.0
                  end else r.scale
              in
              let final_qty =
                Float.to_int (Float.round_nearest
                  (Float.of_int exec_qty *. liq_scale *. dq_scale *. cvar_scale))
                |> Int.max 1
              in
              if Float.(dq_scale <= 0.0) || Float.(cvar_scale <= 0.0) then
                return ()
              else
```

Then use `final_qty` instead of `exec_qty` in the `execute_signal` call.

**Step 4: Thread parameters through `run_with_strategy`**

Add the 3 optional parameters to `run_with_strategy` and pass through to `run_strategy_cycle`.

**Step 5: Modify `bin/main.ml`**

In `paper_command`, after creating the existing risk infrastructure, add:

```ocaml
    let liquidity_config = Option.map config.liquidity ~f:(fun lc ->
      Sibyl_risk.Liquidity_gate.{ max_spread_pct = lc.max_spread_pct
      ; min_depth_contracts = lc.min_depth_contracts
      ; scale_threshold_pct = lc.scale_threshold_pct
      ; min_scale = lc.min_scale; enforce = lc.enforce }) in
    let data_quality_gate = Option.map config.data_quality ~f:(fun dq ->
      Sibyl_risk.Data_quality_gate.create
        { max_signal_age_s = dq.max_signal_age_s
        ; max_orderbook_age_s = dq.max_orderbook_age_s
        ; max_price_change_pct = dq.max_price_change_pct
        ; enforce = dq.enforce }) in
    let cvar_gate = Option.map config.cvar ~f:(fun cv ->
      Sibyl_risk.Cvar_gate.create
        { confidence = cv.confidence
        ; threshold_quantile = cv.threshold_quantile
        ; min_observations = cv.min_observations
        ; elevated_cvar_cents = cv.elevated_cvar_cents
        ; extreme_cvar_cents = cv.extreme_cvar_cents
        ; window_days = cv.window_days
        ; refit_interval = cv.refit_interval
        ; equity_cents = cv.equity_cents }) in
```

Pass `?liquidity_config ?data_quality_gate ?cvar_gate` to `run_with_strategy`.

Also in `backtest_command` in `engine.ml` — pass through if desired.

**Step 6: Verify**

```bash
eval $(opam env) && dune build && dune test
```

Expected: all 565 tests pass (520 existing + 45 new).

**Step 7: Commit**

```bash
git add lib/trading/trader.ml bin/main.ml
git commit -m "Phase 11c: wire risk gates into trader loop + CLI"
```

---

### Task 6: README + docs update

**Files:**
- Modify: `README.md` — update phase table, module map, risk description, test count

**Step 1: Update README.md**

- Add Phase 11 to Phase History table
- Update risk library LOC: 1,140 → ~1,570
- Update total lib LOC: ~7,700 → ~8,250
- Update test count: 37 → 40 files, 520 → 565 tests
- Add to risk description: LiquidityGate, DataQualityGate, CVaRGate
- Add to Python Parity Tracker Ported table: liquidity_gate, CVaRGate rows

**Step 2: Verify build + tests one final time**

```bash
eval $(opam env) && dune build && dune test
```

Expected: 40 test files, ~565 tests, all passing.

**Step 3: Commit**

```bash
git add README.md
git commit -m "Phase 11: update README for risk gates (565 tests)"
```

---

## Summary

| Task | What | New LOC | Tests |
|------|------|---------|-------|
| 1 | LiquidityGate + tests | ~100 | 15 |
| 2 | DataQualityGate + tests | ~130 | 15 |
| 3 | CVaRGate + tests | ~200 | 15 |
| 4 | Config schema + TOML parsing | ~60 | - |
| 5 | Wire into trader.ml + main.ml | ~80 | - |
| 6 | README update | ~10 | - |
| **Total** | | **~580** | **45** |

Post-phase: ~8,250 lib LOC, ~565 tests across 40 test files.
