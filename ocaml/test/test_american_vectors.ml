(** American (BAW) reference vectors — OCaml side.

    Loads tests/shared_test_vectors/american_reference.json and verifies
    Sibyl_pricing.American.price_call reproduces the Python BAWPricer outputs
    (the reference of record — crypto v16b's options features come from it). With
    the erf-accurate norm_cdf both sides agree to ~1e-14 on price; critical_price
    has a looser tolerance because the early-exercise boundary equation is flat
    near its root (S* is ill-conditioned).

    The matching Python test is tests/unit/pricing/test_american_vectors.py.
    Never loosen a tolerance to hide drift (ADR-009). *)

open! Core

let vectors_path =
  let candidates =
    [ "../../../../tests/shared_test_vectors/american_reference.json"
    ; "../../../tests/shared_test_vectors/american_reference.json"
    ; "tests/shared_test_vectors/american_reference.json"
    ; "../tests/shared_test_vectors/american_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "american_reference.json not found in any candidate location"

let run_vector (vector : Yojson.Safe.t) (tolerances : Yojson.Safe.t) (idx : int) : unit =
  let open Yojson.Safe.Util in
  let inp = vector |> member "inputs" in
  let exp = vector |> member "expected" in
  let p : Sibyl_pricing.American.params =
    { spot = inp |> member "spot" |> to_number
    ; strike = inp |> member "strike" |> to_number
    ; tte = (inp |> member "tte_days" |> to_number) /. 365.0
    ; vol = inp |> member "vol" |> to_number
    ; rate = inp |> member "rate" |> to_number
    }
  in
  let check field expected actual =
    let t = tolerances |> member field |> to_number in
    if Float.(Float.abs (actual -. expected) > t)
    then
      Alcotest.failf "vector %d %s: expected %.12f got %.12f (tol %.3g)" idx field expected actual t
  in
  match Sibyl_pricing.American.price_call p with
  | Error e ->
    Alcotest.failf "vector %d: price_call error %s" idx
      (Sexp.to_string (Sibyl_pricing.American.sexp_of_error e))
  | Ok r ->
    check "european_price" (exp |> member "european_price" |> to_number) r.european_price;
    check "american_price" (exp |> member "american_price" |> to_number) r.american_price;
    check "early_exercise_premium" (exp |> member "early_exercise_premium" |> to_number)
      r.early_exercise_premium;
    check "critical_price" (exp |> member "critical_price" |> to_number) r.critical_price

let () =
  let spec = Yojson.Safe.from_string (In_channel.read_all vectors_path) in
  let open Yojson.Safe.Util in
  let tolerances = spec |> member "tolerances" in
  let vectors = spec |> member "vectors" |> to_list in
  Alcotest.run "American BAW Shared Vectors"
    [ ( "reference_vectors"
      , List.mapi vectors ~f:(fun i v ->
          Alcotest.test_case (sprintf "vector_%d" i) `Quick (fun () -> run_vector v tolerances i))
      )
    ]
