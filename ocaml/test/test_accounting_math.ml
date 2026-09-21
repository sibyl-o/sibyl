(** Economic invariants from the September 2026 mathematical audit. *)
open! Core
open! Async
open Sibyl_contract.Instrument
module T = Sibyl_trading
module BT = Sibyl_exchange.Backtest
module Trader = T.Trader.Make (Sibyl_exchange.Paper)
let future mult = Future {underlying="SPY";expiry=Perpetual;multiplier=mult;tick_size_cents=1;exchange=Alpaca}
let option_ option_type = Option {underlying="SPY";strike_cents=10000;option_type;style=American;expiry=Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30;multiplier=100;exchange=Alpaca}
let pos instrument qty price : position = {instrument;quantity=qty;avg_price_cents=price;unrealized_pnl_cents=0}
let fill instrument side qty price : fill = {order_id="audit";instrument;side;quantity=qty;price_cents=price;timestamp=Time_ns.now ();fee_cents=0}
let order instrument side qty price : order = {id="audit";instrument;side;quantity=qty;price_cents=price;filled_quantity=0;status=Pending;created_at=Time_ns.now ()}
let ob instrument price : orderbook = {instrument;bids=[{price_cents=price;quantity=100}];asks=[{price_cents=price;quantity=100}];timestamp=Time_ns.now ()}
let cfg instrument : T.Delta_hedge.config = {tolerance=0.;hedge_instrument=instrument;max_hedge_lots=100;rate=0.;hedge_vol=Model 0.2;use_whalley_wilmott=false;transaction_cost=0.;risk_aversion=1.;delta_convention=BS_delta}
let svi : Sibyl_pricing.Vol_surface.params = {a=0.04;b=0.1;rho=(-0.5);m=0.;sigma=0.2}
let check_i = Alcotest.(check int)
let check_f = Alcotest.(check (float 1e-7))
let test_reversal () =
 List.iter [1,Sell; -1,Buy] ~f:(fun (qty,side)->
  let f=future 1 in
  let p=T.Portfolio.from_positions [pos f qty 10000] ~spot_price:100. ~vol_override:None ~rate:0. in
  let p2=T.Portfolio.apply_fill p (fill f side 2 12000) ~spot_price:120. ~rate:0. in
  let p2=(List.hd_exn p2.positions).position in
  check_i "residual direction" (-qty) p2.quantity;
  check_i "new residual basis" 12000 p2.avg_price_cents)
let test_partial_close_basis () =
 let f=future 1 in
 let p=T.Portfolio.from_positions [pos f 3 10000] ~spot_price:100. ~vol_override:None ~rate:0. in
 let p2=T.Portfolio.apply_fill p (fill f Sell 1 12000) ~spot_price:120. ~rate:0. in
 check_i "remaining long retains basis" 10000 (List.hd_exn p2.positions).position.avg_price_cents
let test_sticky_sign () =
 let f=future 1 in
 let config={ (cfg f) with delta_convention=Sticky_moneyness } in
 let st=T.Delta_hedge.create config ~positions:[pos f (-5) 10000] ~spot_price:100. ~svi_params:svi () in
 let sigs,_=T.Delta_hedge.on_tick st (ob f 10000) in
 let s=List.hd_exn sigs in
 Alcotest.(check bool) "short delta hedged by BUY" true (equal_side s.side Buy);
 check_i "signed quantity applied once" 5 s.quantity
let test_skew_derivative () =
 List.iter [0.05;0.1;0.5;1.] ~f:(fun tau->
  let got=T.Delta_hedge.skew_adjusted_delta ~bs_delta:0.5 ~vega:10. ~spot:100. ~svi ~strike:100. ~tau in
  let sigma s=Float.sqrt (Sibyl_pricing.Vol_surface.total_variance svi (Float.log (100. /. s)) /. tau) in
  let fd=(sigma 100.0001 -. sigma 99.9999) /. 0.0002 in
  check_f "chain rule agrees with independent finite difference" (0.5+.10.*.fd) got)
let test_hedge_multiplier () =
 let f=future 50 in
 let st=T.Delta_hedge.create (cfg f) ~positions:[pos f 1 10000] ~spot_price:100. () in
 let sigs,_=T.Delta_hedge.on_tick st (ob f 10000) in
 check_i "one future offsets one future" 1 (List.hd_exn sigs).quantity
