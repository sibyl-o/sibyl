(** Tests for the CopyTrader strategy.

    Covers: Kelly sizing with convergence boost, mode-based filtering,
    slippage rejection, ranking, position tracking, staleness, exits, IPC. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading.Copy_trader

let now_iso () =
  Time_float.to_string_iso8601_basic (Time_float.now ()) ~zone:Time_float.Zone.utc

let make_bridge () =
  let dir = Filename_unix.temp_dir "copy_trader_test" "" in
  Sibyl_ipc.Bridge.create ~base_dir:dir ()

let make_leader_signal
    ?(leader_wallet = "0x56687bf447db6ffa42ffe2204a05edaa20f55839")
    ?(leader_name = "Theo4")
    ?(leader_rank = 1)
    ?(leader_roi = 0.513)
    ?(leader_bucket = "conviction")
    ?(token_id = "0xabc123")
    ?(market_title = "Will Fed cut rates in June 2026?")
    ?(side = "BUY")
    ?(leader_price_cents = 42)
    ?(leader_size = 5000)
    ?(current_yes_bid = 41)
    ?(current_yes_ask = 43)
    ?(leader_confidence = 0.65)
    ?(convergence_count = 3)
    ?(time_to_resolution_hours = 480.0)
    ?(detected_at = "")
    ?(domain = "general")
    ?(source_exchange = "polymarket")
    ()
  : Sibyl_ipc.Message.leader_signal =
  let detected_at = if String.is_empty detected_at then now_iso () else detected_at in
  { leader_wallet; leader_name; leader_rank; leader_roi; leader_bucket
  ; token_id; market_title; side; leader_price_cents; leader_size
  ; current_yes_bid; current_yes_ask; leader_confidence
  ; convergence_count; time_to_resolution_hours; detected_at
  ; domain; source_exchange
  }

let make_leader_exit
    ?(leader_wallet = "0x56687bf447db6ffa42ffe2204a05edaa20f55839")
    ?(leader_name = "Theo4")
    ?(token_id = "0xabc123")
    ?(market_title = "Will Fed cut rates in June 2026?")
    ?(exit_side = "SELL")
    ?(exit_price_cents = 55)
    ?(exit_size = 5000)
    ?(convergence_exit_count = 2)
    ?(detected_at = "")
    ?(domain = "general")
    ?(source_exchange = "polymarket")
    ()
  : Sibyl_ipc.Message.leader_exit =
  let detected_at = if String.is_empty detected_at then now_iso () else detected_at in
  { leader_wallet; leader_name; token_id; market_title
  ; exit_side; exit_price_cents; exit_size; convergence_exit_count; detected_at
  ; domain; source_exchange
  }

let write_leader_signals bridge ?(exits = []) signals =
  let queue : Sibyl_ipc.Message.leader_signal_queue =
    { signals; exits; updated_at = now_iso ()
    ; scan_cycle = 1; leaders_tracked = 200; leaders_active = 8
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_leader_signal_queue queue in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = bridge.Sibyl_ipc.Bridge.base_dir ^/ "leader_signals.json" in
  Out_channel.write_all path ~data:content

(* ── Kelly tests ───────────────────────────── *)

let test_copy_kelly_positive () =
  let f = copy_kelly ~leader_confidence:0.70 ~convergence_count:1
    ~convergence_weight:0.3 ~entry_price_cents:55 ~cap:0.12 in
  Alcotest.(check bool) "positive" true Float.(f > 0.0);
  Alcotest.(check bool) "capped" true Float.(f <= 0.12)

let test_copy_kelly_convergence_boost () =
  (* Use high cap (1.0) to avoid capping distortion *)
  let f1 = copy_kelly ~leader_confidence:0.70 ~convergence_count:1
    ~convergence_weight:0.3 ~entry_price_cents:55 ~cap:1.0 in
  let f3 = copy_kelly ~leader_confidence:0.70 ~convergence_count:3
    ~convergence_weight:0.3 ~entry_price_cents:55 ~cap:1.0 in
  (* convergence=3 → boost = 1 + 2*0.3 = 1.6x *)
  Alcotest.(check bool) "convergence boosts kelly" true Float.(f3 > f1);
  let expected_ratio = 1.6 in
  let actual_ratio = f3 /. f1 in
  Alcotest.(check bool) "ratio ~1.6x"
    true Float.(Float.abs (actual_ratio -. expected_ratio) < 0.01)

let test_copy_kelly_capped () =
  let f = copy_kelly ~leader_confidence:0.95 ~convergence_count:5
    ~convergence_weight:0.3 ~entry_price_cents:10 ~cap:0.12 in
  Alcotest.(check (float 0.001)) "capped at 0.12" 0.12 f

let test_copy_kelly_zero_no_edge () =
  let f = copy_kelly ~leader_confidence:0.50 ~convergence_count:1
    ~convergence_weight:0.3 ~entry_price_cents:50 ~cap:0.12 in
  Alcotest.(check bool) "zero" true Float.(f <= 0.0)

(* ── Strategy tests ───────────────────────── *)

let test_no_signals_no_trades () =
  let bridge = make_bridge () in
  let strat = create_strategy ~config:default_config ~bridge () in
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "no signals" 0 (List.length signals)

let test_mirror_mode_copies_all () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  ; kelly_fraction_cap = 0.20
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ~convergence_count:1 ()
  ; make_leader_signal ~token_id:"tok2" ~convergence_count:1 ()
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "mirror copies all" 2 (List.length signals)

let test_convergence_mode_filters () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Convergence; min_convergence = 3; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ~convergence_count:1 ()
  ; make_leader_signal ~token_id:"tok2" ~convergence_count:3 ()
  ; make_leader_signal ~token_id:"tok3" ~convergence_count:5 ()
  ];
  let signals = strat.on_tick [] None in
  (* Only tok2 (conv=3) and tok3 (conv=5) pass *)
  Alcotest.(check int) "convergence filters" 2 (List.length signals)

let test_selective_mode_bucket_filter () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Selective; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ~leader_bucket:"conviction"
      ~convergence_count:2 ()
  ; make_leader_signal ~token_id:"tok2" ~leader_bucket:"grinder"
      ~convergence_count:5 ()
  ; make_leader_signal ~token_id:"tok3" ~leader_bucket:"specialist"
      ~convergence_count:3 ()
  ];
  let signals = strat.on_tick [] None in
  (* Selective: only conviction/specialist with conv>=2 *)
  Alcotest.(check int) "selective filters" 2 (List.length signals)

