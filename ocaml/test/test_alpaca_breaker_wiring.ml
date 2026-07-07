open! Core
open Async

let run f = Thread_safe.block_on_async_exn f
let t0 = Time_ns.epoch

let test_open_breaker_fails_fast () =
  run (fun () ->
    let breaker = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:1 () in
    let calls = ref 0 in
    let body () = incr calls; return (Error "boom") in
    (* first call: allowed, records failure -> trips (threshold 1) *)
    let%bind _ = Sibyl_exchange.Http_request.with_breaker breaker ~label:"alpaca" ~now:(fun () -> t0) body in
    (* second call: breaker open -> must NOT invoke body *)
    let%bind r2 = Sibyl_exchange.Http_request.with_breaker breaker ~label:"alpaca" ~now:(fun () -> t0) body in
    Alcotest.(check int) "body called once (2nd fast-failed)" 1 !calls;
    Alcotest.(check bool) "2nd returns circuit-open error" true
      (match r2 with Error e -> String.is_substring e ~substring:"circuit open" | Ok _ -> false);
    return ())

let test_success_passes_through () =
  run (fun () ->
    let breaker = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:2 () in
    let body () = return (Ok 7) in
    let%bind r = Sibyl_exchange.Http_request.with_breaker breaker ~label:"alpaca" ~now:(fun () -> t0) body in
    Alcotest.(check bool) "ok passes through" true (match r with Ok 7 -> true | _ -> false);
    return ())

let () =
  Alcotest.run "alpaca_breaker_wiring"
    [ ("wiring",
       [ Alcotest.test_case "open_breaker_fails_fast" `Quick test_open_breaker_fails_fast
       ; Alcotest.test_case "success_passes_through" `Quick test_success_passes_through ]) ]
