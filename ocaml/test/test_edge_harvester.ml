(** Tests for the EdgeHarvester strategy.

    Covers: Kelly sizing, edge filtering, ranking, signal generation,
    position tracking, staleness detection, IPC round-trip. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading.Edge_harvester

let now_iso () =
  Time_float.to_string_iso8601_basic (Time_float.now ()) ~zone:Time_float.Zone.utc

let make_bridge () =
  let dir = Filename_unix.temp_dir "edge_harvester_test" "" in
  Sibyl_ipc.Bridge.create ~base_dir:dir ()

let make_edge
    ?(contract_id = "KXBTC-260315-T95000")
    ?(domain = "crypto")
    ?(exchange = "kalshi")
    ?(model_prob_cents = 62)
    ?(market_mid_cents = 55)
    ?(yes_bid_cents = 54)
    ?(yes_ask_cents = 56)
    ?(gross_edge_cents = 7)
    ?(rt_cost_cents = 5)
    ?(net_edge_cents = 2)
    ?(kelly_fraction = 0.08)
    ?(confidence = 0.85)
    ?(model_source = "crypto_v11")
    ?(volume_24h = 1200)
    ?(open_interest = 500)
    ()
  : Sibyl_ipc.Message.contract_edge =
  { contract_id; domain; exchange; model_prob_cents; market_mid_cents
  ; yes_bid_cents; yes_ask_cents; gross_edge_cents; rt_cost_cents
  ; net_edge_cents; kelly_fraction; confidence; model_source
  ; volume_24h; open_interest
  }

let write_edges bridge edges =
  let queue : Sibyl_ipc.Message.edge_queue =
    { edges; updated_at = now_iso (); scan_cycle = 1; generated_at_epoch = Core_unix.gettimeofday () }
  in
  let json = Sibyl_ipc.Message.yojson_of_edge_queue queue in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = bridge.Sibyl_ipc.Bridge.base_dir ^/ "contract_edges.json" in
  Out_channel.write_all path ~data:content

(* ── Kelly fraction tests ───────────────────── *)

let test_kelly_positive () =
  let f = kelly_fraction ~model_prob_cents:70 ~entry_price_cents:55 ~cap:0.10 in
  Alcotest.(check bool) "positive" true Float.(f > 0.0);
  Alcotest.(check bool) "capped" true Float.(f <= 0.10)

let test_kelly_zero_when_no_edge () =
  (* Model says 50%, price is 50¢ — no edge *)
  let f = kelly_fraction ~model_prob_cents:50 ~entry_price_cents:50 ~cap:0.10 in
  Alcotest.(check bool) "zero" true Float.(f <= 0.0)

let test_kelly_capped () =
  (* Very high confidence, very cheap → Kelly would be huge, but capped *)
  let f = kelly_fraction ~model_prob_cents:95 ~entry_price_cents:10 ~cap:0.10 in
  Alcotest.(check (float 0.001)) "capped at 0.10" 0.10 f

let test_kelly_invalid_price () =
  let f1 = kelly_fraction ~model_prob_cents:70 ~entry_price_cents:0 ~cap:0.10 in
  let f2 = kelly_fraction ~model_prob_cents:70 ~entry_price_cents:100 ~cap:0.10 in
  Alcotest.(check (float 0.001)) "zero at 0" 0.0 f1;
  Alcotest.(check (float 0.001)) "zero at 100" 0.0 f2

(* ── Strategy tests ─────────────────────────── *)

let test_no_edges_no_signals () =
  let bridge = make_bridge () in
  let config = { default_config with bankroll_cents = 10_000 } in
  let strat = create_strategy ~config ~bridge () in
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "no signals" 0 (List.length signals)

let test_edges_below_threshold () =
  let bridge = make_bridge () in
  let config = { default_config with min_net_edge_cents = 5; bankroll_cents = 10_000 } in
  let strat = create_strategy ~config ~bridge () in
  (* Write edges with net_edge=2 < min=5 *)
  write_edges bridge [make_edge ~net_edge_cents:2 ()];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "no signals" 0 (List.length signals)

let test_edges_above_threshold () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 2
  ; bankroll_cents = 10_000
  ; kelly_fraction_cap = 0.10
  ; max_position_per_contract = 10
  } in
  let strat = create_strategy ~config ~bridge () in
  write_edges bridge [make_edge ~net_edge_cents:5 ~model_prob_cents:70 ~yes_ask_cents:55 ()];
  let signals = strat.on_tick [] None in
  Alcotest.(check bool) "has signals" true (List.length signals > 0)

