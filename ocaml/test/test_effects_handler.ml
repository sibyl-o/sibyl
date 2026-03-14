(** Tests for the functor-based effects handler system. *)

open! Core
open Sibyl_effects.Effects_handler

(* ── Retry tests ───────────────────────────────────────────────── *)

let test_retry_succeeds_first_attempt () =
  let calls = ref 0 in
  let result =
    Retry.with_retry ~max_attempts:3 (fun () ->
      Int.incr calls;
      Ok 42)
  in
  Alcotest.(check (result int string)) "ok 42" (Ok 42) result;
  Alcotest.(check int) "called once" 1 !calls

let test_retry_succeeds_after_failures () =
  let calls = ref 0 in
  let result =
    Retry.with_retry ~max_attempts:3 (fun () ->
      Int.incr calls;
      if !calls < 3 then Error "not yet" else Ok 99)
  in
  Alcotest.(check (result int string)) "ok 99" (Ok 99) result;
  Alcotest.(check int) "called 3 times" 3 !calls

let test_retry_fails_after_max_attempts () =
  let calls = ref 0 in
  let result =
    Retry.with_retry ~max_attempts:2 (fun () ->
      Int.incr calls;
      Error "boom")
  in
  (match result with
   | Error msg ->
     Alcotest.(check bool) "contains 'failed'" true
       (String.is_substring msg ~substring:"failed after 2 attempts");
     Alcotest.(check bool) "contains last error" true
       (String.is_substring msg ~substring:"boom")
   | Ok _ -> Alcotest.fail "expected error");
  Alcotest.(check int) "called twice" 2 !calls

let test_retry_max_one () =
  let result =
    Retry.with_retry ~max_attempts:1 (fun () -> Error "single fail")
  in
  (match result with
   | Error _ -> ()
   | Ok _ -> Alcotest.fail "expected error")

let test_retry_zero_attempts () =
  let result =
    Retry.with_retry ~max_attempts:0 (fun () -> Ok "unreachable")
  in
  (match result with
   | Error msg ->
     Alcotest.(check bool) "no attempts" true
       (String.is_substring msg ~substring:"0 attempts")
   | Ok _ -> Alcotest.fail "expected error with 0 attempts")

(* ── DryRun tests ──────────────────────────────────────────────── *)

let test_dryrun_records_entries () =
  let ctx = DryRun.create () in
  DryRun.record ctx "order" "BUY BTC 1.0 @ 50000";
  DryRun.record ctx "order" "SELL ETH 5.0 @ 3200";
  let entries = DryRun.entries ctx in
  Alcotest.(check int) "2 entries" 2 (List.length entries);
  let first = List.hd_exn entries in
  Alcotest.(check string) "action" "order" first.action;
  Alcotest.(check string) "details" "BUY BTC 1.0 @ 50000" first.details;
  Alcotest.(check bool) "timestamp > 0" true (Float.( > ) first.timestamp 0.0)

let test_dryrun_empty () =
  let ctx = DryRun.create () in
  Alcotest.(check int) "no entries" 0 (List.length (DryRun.entries ctx))

let test_dryrun_run_captures () =
  let entries, result =
    DryRun.run (fun ctx ->
      DryRun.record ctx "check" "risk gate";
      DryRun.record ctx "execute" "place order";
      42)
  in
  Alcotest.(check int) "result" 42 result;
  Alcotest.(check int) "2 entries" 2 (List.length entries);
  let actions = List.map entries ~f:(fun e -> e.action) in
  Alcotest.(check (list string)) "actions" ["check"; "execute"] actions

let test_dryrun_preserves_order () =
  let ctx = DryRun.create () in
  List.iter ["a"; "b"; "c"; "d"] ~f:(fun s ->
    DryRun.record ctx "step" s);
  let details = List.map (DryRun.entries ctx) ~f:(fun e -> e.details) in
  Alcotest.(check (list string)) "order" ["a"; "b"; "c"; "d"] details

