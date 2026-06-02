(** Rough Heston reference vectors — OCaml side.

    Loads tests/shared_test_vectors/rough_heston_reference.json and verifies
    Sibyl_pricing.Rough_heston.price reproduces the frozen prices at the default
    n_steps=200. Rough Heston has NO Python twin → the golden is FROZEN from this
    engine (regression pin). Correctness is anchored separately by a closed-form
    limit in tests/unit/trading/hedging/test_rough_heston_parity.py (h→0.5
    approaches classical Heston, at the Adams-discretization tolerance ~3e-2).
    Never loosen the tolerance to hide drift (ADR-009). *)

open! Core

let vectors_path =
  let candidates =
    [ "../../../../tests/shared_test_vectors/rough_heston_reference.json"
    ; "../../../tests/shared_test_vectors/rough_heston_reference.json"
    ; "tests/shared_test_vectors/rough_heston_reference.json"
    ; "../tests/shared_test_vectors/rough_heston_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "rough_heston_reference.json not found in any candidate location"

let run_vector (vector : Yojson.Safe.t) (tolerances : Yojson.Safe.t) (idx : int) : unit =
  let open Yojson.Safe.Util in
  let inp = vector |> member "inputs" in
  let exp = vector |> member "expected" in
  let p : Sibyl_pricing.Rough_heston.params =
    { v0 = inp |> member "v0" |> to_number
    ; kappa = inp |> member "kappa" |> to_number
    ; theta = inp |> member "theta" |> to_number
    ; sigma = inp |> member "sigma" |> to_number
    ; rho = inp |> member "rho" |> to_number
    ; h = inp |> member "h" |> to_number
    }
  in
  let spot = inp |> member "spot" |> to_number in
  let strike = inp |> member "strike" |> to_number in
  let tte = (inp |> member "tte_days" |> to_number) /. 365.0 in
  let rate = inp |> member "rate" |> to_number in
  let option_type =
    if inp |> member "is_put" |> to_bool
    then Sibyl_contract.Instrument.Put
    else Sibyl_contract.Instrument.Call
  in
  match Sibyl_pricing.Rough_heston.price p ~spot ~strike ~tte ~rate ~option_type ~n_steps:200 () with
  | Some price ->
    let t = tolerances |> member "price" |> to_number in
    let expected = exp |> member "price" |> to_number in
    if Float.(Float.abs (price -. expected) > t)
    then Alcotest.failf "vector %d price: expected %.15f got %.15f (tol %.3g)" idx expected price t
  | None -> Alcotest.failf "vector %d: Rough_heston.price returned None" idx

let () =
  let spec = Yojson.Safe.from_string (In_channel.read_all vectors_path) in
  let open Yojson.Safe.Util in
  let tolerances = spec |> member "tolerances" in
  let vectors = spec |> member "vectors" |> to_list in
  Alcotest.run "Rough Heston Shared Vectors"
    [ ( "reference_vectors"
      , List.mapi vectors ~f:(fun i v ->
          Alcotest.test_case (sprintf "vector_%d" i) `Quick (fun () -> run_vector v tolerances i))
      )
    ]
