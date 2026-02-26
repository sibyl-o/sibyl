(** Tests for EXCHANGE module type compliance.
    Verifies that all exchange modules satisfy the EXCHANGE signature. *)

open! Core
open! Async

let run_async f = Thread_safe.block_on_async_exn f

(** Helper: verify any EXCHANGE module can connect (even if it returns Error). *)
let test_module_connect (type c)
    (module E : Sibyl_exchange.Exchange_intf.EXCHANGE with type connection = c)
    expected_ok name =
  run_async (fun () ->
    let%bind result = E.connect () in
    Alcotest.(check bool) name expected_ok (Result.is_ok result);
    return ())

(* ── Paper satisfies EXCHANGE ────────────────── *)

let test_paper_is_exchange () =
  test_module_connect (module Sibyl_exchange.Paper) true "paper connects"

(* ── CME stub returns Error ──────────────────── *)

let test_cme_is_exchange () =
  test_module_connect (module Sibyl_exchange.Cme) false "cme returns error"

(* ── IBKR stub returns Error ─────────────────── *)

let test_ibkr_is_exchange () =
  test_module_connect (module Sibyl_exchange.Ibkr) false "ibkr returns error"

(* ── Deribit stub returns Error ──────────────── *)

let test_deribit_is_exchange () =
  test_module_connect (module Sibyl_exchange.Deribit) false "deribit stub returns error"

(* ── Exchange IDs are correct ────────────────── *)

let test_exchange_ids () =
  let open Sibyl_contract.Instrument in
  Alcotest.(check bool) "paper is deribit"
    true (equal_exchange Sibyl_exchange.Paper.exchange_id Deribit);
  Alcotest.(check bool) "cme is cme"
    true (equal_exchange Sibyl_exchange.Cme.exchange_id CME);
  Alcotest.(check bool) "ibkr is ibkr"
    true (equal_exchange Sibyl_exchange.Ibkr.exchange_id IBKR);
  Alcotest.(check bool) "deribit is deribit"
    true (equal_exchange Sibyl_exchange.Deribit.exchange_id Deribit)

(* ── Runner ──────────────────────────────────── *)

let () =
  Alcotest.run
    "exchange_intf"
    [ ( "compliance"
      , [ Alcotest.test_case "paper" `Quick test_paper_is_exchange
        ; Alcotest.test_case "cme" `Quick test_cme_is_exchange
        ; Alcotest.test_case "ibkr" `Quick test_ibkr_is_exchange
        ; Alcotest.test_case "deribit" `Quick test_deribit_is_exchange
        ] )
    ; ( "identity"
      , [ Alcotest.test_case "exchange_ids" `Quick test_exchange_ids
        ] )
    ]
