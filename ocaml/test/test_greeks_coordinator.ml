(** Tests for Portfolio_greeks_coordinator — book aggregation + signal gate. *)

open! Core
open Sibyl_contract.Instrument

module Coord = Sibyl_trading.Portfolio_greeks_coordinator

(* ── Helpers ──────────────────────────────────────────────── *)

let mk_option_signal ~side ~strike ~qty =
  Sibyl_trading.Strategy_intf.{
    instrument = Option {
      underlying = "AAPL";
      strike_cents = strike;
      expiry = Date.add_days (Date.today ~zone:Time_float.Zone.utc) 30;
      option_type = Call;
      style = American;
      multiplier = 100;
      exchange = Alpaca;
    };
    side;
    price_cents = 500;
    quantity = qty;
    reason = "test";
  }

let mk_equity_signal ~side ~qty =
  Sibyl_trading.Strategy_intf.{
    instrument = Future {
      underlying = "AAPL";
      expiry = Perpetual;
      multiplier = 1;
      tick_size_cents = 1;
      exchange = Alpaca;
    };
    side;
    price_cents = 15000;  (* $150 *)
    quantity = qty;
    reason = "test";
  }

let empty_book : Coord.book =
  { total = { delta = 0.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 }
  ; per_strategy = []
  ; n_options_positions = 0
  ; n_equity_positions = 0
  }

(* ── Tests ────────────────────────────────────────────────── *)

let test_would_breach_passes_when_empty_book_and_no_limits () =
  let result = Coord.would_breach ~book:empty_book ~limits:Coord.no_limits
    ~signal_delta_dollars:1_000_000.0
    ~signal_vega_dollars:1_000_000.0
    ~signal_gamma_dollars:1_000_000.0 ()
  in
  match result with
  | Ok_approved -> ()
  | Blocked reason -> Alcotest.failf "Expected approval, got: %s" reason

let test_would_breach_blocks_delta_over_limit () =
  let limits = { Coord.no_limits with max_net_delta_dollars = Some 1000.0 } in
  let result = Coord.would_breach ~book:empty_book ~limits
    ~signal_delta_dollars:2000.0
    ~signal_vega_dollars:0.0
    ~signal_gamma_dollars:0.0 ()
  in
  match result with
  | Ok_approved -> Alcotest.fail "Expected block, got approval"
  | Blocked reason ->
    Alcotest.(check bool) "reason mentions delta" true
      (String.is_substring reason ~substring:"net_delta")

let test_would_breach_blocks_vega_over_limit () =
  let limits = { Coord.no_limits with max_net_vega_dollars = Some 500.0 } in
  let result = Coord.would_breach ~book:empty_book ~limits
    ~signal_delta_dollars:0.0
    ~signal_vega_dollars:1000.0
    ~signal_gamma_dollars:0.0 ()
  in
  match result with
  | Ok_approved -> Alcotest.fail "Expected block"
  | Blocked reason ->
    Alcotest.(check bool) "reason mentions vega" true
      (String.is_substring reason ~substring:"net_vega")

let test_estimate_signal_greeks_equity () =
  let sig_ = mk_equity_signal ~side:Buy ~qty:100 in
  match Coord.estimate_signal_greeks sig_ ~spot:150.0 ~vol:0.30 ~rate:0.05 with
  | None -> Alcotest.fail "Expected Some Greeks for equity"
  | Some (d, g, v) ->
    (* 100 shares × $150 = $15,000 long delta exposure *)
    Alcotest.(check (float 0.01)) "delta" 15_000.0 d;
    Alcotest.(check (float 0.01)) "gamma" 0.0 g;
    Alcotest.(check (float 0.01)) "vega" 0.0 v

let test_estimate_signal_greeks_equity_sell_negative_delta () =
  let sig_ = mk_equity_signal ~side:Sell ~qty:100 in
  match Coord.estimate_signal_greeks sig_ ~spot:150.0 ~vol:0.30 ~rate:0.05 with
  | None -> Alcotest.fail "Expected Some Greeks"
  | Some (d, _, _) ->
    Alcotest.(check (float 0.01)) "short delta is negative" (-15_000.0) d

