(** Tests for {!Sibyl_trading.Surface_state} — the Incremental live-risk cache.

    The load-bearing property is *selective recompute*: ticking one underlying
    refits exactly that underlying's SVI surface, not the whole book. We assert
    this directly via the recompute counter (the same node-count check the PoC
    used), plus that an untouched book refits nothing and that a tick is
    reflected in the read-back surface. *)

open! Core
module SS = Sibyl_trading.Surface_state
module M = Sibyl_ipc.Message
module LS = Sibyl_trading.Live_surface

let mk_contract ~underlying ~strike ~ct : M.options_chain_contract =
  { occ_symbol = sprintf "%s-%d-%s" underlying (Int.of_float (strike *. 100.0)) ct
  ; underlying
  ; strike
  ; expiry = "2026-09-18"
  ; contract_type = ct
  ; bid = 1.0
  ; ask = 1.2
  ; last = 1.1
  ; volume = 10
  ; oi = 100
  ; iv = 0.25
  ; delta = 0.5
  ; gamma = 0.01
  ; theta = -0.01
  ; vega = 0.10
  }

(* A small but well-formed chain (5 strikes x call/put) per underlying. The fit
   need not succeed for the recompute-count test — we count node executions, not
   successful calibrations — but a plausible chain keeps the test realistic. *)
let mk_chain underlying ~spot : M.options_chain_contract list =
  List.concat_map [ 0.90; 0.95; 1.00; 1.05; 1.10 ] ~f:(fun m ->
    let strike = spot *. m in
    [ mk_contract ~underlying ~strike ~ct:"call"; mk_contract ~underlying ~strike ~ct:"put" ])

let underlyings = [ "AAA"; "BBB"; "CCC"; "DDD"; "EEE" ]

let seed_book () : SS.t =
  let t = SS.create () in
  List.iter underlyings ~f:(fun u -> SS.set t ~underlying:u ~spot:100.0 ~contracts:(mk_chain u ~spot:100.0));
  SS.stabilize t;
  t

(* The headline invariant: one tick => exactly one surface refit. *)
let test_one_tick_one_refit () =
  let t = seed_book () in
  let cold = SS.recomputes t in
  Alcotest.(check int) "cold stabilize refits every underlying" (List.length underlyings) cold;
  SS.set t ~underlying:"CCC" ~spot:101.0 ~contracts:(mk_chain "CCC" ~spot:100.0);
  SS.stabilize t;
  Alcotest.(check int) "one tick => exactly one surface refit" 1 (SS.recomputes t - cold)

(* No inputs changed => Incremental refits nothing. *)
let test_untouched_not_refit () =
  let t = seed_book () in
  let cold = SS.recomputes t in
  SS.stabilize t;
  Alcotest.(check int) "no-op stabilize => zero refits" cold (SS.recomputes t)

(* Ticking many underlyings at once refits exactly that many, not all. *)
let test_partial_book_tick () =
  let t = seed_book () in
  let cold = SS.recomputes t in
  List.iter [ "AAA"; "DDD" ] ~f:(fun u ->
    SS.set t ~underlying:u ~spot:102.0 ~contracts:(mk_chain u ~spot:100.0));
  SS.stabilize t;
  Alcotest.(check int) "two ticks => exactly two refits" 2 (SS.recomputes t - cold)

(* The read-back surface reflects the latest tick. *)
let test_surface_reflects_tick () =
  let t = SS.create () in
  SS.set t ~underlying:"AAA" ~spot:100.0 ~contracts:(mk_chain "AAA" ~spot:100.0);
  SS.stabilize t;
  let s0 = SS.surface t ~underlying:"AAA" |> Option.value_exn in
  Alcotest.(check (float 1e-9)) "surface spot = set spot" 100.0 s0.LS.spot;
  SS.set t ~underlying:"AAA" ~spot:123.0 ~contracts:(mk_chain "AAA" ~spot:100.0);
  SS.stabilize t;
  let s1 = SS.surface t ~underlying:"AAA" |> Option.value_exn in
  Alcotest.(check (float 1e-9)) "surface spot reflects tick" 123.0 s1.LS.spot

let test_unknown_underlying_is_none () =
  let t = seed_book () in
  Alcotest.(check bool) "unset underlying => None" true
    (Option.is_none (SS.surface t ~underlying:"ZZZ"));
  Alcotest.(check int) "book has all underlyings" (List.length underlyings) (SS.n_underlyings t)

(* ── RPC layer (Phase B: surface.* over the warm kernel) ── *)

let contracts_json u ~spot =
  `List (List.map (mk_chain u ~spot) ~f:M.yojson_of_options_chain_contract)

let unwrap = function
  | Ok x -> x
  | Error e -> Alcotest.failf "rpc unexpected error: %s" e

let int_field j k = Yojson.Safe.Util.(member k j |> to_int)
let num_field j k = Yojson.Safe.Util.(member k j |> to_number)

let test_rpc_set_stabilize_get () =
  let t = SS.create () in
  let set u s =
    unwrap
      (SS.handle_rpc t "surface.set"
         (`Assoc
           [ "underlying", `String u; "spot", `Float s; "contracts", contracts_json u ~spot:s ]))
  in
  let _ = set "AAA" 100.0 in
  let _ = set "BBB" 100.0 in
  let stab1 = unwrap (SS.handle_rpc t "surface.stabilize" (`Assoc [])) in
  Alcotest.(check int) "cold => 2 refits" 2 (int_field stab1 "recomputes");
  Alcotest.(check int) "2 underlyings" 2 (int_field stab1 "n_underlyings");
  let _ = set "AAA" 105.0 in
  let stab2 = unwrap (SS.handle_rpc t "surface.stabilize" (`Assoc [])) in
  Alcotest.(check int) "one tick => +1 refit" 3 (int_field stab2 "recomputes");
  let g = unwrap (SS.handle_rpc t "surface.get" (`Assoc [ "underlying", `String "AAA" ])) in
  Alcotest.(check (float 1e-9)) "get reflects tick" 105.0 (num_field g "spot")

let test_rpc_errors () =
  let t = SS.create () in
  Alcotest.(check bool) "unknown method errors" true
    (Result.is_error (SS.handle_rpc t "surface.bogus" (`Assoc [])));
  Alcotest.(check bool) "get unknown underlying errors" true
    (Result.is_error (SS.handle_rpc t "surface.get" (`Assoc [ "underlying", `String "ZZZ" ])));
  Alcotest.(check bool) "set missing spot errors" true
    (Result.is_error
       (SS.handle_rpc t "surface.set" (`Assoc [ "underlying", `String "AAA"; "contracts", `List [] ])))

let () =
  Alcotest.run "Surface_state (Incremental live risk)"
    [ ( "selective_recompute"
      , [ Alcotest.test_case "one_tick_one_refit" `Quick test_one_tick_one_refit
        ; Alcotest.test_case "untouched_not_refit" `Quick test_untouched_not_refit
        ; Alcotest.test_case "partial_book_tick" `Quick test_partial_book_tick
        ] )
    ; ( "correctness"
      , [ Alcotest.test_case "surface_reflects_tick" `Quick test_surface_reflects_tick
        ; Alcotest.test_case "unknown_underlying_is_none" `Quick test_unknown_underlying_is_none
        ] )
    ; ( "rpc"
      , [ Alcotest.test_case "set_stabilize_get" `Quick test_rpc_set_stabilize_get
        ; Alcotest.test_case "errors" `Quick test_rpc_errors
        ] )
    ]
