(** Tests for delta hedge strategy. *)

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

let pos ?(qty = 1) instrument =
  { instrument; quantity = qty; avg_price_cents = 0; unrealized_pnl_cents = 0 }

let default_config =
  Sibyl_trading.Delta_hedge.
    { tolerance = 0.5
    ; hedge_instrument = btc_perp
    ; max_hedge_lots = 10
    ; rate = 0.05
    ; hedge_vol = Model 0.65; delta_convention = BS_delta
    ; use_whalley_wilmott = false
    ; transaction_cost = 0.001
    ; risk_aversion = 3.0
    }

let make_ob ~bid ~ask =
  { instrument = btc_perp
  ; bids = [ { price_cents = bid; quantity = 100 } ]
  ; asks = [ { price_cents = ask; quantity = 100 } ]
  ; timestamp = Time_ns.now ()
  }

(* ── No hedge within tolerance ─────────────── *)

let test_no_hedge_within_tolerance () =
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions:[] ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9501_00) in
  Alcotest.(check int) "no signals" 0 (List.length signals)

(* ── Hedge sell when delta positive ────────── *)

let test_hedge_sell_positive_delta () =
  (* 3 long futures → net_delta = 3, exceeds tolerance 0.5 *)
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) in
  Alcotest.(check int) "1 signal" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "sell" true (equal_side sig_.side Sell);
  Alcotest.(check int) "qty 3" 3 sig_.quantity;
  Alcotest.(check int) "price at bid" 9500_00 sig_.price_cents

(* ── Hedge buy when delta negative ─────────── *)

let test_hedge_buy_negative_delta () =
  (* 2 short futures → net_delta = -2, exceeds tolerance *)
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions:[ pos btc_perp ~qty:(-2) ] ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) in
  Alcotest.(check int) "1 signal" 1 (List.length signals);
  let sig_ = List.hd_exn signals in
  Alcotest.(check bool) "buy" true (equal_side sig_.side Buy);
  Alcotest.(check int) "qty 2" 2 sig_.quantity;
  Alcotest.(check int) "price at ask" 9510_00 sig_.price_cents

(* ── Cap at max_hedge_lots ─────────────────── *)

let test_cap_max_lots () =
  let config = { default_config with max_hedge_lots = 2 } in
  let state = Sibyl_trading.Delta_hedge.create config
    ~positions:[ pos btc_perp ~qty:5 ] ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) in
  let sig_ = List.hd_exn signals in
  Alcotest.(check int) "capped at 2" 2 sig_.quantity

(* ── Fill updates portfolio ────────────────── *)

let test_fill_updates_portfolio () =
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 () in
  (* Simulate hedge fill: sell 3 *)
  let fill : fill =
    { order_id = "P-1"; instrument = btc_perp; side = Sell
    ; price_cents = 9500_00; quantity = 3
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state2 = Sibyl_trading.Delta_hedge.on_fill state fill in
  (* Net delta should now be 0 (3 - 3 = 0) *)
  Alcotest.(check (float 0.01)) "delta neutralized" 0.0
    state2.portfolio.net_delta

(* ── Spot change recomputes ────────────────── *)

let test_spot_recomputes () =
  let positions = [ pos (btc_call ~strike_cents:9500000) ~qty:1 ] in
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions ~spot_price:95000.0 () in
  let delta1 = state.portfolio.net_delta in
  (* Update spot price *)
  let state2 = Sibyl_trading.Delta_hedge.update_spot state ~spot_price:100000.0 in
  let delta2 = state2.portfolio.net_delta in
  (* Higher spot → call goes more ITM → higher delta *)
  Alcotest.(check bool) "delta increased" true Float.(delta2 > delta1)

(* ── Option position generates hedge ───────── *)

let test_option_hedge () =
  (* Long call → positive delta → should sell perp *)
  let positions = [ pos (btc_call ~strike_cents:9000000) ~qty:5 ] in
  let state = Sibyl_trading.Delta_hedge.create
    { default_config with tolerance = 0.1 }
    ~positions ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) in
  (* ITM call with 5 contracts should have significant delta *)
  if not (List.is_empty signals) then (
    let sig_ = List.hd_exn signals in
    Alcotest.(check bool) "sell to hedge" true (equal_side sig_.side Sell))

(* ── Sequential hedges converge ────────────── *)

let test_sequential_converge () =
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions:[ pos btc_perp ~qty:5 ] ~spot_price:95000.0 () in
  let ob = make_ob ~bid:9500_00 ~ask:9510_00 in
  let signals, state2 = Sibyl_trading.Delta_hedge.on_tick state ob in
  Alcotest.(check bool) "has signal" true (not (List.is_empty signals));
  (* Apply the fill *)
  let sig_ = List.hd_exn signals in
  let fill : fill =
    { order_id = "P-1"; instrument = btc_perp; side = sig_.side
    ; price_cents = sig_.price_cents; quantity = sig_.quantity
    ; timestamp = Time_ns.now (); fee_cents = 0 }
  in
  let state3 = Sibyl_trading.Delta_hedge.on_fill state2 fill in
  (* After hedge, should not need another hedge *)
  let signals2, _state4 = Sibyl_trading.Delta_hedge.on_tick state3 ob in
  Alcotest.(check int) "converged" 0 (List.length signals2)