let test_ranking_by_net_edge () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 1
  ; bankroll_cents = 100_000
  ; max_simultaneous_positions = 2
  } in
  let strat = create_strategy ~config ~bridge () in
  let edges = [
    make_edge ~contract_id:"LOW" ~net_edge_cents:2 ~model_prob_cents:60 ~yes_ask_cents:55 ()
  ; make_edge ~contract_id:"HIGH" ~net_edge_cents:8 ~model_prob_cents:80 ~yes_ask_cents:55 ()
  ; make_edge ~contract_id:"MED" ~net_edge_cents:4 ~model_prob_cents:65 ~yes_ask_cents:55 ()
  ] in
  write_edges bridge edges;
  let signals = strat.on_tick [] None in
  (* Should get top 2: HIGH and MED *)
  Alcotest.(check int) "top 2" 2 (List.length signals);
  let first = List.hd_exn signals in
  Alcotest.(check bool) "first is HIGH"
    true (String.is_substring first.reason ~substring:"net=8")

let test_position_tracking () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 1
  ; bankroll_cents = 10_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_edges bridge [make_edge ~net_edge_cents:5 ~model_prob_cents:70 ~yes_ask_cents:55 ()];
  let signals = strat.on_tick [] None in
  Alcotest.(check bool) "has signal" true (List.length signals > 0);
  (* Simulate fill *)
  let signal = List.hd_exn signals in
  let fill : fill =
    { order_id = "fill1"
    ; instrument = signal.instrument
    ; side = signal.side
    ; price_cents = signal.price_cents
    ; quantity = signal.quantity
    ; timestamp = Time_ns.now ()
    ; fee_cents = 2
    }
  in
  strat.on_fill fill;
  (* Same edge again — should not signal (position exists) *)
  let signals2 = strat.on_tick [] None in
  Alcotest.(check int) "no duplicate signal" 0 (List.length signals2)

let test_stale_edges_ignored () =
  let bridge = make_bridge () in
  let config = { default_config with scan_stale_seconds = 0.001 } in
  let strat = create_strategy ~config ~bridge () in
  (* Write edges then wait for staleness *)
  write_edges bridge [make_edge ~net_edge_cents:10 ~model_prob_cents:80 ()];
  Core_unix.nanosleep 0.01 |> (ignore : float -> unit);
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "stale → no signals" 0 (List.length signals)

let test_signal_instrument_is_binary () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 1
  ; bankroll_cents = 10_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_edges bridge [make_edge ~net_edge_cents:5 ~model_prob_cents:70 ~yes_ask_cents:55
    ~domain:"crypto" ~exchange:"kalshi" ()];
  let signals = strat.on_tick [] None in
  match signals with
  | [] -> Alcotest.fail "expected signal"
  | s :: _ ->
    (match s.instrument with
     | Binary b ->
       Alcotest.(check string) "domain" "crypto" b.domain;
       Alcotest.(check bool) "exchange is Kalshi"
         true (equal_exchange b.exchange Kalshi)
     | _ -> Alcotest.fail "expected Binary instrument")

let test_max_positions_limit () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 1
  ; bankroll_cents = 100_000
  ; max_simultaneous_positions = 1
  } in
  let strat = create_strategy ~config ~bridge () in
  let edges = [
    make_edge ~contract_id:"A" ~net_edge_cents:5 ~model_prob_cents:70 ~yes_ask_cents:55 ()
  ; make_edge ~contract_id:"B" ~net_edge_cents:4 ~model_prob_cents:65 ~yes_ask_cents:55 ()
  ] in
  write_edges bridge edges;
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "limited to 1" 1 (List.length signals)

let test_buy_yes_direction () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 1
  ; bankroll_cents = 10_000
  } in
  let strat = create_strategy ~config ~bridge () in
  (* Positive gross_edge → buy YES *)
  write_edges bridge [make_edge ~gross_edge_cents:7 ~net_edge_cents:5
    ~model_prob_cents:70 ~yes_ask_cents:55 ()];
  let signals = strat.on_tick [] None in
  match signals with
  | s :: _ -> Alcotest.(check bool) "buy side" true (equal_side s.side Buy)
  | [] -> Alcotest.fail "expected signal"