let test_slippage_rejection () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; max_slippage_cents = 3; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    (* Leader paid 42c, current ask is 43c → slippage=1 → OK *)
    make_leader_signal ~token_id:"tok1" ~leader_price_cents:42
      ~current_yes_ask:43 ()
    (* Leader paid 42c, current ask is 50c → slippage=8 → rejected *)
  ; make_leader_signal ~token_id:"tok2" ~leader_price_cents:42
      ~current_yes_ask:50 ()
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "slippage filters out 1" 1 (List.length signals)

let test_leader_roi_filter () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; min_leader_roi = 0.20; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ~leader_roi:0.10 ()
  ; make_leader_signal ~token_id:"tok2" ~leader_roi:0.50 ()
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "roi filter" 1 (List.length signals)

let test_leader_rank_filter () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; max_leader_rank = 50; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ~leader_rank:10 ()
  ; make_leader_signal ~token_id:"tok2" ~leader_rank:100 ()
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "rank filter" 1 (List.length signals)

let test_resolution_window_filter () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror
  ; min_time_to_resolution_hours = 24.0
  ; max_time_to_resolution_hours = 5000.0
  ; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ~time_to_resolution_hours:12.0 ()  (* too soon *)
  ; make_leader_signal ~token_id:"tok2" ~time_to_resolution_hours:480.0 ()  (* OK *)
  ; make_leader_signal ~token_id:"tok3" ~time_to_resolution_hours:6000.0 ()  (* too far *)
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "resolution window" 1 (List.length signals)

let test_position_tracking_no_duplicates () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [make_leader_signal ()];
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
  (* Same token again — should not signal (position exists) *)
  let signals2 = strat.on_tick [] None in
  Alcotest.(check int) "no duplicate" 0 (List.length signals2)

let test_stale_signals_ignored () =
  let bridge = make_bridge () in
  let config = { default_config with scan_stale_seconds = 0.001 } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [make_leader_signal ()];
  Core_unix.nanosleep 0.01 |> (ignore : float -> unit);
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "stale → no signals" 0 (List.length signals)

