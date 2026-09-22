(** Unit tests for the pure quant-kernel request handlers (ADR-007 A2).

    Exercises [Sibyl_kernel.Handlers.dispatch] directly — no process spawn. The
    end-to-end `serve` transport (stdio loop, restart-on-crash) is covered by
    the Python integration test tests/unit/trading/hedging/test_dx_kernel.py. *)

open! Core

let dispatch = Sibyl_kernel.Handlers.dispatch
let num j = Yojson.Safe.Util.to_number j
let member k j = Yojson.Safe.Util.member k j

let net_json =
  Yojson.Safe.from_string
    {|{"weights":{"layers":[{"weights":[[1.0,-2.0],[0.5,0.5],[-1.0,0.0]],"biases":[0.1,-0.2,0.3],"activation":"relu"},{"weights":[[0.7,-0.4,1.2]],"biases":[0.05],"activation":"tanh"}]},"inputs":[[0.5,-0.3]]}|}

let test_ping () =
  match dispatch "ping" (`Assoc []) with
  | Error e -> Alcotest.failf "ping failed: %s" e
  | Ok r ->
    Alcotest.(check bool) "pong" true (Yojson.Safe.Util.to_bool (member "pong" r));
    let methods = Yojson.Safe.Util.to_list (member "methods" r) in
    Alcotest.(check bool)
      "advertises nn.forward"
      true
      (List.exists methods ~f:(fun m ->
         String.equal (Yojson.Safe.Util.to_string m) "nn.forward"))

let test_nn_forward_matches_golden () =
  match dispatch "nn.forward" net_json with
  | Error e -> Alcotest.failf "nn.forward failed: %s" e
  | Ok r ->
    let out =
      member "outputs" r
      |> Yojson.Safe.Util.to_list
      |> List.hd_exn
      |> Yojson.Safe.Util.to_list
      |> List.hd_exn
      |> num
    in
    (* Same value the A0 golden fixture / one-shot path produce. *)
    Alcotest.(check (float 1e-12)) "matches golden" 0.7113937318189626 out

let bs_params =
  `Assoc
    [ "spot", `Float 100.0
    ; "strike", `Float 100.0
    ; "vol", `Float 0.3
    ; "tte_days", `Float 30.0
    ; "rate", `Float 0.05
    ]

let test_price_bs () =
  match dispatch "price.bs" bs_params with
  | Error e -> Alcotest.failf "price.bs failed: %s" e
  | Ok r ->
    let price = num (member "price" r) in
    Alcotest.(check bool) "ATM 30d price sane" true Float.(price > 3.0 && price < 4.5);
    Alcotest.(check bool)
      "delta present"
      true
      (match member "delta" r with `Float _ -> true | _ -> false)

let test_iv_roundtrip () =
  (* Price an ATM call, then invert it — should recover ~0.30. *)
  match dispatch "price.bs" bs_params with
  | Error e -> Alcotest.failf "price.bs failed: %s" e
  | Ok pr ->
    let price = num (member "price" pr) in
    let iv_req =
      `Assoc
        [ "spot", `Float 100.0
        ; "strike", `Float 100.0
        ; "price", `Float price
        ; "tte_days", `Float 30.0
        ; "rate", `Float 0.05
        ]
    in
    (match dispatch "iv.bs" iv_req with
     | Error e -> Alcotest.failf "iv.bs failed: %s" e
     | Ok r -> Alcotest.(check (float 1e-3)) "recovers vol" 0.30 (num (member "iv" r)))

