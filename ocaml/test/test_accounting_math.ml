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
  (* Strike must differ from spot. An earlier revision used strike = spot = 100,
     so `spot` and `strike` were the same number inside `skew_adjusted_delta` and
     swapping them changed nothing — a reviewer named exactly that mutation and
     it survived the whole suite. It is a fixture that cannot tell two rules
     apart, in a test whose job is to pin a derivative.

     Three strikes on both sides of spot, so the ATM case (where k = 0 and
     dw/dk is at the SVI vertex) cannot stand in for the skewed ones either. *)
  List.iter [ 90.; 100.; 115. ] ~f:(fun strike ->
    List.iter [0.05;0.1;0.5;1.] ~f:(fun tau->
     let got=T.Delta_hedge.skew_adjusted_delta ~bs_delta:0.5 ~vega:10. ~spot:100. ~svi ~strike ~tau in
     (* Independent oracle: differentiate sigma(spot) numerically at fixed
        strike, which is what dsigma/dS means. *)
     let sigma s=Float.sqrt (Sibyl_pricing.Vol_surface.total_variance svi (Float.log (strike /. s)) /. tau) in
     let fd=(sigma 100.0001 -. sigma 99.9999) /. 0.0002 in
     check_f "chain rule agrees with independent finite difference" (0.5+.10.*.fd) got))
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

let test_realized_honours_the_future_multiplier () =
  (* Every row above is an Option, so `| Future f -> f.multiplier` in
     `realized_on_fill` was unpinned: changing it to `| Future _ -> 1` left the
     whole suite green while every realized future P&L in the paper fleet came
     out 50x too small. Named by one leg, confirmed by running it.

     Long 2 @ 10000, sold 2 @ 10100: 100 cents x 2 closed x multiplier 50. *)
  let f = future 50 in
  check_i "a future realizes at its multiplier, not at 1"
    10_000
    (T.Pnl_tracker.realized_on_fill ~position:(pos f 2 10_000) (fill f Sell 2 10_100));
  (* And the same for a short, so a sign error cannot hide behind the size. *)
  check_i "short future realizes the opposite direction"
    10_000
    (T.Pnl_tracker.realized_on_fill ~position:(pos f (-2) 10_100) (fill f Buy 2 10_000))

let test_exchange_cash_and_nav_honour_the_multiplier () =
  Thread_safe.block_on_async_exn (fun () ->
    (* THE HOLE THE WHOLE PR EXISTS TO CLOSE, and it was open in the tests.
       Every `place_order` in this file used an Option, so the exchange
       multiplier matches in `paper.ml`/`backtest.ml` were pinned only on that
       arm: `| Future _ -> 1` and `| Binary _ -> 0` both left the suite green
       while cash and NAV came out 50x small and zero respectively. Two legs
       named it independently; both mutations were run and confirmed.

       A future at multiplier 50, bought 2 @ 10000c: cash moves by
       10000 x 2 x 50 = 1,000,000 cents, and NAV is unchanged at the same mark
       because the cash paid comes back as marked position value. *)
    let%bind conn = Sibyl_exchange.Paper.connect () >>| Result.ok_exn in
    let initial = conn.balance.available_cents in
    let f = future 50 in
    let%bind _ = Sibyl_exchange.Paper.place_order conn (order f Buy 2 10_000) in
    check_i "future cash debit carries the multiplier"
      (initial - 1_000_000) conn.balance.available_cents;
    check_i "future entry preserves NAV" initial conn.balance.total_equity_cents;
    Sibyl_exchange.Paper.inject_orderbook conn (ob f 10_100);
    Sibyl_exchange.Paper.update_unrealized_pnl conn;
    check_i "a 100c mark gain on 2 contracts x50 is 10000c"
      (initial + 10_000) conn.balance.total_equity_cents;
    (* A binary carries multiplier 1 — not 0, which would make it free. *)
    let b = Binary { contract_id = "KXTEST-26DEC31-T100"; domain = "crypto"; exchange = Kalshi } in
    let before = conn.balance.available_cents in
    let%bind _ = Sibyl_exchange.Paper.place_order conn (order b Buy 3 40) in
    check_i "a binary costs price x quantity, not nothing"
      (before - 120) conn.balance.available_cents;
    (* And MARK it — the cash line above pins the `place_order` copy of the
       multiplier match, not the `update_unrealized_pnl` one. An earlier
       revision never marked the binary, so `| Binary _ -> 0` in the NAV match
       survived in both exchanges: every held binary contributed nothing to
       equity and the suite stayed green. Two legs named it; running it
       confirmed them. 3 contracts, 40c -> 45c, multiplier 1 = +15c. *)
    let nav_before = conn.balance.total_equity_cents in
    Sibyl_exchange.Paper.inject_orderbook conn (ob b 45);
    Sibyl_exchange.Paper.update_unrealized_pnl conn;
    check_i "binary mark gain carries multiplier 1, not 0"
      (nav_before + 15) conn.balance.total_equity_cents;
    return ())