(* ── Compose tests ─────────────────────────────────────────────── *)

let test_pipe_two () =
  let add1 x = x + 1 in
  let double x = x * 2 in
  let f = Compose.pipe add1 double in
  Alcotest.(check int) "pipe (1+1)*2=4" 4 (f 1);
  Alcotest.(check int) "pipe (5+1)*2=12" 12 (f 5)

let test_compose_empty_is_identity () =
  let f = Compose.compose_handlers [] in
  Alcotest.(check int) "identity 7" 7 (f 7);
  Alcotest.(check int) "identity 0" 0 (f 0)

let test_compose_single () =
  let f = Compose.compose_handlers [(fun x -> x + 10)] in
  Alcotest.(check int) "add 10" 15 (f 5)

let test_compose_multiple () =
  let f =
    Compose.compose_handlers
      [ (fun x -> x + 1)
      ; (fun x -> x * 3)
      ; (fun x -> x - 2)
      ]
  in
  (* (0+1)*3-2 = 1 *)
  Alcotest.(check int) "compose" 1 (f 0);
  (* (10+1)*3-2 = 31 *)
  Alcotest.(check int) "compose 10" 31 (f 10)

(* ── LogEffect tests ───────────────────────────────────────────── *)

let test_log_effect_name () =
  Alcotest.(check string) "name" "log" LogEffect.name

let test_dryrun_log_handler () =
  let ctx = DryRun.create () in
  DryRunLogHandler.handle ctx "test message";
  let entries = DryRun.entries ctx in
  Alcotest.(check int) "1 entry" 1 (List.length entries);
  let e = List.hd_exn entries in
  Alcotest.(check string) "action" "log" e.action;
  Alcotest.(check string) "details" "test message" e.details

(* ── PriceEffect tests ─────────────────────────────────────────── *)

let test_price_effect_name () =
  Alcotest.(check string) "name" "price" PriceEffect.name

let test_static_price_handler_found () =
  let prices = [("BTC", 50000.0); ("ETH", 3200.0)] in
  let p = StaticPriceHandler.handle prices "BTC" in
  Alcotest.(check (float 0.01)) "BTC price" 50000.0 p

let test_static_price_handler_missing () =
  let prices = [("BTC", 50000.0)] in
  let p = StaticPriceHandler.handle prices "DOGE" in
  Alcotest.(check (float 0.01)) "missing -> 0.0" 0.0 p

(* ── RiskEffect tests ──────────────────────────────────────────── *)

let test_risk_effect_name () =
  Alcotest.(check string) "name" "risk" RiskEffect.name

let test_risk_check_valid () =
  let ctx : risk_limit_config = { max_size = 100.0 } in
  let ok =
    SimpleLimitRiskHandler.handle ctx
      (RiskEffect.check ~symbol:"BTC" ~size:50.0 ~price:50000.0)
  in
  Alcotest.(check bool) "within limits" true ok

let test_risk_check_exceeds_size () =
  let ctx : risk_limit_config = { max_size = 10.0 } in
  let ok =
    SimpleLimitRiskHandler.handle ctx
      (RiskEffect.check ~symbol:"BTC" ~size:20.0 ~price:50000.0)
  in
  Alcotest.(check bool) "over limit" false ok

let test_risk_check_zero_price () =
  let ctx : risk_limit_config = { max_size = 100.0 } in
  let ok =
    SimpleLimitRiskHandler.handle ctx
      (RiskEffect.check ~symbol:"BTC" ~size:5.0 ~price:0.0)
  in
  Alcotest.(check bool) "zero price rejected" false ok

let test_risk_check_negative_price () =
  let ctx : risk_limit_config = { max_size = 100.0 } in
  let ok =
    SimpleLimitRiskHandler.handle ctx
      (RiskEffect.check ~symbol:"BTC" ~size:5.0 ~price:(-1.0))
  in
  Alcotest.(check bool) "negative price rejected" false ok

