(** Tests for portfolio Greeks aggregation. *)

open! Core
open Sibyl_contract.Instrument

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

(** Make a BTC call option expiring far in the future. *)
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

let pos ?(qty = 1) instrument =
  { instrument; quantity = qty; avg_price_cents = 0; unrealized_pnl_cents = 0 }

let eps = 0.01

(* ── Empty portfolio ─────────────────────────── *)

let test_empty_portfolio () =
  let p = Sibyl_trading.Portfolio.from_positions []
    ~spot_price:95000.0 ~vol_override:None ~rate:0.05 in
  Alcotest.(check int) "no positions" 0 (List.length p.positions);
  Alcotest.(check (float eps)) "zero delta" 0.0 p.net_delta;
  Alcotest.(check (float eps)) "zero underlying" 0.0 p.underlying_delta

(* ── Future delta ────────────────────────────── *)

let test_future_delta () =
  let positions = [ pos btc_perp ~qty:5 ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:None ~rate:0.05 in
  Alcotest.(check (float eps)) "future delta=5" 5.0 p.net_delta;
  Alcotest.(check (float eps)) "underlying delta=5" 5.0 p.underlying_delta

let test_short_future_delta () =
  let positions = [ pos btc_perp ~qty:(-3) ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:None ~rate:0.05 in
  Alcotest.(check (float eps)) "short future delta=-3" (-3.0) p.net_delta

(* ── Call option delta ───────────────────────── *)

let test_long_call_delta () =
  let positions = [ pos (btc_call ~strike_cents:9500000) ~qty:1 ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:(Some 0.65) ~rate:0.05 in
  (* ATM call: delta ≈ 0.5 *)
  Alcotest.(check bool) "call delta > 0" true Float.(p.net_delta > 0.0);
  Alcotest.(check bool) "call delta < 1" true Float.(p.net_delta < 1.0)

let test_short_call_delta () =
  let positions = [ pos (btc_call ~strike_cents:9500000) ~qty:(-1) ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:(Some 0.65) ~rate:0.05 in
  Alcotest.(check bool) "short call delta < 0" true Float.(p.net_delta < 0.0)

(* ── Put option delta ────────────────────────── *)

let test_long_put_delta () =
  let positions = [ pos (btc_put ~strike_cents:9500000) ~qty:1 ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:(Some 0.65) ~rate:0.05 in
  (* ATM put: delta ≈ -0.5 *)
  Alcotest.(check bool) "put delta < 0" true Float.(p.net_delta < 0.0)

(* ── Mixed portfolio ─────────────────────────── *)

let test_mixed_portfolio () =
  let positions =
    [ pos btc_perp ~qty:1  (* delta = 1 *)
    ; pos (btc_call ~strike_cents:9500000) ~qty:2  (* delta ≈ 2×0.5 = 1 *)
    ; pos (btc_put ~strike_cents:9500000) ~qty:(-1)  (* delta ≈ 0.5 (short put) *)
    ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:(Some 0.65) ~rate:0.05 in
  (* Net delta should be > 0 (long bias: perp + calls) *)
  Alcotest.(check bool) "mixed delta > 0" true Float.(p.net_delta > 0.0);
  Alcotest.(check int) "3 positions" 3 (List.length p.positions);
  (* Underlying delta should only be from the future *)
  Alcotest.(check (float eps)) "underlying from future" 1.0 p.underlying_delta

(* ── needs_hedge ────────────────────────────── *)

let test_needs_hedge_true () =
  let positions = [ pos btc_perp ~qty:5 ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:None ~rate:0.05 in
  Alcotest.(check bool) "needs hedge" true
    (Sibyl_trading.Portfolio.needs_hedge p ~tolerance:0.5)

let test_needs_hedge_false () =
  let positions = [ pos btc_perp ~qty:0 ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:None ~rate:0.05 in
  Alcotest.(check bool) "no hedge needed" false
    (Sibyl_trading.Portfolio.needs_hedge p ~tolerance:0.5)

(* ── apply_fill ─────────────────────────────── *)

let test_apply_fill () =
  let positions = [ pos btc_perp ~qty:1 ] in
  let p = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:None ~rate:0.05 in
  Alcotest.(check (float eps)) "initial delta" 1.0 p.net_delta;
  let fill : fill =
    { order_id = "T1"; instrument = btc_perp; side = Sell
    ; price_cents = 9500_00; quantity = 1
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let p2 = Sibyl_trading.Portfolio.apply_fill p fill
    ~spot_price:95000.0 ~rate:0.05 in
  Alcotest.(check (float eps)) "delta after sell" 0.0 p2.net_delta

(* ── vol_override ───────────────────────────── *)

let test_vol_override () =
  let positions = [ pos (btc_call ~strike_cents:9500000) ~qty:1 ] in
  let p1 = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:(Some 0.30) ~rate:0.05 in
  let p2 = Sibyl_trading.Portfolio.from_positions positions
    ~spot_price:95000.0 ~vol_override:(Some 1.00) ~rate:0.05 in
  (* Higher vol should push delta closer to 0.5 (more uncertainty) *)
  Alcotest.(check bool) "vol affects delta" true
    Float.(Float.abs (p1.net_delta -. p2.net_delta) > 0.001)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "portfolio"
    [ ( "empty"
      , [ Alcotest.test_case "empty" `Quick test_empty_portfolio ] )
    ; ( "futures"
      , [ Alcotest.test_case "long" `Quick test_future_delta
        ; Alcotest.test_case "short" `Quick test_short_future_delta
        ] )
    ; ( "options"
      , [ Alcotest.test_case "long_call" `Quick test_long_call_delta
        ; Alcotest.test_case "short_call" `Quick test_short_call_delta
        ; Alcotest.test_case "long_put" `Quick test_long_put_delta
        ] )
    ; ( "mixed"
      , [ Alcotest.test_case "mixed" `Quick test_mixed_portfolio ] )
    ; ( "hedge"
      , [ Alcotest.test_case "needs_true" `Quick test_needs_hedge_true
        ; Alcotest.test_case "needs_false" `Quick test_needs_hedge_false
        ] )
    ; ( "fill"
      , [ Alcotest.test_case "apply" `Quick test_apply_fill ] )
    ; ( "config"
      , [ Alcotest.test_case "vol_override" `Quick test_vol_override ] )
    ]