let test_heston () =
  let p =
    `Assoc
      [ "spot", `Float 100.0
      ; "strike", `Float 100.0
      ; "v0", `Float 0.04
      ; "kappa", `Float 1.5
      ; "theta", `Float 0.04
      ; "sigma", `Float 0.3
      ; "rho", `Float (-0.6)
      ; "tte_days", `Float 90.0
      ]
  in
  match dispatch "price.heston" p with
  | Error e -> Alcotest.failf "price.heston failed: %s" e
  | Ok r -> Alcotest.(check bool) "heston price positive" true Float.(num (member "price" r) > 0.0)

let test_iv_heston () =
  let p =
    `Assoc
      [ "spot", `Float 100.0; "strike", `Float 100.0; "v0", `Float 0.04
      ; "kappa", `Float 1.5; "theta", `Float 0.04; "sigma", `Float 0.3
      ; "rho", `Float (-0.6); "tte_days", `Float 90.0 ]
  in
  match dispatch "iv.heston" p with
  | Error e -> Alcotest.failf "iv.heston failed: %s" e
  | Ok r ->
    (* ATM-ish Heston IV ≈ √v0 = 0.20 *)
    Alcotest.(check (float 0.03)) "iv near sqrt(v0)" 0.20 (num (member "iv" r))

let test_sabr_iv () =
  let p =
    `Assoc
      [ "alpha", `Float 0.20; "rho", `Float (-0.3); "nu", `Float 0.40
      ; "forward", `Float 100.0; "strike", `Float 110.0; "tte_days", `Float 90.0 ]
  in
  match dispatch "iv.sabr" p with
  | Error e -> Alcotest.failf "iv.sabr failed: %s" e
  | Ok r ->
    (* Post-fix: 10%-OTM IV is a SANE perturbation of alpha (~0.196), not ~5×. *)
    Alcotest.(check bool) "iv.sabr OTM sane" true Float.(num (member "iv" r) > 0.15 && num (member "iv" r) < 0.25)

let test_sabr_price () =
  let p =
    `Assoc
      [ "alpha", `Float 0.25; "rho", `Float (-0.2); "nu", `Float 0.30
      ; "spot", `Float 100.0; "strike", `Float 100.0; "tte_days", `Float 90.0; "rate", `Float 0.05 ]
  in
  match dispatch "price.sabr" p with
  | Error e -> Alcotest.failf "price.sabr failed: %s" e
  | Ok r -> Alcotest.(check bool) "sabr price positive" true Float.(num (member "price" r) > 0.0)

let svi_params =
  `Assoc
    [ "a", `Float 0.04
    ; "b", `Float 0.10
    ; "rho", `Float (-0.20)
    ; "m", `Float 0.0
    ; "sigma", `Float 0.30
    ; "log_moneyness", `Float 0.0
    ]

let test_svi_total_variance () =
  match dispatch "svi.total_variance" svi_params with
  | Error e -> Alcotest.failf "svi.total_variance failed: %s" e
  | Ok r ->
    (* ATM (k=m=0): w = a + b*sigma = 0.04 + 0.10*0.30 = 0.07 (exact). *)
    Alcotest.(check (float 1e-12)) "ATM total variance" 0.07 (num (member "total_variance" r))

let test_svi_iv () =
  let p =
    `Assoc
      [ "a", `Float 0.04
      ; "b", `Float 0.10
      ; "rho", `Float (-0.20)
      ; "m", `Float 0.0
      ; "sigma", `Float 0.30
      ; "log_moneyness", `Float 0.0
      ; "tte_years", `Float 0.25
      ]
  in
  match dispatch "svi.iv" p with
  | Error e -> Alcotest.failf "svi.iv failed: %s" e
  | Ok r ->
    (* iv = sqrt(0.07 / 0.25) = sqrt(0.28). *)
    Alcotest.(check (float 1e-12)) "ATM iv" (Float.sqrt 0.28) (num (member "iv" r))

let test_svi_iv_rejects_nonpositive_tte () =
  let p =
    `Assoc
      [ "a", `Float 0.04; "b", `Float 0.10; "rho", `Float (-0.20); "m", `Float 0.0
      ; "sigma", `Float 0.30; "log_moneyness", `Float 0.0; "tte_years", `Float 0.0 ]
  in
  match dispatch "svi.iv" p with
  | Ok _ -> Alcotest.fail "tte=0 should error"
  | Error _ -> ()