let test_sell_direction () =
  let bridge = make_bridge () in
  let config = { default_config with
    min_net_edge_cents = 1
  ; bankroll_cents = 10_000
  } in
  let strat = create_strategy ~config ~bridge () in
  (* Negative gross_edge → sell (buy NO in prediction market context) *)
  write_edges bridge [make_edge ~gross_edge_cents:(-7) ~net_edge_cents:5
    ~model_prob_cents:30 ~kelly_fraction:0.08
    ~yes_bid_cents:62 ~yes_ask_cents:64 ()];
  let signals = strat.on_tick [] None in
  match signals with
  | s :: _ -> Alcotest.(check bool) "sell side" true (equal_side s.side Sell)
  | [] -> Alcotest.fail "expected signal"

let test_portfolio_greeks_zero () =
  let bridge = make_bridge () in
  let strat = create_strategy ~config:default_config ~bridge () in
  let greeks = strat.portfolio_greeks () in
  Alcotest.(check (float 0.001)) "delta zero" 0.0 greeks.delta;
  Alcotest.(check (float 0.001)) "gamma zero" 0.0 greeks.gamma

(* ── IPC round-trip test ─────────────────────── *)

let test_edge_ipc_roundtrip () =
  let bridge = make_bridge () in
  let edge = make_edge () in
  let queue : Sibyl_ipc.Message.edge_queue =
    { edges = [edge]; updated_at = now_iso (); scan_cycle = 42; generated_at_epoch = Core_unix.gettimeofday () }
  in
  let json = Sibyl_ipc.Message.yojson_of_edge_queue queue in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = bridge.base_dir ^/ "contract_edges.json" in
  Out_channel.write_all path ~data:content;
  match Sibyl_ipc.Bridge.read_edges bridge with
  | Ok (Some q) ->
    Alcotest.(check int) "scan_cycle" 42 q.scan_cycle;
    Alcotest.(check int) "1 edge" 1 (List.length q.edges);
    let e = List.hd_exn q.edges in
    Alcotest.(check string) "contract_id" "KXBTC-260315-T95000" e.contract_id;
    Alcotest.(check int) "net_edge" 2 e.net_edge_cents
  | Ok None -> Alcotest.fail "expected Some"
  | Error msg -> Alcotest.fail (sprintf "error: %s" msg)

let test_edge_ipc_missing () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_edges bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error msg -> Alcotest.fail (sprintf "error: %s" msg)

let test_clear_edges () =
  let bridge = make_bridge () in
  write_edges bridge [make_edge ()];
  (match Sibyl_ipc.Bridge.read_edges bridge with
   | Ok (Some _) -> ()
   | _ -> Alcotest.fail "expected Some");
  (match Sibyl_ipc.Bridge.clear_edges bridge with
   | Ok () -> ()
   | Error msg -> Alcotest.fail msg);
  (match Sibyl_ipc.Bridge.read_edges bridge with
   | Ok None -> ()
   | _ -> Alcotest.fail "expected None after clear")

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run "edge_harvester"
    [ ( "kelly"
      , [ Alcotest.test_case "positive" `Quick test_kelly_positive
        ; Alcotest.test_case "zero_no_edge" `Quick test_kelly_zero_when_no_edge
        ; Alcotest.test_case "capped" `Quick test_kelly_capped
        ; Alcotest.test_case "invalid_price" `Quick test_kelly_invalid_price
        ] )
    ; ( "strategy"
      , [ Alcotest.test_case "no_edges" `Quick test_no_edges_no_signals
        ; Alcotest.test_case "below_threshold" `Quick test_edges_below_threshold
        ; Alcotest.test_case "above_threshold" `Quick test_edges_above_threshold
        ; Alcotest.test_case "ranking" `Quick test_ranking_by_net_edge
        ; Alcotest.test_case "position_tracking" `Quick test_position_tracking
        ; Alcotest.test_case "stale_ignored" `Quick test_stale_edges_ignored
        ; Alcotest.test_case "binary_instrument" `Quick test_signal_instrument_is_binary
        ; Alcotest.test_case "max_positions" `Quick test_max_positions_limit
        ; Alcotest.test_case "buy_yes" `Quick test_buy_yes_direction
        ; Alcotest.test_case "sell" `Quick test_sell_direction
        ; Alcotest.test_case "greeks_zero" `Quick test_portfolio_greeks_zero
        ] )
    ; ( "ipc"
      , [ Alcotest.test_case "roundtrip" `Quick test_edge_ipc_roundtrip
        ; Alcotest.test_case "missing" `Quick test_edge_ipc_missing
        ; Alcotest.test_case "clear" `Quick test_clear_edges
        ] )
    ]
