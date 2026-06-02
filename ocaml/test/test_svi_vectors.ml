(** Shared SVI reference vectors — OCaml side.

    Loads tests/shared_test_vectors/svi_reference.json and verifies OCaml's
    Sibyl_pricing.Vol_surface produces the same total variance + implied vol as
    Python's crypto/vol_surface.py within the declared tolerances. SVI is the
    ONE exotic with an exact Python twin (identical Gatheral closed form, pure
    arithmetic), so the tolerance is 1e-12.

    The matching Python test is tests/unit/pricing/test_svi_vectors.py; the
    runtime kernel-parity test is tests/unit/trading/hedging/test_svi_parity.py.

    If you change ocaml/lib/pricing/vol_surface.ml and this fails, either the
    OCaml change is wrong OR the Python twin needs the same update — never "fix"
    by loosening the tolerance (ADR-009). *)

open! Core

let vectors_path =
  let candidates =
    [ "../../../../tests/shared_test_vectors/svi_reference.json"
    ; "../../../tests/shared_test_vectors/svi_reference.json"
    ; "tests/shared_test_vectors/svi_reference.json"
    ; "../tests/shared_test_vectors/svi_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "svi_reference.json not found in any candidate location"

let run_vector (vector : Yojson.Safe.t) (tolerances : Yojson.Safe.t) (idx : int) : unit =
  let open Yojson.Safe.Util in
  let inp = vector |> member "inputs" in
  let exp = vector |> member "expected" in
  let params : Sibyl_pricing.Vol_surface.params =
    { a = inp |> member "a" |> to_number
    ; b = inp |> member "b" |> to_number
    ; rho = inp |> member "rho" |> to_number
    ; m = inp |> member "m" |> to_number
    ; sigma = inp |> member "sigma" |> to_number
    }
  in
  let k = inp |> member "log_moneyness" |> to_number in
  let tte = inp |> member "tte_years" |> to_number in
  let check field expected actual =
    let t = tolerances |> member field |> to_number in
    let diff = Float.abs (actual -. expected) in
    if Float.(diff > t)
    then
      Alcotest.failf "vector %d %s: expected %.15f got %.15f (diff %.3g > tol %.3g)" idx field
        expected actual diff t
  in
  let w = Sibyl_pricing.Vol_surface.total_variance params k in
  check "total_variance" (exp |> member "total_variance" |> to_number) w;
  match Sibyl_pricing.Vol_surface.interpolate_vol params ~log_moneyness:k ~tte with
  | Some iv -> check "iv" (exp |> member "iv" |> to_number) iv
  | None -> Alcotest.failf "vector %d: interpolate_vol returned None (tte=%.6f)" idx tte

let () =
  let spec = Yojson.Safe.from_string (In_channel.read_all vectors_path) in
  let open Yojson.Safe.Util in
  let tolerances = spec |> member "tolerances" in
  let vectors = spec |> member "vectors" |> to_list in
  Alcotest.run "SVI Shared Vectors"
    [ ( "reference_vectors"
      , List.mapi vectors ~f:(fun i v ->
          Alcotest.test_case (sprintf "vector_%d" i) `Quick (fun () -> run_vector v tolerances i))
      )
    ]