let test_estimate_signal_greeks_option_call_buy_positive_delta () =
  (* ATM call: delta ~0.5, so 1 contract × 100 multiplier × 0.5 × $150 ~ $7,500 *)
  let sig_ = mk_option_signal ~side:Buy ~strike:15000 ~qty:1 in
  match Coord.estimate_signal_greeks sig_ ~spot:150.0 ~vol:0.30 ~rate:0.05 with
  | None -> Alcotest.fail "Expected Some Greeks"
  | Some (d, _, v) ->
    Alcotest.(check bool) "call delta positive" true Float.(d > 0.0);
    Alcotest.(check bool) "long option vega positive" true Float.(v > 0.0)

let test_filter_signals_passes_all_under_limit () =
  let signals = [ mk_equity_signal ~side:Buy ~qty:1 ] in
  let limits = { Coord.no_limits with max_net_delta_dollars = Some 1_000_000.0 } in
  let approved, blocked, _ = Coord.filter_signals
    ~book:empty_book ~limits ~spot:150.0 ~vol:0.30 ~rate:0.05 signals
  in
  Alcotest.(check int) "all approved" 1 (List.length approved);
  Alcotest.(check int) "none blocked" 0 blocked

let test_filter_signals_blocks_when_cumulative_exceeds () =
  (* 3 signals of $15k delta each — total $45k exceeds $30k limit *)
  let signals = [
    mk_equity_signal ~side:Buy ~qty:100;
    mk_equity_signal ~side:Buy ~qty:100;
    mk_equity_signal ~side:Buy ~qty:100;
  ] in
  let limits = { Coord.no_limits with max_net_delta_dollars = Some 30_000.0 } in
  let approved, blocked, _ = Coord.filter_signals
    ~book:empty_book ~limits ~spot:150.0 ~vol:0.30 ~rate:0.05 signals
  in
  (* First 2 approved ($30k), third blocked *)
  Alcotest.(check int) "first 2 approved" 2 (List.length approved);
  Alcotest.(check int) "one blocked" 1 blocked

let test_filter_signals_fails_open_on_estimation_failure () =
  (* Binary instrument returns None from estimate_signal_greeks — should pass *)
  let sig_ : Sibyl_trading.Strategy_intf.signal = {
    instrument = Binary { contract_id = "KXTEST"; domain = "crypto"; exchange = Kalshi };
    side = Buy; price_cents = 50; quantity = 10; reason = "binary";
  } in
  let limits = { Coord.no_limits with max_net_delta_dollars = Some 0.01 } in
  let approved, blocked, _ = Coord.filter_signals
    ~book:empty_book ~limits ~spot:100.0 ~vol:0.30 ~rate:0.05 [sig_]
  in
  Alcotest.(check int) "binary passes coordinator (fail-open)" 1 (List.length approved);
  Alcotest.(check int) "no block" 0 blocked

(* ── Auto-hedge tests ─────────────────────────────────── *)

let test_hedge_signal_none_when_no_threshold () =
  let limits = { Coord.no_limits with auto_hedge_delta_threshold = None } in
  let book = { empty_book with
    total = { delta = 50_000.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 } } in
  let spy = Future { underlying = "SPY"; expiry = Perpetual; multiplier = 1;
                     tick_size_cents = 1; exchange = Alpaca } in
  match Coord.delta_hedge_signal ~book ~limits ~hedge_instrument:spy
          ~hedge_price_cents:50000 with
  | None -> ()
  | Some _ -> Alcotest.fail "Expected None when threshold unset"

let test_hedge_signal_none_when_delta_below_threshold () =
  let limits = { Coord.no_limits with auto_hedge_delta_threshold = Some 1000.0 } in
  let book = { empty_book with
    total = { delta = 500.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 } } in
  let spy = Future { underlying = "SPY"; expiry = Perpetual; multiplier = 1;
                     tick_size_cents = 1; exchange = Alpaca } in
  match Coord.delta_hedge_signal ~book ~limits ~hedge_instrument:spy
          ~hedge_price_cents:50000 with
  | None -> ()
  | Some _ -> Alcotest.fail "Expected None below threshold"

