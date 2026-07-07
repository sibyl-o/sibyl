open! Core
open Async

let run f = Thread_safe.block_on_async_exn f
let t0 = Time_ns.epoch

let test_open_breaker_fails_fast () =
  run (fun () ->
    let breaker = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:1 () in
    let calls = ref 0 in
    let body () = incr calls; return (Error "boom") in
    let%bind _ = Sibyl_exchange.Http_request.with_breaker breaker ~label:"x" ~now:(fun () -> t0) body in
    let%bind r2 = Sibyl_exchange.Http_request.with_breaker breaker ~label:"x" ~now:(fun () -> t0) body in
    Alcotest.(check int) "body called once" 1 !calls;
    Alcotest.(check bool) "2nd is circuit-open" true
      (match r2 with Error e -> String.is_substring e ~substring:"circuit open" | Ok _ -> false);
    return ())

let test_deadline_times_out () =
  run (fun () ->
    let%bind r = Sibyl_exchange.Http_request.run_attempt_with_deadline ~timeout_s:0.05
                   (fun () -> Deferred.never ()) in
    Alcotest.(check bool) "hang -> `Timeout" true (match r with `Timeout -> true | _ -> false);
    return ())

let test_deadline_passes_result () =
  run (fun () ->
    let%bind r = Sibyl_exchange.Http_request.run_attempt_with_deadline ~timeout_s:5.0
                   (fun () -> return 42) in
    Alcotest.(check bool) "fast -> `Result 42" true (match r with `Result 42 -> true | _ -> false);
    return ())

let test_deadline_catches_exn () =
  run (fun () ->
    let%bind r = Sibyl_exchange.Http_request.run_attempt_with_deadline ~timeout_s:5.0
                   (fun () -> failwith "conn refused") in
    Alcotest.(check bool) "raise -> `Exn" true (match r with `Exn _ -> true | _ -> false);
    return ())

let () =
  Alcotest.run "http_request"
    [ ("breaker", [ Alcotest.test_case "open_fails_fast" `Quick test_open_breaker_fails_fast ])
    ; ("deadline",
       [ Alcotest.test_case "times_out" `Quick test_deadline_times_out
       ; Alcotest.test_case "passes_result" `Quick test_deadline_passes_result
       ; Alcotest.test_case "catches_exn" `Quick test_deadline_catches_exn ]) ]
