(** Tests for vol arb strategy. *)

open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let btc_call ~strike_cents =
  Option
    { underlying = "BTC"
    ; strike_cents
    ; option_type = Call
    ; style = European
    ; expiry = Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30
    ; multiplier = 1
    ; exchange = Deribit
    }

let btc_put ~strike_cents =
  Option
    { underlying = "BTC"
    ; strike_cents
    ; option_type = Put
    ; style = European
    ; expiry = Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30
    ; multiplier = 1
    ; exchange = Deribit
    }

let default_config : Sibyl_trading.Vol_arb.config =
  { entry_z = 2.0
  ; exit_z = 0.5
  ; max_lots = 5
  ; refit_ticks = 10
  ; instrument = btc_perp
  ; rate = 0.05
  ; surface_model = SVI
  }

let make_ob inst ~bid ~ask =
  { instrument = inst
  ; bids = [ { price_cents = bid; quantity = 100 } ]
  ; asks = [ { price_cents = ask; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

(* ── 1. No surface → no signals ──────────────── *)

let test_no_surface () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:95000.0 in
  let obs = [ make_ob (btc_call ~strike_cents:9500000) ~bid:500_00 ~ask:510_00 ] in
  let signals = Sibyl_trading.Vol_arb.generate_signals state obs in
  Alcotest.(check int) "no surface → no signals" 0 (List.length signals)

(* ── 2. Surface present, no options in orderbooks → no signals ── *)

let test_below_threshold () =
  (* Create a state with a surface but pass only a perp orderbook (no options) *)
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:95000.0 in
  let surface : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 }
  in
  let state = { state with surface = Some surface } in
  let obs = [ make_ob btc_perp ~bid:9500_000 ~ask:9501_000 ] in
  let signals = Sibyl_trading.Vol_arb.generate_signals state obs in
  Alcotest.(check int) "no options → no signals" 0 (List.length signals)

(* ── 3. on_fill tracking: buy then sell closes position ───── *)

let test_on_fill_tracking () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:95000.0 in
  let call = btc_call ~strike_cents:9500000 in
  (* Buy fill *)
  let fill_buy : fill =
    { order_id = "V-1"; instrument = call; side = Buy
    ; price_cents = 500_00; quantity = 3
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state = Sibyl_trading.Vol_arb.on_fill state fill_buy in
  Alcotest.(check int) "1 position after buy" 1 (List.length state.positions);
  let vp = List.hd_exn state.positions in
  Alcotest.(check int) "qty = 3" 3 vp.quantity;
  (* Sell fill to close *)
  let fill_sell : fill =
    { order_id = "V-2"; instrument = call; side = Sell
    ; price_cents = 510_00; quantity = 3
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state = Sibyl_trading.Vol_arb.on_fill state fill_sell in
  Alcotest.(check int) "position closed" 0 (List.length state.positions)

(* ── 4. max_lots config value ─────────────────── *)

let test_max_lots () =
  let config = { default_config with max_lots = 3 } in
  Alcotest.(check int) "max_lots = 3" 3 config.max_lots

(* ── 5. Refit cadence — counter behavior ───────── *)

let test_refit_cadence () =
  let config = { default_config with refit_ticks = 3 } in
  let state = Sibyl_trading.Vol_arb.create config ~spot_price:95000.0 in
  Alcotest.(check int) "initial ticks_since_fit" 0 state.ticks_since_fit;
  let obs = [ make_ob btc_perp ~bid:9500_000 ~ask:9501_000 ] in
  (* Tick 1 *)
  let _signals, state = Sibyl_trading.Vol_arb.on_tick state obs in
  Alcotest.(check int) "after tick 1" 1 state.ticks_since_fit;
  (* Tick 2 *)
  let _signals, state = Sibyl_trading.Vol_arb.on_tick state obs in
  Alcotest.(check int) "after tick 2" 2 state.ticks_since_fit;
  (* Tick 3 — refit attempt resets counter *)
  let _signals, state = Sibyl_trading.Vol_arb.on_tick state obs in
  Alcotest.(check int) "after tick 3 (refit resets)" 0 state.ticks_since_fit

(* ── 6. Spot price updates in state ────────────── *)

let test_spot_update () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:90000.0 in
  let obs = [ make_ob btc_perp ~bid:9500_000 ~ask:9501_000 ] in
  let _signals, state = Sibyl_trading.Vol_arb.on_tick state obs in
  (* mid = (9500000 + 9501000) / 2 = 9500500 cents = 95005.0 *)
  Alcotest.(check (float 1.0)) "spot updated from perp"
    95005.0 state.spot_price

(* ── 7. Create — initial state is correct ─────── *)

let test_create () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:42000.0 in
  Alcotest.(check bool) "no surface" true (Option.is_none state.surface);
  Alcotest.(check int) "no positions" 0 (List.length state.positions);
  Alcotest.(check int) "ticks = 0" 0 state.ticks_since_fit;
  Alcotest.(check (float 0.01)) "spot = 42000" 42000.0 state.spot_price

(* ── 8. Name ──────────────────────────────────── *)

let test_name () =
  Alcotest.(check string) "name" "vol_arb" Sibyl_trading.Vol_arb.name

(* ── 9. Fill accumulates quantity ─────────────── *)

let test_fill_accumulates () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:95000.0 in
  let call = btc_call ~strike_cents:9500000 in
  let fill1 : fill =
    { order_id = "V-1"; instrument = call; side = Buy
    ; price_cents = 500_00; quantity = 2
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state = Sibyl_trading.Vol_arb.on_fill state fill1 in
  let fill2 : fill =
    { order_id = "V-2"; instrument = call; side = Buy
    ; price_cents = 505_00; quantity = 3
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state = Sibyl_trading.Vol_arb.on_fill state fill2 in
  Alcotest.(check int) "1 position" 1 (List.length state.positions);
  let vp = List.hd_exn state.positions in
  Alcotest.(check int) "accumulated qty = 5" 5 vp.quantity

(* ── 10. Fills on different instruments → separate positions ── *)

let test_fill_different_instruments () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:95000.0 in
  let call = btc_call ~strike_cents:9500000 in
  let put = btc_put ~strike_cents:8500000 in
  let fill_call : fill =
    { order_id = "V-1"; instrument = call; side = Buy
    ; price_cents = 500_00; quantity = 1
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let fill_put : fill =
    { order_id = "V-2"; instrument = put; side = Buy
    ; price_cents = 200_00; quantity = 2
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state = Sibyl_trading.Vol_arb.on_fill state fill_call in
  let state = Sibyl_trading.Vol_arb.on_fill state fill_put in
  Alcotest.(check int) "2 positions" 2 (List.length state.positions)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "vol_arb"
    [ ( "no_signals"
      , [ Alcotest.test_case "no_surface" `Quick test_no_surface
        ; Alcotest.test_case "below_threshold" `Quick test_below_threshold
        ] )
    ; ( "fills"
      , [ Alcotest.test_case "buy_sell_close" `Quick test_on_fill_tracking
        ; Alcotest.test_case "fill_accumulates" `Quick test_fill_accumulates
        ; Alcotest.test_case "different_instruments" `Quick test_fill_different_instruments
        ] )
    ; ( "config"
      , [ Alcotest.test_case "max_lots" `Quick test_max_lots
        ; Alcotest.test_case "refit_cadence" `Quick test_refit_cadence
        ] )
    ; ( "state"
      , [ Alcotest.test_case "spot_update" `Quick test_spot_update
        ; Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "name" `Quick test_name
        ] )
    ]