let test_risk_check_exact_limit () =
  let ctx : risk_limit_config = { max_size = 50.0 } in
  let ok =
    SimpleLimitRiskHandler.handle ctx
      (RiskEffect.check ~symbol:"ETH" ~size:50.0 ~price:3200.0)
  in
  Alcotest.(check bool) "exact limit passes" true ok

(* ── Pipeline tests ────────────────────────────────────────────── *)

let test_pipeline_empty () =
  let entries, result = run_pipeline [] 42 in
  Alcotest.(check int) "unchanged" 42 result;
  Alcotest.(check int) "no entries" 0 (List.length entries)

let test_pipeline_multi_step () =
  let steps =
    [ { step_name = "validate"
      ; run = (fun ctx x ->
          DryRun.record ctx "validate" (sprintf "checking %d" x);
          x)
      }
    ; { step_name = "transform"
      ; run = (fun ctx x ->
          let y = x * 2 in
          DryRun.record ctx "transform" (sprintf "%d -> %d" x y);
          y)
      }
    ]
  in
  let entries, result = run_pipeline steps 10 in
  Alcotest.(check int) "10*2=20" 20 result;
  (* 2 pipeline "entering" entries + 2 user entries = 4 *)
  Alcotest.(check int) "4 entries" 4 (List.length entries)

(* ── Runner ────────────────────────────────────────────────────── *)

let () =
  Alcotest.run
    "effects_handler"
    [ ( "retry"
      , [ Alcotest.test_case "succeeds first" `Quick
            test_retry_succeeds_first_attempt
        ; Alcotest.test_case "succeeds after failures" `Quick
            test_retry_succeeds_after_failures
        ; Alcotest.test_case "fails after max" `Quick
            test_retry_fails_after_max_attempts
        ; Alcotest.test_case "max one" `Quick test_retry_max_one
        ; Alcotest.test_case "zero attempts" `Quick
            test_retry_zero_attempts
        ] )
    ; ( "dryrun"
      , [ Alcotest.test_case "records entries" `Quick
            test_dryrun_records_entries
        ; Alcotest.test_case "empty" `Quick test_dryrun_empty
        ; Alcotest.test_case "run captures" `Quick
            test_dryrun_run_captures
        ; Alcotest.test_case "preserves order" `Quick
            test_dryrun_preserves_order
        ] )
    ; ( "compose"
      , [ Alcotest.test_case "pipe two" `Quick test_pipe_two
        ; Alcotest.test_case "empty = identity" `Quick
            test_compose_empty_is_identity
        ; Alcotest.test_case "single handler" `Quick test_compose_single
        ; Alcotest.test_case "multiple handlers" `Quick
            test_compose_multiple
        ] )
    ; ( "log_effect"
      , [ Alcotest.test_case "name" `Quick test_log_effect_name
        ; Alcotest.test_case "dryrun handler" `Quick
            test_dryrun_log_handler
        ] )
    ; ( "price_effect"
      , [ Alcotest.test_case "name" `Quick test_price_effect_name
        ; Alcotest.test_case "found" `Quick test_static_price_handler_found
        ; Alcotest.test_case "missing" `Quick
            test_static_price_handler_missing
        ] )
    ; ( "risk_effect"
      , [ Alcotest.test_case "name" `Quick test_risk_effect_name
        ; Alcotest.test_case "valid" `Quick test_risk_check_valid
        ; Alcotest.test_case "exceeds size" `Quick
            test_risk_check_exceeds_size
        ; Alcotest.test_case "zero price" `Quick test_risk_check_zero_price
        ; Alcotest.test_case "negative price" `Quick
            test_risk_check_negative_price
        ; Alcotest.test_case "exact limit" `Quick
            test_risk_check_exact_limit
        ] )
    ; ( "pipeline"
      , [ Alcotest.test_case "empty" `Quick test_pipeline_empty
        ; Alcotest.test_case "multi step" `Quick test_pipeline_multi_step
        ] )
    ]