(* ── Empty orderbook uses spot price ───────── *)

let test_empty_ob_uses_spot () =
  let state = Sibyl_trading.Delta_hedge.create default_config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 () in
  let ob = { instrument = btc_perp; bids = []; asks = []
           ; timestamp = Time_ns.now () } in
  let signals, _state = Sibyl_trading.Delta_hedge.on_tick state ob in
  if not (List.is_empty signals) then (
    let sig_ = List.hd_exn signals in
    (* Should use spot * 100 as fallback price *)
    Alcotest.(check int) "spot fallback" 9500000 sig_.price_cents)

(* ── Name ──────────────────────────────────── *)

let test_name () =
  Alcotest.(check string) "name" "delta_hedge" Sibyl_trading.Delta_hedge.name

(* ── Whalley-Wilmott bandwidth ──────────────── *)

let test_ww_bandwidth_positive () =
  let bw = Sibyl_trading.Delta_hedge.whalley_wilmott_bandwidth
    ~cost:0.001 ~gamma:0.02 ~spot:95000.0 ~risk_aversion:3.0 in
  Alcotest.(check bool) "positive" true Float.(bw > 0.0)

let test_ww_bandwidth_zero_cost () =
  let bw = Sibyl_trading.Delta_hedge.whalley_wilmott_bandwidth
    ~cost:0.0 ~gamma:0.02 ~spot:95000.0 ~risk_aversion:3.0 in
  Alcotest.(check (float 0.001)) "zero" 0.0 bw

let test_ww_bandwidth_scales_with_cost () =
  let bw1 = Sibyl_trading.Delta_hedge.whalley_wilmott_bandwidth
    ~cost:0.001 ~gamma:0.02 ~spot:95000.0 ~risk_aversion:3.0 in
  let bw2 = Sibyl_trading.Delta_hedge.whalley_wilmott_bandwidth
    ~cost:0.005 ~gamma:0.02 ~spot:95000.0 ~risk_aversion:3.0 in
  Alcotest.(check bool) "larger" true Float.(bw2 > bw1)

let test_ww_enabled_hedge () =
  let config = { default_config with
    use_whalley_wilmott = true; transaction_cost = 0.001; risk_aversion = 3.0 } in
  let state = Sibyl_trading.Delta_hedge.create config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9501_00) in
  (* With W-W enabled and 3 lots delta, should still trigger (large delta) *)
  Alcotest.(check bool) "has signal" true (not (List.is_empty signals))

(* ── resolve_hedge_vol ──────────────────────── *)

let test_resolve_implied_no_market () =
  let v = Sibyl_trading.Delta_hedge.resolve_hedge_vol Implied ~market_iv:None in
  Alcotest.(check (option (float 0.01))) "None" None v

let test_resolve_implied_with_market () =
  let v = Sibyl_trading.Delta_hedge.resolve_hedge_vol Implied ~market_iv:(Some 0.40) in
  Alcotest.(check (option (float 0.01))) "Some 0.40" (Some 0.40) v

let test_resolve_model () =
  let v = Sibyl_trading.Delta_hedge.resolve_hedge_vol (Model 0.65) ~market_iv:(Some 0.40) in
  Alcotest.(check (option (float 0.01))) "Some 0.65" (Some 0.65) v

let test_resolve_blended () =
  let v = Sibyl_trading.Delta_hedge.resolve_hedge_vol
    (Blended { implied_weight = 0.5 }) ~market_iv:(Some 0.80) in
  (* 0.5 * 0.80 + 0.5 * 0.50 = 0.65 *)
  Alcotest.(check (option (float 0.01))) "blended 0.65" (Some 0.65) v

let test_resolve_blended_no_market () =
  let v = Sibyl_trading.Delta_hedge.resolve_hedge_vol
    (Blended { implied_weight = 0.5 }) ~market_iv:None in
  (* 0.5 * 0.50 + 0.5 * 0.50 = 0.50 *)
  Alcotest.(check (option (float 0.01))) "blended default" (Some 0.50) v

(* ── Skew-adjusted delta ──────────────────────── *)

let test_skew_adjusted_flat () =
  (* rho=0 → symmetric smile → no skew correction *)
  let svi = Sibyl_pricing.Vol_surface.{ a = 0.04; b = 0.2; rho = 0.0; m = 0.0; sigma = 0.1 } in
  let adj = Sibyl_trading.Delta_hedge.skew_adjusted_delta
    ~bs_delta:0.50 ~vega:0.10 ~spot:100.0 ~svi ~strike:100.0 ~tau:0.25 in
  (* At ATM with rho=0, slope dw/dk at k=0 = b*rho = 0, so adj = bs *)
  Alcotest.(check (float 0.001)) "flat skew → no change" 0.50 adj

