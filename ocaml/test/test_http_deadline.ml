open! Core
open Async

let run f = Thread_safe.block_on_async_exn f

let test_times_out_on_hang () =
  run (fun () ->
    let%bind r =
      Sibyl_exchange.Http_deadline.with_deadline ~label:"test" ~timeout_s:0.05
        (fun () -> Deferred.never ())
    in
    Alcotest.(check bool) "hang -> Error timed out" true
      (match r with Error e -> String.is_substring e ~substring:"timed out" | Ok () -> false);
    return ())

let test_passes_ok_through () =
  run (fun () ->
    let%bind r =
      Sibyl_exchange.Http_deadline.with_deadline ~timeout_s:5.0 (fun () -> return (Ok 42))
    in
    Alcotest.(check bool) "fast Ok passes" true (match r with Ok 42 -> true | _ -> false);
    return ())

let test_passes_error_through () =
  run (fun () ->
    let%bind r =
      Sibyl_exchange.Http_deadline.with_deadline ~timeout_s:5.0
        (fun () -> return (Error "boom"))
    in
    Alcotest.(check bool) "fast Error passes verbatim" true
      (match r with Error "boom" -> true | _ -> false);
    return ())

let () =
  Alcotest.run "http_deadline"
    [ ( "deadline"
      , [ Alcotest.test_case "times_out_on_hang" `Quick test_times_out_on_hang
        ; Alcotest.test_case "passes_ok_through" `Quick test_passes_ok_through
        ; Alcotest.test_case "passes_error_through" `Quick test_passes_error_through
        ] ) ]
