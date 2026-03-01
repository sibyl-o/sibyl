(** Tests for portfolio Greeks with multiplier-aware scaling.

    Verifies that:
    - Deribit options (multiplier=1) produce unchanged behavior
    - Alpaca equity options (multiplier=100) scale Greeks correctly
    - Mixed portfolios (option + equity hedge) compute net delta correctly *)

open! Core
open Sibyl_contract.Instrument

(** Helper: make a Deribit option position (multiplier=1). *)
let deribit_option ~underlying ~strike ~option_type ~qty =
  let inst = Option
    { underlying
    ; strike_cents = strike
    ; option_type
    ; style = European
    ; expiry = Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30
    ; multiplier = 1
    ; exchange = Deribit
    }
  in
  { instrument = inst; quantity = qty
  ; avg_price_cents = 0; unrealized_pnl_cents = 0 }

(** Helper: make an Alpaca equity option (multiplier=100). *)
let alpaca_option ~underlying ~strike ~option_type ~qty =
  let inst = Option
    { underlying
    ; strike_cents = strike
    ; option_type
    ; style = American
    ; expiry = Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30
    ; multiplier = 100
    ; exchange = Alpaca
    }
  in
  { instrument = inst; quantity = qty
  ; avg_price_cents = 0; unrealized_pnl_cents = 0 }

(** Helper: make an equity hedge position (Alpaca Future, multiplier=1). *)
let equity_hedge ~underlying ~qty =
  let inst = Future
    { underlying
    ; expiry = Perpetual
    ; multiplier = 1
    ; tick_size_cents = 1
    ; exchange = Alpaca
    }
  in
  { instrument = inst; quantity = qty
  ; avg_price_cents = 0; unrealized_pnl_cents = 0 }

(** Helper: make a Deribit perpetual (multiplier=1). *)
let deribit_perp ~underlying ~qty =
  let inst = Future
    { underlying
    ; expiry = Perpetual
    ; multiplier = 1
    ; tick_size_cents = 1
    ; exchange = Deribit
    }
  in
  { instrument = inst; quantity = qty
  ; avg_price_cents = 0; unrealized_pnl_cents = 0 }

(* ── Deribit option: multiplier=1, unchanged ── *)

let test_deribit_single_option () =
  let pos = deribit_option ~underlying:"BTC" ~strike:10_000_000
    ~option_type:Call ~qty:1 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [pos]
      ~spot_price:100_000.0 ~vol_override:(Some 0.50) ~rate:0.05
  in
  (* Deribit option multiplier=1: per_unit_delta * 1 * 1 = per_unit_delta *)
  let delta = portfolio.aggregate.delta in
  (* ATM 30-day call has delta ~0.5; since multiplier=1, qty=1 → delta ~ 0.5 *)
  Alcotest.(check bool) "delta in (0.3, 0.8)"
    true (Float.(delta > 0.3) && Float.(delta < 0.8))

let test_deribit_multiplier_unchanged () =
  (* Two Deribit contracts: multiplier=1 each, qty=5 *)
  let pos = deribit_option ~underlying:"BTC" ~strike:10_000_000
    ~option_type:Call ~qty:5 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [pos]
      ~spot_price:100_000.0 ~vol_override:(Some 0.50) ~rate:0.05
  in
  let delta = portfolio.aggregate.delta in
  (* qty=5, mult=1 → notional_qty=5 → delta ~ 5 * 0.5 = 2.5 *)
  Alcotest.(check bool) "delta in (1.5, 4.0)"
    true (Float.(delta > 1.5) && Float.(delta < 4.0))

(* ── Alpaca equity option: multiplier=100 ──── *)

let test_alpaca_option_multiplier () =
  (* 1 Alpaca AAPL call, multiplier=100 *)
  let pos = alpaca_option ~underlying:"AAPL" ~strike:15_000
    ~option_type:Call ~qty:1 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [pos]
      ~spot_price:150.0 ~vol_override:(Some 0.30) ~rate:0.045
  in
  let delta = portfolio.aggregate.delta in
  (* ATM 30-day call: per_unit_delta ~0.55, notional_qty = 1 * 100 = 100
     → delta ~ 55 *)
  Alcotest.(check bool) "delta in (30, 80)"
    true (Float.(delta > 30.0) && Float.(delta < 80.0))

let test_alpaca_five_contracts () =
  (* 5 Alpaca SPY puts, multiplier=100 *)
  let pos = alpaca_option ~underlying:"SPY" ~strike:45_000
    ~option_type:Put ~qty:5 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [pos]
      ~spot_price:450.0 ~vol_override:(Some 0.20) ~rate:0.045
  in
  let delta = portfolio.aggregate.delta in
  (* ATM put: per_unit_delta ~ -0.45, notional_qty = 5 * 100 = 500
     → delta ~ -225 *)
  Alcotest.(check bool) "delta negative"
    true (Float.(delta < 0.0));
  Alcotest.(check bool) "delta in (-350, -100)"
    true (Float.(delta > -350.0) && Float.(delta < -100.0))