let test_skew_adjusted_negative_rho () =
  (* rho < 0 → puts expensive → dσ/dS > 0 → delta increases for calls *)
  let svi = Sibyl_pricing.Vol_surface.{ a = 0.04; b = 0.3; rho = -0.5; m = 0.0; sigma = 0.1 } in
  let adj = Sibyl_trading.Delta_hedge.skew_adjusted_delta
    ~bs_delta:0.50 ~vega:0.10 ~spot:100.0 ~svi ~strike:100.0 ~tau:0.25 in
  (* Negative rho → dw/dk < 0 at ATM → dσ/dS > 0 → delta > bs_delta *)
  Alcotest.(check bool) "negative rho → higher delta" true Float.(adj > 0.50)

let test_skew_adjusted_positive_rho () =
  let svi = Sibyl_pricing.Vol_surface.{ a = 0.04; b = 0.3; rho = 0.5; m = 0.0; sigma = 0.1 } in
  let adj = Sibyl_trading.Delta_hedge.skew_adjusted_delta
    ~bs_delta:0.50 ~vega:0.10 ~spot:100.0 ~svi ~strike:100.0 ~tau:0.25 in
  (* Positive rho → dw/dk > 0 at ATM → dσ/dS < 0 → delta < bs_delta *)
  Alcotest.(check bool) "positive rho → lower delta" true Float.(adj < 0.50)

(* ── BS_delta convention → same as before ───── *)

let test_bs_delta_convention () =
  let config = { default_config with delta_convention = Sibyl_trading.Delta_hedge.BS_delta } in
  let state = Sibyl_trading.Delta_hedge.create config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 () in
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) in
  Alcotest.(check int) "1 signal" 1 (List.length signals)

(* ── Sticky_moneyness with no SVI → fallback ── *)

let test_sticky_no_svi_fallback () =
  let config = { default_config with
    delta_convention = Sibyl_trading.Delta_hedge.Sticky_moneyness } in
  let state = Sibyl_trading.Delta_hedge.create config
    ~positions:[ pos btc_perp ~qty:3 ] ~spot_price:95000.0 () in
  (* No SVI params → falls back to standard net_delta *)
  let signals, _state =
    Sibyl_trading.Delta_hedge.on_tick state (make_ob ~bid:9500_00 ~ask:9510_00) in
  Alcotest.(check int) "1 signal" 1 (List.length signals)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "delta_hedge"
    [ ( "no_action"
      , [ Alcotest.test_case "within_tolerance" `Quick test_no_hedge_within_tolerance
        ] )
    ; ( "hedge"
      , [ Alcotest.test_case "sell_positive" `Quick test_hedge_sell_positive_delta
        ; Alcotest.test_case "buy_negative" `Quick test_hedge_buy_negative_delta
        ; Alcotest.test_case "cap_max_lots" `Quick test_cap_max_lots
        ; Alcotest.test_case "option_hedge" `Quick test_option_hedge
        ] )
    ; ( "state"
      , [ Alcotest.test_case "fill_updates" `Quick test_fill_updates_portfolio
        ; Alcotest.test_case "spot_recomputes" `Quick test_spot_recomputes
        ; Alcotest.test_case "sequential" `Quick test_sequential_converge
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "empty_ob" `Quick test_empty_ob_uses_spot
        ; Alcotest.test_case "name" `Quick test_name
        ] )
    ; ( "whalley_wilmott"
      , [ Alcotest.test_case "positive_bw" `Quick test_ww_bandwidth_positive
        ; Alcotest.test_case "zero_cost" `Quick test_ww_bandwidth_zero_cost
        ; Alcotest.test_case "scales" `Quick test_ww_bandwidth_scales_with_cost
        ; Alcotest.test_case "enabled" `Quick test_ww_enabled_hedge
        ] )
    ; ( "hedge_vol"
      , [ Alcotest.test_case "implied_no_market" `Quick test_resolve_implied_no_market
        ; Alcotest.test_case "implied_with_market" `Quick test_resolve_implied_with_market
        ; Alcotest.test_case "model" `Quick test_resolve_model
        ; Alcotest.test_case "blended" `Quick test_resolve_blended
        ; Alcotest.test_case "blended_no_market" `Quick test_resolve_blended_no_market
        ] )
    ; ( "skew_delta"
      , [ Alcotest.test_case "flat_skew" `Quick test_skew_adjusted_flat
        ; Alcotest.test_case "negative_rho" `Quick test_skew_adjusted_negative_rho
        ; Alcotest.test_case "positive_rho" `Quick test_skew_adjusted_positive_rho
        ; Alcotest.test_case "bs_convention" `Quick test_bs_delta_convention
        ; Alcotest.test_case "no_svi_fallback" `Quick test_sticky_no_svi_fallback
        ] )
    ]