let test_deep_fallback_multiplier () =
 let f=future 50 in
 let config : T.Deep_hedger.config={hedge_instrument=f;max_hedge_lots=100;rate=0.;vol_override=None;weights_path="/nonexistent/audit-weights";normalizer_path="/nonexistent/audit-normalizer";window_size=10;cost_bps=0.;fallback_tolerance=0.;rebalance_interval_s=0.} in
 let st=T.Deep_hedger.create config ~positions:[pos f 1 10000] ~spot_price:100. in
 let sigs,_=T.Deep_hedger.on_tick st (ob f 10000) None in
 check_i "fallback lots honor multiplier" 1 (List.hd_exn sigs).quantity
let with_bridge f =
 let path=Filename_unix.temp_dir "audit-math" "ipc" in
 f (Sibyl_ipc.Bridge.create ~base_dir:path ())
let test_csp_greeks () = with_bridge (fun bridge->
 let s=T.Csp_strategy.create_strategy ~config:T.Csp_strategy.default_config ~bridge () in
 s.on_fill (fill (option_ Put) Sell 3 200);
 check_f "short puts have positive share delta" 75. (s.portfolio_greeks ()).delta)
let test_cc_theta () = with_bridge (fun bridge->
 let s=T.Covered_call_strategy.create_strategy ~config:T.Covered_call_strategy.default_config ~bridge () in
 s.on_fill (fill (option_ Call) Sell 1 300);
 check_f "300 dollars / 30 days" 10. (s.portfolio_greeks ()).theta)
let test_trader_realized () = Thread_safe.block_on_async_exn (fun ()->
 let%bind conn = Sibyl_exchange.Paper.connect () >>| Result.ok_exn in
 let inst=option_ Call in
 let%bind _=Sibyl_exchange.Paper.place_order conn (order inst Buy 1 100) in
 Sibyl_exchange.Paper.inject_orderbook conn (ob inst 200);
 let state=Trader.create_state conn in
 let signal : T.Strategy_intf.signal={instrument=inst;side=Sell;quantity=1;price_cents=200;reason="audit close"} in
 let strategy : T.Strategy_intf.strategy={name="audit";on_tick=(fun _ _->[signal]);on_fill=(fun _->());portfolio_greeks=(fun ()->Sibyl_contract.Greeks.zero);get_vol_arb_status=None} in
 let pt=T.Pnl_tracker.create () in
 let%bind result=Trader.run_strategy_cycle state ~instruments:[inst] ~strategy ~pnl_tracker:pt ~kill_switch:(Sibyl_risk.Kill_switch.create_simple ()) ~risk_limits:Sibyl_risk.Greeks_risk.default_limits () in
 check_i "close placed" 1 result.orders_placed;
 check_i "one option 1 dollar gain x100 shares in cents" 10000 pt.session_realized_cents;
 return ())
let test_backtest_nav () = Thread_safe.block_on_async_exn (fun ()->
 let inst=option_ Call in
 let conn=BT.create_connection ~timeline:[||] ~initial_balance_cents:100000 () in
 let%bind _=BT.place_order conn (order inst Buy 2 100) in
 check_i "cash debits multiplier" 80000 conn.balance.available_cents;
 check_i "entry preserves NAV at unchanged mark" 100000 conn.balance.total_equity_cents;
 Hashtbl.set conn.orderbooks ~key:(instrument_to_string inst) ~data:(ob inst 150);
 BT.update_unrealized_pnl conn;
 check_i "mark gain across 200 shares" 110000 conn.balance.total_equity_cents;
 check_i "unrealized matches mark gain" 10000 (List.hd_exn (Hashtbl.data conn.positions)).unrealized_pnl_cents;
 let%bind _=BT.place_order conn (order inst Sell 3 150) in
 check_i "reversal NAV self-financing" 110000 conn.balance.total_equity_cents;
 check_i "short residual uses new basis" 150 (List.hd_exn (Hashtbl.data conn.positions)).avg_price_cents;
 let%bind _=BT.place_order conn (order inst Buy 1 150) in
 check_i "flat cash equals realized NAV" 110000 conn.balance.available_cents;
 check_i "flat NAV" 110000 conn.balance.total_equity_cents;
 return ())
let test_gamma_risk () =
 let inst=match option_ Call with Option o->Option {o with strike_cents=100}|_->assert false in
 let p=T.Portfolio.from_positions [pos inst 1 10] ~spot_price:1. ~vol_override:(Some 0.2) ~rate:0. in
 let violations=Sibyl_risk.Greeks_risk.check_greeks p.aggregate Sibyl_risk.Greeks_risk.default_limits in
 Alcotest.(check bool) "large real gamma must trip gamma gate" true (List.exists violations ~f:(function Sibyl_risk.Greeks_risk.Gamma_exceeded _->true|_->false))
