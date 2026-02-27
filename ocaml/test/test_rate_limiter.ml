(** Tests for token bucket rate limiter. *)

open! Core
open! Async

let run_async f = Thread_safe.block_on_async_exn f

let float_check = Alcotest.(float 0.5)

(* ── Test 1: create_defaults ─────────────── *)

let test_create_defaults () =
  let rl = Sibyl_exchange.Rate_limiter.create () in
  let m = Sibyl_exchange.Rate_limiter.matching_tokens rl in
  let nm = Sibyl_exchange.Rate_limiter.non_matching_tokens rl in
  (* Should be at max capacity (4.0 and 15.0 respectively, give or take refill) *)
  Alcotest.(check (float 1.0)) "matching ~4" 4.0 m;
  Alcotest.(check (float 2.0)) "non_matching ~15" 15.0 nm

(* ── Test 2: acquire_immediate ───────────── *)

let test_acquire_immediate () =
  run_async (fun () ->
    let rl = Sibyl_exchange.Rate_limiter.create () in
    (* First acquire should succeed immediately *)
    let%bind () = Sibyl_exchange.Rate_limiter.acquire_matching rl in
    let%bind () = Sibyl_exchange.Rate_limiter.acquire_non_matching rl in
    return ())

(* ── Test 3: tokens_decrement ────────────── *)

let test_tokens_decrement () =
  run_async (fun () ->
    let rl = Sibyl_exchange.Rate_limiter.create () in
    let before = Sibyl_exchange.Rate_limiter.matching_tokens rl in
    let%bind () = Sibyl_exchange.Rate_limiter.acquire_matching rl in
    let after = Sibyl_exchange.Rate_limiter.matching_tokens rl in
    (* After acquire, tokens should be ~1.0 less (modulo tiny refill) *)
    Alcotest.(check float_check) "decremented ~1" (before -. 1.0) after;
    return ())

(* ── Test 4: refill_over_time ────────────── *)

let test_refill_over_time () =
  run_async (fun () ->
    let rl = Sibyl_exchange.Rate_limiter.create ~matching_rate:10.0 () in
    (* Drain all tokens *)
    let%bind () =
      Deferred.List.iter ~how:`Sequential (List.init 10 ~f:Fn.id) ~f:(fun _ ->
        Sibyl_exchange.Rate_limiter.acquire_matching rl)
    in
    let after_drain = Sibyl_exchange.Rate_limiter.matching_tokens rl in
    Alcotest.(check (float 1.0)) "near 0 after drain" 0.0 after_drain;
    (* Wait a bit for refill *)
    let%bind () = after (Time_float.Span.of_sec 0.2) in
    let after_wait = Sibyl_exchange.Rate_limiter.matching_tokens rl in
    (* Should have refilled ~2.0 tokens (10/s * 0.2s) *)
    Alcotest.(check bool) "refilled > 0" true Float.(after_wait > 0.0);
    return ())

(* ── Test 5: custom_rates ────────────────── *)

let test_custom_rates () =
  let rl = Sibyl_exchange.Rate_limiter.create ~matching_rate:2.0 ~non_matching_rate:8.0 () in
  let m = Sibyl_exchange.Rate_limiter.matching_tokens rl in
  let nm = Sibyl_exchange.Rate_limiter.non_matching_tokens rl in
  Alcotest.(check float_check) "custom matching" 2.0 m;
  Alcotest.(check float_check) "custom non_matching" 8.0 nm

(* ── Runner ────────────────────────────────── *)

let () =
  Alcotest.run
    "rate_limiter"
    [ ( "create"
      , [ Alcotest.test_case "defaults" `Quick test_create_defaults
        ; Alcotest.test_case "custom_rates" `Quick test_custom_rates
        ] )
    ; ( "acquire"
      , [ Alcotest.test_case "immediate" `Quick test_acquire_immediate
        ; Alcotest.test_case "decrement" `Quick test_tokens_decrement
        ; Alcotest.test_case "refill" `Quick test_refill_over_time
        ] )
    ]