let test_backtest_cash_honours_the_multiplier () =
  Thread_safe.block_on_async_exn (fun () ->
    (* The Backtest twin of the case above. `backtest.ml` carries its own copy
       of both multiplier matches and its own NAV accumulator, so a fix or a
       regression in one does not show up in the other. *)
    let f = future 50 in
    let conn = BT.create_connection ~timeline:[||] ~initial_balance_cents:2_000_000 () in
    let%bind _ = BT.place_order conn (order f Buy 2 10_000) in
    check_i "backtest future cash debit carries the multiplier"
      1_000_000 conn.balance.available_cents;
    check_i "backtest future entry preserves NAV" 2_000_000 conn.balance.total_equity_cents;
    Hashtbl.set conn.orderbooks ~key:(instrument_to_string f) ~data:(ob f 10_100);
    BT.update_unrealized_pnl conn;
    check_i "backtest mark gain scales by the multiplier"
      2_010_000 conn.balance.total_equity_cents;
    let b = Binary { contract_id = "KXTEST-26DEC31-T100"; domain = "crypto"; exchange = Kalshi } in
    let before = conn.balance.available_cents in
    let%bind _ = BT.place_order conn (order b Buy 3 40) in
    check_i "backtest binary costs price x quantity" (before - 120) conn.balance.available_cents;
    (* And MARK it. An earlier revision bought the binary after the last
       `update_unrealized_pnl` and never marked it, so `| Binary _ -> 0` in the
       NAV match — as opposed to the cash match, which the line above pins —
       survived in both exchanges. Two legs named it independently and running
       it confirmed them: binary positions contributed nothing to NAV and the
       suite stayed green. The future's NAV arm was already pinned by the
       2_010_000 assertion; the binary's was not. *)
    let nav_before = conn.balance.total_equity_cents in
    Hashtbl.set conn.orderbooks ~key:(instrument_to_string b) ~data:(ob b 45);
    BT.update_unrealized_pnl conn;
    check_i "backtest binary mark gain carries multiplier 1, not 0"
      (nav_before + 15) conn.balance.total_equity_cents;
    return ())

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
    (* Assert the ENTRY side too: without it, this test and the short-option one
       below could both be satisfied by a constant. *)
    let option_signal = List.find_exn signals ~f:(fun s ->
      match s.T.Strategy_intf.instrument with Option _ -> true | _ -> false) in
    Alcotest.(check bool) "fixture actually buys the option"
      true (equal_side option_signal.side Buy);
    Alcotest.(check bool) "long option delta is hedged by SELLING the future"
      true (equal_side hedge_signal.side Sell))

let test_vol_arb_hedge_side_short_option () =
  (* An earlier revision of this test used the SAME fixture as the one above —
     `ob (option_ Call) 100` — so its option leg was a BUY, and its only
     assertion was `opt.side <> hedge.side`. A vol_arb emitting `Sell`
     UNCONDITIONALLY satisfied both tests, which is the mutation this pair was
     added to kill. Verified: always-Sell passed 18/18.
     Its comment claimed the opposite in so many words.

     The fix is a fixture where the ENTRY side actually flips. At an option
     price of 1600 the market is rich against the surface, so vol_arb SELLS the
     option — measured through this path — and the hedge must then BUY. The
     assertions are absolute (Sell / Buy), not relational, so no constant
     satisfies both this test and the one above. *)
  let hedge = future 1 in
  let config : T.Vol_arb.config =
    { entry_z = 0.01; exit_z = 0.; max_lots = 5; refit_ticks = 10
    ; instrument = hedge; rate = 0.; surface_model = SVI } in
  let state = T.Vol_arb.create config ~spot_price:100. in
  let state = { state with surface = Some svi } in
  let signals = T.Vol_arb.generate_signals state [ob (option_ Call) 1600] in
  let option_signal = List.find_exn signals ~f:(fun s ->
    match s.T.Strategy_intf.instrument with Option _ -> true | _ -> false) in
  let hedge_signal = List.find_exn signals ~f:(fun s ->
    match s.T.Strategy_intf.instrument with Future _ -> true | _ -> false) in
  (* Guards the fixture: if the entry ever stops being short, the BUY assertion
     below stops discriminating and this line says so instead of passing. *)
  Alcotest.(check bool) "fixture actually shorts the option"
    true (equal_side option_signal.side Sell);
  Alcotest.(check bool) "a short option's negative delta is hedged by BUYING"
    true (equal_side hedge_signal.side Buy)

