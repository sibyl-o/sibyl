(** Shared BS reference vectors — OCaml side.

    Loads tests/shared_test_vectors/bs_reference.json and verifies OCaml's
    Black_scholes produces the same values as Python's bs_greeks within
    the declared tolerances. Any drift between OCaml and Python will break
    one of these tests.

    The matching Python test is tests/unit/pricing/test_bs_vectors.py.

    If you update ocaml/lib/pricing/black_scholes.ml and this test fails,
    either the OCaml change is wrong OR the Python side needs the same
    update — never "fix" by loosening tolerance. *)

open! Core

let vectors_path =
  (* Look upward from cwd for the shared vectors file — works whether we run
     from _build/default/test or from project root. *)
  let candidates = [
    "../../../../tests/shared_test_vectors/bs_reference.json";
    "../../../tests/shared_test_vectors/bs_reference.json";
    "tests/shared_test_vectors/bs_reference.json";
    "../tests/shared_test_vectors/bs_reference.json";
  ] in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "bs_reference.json not found in any candidate location"

let normalize_option_type = function
  | "call" -> Sibyl_contract.Instrument.Call
  | "put" -> Sibyl_contract.Instrument.Put
  | s -> failwithf "unknown option_type: %s" s ()

let run_vector (vector : Yojson.Safe.t) (tolerances : Yojson.Safe.t) : unit =
  let open Yojson.Safe.Util in
  let id = vector |> member "id" |> to_string in
  let inp = vector |> member "inputs" in
  let exp = vector |> member "expected" in
  let params : Sibyl_pricing.Black_scholes.params =
    { spot = inp |> member "spot" |> to_number
    ; strike = inp |> member "strike" |> to_number
    ; tte = inp |> member "tte" |> to_number
    ; vol = inp |> member "vol" |> to_number
    ; rate = inp |> member "rate" |> to_number
    ; option_type = normalize_option_type (inp |> member "option_type" |> to_string)
    }
  in
  match Sibyl_pricing.Black_scholes.price_and_greeks params with
  | Error e ->
    Alcotest.failf "%s: BS pricing failed: %s" id
      (Sexp.to_string (Sibyl_pricing.Black_scholes.sexp_of_error e))
  | Ok result ->
    let tol field =
      tolerances |> member field |> to_number
    in
    let check field expected actual =
      let t = tol field in
      let diff = Float.abs (actual -. expected) in
      Alcotest.check (Alcotest.float t) (sprintf "%s:%s" id field) expected actual;
      if Float.(diff > t) then
        Alcotest.failf "%s %s: expected %.6f, got %.6f (diff %.6f > tol %.6f)"
          id field expected actual diff t
    in
    check "price" (exp |> member "price" |> to_number) result.price;
    check "delta" (exp |> member "delta" |> to_number) result.greeks.delta;
    check "gamma" (exp |> member "gamma" |> to_number) result.greeks.gamma;
    (* OCaml's theta is already per-day (matches Python) *)
    check "theta" (exp |> member "theta" |> to_number) result.greeks.theta;
    (* OCaml's vega is per unit of vol; Python's is per 1% vol shift. Convert. *)
    let ocaml_vega_per_1pct = result.greeks.vega /. 100.0 in
    check "vega" (exp |> member "vega" |> to_number) ocaml_vega_per_1pct;
    let ocaml_rho_per_1pct = result.greeks.rho /. 100.0 in
    check "rho" (exp |> member "rho" |> to_number) ocaml_rho_per_1pct

let load_spec () =
  let content = In_channel.read_all vectors_path in
  Yojson.Safe.from_string content

let mk_test id =
  Alcotest.test_case id `Quick (fun () ->
    let spec = load_spec () in
    let open Yojson.Safe.Util in
    let tolerances = spec |> member "tolerances" in
    let vectors = spec |> member "vectors" |> to_list in
    let vector = List.find_exn vectors ~f:(fun v ->
      String.equal (v |> member "id" |> to_string) id)
    in
    run_vector vector tolerances)

let () =
  Alcotest.run "BS Shared Vectors"
    [ ( "reference_vectors"
      , [ mk_test "atm_call_30d"
        ; mk_test "atm_put_30d"
        ; mk_test "otm_call_90d"
        ; mk_test "itm_put_60d"
        ; mk_test "deep_itm_call"
        ; mk_test "deep_otm_put"
        ; mk_test "short_tenor_atm"
        ; mk_test "long_tenor_atm"
        ; mk_test "zero_rate"
        ; mk_test "high_vol"
        ] )
    ]