(* ── Mixed portfolio: option + equity hedge ── *)

let test_mixed_portfolio_delta () =
  (* 1 Alpaca AAPL call (delta ~+50) + short 50 AAPL shares (delta = -50)
     → net delta ~ 0 *)
  let opt_pos = alpaca_option ~underlying:"AAPL" ~strike:15_000
    ~option_type:Call ~qty:1 in
  let hedge_pos = equity_hedge ~underlying:"AAPL" ~qty:(-50) in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [opt_pos; hedge_pos]
      ~spot_price:150.0 ~vol_override:(Some 0.30) ~rate:0.045
  in
  (* Net delta should be close to 0 (approximately hedged) *)
  let net = portfolio.net_delta in
  Alcotest.(check bool) "approximately hedged |net_delta| < 15"
    true (Float.(Float.abs net < 15.0))

let test_mixed_underlying_delta () =
  (* Equity hedge contributes delta = qty * 1 (multiplier=1) *)
  let hedge_pos = equity_hedge ~underlying:"AAPL" ~qty:100 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [hedge_pos]
      ~spot_price:150.0 ~vol_override:None ~rate:0.045
  in
  Alcotest.(check bool) "equity delta = 100"
    true (Float.(Float.abs (portfolio.underlying_delta -. 100.0) < 0.01))

(* ── Deribit perp: multiplier=1, backward compat ── *)

let test_deribit_perp_delta () =
  let pos = deribit_perp ~underlying:"BTC" ~qty:3 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [pos]
      ~spot_price:100_000.0 ~vol_override:None ~rate:0.05
  in
  (* Perp multiplier=1: delta = 3 * 1 = 3.0 *)
  Alcotest.(check bool) "perp delta = 3.0"
    true (Float.(Float.abs (portfolio.underlying_delta -. 3.0) < 0.01))

(* ── needs_hedge with multiplier ──────────── *)

let test_needs_hedge_after_multiplier () =
  let pos = alpaca_option ~underlying:"AAPL" ~strike:15_000
    ~option_type:Call ~qty:1 in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [pos]
      ~spot_price:150.0 ~vol_override:(Some 0.30) ~rate:0.045
  in
  (* delta ~50 → exceeds tolerance=5.0 → needs hedge *)
  Alcotest.(check bool) "needs hedge"
    true (Sibyl_trading.Portfolio.needs_hedge portfolio ~tolerance:5.0)

let test_no_hedge_when_hedged () =
  let opt_pos = alpaca_option ~underlying:"AAPL" ~strike:15_000
    ~option_type:Call ~qty:1 in
  let hedge_pos = equity_hedge ~underlying:"AAPL" ~qty:(-50) in
  let portfolio =
    Sibyl_trading.Portfolio.from_positions [opt_pos; hedge_pos]
      ~spot_price:150.0 ~vol_override:(Some 0.30) ~rate:0.045
  in
  (* Net delta ~ 0 → tolerance=20 → no hedge needed *)
  let needs = Sibyl_trading.Portfolio.needs_hedge portfolio ~tolerance:20.0 in
  Alcotest.(check bool) "hedged — no hedge needed" false needs

(* ── Test runner ───────────────────────────── *)

let () =
  Alcotest.run "Alpaca Portfolio"
    [ ( "deribit_compat"
      , [ Alcotest.test_case "single_option" `Quick test_deribit_single_option
        ; Alcotest.test_case "multiplier_unchanged" `Quick test_deribit_multiplier_unchanged
        ; Alcotest.test_case "perp_delta" `Quick test_deribit_perp_delta
        ] )
    ; ( "alpaca_multiplier"
      , [ Alcotest.test_case "option_100x" `Quick test_alpaca_option_multiplier
        ; Alcotest.test_case "five_contracts" `Quick test_alpaca_five_contracts
        ] )
    ; ( "mixed"
      , [ Alcotest.test_case "portfolio_delta" `Quick test_mixed_portfolio_delta
        ; Alcotest.test_case "underlying_delta" `Quick test_mixed_underlying_delta
        ] )
    ; ( "hedge_trigger"
      , [ Alcotest.test_case "needs_hedge" `Quick test_needs_hedge_after_multiplier
        ; Alcotest.test_case "no_hedge_hedged" `Quick test_no_hedge_when_hedged
        ] )
    ]