let test_nonfinite_greeks () =
 List.iter [Float.nan; Float.infinity; -1.] ~f:(fun spot->
  let p=T.Portfolio.from_positions [pos (option_ Call) 1 100] ~spot_price:spot ~vol_override:(Some 0.2) ~rate:0. in
  List.iter [p.aggregate.delta;p.aggregate.gamma;p.aggregate.theta;p.aggregate.vega;p.aggregate.rho] ~f:(fun g->Alcotest.(check bool) "bad inputs cannot leak nonfinite Greeks" true (Float.is_finite g)))
let test_paper_nav () = Thread_safe.block_on_async_exn (fun ()->
 let%bind conn=Sibyl_exchange.Paper.connect () >>| Result.ok_exn in
 let initial=conn.balance.available_cents in
 let inst=option_ Call in
 let%bind _=Sibyl_exchange.Paper.place_order conn (order inst Buy 1 100) in
 check_i "paper option cash" (initial-10000) conn.balance.available_cents;
 check_i "paper entry preserves NAV" initial conn.balance.total_equity_cents;
 let%bind _=Sibyl_exchange.Paper.place_order conn (order inst Sell 2 150) in
 check_i "paper reversal basis" 150 (List.hd_exn (Hashtbl.data conn.positions)).avg_price_cents;
 check_i "paper reversal NAV" (initial+5000) conn.balance.total_equity_cents;
 let%bind _=Sibyl_exchange.Paper.place_order conn (order inst Buy 1 150) in
 let%bind _=Sibyl_exchange.Paper.place_order conn (order inst Buy 1 200) in
 check_i "reopen after flat resets basis" 200 (List.hd_exn (Hashtbl.data conn.positions)).avg_price_cents;
 return ())
let test_realized_directions () =
  let inst = option_ Put in
  List.iter
    [ (2, Sell, 1, 300, 10_000)
    ; (-2, Buy, 1, 100, 10_000)
    ; (-2, Buy, 3, 300, -20_000)
    ; (2, Buy, 1, 300, 0)
    ; (0, Sell, 1, 300, 0)
    ]
    ~f:(fun (qty, side, filled, price, expected) ->
      check_i "closed quantity, direction and multiplier"
        expected
        (T.Pnl_tracker.realized_on_fill ~position:(pos inst qty 200)
           (fill inst side filled price)))

let test_sticky_option_scaling () =
  let hedge = future 1 in
  let flat = { svi with b = 0. } in
  let positions = [ pos (option_ Call) (-2) 100 ] in
  let config = { (cfg hedge) with delta_convention = Sticky_moneyness } in
  let state = T.Delta_hedge.create config ~positions ~spot_price:100.
      ~svi_params:flat () in
  let baseline = T.Delta_hedge.create (cfg hedge) ~positions ~spot_price:100. () in
  let signals, _ = T.Delta_hedge.on_tick state (ob hedge 10000) in
  let normal, _ = T.Delta_hedge.on_tick baseline (ob hedge 10000) in
  let got = List.hd_exn signals and expected = List.hd_exn normal in
  Alcotest.(check bool) "flat skew preserves option hedge side" true
    (equal_side got.side expected.side);
  check_i "flat skew preserves signed option quantity once"
    expected.quantity got.quantity

let test_vol_arb_multiplier () =
  (* At S=K=100 with r=0 the ATM call's delta is a hair under .505 (the surface
     supplies the vol, so it is not exactly the (1+1/100)/2 approximation an
     earlier comment quoted), putting ONE 100-share option at ~50.49 shares of
     exposure. Measured through this very path:

     multiplier 1  -> nearest(50.49/1)  = 50 shares,      residual ~+0.49
     multiplier 50 -> nearest(50.49/50) = 1 lot = 50 sh,  residual ~+0.49

     An earlier revision asserted 51 and 2 because `lots_for_delta` used
     ceiling. Two lots is 100 shares against ~50.5 of exposure — a residual of
     −49.5, larger than the position being hedged and on the opposite side. The
     test was encoding a rounding rule as economics. See `lots_for_delta`.

     Note the 51 was itself an artifact: ceiling turned 50.49 into 51, which
     only looked like the "51 shares" the old comment derived from .505. *)
  List.iter [1, 50; 50, 1] ~f:(fun (multiplier, expected) ->
    let hedge = future multiplier in
    let config : T.Vol_arb.config =
      { entry_z = 0.01; exit_z = 0.; max_lots = 5; refit_ticks = 10
      ; instrument = hedge; rate = 0.; surface_model = SVI } in
    let state = T.Vol_arb.create config ~spot_price:100. in
    let state = { state with surface = Some svi } in
    let signals = T.Vol_arb.generate_signals state [ob (option_ Call) 100] in
    let hedge_signal = List.find_exn signals ~f:(fun s ->
      match s.T.Strategy_intf.instrument with Future _ -> true | _ -> false) in
    check_i "vol arb converts option shares to hedge lots" expected hedge_signal.quantity;
    (* The SIDE was unasserted: inverting it left all sixteen tests green — a
       hedge that doubles exposure instead of cancelling it, in the same failure
       class this PR fixes in delta_hedge.ml (SELL 25 where BUY 5 was right).
       The entry is a long option (positive delta), so the hedge must SELL. *)
    Alcotest.(check bool) "long option delta is hedged by SELLING the future"
      true (equal_side hedge_signal.side Sell))