let test_hedge_qty_uses_shares_not_dollars () =
  (* Book has $2000 net long delta; SPY at $500 → need to sell 4 shares *)
  let limits = { Coord.no_limits with auto_hedge_delta_threshold = Some 1000.0 } in
  let book = { empty_book with
    total = { delta = 2000.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 } } in
  let spy = Future { underlying = "SPY"; expiry = Perpetual; multiplier = 1;
                     tick_size_cents = 1; exchange = Alpaca } in
  match Coord.delta_hedge_signal ~book ~limits ~hedge_instrument:spy
          ~hedge_price_cents:50000 with
  | None -> Alcotest.fail "Expected hedge signal"
  | Some sig_ ->
    Alcotest.(check int) "qty=4 shares (not 2000)" 4 sig_.quantity;
    (match sig_.side with
     | Sell -> ()
     | Buy -> Alcotest.fail "Long-delta book should SELL to flatten")

let test_hedge_side_flips_on_short_delta () =
  let limits = { Coord.no_limits with auto_hedge_delta_threshold = Some 1000.0 } in
  let book = { empty_book with
    total = { delta = -2000.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 } } in
  let spy = Future { underlying = "SPY"; expiry = Perpetual; multiplier = 1;
                     tick_size_cents = 1; exchange = Alpaca } in
  match Coord.delta_hedge_signal ~book ~limits ~hedge_instrument:spy
          ~hedge_price_cents:50000 with
  | Some sig_ ->
    (match sig_.side with
     | Buy -> ()
     | Sell -> Alcotest.fail "Short-delta book should BUY to flatten")
  | None -> Alcotest.fail "Expected hedge signal"

let test_hedge_returns_none_on_zero_price () =
  let limits = { Coord.no_limits with auto_hedge_delta_threshold = Some 1000.0 } in
  let book = { empty_book with
    total = { delta = 5000.0; gamma = 0.0; theta = 0.0; vega = 0.0; rho = 0.0 } } in
  let spy = Future { underlying = "SPY"; expiry = Perpetual; multiplier = 1;
                     tick_size_cents = 1; exchange = Alpaca } in
  match Coord.delta_hedge_signal ~book ~limits ~hedge_instrument:spy
          ~hedge_price_cents:0 with
  | None -> ()  (* correct: can't size without valid price *)
  | Some _ -> Alcotest.fail "Should return None when hedge_price_cents=0"

(* ── Runner ─────────────────────────────────────────────── *)

let () =
  Alcotest.run "Portfolio Greeks Coordinator"
    [ ( "breach_checks"
      , [ Alcotest.test_case "no_limits_always_passes" `Quick
            test_would_breach_passes_when_empty_book_and_no_limits
        ; Alcotest.test_case "blocks_delta_over_limit" `Quick
            test_would_breach_blocks_delta_over_limit
        ; Alcotest.test_case "blocks_vega_over_limit" `Quick
            test_would_breach_blocks_vega_over_limit
        ] )
    ; ( "signal_greeks_estimation"
      , [ Alcotest.test_case "equity_buy_positive_delta" `Quick
            test_estimate_signal_greeks_equity
        ; Alcotest.test_case "equity_sell_negative_delta" `Quick
            test_estimate_signal_greeks_equity_sell_negative_delta
        ; Alcotest.test_case "option_call_buy_positive" `Quick
            test_estimate_signal_greeks_option_call_buy_positive_delta
        ] )
    ; ( "filter_signals"
      , [ Alcotest.test_case "passes_all_under_limit" `Quick
            test_filter_signals_passes_all_under_limit
        ; Alcotest.test_case "blocks_cumulative_over_limit" `Quick
            test_filter_signals_blocks_when_cumulative_exceeds
        ; Alcotest.test_case "fails_open_on_estimation_failure" `Quick
            test_filter_signals_fails_open_on_estimation_failure
        ] )
    ; ( "auto_hedge"
      , [ Alcotest.test_case "none_when_no_threshold" `Quick
            test_hedge_signal_none_when_no_threshold
        ; Alcotest.test_case "none_when_below_threshold" `Quick
            test_hedge_signal_none_when_delta_below_threshold
        ; Alcotest.test_case "qty_uses_shares_not_dollars" `Quick
            test_hedge_qty_uses_shares_not_dollars
        ; Alcotest.test_case "side_flips_on_short_delta" `Quick
            test_hedge_side_flips_on_short_delta
        ; Alcotest.test_case "none_on_zero_price" `Quick
            test_hedge_returns_none_on_zero_price
        ] )
    ]
