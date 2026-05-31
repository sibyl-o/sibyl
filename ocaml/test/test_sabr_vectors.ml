(** SABR reference vectors — OCaml side.

    Loads tests/shared_test_vectors/sabr_reference.json and verifies
    Sibyl_pricing.Sabr.implied_vol (Hagan β=1) reproduces the frozen smile. SABR
    has NO Python twin, so the golden is FROZEN from this engine — a regression
    pin (it would have caught the √(FK)-in-z bug fixed in this increment, which
    the old qualitative tests missed). Correctness is anchored separately by
    closed-form limits in tests/unit/trading/hedging/test_sabr_parity.py
    (ν→0 ≈ flat α, ATM ≈ α). Never loosen the tolerance to hide drift (ADR-009). *)

open! Core

let vectors_path =
  let candidates =
    [ "../../../../tests/shared_test_vectors/sabr_reference.json"
    ; "../../../tests/shared_test_vectors/sabr_reference.json"
    ; "tests/shared_test_vectors/sabr_reference.json"
    ; "../tests/shared_test_vectors/sabr_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "sabr_reference.json not found in any candidate location"

let run_vector (vector : Yojson.Safe.t) (tolerances : Yojson.Safe.t) (idx : int) : unit =
  let open Yojson.Safe.Util in
  let inp = vector |> member "inputs" in
  let exp = vector |> member "expected" in
  let p : Sibyl_pricing.Sabr.params =
    { alpha = inp |> member "alpha" |> to_number
    ; rho = inp |> member "rho" |> to_number
    ; nu = inp |> member "nu" |> to_number
    }
  in
  let f = inp |> member "forward" |> to_number in
  let k = inp |> member "strike" |> to_number in
  let tte = (inp |> member "tte_days" |> to_number) /. 365.0 in
  match Sibyl_pricing.Sabr.implied_vol p ~f ~k ~tte with
  | Some iv ->
    let t = tolerances |> member "iv" |> to_number in
    let expected = exp |> member "iv" |> to_number in
    if Float.(Float.abs (iv -. expected) > t)
    then Alcotest.failf "vector %d iv: expected %.15f got %.15f (tol %.3g)" idx expected iv t
  | None -> Alcotest.failf "vector %d: Sabr.implied_vol returned None" idx

let () =
  let spec = Yojson.Safe.from_string (In_channel.read_all vectors_path) in
  let open Yojson.Safe.Util in
  let tolerances = spec |> member "tolerances" in
  let vectors = spec |> member "vectors" |> to_list in
  Alcotest.run "SABR Shared Vectors"
    [ ( "reference_vectors"
      , List.mapi vectors ~f:(fun i v ->
          Alcotest.test_case (sprintf "vector_%d" i) `Quick (fun () -> run_vector v tolerances i))
      )
    ]
