(** Tests for the OCaml-5 effect-based IPC staleness circuit-breaker (D2). *)

open! Core
module S = Sibyl_ipc.Staleness

let test_trips_after_n () =
  let trips = ref 0 in
  let classify _ = S.Stale in
  S.with_circuit_breaker ~max_consecutive:3 ~classify ~on_trip:(fun () -> Int.incr trips) (fun () ->
    (* 5 stale reads: trips on the 3rd consecutive; every read returns None. *)
    List.iter (List.range 0 5) ~f:(fun _ ->
      Alcotest.(check bool) "none when stale" true (Option.is_none (S.read_ipc "k"))));
  Alcotest.(check int) "tripped exactly once" 1 !trips

let test_fresh_resets_the_run () =
  let trips = ref 0 in
  (* stale, stale, FRESH (reset), stale, stale -> never 3 in a row -> no trip. *)
  let seq = Queue.of_list [ S.Stale; S.Stale; S.Fresh (`Int 42); S.Stale; S.Stale ] in
  let classify _ = Queue.dequeue_exn seq in
  S.with_circuit_breaker ~max_consecutive:3 ~classify ~on_trip:(fun () -> Int.incr trips) (fun () ->
    let r1 = S.read_ipc "k" in
    let r2 = S.read_ipc "k" in
    let r3 = S.read_ipc "k" in
    let r4 = S.read_ipc "k" in
    let r5 = S.read_ipc "k" in
    Alcotest.(check bool) "r1 none" true (Option.is_none r1);
    Alcotest.(check bool) "r2 none" true (Option.is_none r2);
    Alcotest.(check bool) "r3 fresh" true (Option.is_some r3);
    Alcotest.(check bool) "r4 none" true (Option.is_none r4);
    Alcotest.(check bool) "r5 none" true (Option.is_none r5));
  Alcotest.(check int) "never tripped" 0 !trips

let test_after_trip_all_none_and_fires_once () =
  let trips = ref 0 in
  let classify _ = S.Stale in
  S.with_circuit_breaker ~max_consecutive:2 ~classify ~on_trip:(fun () -> Int.incr trips) (fun () ->
    ignore (S.read_ipc "k" : Yojson.Safe.t option);
    ignore (S.read_ipc "k" : Yojson.Safe.t option);
    (* tripped now *)
    Alcotest.(check int) "fired on trip" 1 !trips;
    ignore (S.read_ipc "k" : Yojson.Safe.t option);
    ignore (S.read_ipc "k" : Yojson.Safe.t option);
    Alcotest.(check int) "does not re-fire after trip" 1 !trips)

let test_all_fresh_never_trips () =
  let trips = ref 0 in
  let classify _ = S.Fresh (`String "ok") in
  S.with_circuit_breaker ~max_consecutive:2 ~classify ~on_trip:(fun () -> Int.incr trips) (fun () ->
    List.iter (List.range 0 10) ~f:(fun _ ->
      Alcotest.(check bool) "fresh -> Some" true (Option.is_some (S.read_ipc "k"))));
  Alcotest.(check int) "no trip" 0 !trips

let test_classify_mtime_missing () =
  let f = S.classify_mtime ~now:1000.0 ~max_age_s:60.0 ~path_of:(fun k -> "/nonexistent/" ^ k) in
  match f "x" with
  | S.Missing -> ()
  | _ -> Alcotest.fail "missing file should classify as Missing"

let () =
  Alcotest.run
    "staleness"
    [ ( "circuit_breaker"
      , [ Alcotest.test_case "trips_after_n" `Quick test_trips_after_n
        ; Alcotest.test_case "fresh_resets" `Quick test_fresh_resets_the_run
        ; Alcotest.test_case "after_trip_all_none" `Quick test_after_trip_all_none_and_fires_once
        ; Alcotest.test_case "all_fresh_never_trips" `Quick test_all_fresh_never_trips
        ; Alcotest.test_case "classify_mtime_missing" `Quick test_classify_mtime_missing
        ] )
    ]