let test_american () =
  let p =
    `Assoc
      [ "spot", `Float 100.0; "strike", `Float 100.0; "vol", `Float 0.3
      ; "tte_days", `Float 90.0; "rate", `Float 0.05 ]
  in
  match dispatch "price.american" p with
  | Error e -> Alcotest.failf "price.american failed: %s" e
  | Ok r ->
    let am = num (member "american_price" r) in
    let eu = num (member "european_price" r) in
    Alcotest.(check bool) "american >= european > 0" true Float.(am >= eu && eu > 0.0);
    ignore (Yojson.Safe.to_string ~std:true r : string);
    Alcotest.(check bool) "unavailable boundary is JSON null" true
      (match member "critical_price" r with `Null -> true | _ -> false)

let test_bates () =
  let p =
    `Assoc
      [ "spot", `Float 100.0; "strike", `Float 100.0; "v0", `Float 0.04
      ; "kappa", `Float 1.5; "theta", `Float 0.04; "sigma", `Float 0.3
      ; "rho", `Float (-0.6); "intensity", `Float 0.5; "jump_mean", `Float (-0.10)
      ; "jump_vol", `Float 0.15; "tte_days", `Float 90.0; "rate", `Float 0.05 ]
  in
  match dispatch "price.bates" p with
  | Error e -> Alcotest.failf "price.bates failed: %s" e
  | Ok r -> Alcotest.(check bool) "bates price positive" true Float.(num (member "price" r) > 0.0)

let test_rough_heston () =
  let p =
    `Assoc
      [ "spot", `Float 100.0; "strike", `Float 100.0; "v0", `Float 0.04
      ; "kappa", `Float 1.5; "theta", `Float 0.04; "sigma", `Float 0.3
      ; "rho", `Float (-0.6); "h", `Float 0.10; "tte_days", `Float 90.0; "rate", `Float 0.05 ]
  in
  match dispatch "price.rough_heston" p with
  | Error e -> Alcotest.failf "price.rough_heston failed: %s" e
  | Ok r ->
    Alcotest.(check bool) "rough_heston price positive" true Float.(num (member "price" r) > 0.0)

let test_unknown_method () =
  match dispatch "bogus.method" (`Assoc []) with
  | Ok _ -> Alcotest.fail "unknown method should error"
  | Error e ->
    Alcotest.(check bool) "mentions unknown" true (String.is_substring e ~substring:"unknown method")

let test_missing_field () =
  match dispatch "price.bs" (`Assoc [ "strike", `Float 100.0 ]) with
  | Ok _ -> Alcotest.fail "missing spot should error"
  | Error e -> Alcotest.(check bool) "mentions spot" true (String.is_substring e ~substring:"spot")

let () =
  Alcotest.run
    "kernel_handlers"
    [ ( "dispatch"
      , [ Alcotest.test_case "ping" `Quick test_ping
        ; Alcotest.test_case "nn_forward_matches_golden" `Quick test_nn_forward_matches_golden
        ; Alcotest.test_case "price_bs" `Quick test_price_bs
        ; Alcotest.test_case "iv_roundtrip" `Quick test_iv_roundtrip
        ; Alcotest.test_case "heston" `Quick test_heston
        ; Alcotest.test_case "iv_heston" `Quick test_iv_heston
        ; Alcotest.test_case "sabr_iv" `Quick test_sabr_iv
        ; Alcotest.test_case "sabr_price" `Quick test_sabr_price
        ; Alcotest.test_case "svi_total_variance" `Quick test_svi_total_variance
        ; Alcotest.test_case "svi_iv" `Quick test_svi_iv
        ; Alcotest.test_case "svi_iv_rejects_nonpositive_tte" `Quick test_svi_iv_rejects_nonpositive_tte
        ; Alcotest.test_case "american" `Quick test_american
        ; Alcotest.test_case "bates" `Quick test_bates
        ; Alcotest.test_case "rough_heston" `Quick test_rough_heston
        ; Alcotest.test_case "unknown_method" `Quick test_unknown_method
        ; Alcotest.test_case "missing_field" `Quick test_missing_field
        ] )
    ]
