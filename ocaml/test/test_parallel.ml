(** Tests for the multicore parallel-map helper (domainslib) — roadmap D3. *)

open! Core
module P = Sibyl_trading.Parallel

let test_sequential_equals_list_map () =
  Alcotest.(check (list int))
    "num_domains=1 == List.map"
    [ 1; 4; 9; 16; 25 ]
    (P.map ~num_domains:1 ~f:(fun x -> x * x) [ 1; 2; 3; 4; 5 ])

let test_parallel_preserves_order () =
  let xs = List.range 0 200 in
  Alcotest.(check (list int))
    "parallel preserves input order"
    (List.map xs ~f:(fun x -> (x * 3) + 1))
    (P.map ~num_domains:4 ~f:(fun x -> (x * 3) + 1) xs)

let test_empty () =
  Alcotest.(check (list int)) "empty" [] (P.map ~num_domains:4 ~f:Fn.id [])

let test_single () =
  Alcotest.(check (list int)) "single" [ 7 ] (P.map ~num_domains:4 ~f:Fn.id [ 7 ])

let test_default_is_sequential () =
  (* No num_domains → defaults to SIBYL_DX_CALIB_DOMAINS (unset → 1) → still correct. *)
  Alcotest.(check (list int)) "default" [ 2; 4; 6 ] (P.map ~f:(fun x -> x * 2) [ 1; 2; 3 ])

let () =
  Alcotest.run
    "parallel"
    [ ( "map"
      , [ Alcotest.test_case "sequential_equals_list_map" `Quick test_sequential_equals_list_map
        ; Alcotest.test_case "parallel_preserves_order" `Quick test_parallel_preserves_order
        ; Alcotest.test_case "empty" `Quick test_empty
        ; Alcotest.test_case "single" `Quick test_single
        ; Alcotest.test_case "default_is_sequential" `Quick test_default_is_sequential
        ] )
    ]
