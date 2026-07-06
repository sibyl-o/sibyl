open! Core

let t0 = Time_ns.epoch
let after_s s = Time_ns.add t0 (Time_ns.Span.of_sec s)

let test_trips_after_threshold () =
  let cb = Sibyl_exchange.Circuit_breaker.create ~max_consecutive_failures:3 ~cooldown_s:30.0 () in
  let open Sibyl_exchange.Circuit_breaker in
  Alcotest.(check bool) "starts closed" true (Poly.equal (state cb) `Closed);
  record_failure cb ~now:t0;
  record_failure cb ~now:t0;
  Alcotest.(check bool) "still closed at 2" true (Poly.equal (state cb) `Closed);
  record_failure cb ~now:t0;
  Alcotest.(check bool) "open at 3" true (Poly.equal (state cb) `Open);
  Alcotest.(check bool) "rejects while open" true
    (match before_request cb ~now:(after_s 1.0) with `Reject _ -> true | `Allow -> false)

let test_success_resets () =
  let open Sibyl_exchange.Circuit_breaker in
  let cb = create ~max_consecutive_failures:3 () in
  record_failure cb ~now:t0; record_failure cb ~now:t0;
  record_success cb;
  record_failure cb ~now:t0; record_failure cb ~now:t0;
  Alcotest.(check bool) "counter reset by success" true (Poly.equal (state cb) `Closed)

let test_half_open_after_cooldown () =
  let open Sibyl_exchange.Circuit_breaker in
  let cb = create ~max_consecutive_failures:1 ~cooldown_s:30.0 () in
  record_failure cb ~now:t0;                       (* -> Open at t0 *)
  Alcotest.(check bool) "reject before cooldown" true
    (match before_request cb ~now:(after_s 10.0) with `Reject _ -> true | `Allow -> false);
  Alcotest.(check bool) "half-open allows after cooldown" true
    (match before_request cb ~now:(after_s 31.0) with `Allow -> true | `Reject _ -> false);
  Alcotest.(check bool) "state is half_open" true (Poly.equal (state cb) `Half_open);
  record_success cb;
  Alcotest.(check bool) "probe success closes" true (Poly.equal (state cb) `Closed)

let test_half_open_probe_failure_reopens () =
  let open Sibyl_exchange.Circuit_breaker in
  let cb = create ~max_consecutive_failures:1 ~cooldown_s:30.0 () in
  record_failure cb ~now:t0;
  ignore (before_request cb ~now:(after_s 31.0) : [ `Allow | `Reject of string ]);
  record_failure cb ~now:(after_s 31.0);
  Alcotest.(check bool) "probe failure reopens" true (Poly.equal (state cb) `Open)

let () =
  Alcotest.run "circuit_breaker"
    [ ( "breaker"
      , [ Alcotest.test_case "trips_after_threshold" `Quick test_trips_after_threshold
        ; Alcotest.test_case "success_resets" `Quick test_success_resets
        ; Alcotest.test_case "half_open_after_cooldown" `Quick test_half_open_after_cooldown
        ; Alcotest.test_case "half_open_probe_failure_reopens" `Quick test_half_open_probe_failure_reopens
        ] ) ]