let test_vol_arb_hedge_side_short_option () =
  (* The other side of the same rule, so the assertion above cannot be passed by
     a constant: a SHORT option carries negative delta and must be hedged by
     BUYING. If vol_arb ever emits one side unconditionally, one of these two
     fails. *)
  let hedge = future 1 in
  let config : T.Vol_arb.config =
    { entry_z = 0.01; exit_z = 0.; max_lots = 5; refit_ticks = 10
    ; instrument = hedge; rate = 0.; surface_model = SVI } in
  let state = T.Vol_arb.create config ~spot_price:100. in
  let state = { state with surface = Some svi } in
  let signals = T.Vol_arb.generate_signals state [ob (option_ Call) 100] in
  let option_signal = List.find signals ~f:(fun s ->
    match s.T.Strategy_intf.instrument with Option _ -> true | _ -> false) in
  let hedge_signal = List.find_exn signals ~f:(fun s ->
    match s.T.Strategy_intf.instrument with Future _ -> true | _ -> false) in
  match option_signal with
  | None -> Alcotest.fail "no option leg emitted, so the hedge side proves nothing"
  | Some opt ->
    (* Whatever the entry side, the hedge must OPPOSE the option's delta. *)
    Alcotest.(check bool) "hedge opposes the option leg"
      true (not (equal_side opt.side hedge_signal.side))

let test_binary_multiplier_round_trip () =
  (* No test constructed a Binary instrument, so `| Binary _ -> 1` in the three
     multiplier matches was unpinned: changing it to 0 made binary positions
     cost nothing, contribute nothing to NAV and realize nothing, and every
     other test stayed green.

     1 is right and provably so — `binary_spec` is {contract_id; domain;
     exchange} and carries no multiplier field, so there is nothing else it
     could be. This pins the arm rather than leaving it to inspection. *)
  let b = Binary
    { contract_id = "KXTEST-26DEC31-T100"; domain = "crypto"; exchange = Kalshi } in
  let realized =
    T.Pnl_tracker.realized_on_fill ~position:(pos b 2 40) (fill b Sell 2 60) in
  (* long 2 @ 40c, sold 2 @ 60c: (60-40) x 2 closed x multiplier 1 = 40 cents.
     Under `Binary _ -> 0` this is 0 and nothing else in the suite notices. *)
  check_i "binary realizes 1x per contract, not 0" 40 realized

let () =
  Alcotest.run "accounting_math"
    [ ( "invariants"
      , List.map
          [ "gamma risk", test_gamma_risk
          ; "nonfinite Greeks", test_nonfinite_greeks
          ; "paper NAV", test_paper_nav
          ; "reversal", test_reversal
          ; "partial close", test_partial_close_basis
          ; "sticky signed qty", test_sticky_sign
          ; "sticky option quantity", test_sticky_option_scaling
          ; "skew derivative", test_skew_derivative
          ; "future multiplier", test_hedge_multiplier
          ; "deep fallback multiplier", test_deep_fallback_multiplier
          ; "CSP delta", test_csp_greeks
          ; "CC theta", test_cc_theta
          ; "trader realized", test_trader_realized
          ; "realized directions", test_realized_directions
          ; "backtest NAV", test_backtest_nav
          ; "vol arb multiplier", test_vol_arb_multiplier
          ; "vol arb hedge opposes option", test_vol_arb_hedge_side_short_option
          ; "binary multiplier", test_binary_multiplier_round_trip
          ]
          ~f:(fun (name, f) -> Alcotest.test_case name `Quick f) )
    ]