let test_lots_for_delta_table () =
  (* `lots_for_delta` is pinned through the strategy above, which only ever
     asserts the COUNTS (50 and 1). Floor produces those same counts, so
     `round_nearest -> round_down` survived the whole suite — the tests pinned
     the numbers, not the rule. These call it directly, at the inputs where the
     candidate rules disagree.

     Also pins the guards and the saturation, which the strategy path never
     reaches. The multiplier guard matters MORE since saturation landed: with
     `multiplier = 0`, `|delta| /. 0.` is infinity, `round_nearest infinity` is
     infinity, and `Float.min infinity 1e9` is a clean 1e9 — so a zero
     multiplier would now produce a full-size hedge rather than the old
     undefined behaviour. *)
  let f = future 1 and f50 = future 50 in
  let lots instrument delta = T.Delta_hedge.lots_for_delta ~instrument ~delta in
  (* Nearest vs floor disagree only when the fraction is >= 1/2. *)
  check_i "50.5 rounds to 51, not 50" 51 (lots f 50.5);
  check_i "negative delta uses magnitude" 51 (lots f (-50.5));
  check_i "74.9 at multiplier 50 is 1 lot" 1 (lots f50 74.9);
  check_i "75.5 at multiplier 50 is 2 lots" 2 (lots f50 75.5);
  (* Sub-half-lot crumbs produce no hedge rather than a full lot. *)
  check_i "0.4 is not worth a lot" 0 (lots f 0.4);
  check_i "a 1e-15 crumb is not worth a lot" 0 (lots f 1e-15);
  (* Guards: an unhedgeable instrument yields no hedge, never a wrong one. *)
  check_i "zero multiplier refuses" 0 (lots (future 0) 50.5);
  check_i "negative multiplier refuses" 0 (lots (future (-50)) 50.5);
  check_i "nan delta refuses" 0 (lots f Float.nan);
  check_i "infinite delta refuses" 0 (lots f Float.infinity);
  (* Saturation: a finite but absurd delta clamps instead of wrapping to -1,
     which `Int.min` would carry into "no hedge at all" on the largest book. *)
  check_i "1e300 saturates rather than wrapping" 1_000_000_000 (lots f 1e300)

let test_the_display_key_really_collides () =
  (* Documents the deferred identity collision and pins `realized_on_fill`
     against the right basis. It deliberately does NOT claim to pin the
     trader's lookup: reverting that lookup to the string key still passes this
     suite, and cannot be made to fail end-to-end, because `Paper` and
     `Backtest` key their own position tables by the same colliding string —
     the two strikes are merged before the trader ever sees them. See the
     comment at that call site. *)
  let at strike = Option {underlying="SPY";strike_cents=strike;option_type=Call;
    style=American;expiry=Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30;
    multiplier=100;exchange=Alpaca} in
  let a = at 10000 and b = at 10050 in
  (* The premise: they really do collide on the display key. If a future change
     makes `instrument_to_string` faithful, this assertion fails and tells the
     reader the test is no longer discriminating, rather than passing quietly. *)
  Alcotest.(check string) "the two strikes share a display key"
    (instrument_to_string a) (instrument_to_string b);
  Alcotest.(check bool) "but are structurally distinct" false (equal_instrument a b);
  (* Given the RIGHT position, realized P&L uses its basis. This is the half
     that is genuinely pinned. *)
  let realized = T.Pnl_tracker.realized_on_fill ~position:(pos b 1 200) (fill b Sell 1 250) in
  check_i "realized against the matching position's basis" 5000 realized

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
          ; "realized honours the future multiplier",
            test_realized_honours_the_future_multiplier
          ; "paper cash/NAV honour the multiplier",
            test_exchange_cash_and_nav_honour_the_multiplier
          ; "backtest cash/NAV honour the multiplier",
            test_backtest_cash_honours_the_multiplier
          ; "backtest NAV", test_backtest_nav
          ; "vol arb multiplier", test_vol_arb_multiplier
          ; "vol arb hedge opposes option", test_vol_arb_hedge_side_short_option
          ; "binary multiplier", test_binary_multiplier_round_trip
          ; "lots_for_delta table", test_lots_for_delta_table
          ; "display key collides", test_the_display_key_really_collides
          ]
          ~f:(fun (name, f) -> Alcotest.test_case name `Quick f) )
    ]