let test_ranking_by_convergence_x_roi () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  ; max_simultaneous_positions = 2
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"low" ~convergence_count:1 ~leader_roi:0.10 ()
  ; make_leader_signal ~token_id:"high" ~convergence_count:5 ~leader_roi:0.50 ()
  ; make_leader_signal ~token_id:"med" ~convergence_count:3 ~leader_roi:0.20 ()
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "top 2" 2 (List.length signals);
  let first = List.hd_exn signals in
  Alcotest.(check bool) "first is highest ranked"
    true (String.is_substring first.reason ~substring:"conv=5")

let test_max_positions_limit () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  ; max_simultaneous_positions = 1
  } in
  let strat = create_strategy ~config ~bridge () in
  write_leader_signals bridge [
    make_leader_signal ~token_id:"tok1" ()
  ; make_leader_signal ~token_id:"tok2" ()
  ];
  let signals = strat.on_tick [] None in
  Alcotest.(check int) "limited to 1" 1 (List.length signals)

let test_exit_on_leader_exit () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  ; exit_on_leader_exit = true
  } in
  let strat = create_strategy ~config ~bridge () in
  (* First: enter a position *)
  write_leader_signals bridge [make_leader_signal ~token_id:"tok1" ()];
  let signals = strat.on_tick [] None in
  Alcotest.(check bool) "has entry" true (List.length signals > 0);
  let signal = List.hd_exn signals in
  strat.on_fill
    { order_id = "fill1"; instrument = signal.instrument
    ; side = signal.side; price_cents = signal.price_cents
    ; quantity = signal.quantity; timestamp = Time_ns.now (); fee_cents = 2
    };
  (* Now leader exits *)
  write_leader_signals bridge ~exits:[make_leader_exit ~token_id:"tok1" ()] [];
  let exit_signals = strat.on_tick [] None in
  Alcotest.(check bool) "has exit signal" true (List.length exit_signals > 0);
  let exit_sig = List.hd_exn exit_signals in
  Alcotest.(check bool) "exit is sell"
    true (equal_side exit_sig.side Sell)

let test_convergence_exit_signal () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  ; exit_on_leader_exit = true
  } in
  let strat = create_strategy ~config ~bridge () in
  (* Enter position *)
  write_leader_signals bridge [make_leader_signal ~token_id:"tok1" ()];
  let signals = strat.on_tick [] None in
  let signal = List.hd_exn signals in
  strat.on_fill
    { order_id = "fill1"; instrument = signal.instrument
    ; side = signal.side; price_cents = signal.price_cents
    ; quantity = signal.quantity; timestamp = Time_ns.now (); fee_cents = 2
    };
  (* Leader exit with convergence *)
  write_leader_signals bridge
    ~exits:[make_leader_exit ~token_id:"tok1" ~convergence_exit_count:3 ()] [];
  let exit_signals = strat.on_tick [] None in
  Alcotest.(check bool) "has exit" true (List.length exit_signals > 0);
  let exit_sig = List.hd_exn exit_signals in
  Alcotest.(check bool) "reason mentions conv_exit"
    true (String.is_substring exit_sig.reason ~substring:"conv_exit=3")

