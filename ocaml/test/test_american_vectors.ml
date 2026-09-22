(** Non-dividend American-call fixture checks. The legacy Python fixture is
    used only for its European Black-Scholes oracle. Its BAW premiums and finite
    critical prices are intentionally NOT correctness targets here.

    Why the critical prices are artifacts, measured rather than asserted: of the
    nine vectors, six carry a critical_price of exactly 10x strike — the Python
    Newton iteration's clamp ceiling, which it is pinned to when it never
    converges — and a seventh carries 1.5x strike, the untouched initial guess.
    Seven of nine are therefore not roots of the boundary equation at all. For a
    non-dividend call at a nonnegative rate there is no finite boundary to find:
    early exercise is never optimal, which is a theorem, not an approximation.
    So this side asserts american = european, premium = 0, and no boundary.

    THE PYTHON SIDE STILL ASSERTS THE OPPOSITE, FROM THIS SAME FILE.
    tests/unit/pricing/test_american_vectors.py pins critical_price to those
    artifacts at abs=1e-4, and src/sibyl/domains/crypto/american_pricer.py
    remains the reference of record for crypto v16b's options features —
    options_implied.py builds a BAWPricer per call. The two twins now disagree
    about one field of a shared fixture BY DESIGN, so do not "fix" either side
    into agreement without reading the audit first.

    What is NOT affected: implied_probability consumes american_price only, so
    the divergence does not reach the live crypto feature path. Verified
    2026-09-21 by reading the call site, not inferred from the field's name.

    The matching Python test is tests/unit/pricing/test_american_vectors.py.
    Never loosen a tolerance to hide drift (ADR-009).
    See the 2026-09-15 pricing audit. *)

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
    (* The Python BAW fixture's finite boundary and positive premium were
       audited as invalid for non-dividend calls at nonnegative rates.
       Retain its independently correct European BS price as the oracle. *)
    check "american_price" r.european_price r.american_price;
    check "early_exercise_premium" 0.0 r.early_exercise_premium;
    Alcotest.(check bool) "no finite exercise boundary" true
      (Float.is_inf r.critical_price)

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
