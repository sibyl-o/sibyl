(** Tests for WebSocket connection state machine.
    Verifies state transitions, staleness detection, and callbacks
    WITHOUT making any network connections. *)

open! Core
open! Async

let run_async f = Thread_safe.block_on_async_exn f

(* ── Test 1: Initial state is Failed after create ─── *)

let test_initial_state () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check bool) "not connected" false (Sibyl_exchange.Deribit_ws.is_connected t);
    (match Sibyl_exchange.Deribit_ws.connection_state t with
     | Sibyl_exchange.Deribit_ws.Failed -> ()
     | _ -> Alcotest.fail "expected Failed state");
    return ())

(* ── Test 2: is_stale true at epoch ──────────────── *)

let test_is_stale () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    (* last_message_at is epoch, so diff is huge → stale *)
    Alcotest.(check bool) "stale at epoch" true (Sibyl_exchange.Deribit_ws.is_stale t);
    return ())

(* ── Test 3: max_reconnect_attempts default is 5 ─── *)

let test_max_reconnect_default () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check int) "max_reconnect_attempts" 5 t.max_reconnect_attempts;
    return ())

(* ── Test 4: heartbeat_timeout_s default is 30.0 ─── *)

let test_heartbeat_timeout_default () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check (float 0.01)) "heartbeat_timeout_s" 30.0 t.heartbeat_timeout_s;
    return ())

(* ── Test 5: set_on_state_change registers callback ─ *)

let test_callback_set () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check bool) "no callback initially" true (Option.is_none t.on_state_change);
    Sibyl_exchange.Deribit_ws.set_on_state_change t ~f:(fun _state -> ());
    Alcotest.(check bool) "callback set" true (Option.is_some t.on_state_change);
    return ())

(* ── Test 6: connection_state sexp roundtrip ──────── *)

let test_state_sexp () =
  let open Sibyl_exchange.Deribit_ws in
  let states =
    [ Connected; Reconnecting 3; Failed; RestFallback ]
  in
  List.iter states ~f:(fun st ->
    let s = Sexp.to_string (sexp_of_connection_state st) in
    let st' = connection_state_of_sexp (Sexp.of_string s) in
    let s' = Sexp.to_string (sexp_of_connection_state st') in
    Alcotest.(check string) "sexp roundtrip" s s')

(* ── Test 7: close sets state to Failed ─────────── *)

let test_close_sets_state () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    (* Manually simulate Connected state *)
    t.state <- Sibyl_exchange.Deribit_ws.Connected;
    let%bind () = Sibyl_exchange.Deribit_ws.close t in
    (match Sibyl_exchange.Deribit_ws.connection_state t with
     | Sibyl_exchange.Deribit_ws.Failed -> ()
     | _ -> Alcotest.fail "expected Failed after close");
    return ())

(* ── Test 8: close fires state_change callback ───── *)

let test_close_fires_callback () =
  run_async (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    let seen = ref [] in
    Sibyl_exchange.Deribit_ws.set_on_state_change t ~f:(fun st ->
      seen := st :: !seen);
    (* Simulate Connected then close *)
    t.state <- Sibyl_exchange.Deribit_ws.Connected;
    let%bind () = Sibyl_exchange.Deribit_ws.close t in
    Alcotest.(check int) "callback fired once" 1 (List.length !seen);
    (match List.hd_exn !seen with
     | Sibyl_exchange.Deribit_ws.Failed -> ()
     | _ -> Alcotest.fail "expected Failed in callback");
    return ())

(* ── Runner ─────────────────────────────────────── *)

let () =
  Alcotest.run
    "ws_resilience"
    [ ( "state"
      , [ Alcotest.test_case "initial" `Quick test_initial_state
        ; Alcotest.test_case "close_sets_failed" `Quick test_close_sets_state
        ; Alcotest.test_case "close_fires_callback" `Quick test_close_fires_callback
        ; Alcotest.test_case "sexp_roundtrip" `Quick test_state_sexp
        ] )
    ; ( "staleness"
      , [ Alcotest.test_case "stale_at_epoch" `Quick test_is_stale ] )
    ; ( "defaults"
      , [ Alcotest.test_case "max_reconnect" `Quick test_max_reconnect_default
        ; Alcotest.test_case "heartbeat_timeout" `Quick test_heartbeat_timeout_default
        ] )
    ; ( "callback"
      , [ Alcotest.test_case "set_callback" `Quick test_callback_set ] )
    ]