let test_no_exit_when_disabled () =
  let bridge = make_bridge () in
  let config = { default_config with
    mode = Mirror; bankroll_cents = 100_000
  ; exit_on_leader_exit = false
  } in
  let strat = create_strategy ~config ~bridge () in
  (* Enter position *)
  write_leader_signals bridge [make_leader_signal ~token_id:"tok1" ()];
  let signals = strat.on_tick [] None in
  let signal = List.hd_exn signals in
  strat.on_fill
    { order_id = "fill1"; instrument = signal.instrument
    ; side = signal.side; price_cents = signal.price_cents
    ; quantity = signal.quantity; timestamp = Time_ns.now (); fee_cents = 2
    };
  (* Leader exits but config says don't follow *)
  write_leader_signals bridge
    ~exits:[make_leader_exit ~token_id:"tok1" ()] [];
  let exit_signals = strat.on_tick [] None in
  Alcotest.(check int) "no exit signal" 0 (List.length exit_signals)

(* ── IPC tests ─────────────────────────────── *)

let test_leader_signal_roundtrip () =
  let bridge = make_bridge () in
  let signal = make_leader_signal () in
  let queue : Sibyl_ipc.Message.leader_signal_queue =
    { signals = [signal]; exits = []; updated_at = now_iso ()
    ; scan_cycle = 42; leaders_tracked = 200; leaders_active = 8
    }
  in
  let json = Sibyl_ipc.Message.yojson_of_leader_signal_queue queue in
  let content = Yojson.Safe.pretty_to_string json ^ "\n" in
  let path = bridge.Sibyl_ipc.Bridge.base_dir ^/ "leader_signals.json" in
  Out_channel.write_all path ~data:content;
  match Sibyl_ipc.Bridge.read_leader_signals bridge with
  | Ok (Some q) ->
    Alcotest.(check int) "scan_cycle" 42 q.scan_cycle;
    Alcotest.(check int) "leaders_tracked" 200 q.leaders_tracked;
    Alcotest.(check int) "1 signal" 1 (List.length q.signals);
    let s = List.hd_exn q.signals in
    Alcotest.(check string) "leader_name" "Theo4" s.leader_name;
    Alcotest.(check int) "leader_rank" 1 s.leader_rank;
    Alcotest.(check string) "bucket" "conviction" s.leader_bucket
  | Ok None -> Alcotest.fail "expected Some"
  | Error msg -> Alcotest.fail (sprintf "error: %s" msg)

let test_missing_ipc_file () =
  let bridge = make_bridge () in
  match Sibyl_ipc.Bridge.read_leader_signals bridge with
  | Ok None -> ()
  | Ok (Some _) -> Alcotest.fail "expected None"
  | Error msg -> Alcotest.fail (sprintf "error: %s" msg)

let test_clear_leader_signals () =
  let bridge = make_bridge () in
  write_leader_signals bridge [make_leader_signal ()];
  (match Sibyl_ipc.Bridge.read_leader_signals bridge with
   | Ok (Some _) -> ()
   | _ -> Alcotest.fail "expected Some");
  (match Sibyl_ipc.Bridge.clear_leader_signals bridge with
   | Ok () -> ()
   | Error msg -> Alcotest.fail msg);
  (match Sibyl_ipc.Bridge.read_leader_signals bridge with
   | Ok None -> ()
   | _ -> Alcotest.fail "expected None after clear")

(* ── Runner ───────────────────────────────── *)

let () =
  Alcotest.run "copy_trader"
    [ ( "kelly"
      , [ Alcotest.test_case "positive" `Quick test_copy_kelly_positive
        ; Alcotest.test_case "convergence_boost" `Quick test_copy_kelly_convergence_boost
        ; Alcotest.test_case "capped" `Quick test_copy_kelly_capped
        ; Alcotest.test_case "zero_no_edge" `Quick test_copy_kelly_zero_no_edge
        ] )
    ; ( "strategy"
      , [ Alcotest.test_case "no_signals" `Quick test_no_signals_no_trades
        ; Alcotest.test_case "mirror_mode" `Quick test_mirror_mode_copies_all
        ; Alcotest.test_case "convergence_mode" `Quick test_convergence_mode_filters
        ; Alcotest.test_case "selective_mode" `Quick test_selective_mode_bucket_filter
        ; Alcotest.test_case "slippage" `Quick test_slippage_rejection
        ; Alcotest.test_case "roi_filter" `Quick test_leader_roi_filter
        ; Alcotest.test_case "rank_filter" `Quick test_leader_rank_filter
        ; Alcotest.test_case "resolution_window" `Quick test_resolution_window_filter
        ; Alcotest.test_case "no_duplicates" `Quick test_position_tracking_no_duplicates
        ; Alcotest.test_case "stale_ignored" `Quick test_stale_signals_ignored
        ; Alcotest.test_case "ranking" `Quick test_ranking_by_convergence_x_roi
        ; Alcotest.test_case "max_positions" `Quick test_max_positions_limit
        ; Alcotest.test_case "exit_on_leader" `Quick test_exit_on_leader_exit
        ; Alcotest.test_case "convergence_exit" `Quick test_convergence_exit_signal
        ; Alcotest.test_case "no_exit_disabled" `Quick test_no_exit_when_disabled
        ] )
    ; ( "ipc"
      , [ Alcotest.test_case "roundtrip" `Quick test_leader_signal_roundtrip
        ; Alcotest.test_case "missing" `Quick test_missing_ipc_file
        ; Alcotest.test_case "clear" `Quick test_clear_leader_signals
        ] )
    ]
