(** Rough Heston reference vectors — OCaml side.

    Loads tests/shared_test_vectors/rough_heston_reference.json and checks each
    vector TWICE, because the two checks answer different questions.

    [expected.price] is a DRIFT PIN at 1e-9: this engine's own 200-step output,
    frozen. Rough Heston has no Python twin, so the pin cannot be a correctness
    oracle — it is this engine agreeing with its own past self, and it would go
    on passing while the scheme was wrong.

    [independent.adams_2000] is the correctness anchor: a fractional Adams PECE
    solver on 64-node Gauss-Laguerre quadrature at 2000 steps, in
    ocaml/test/reference_rough_prices.py, sharing no code with the OCaml scheme.
    The 200-step endpoint scheme is measurably biased against it — up to 1.3e-3
    on the 110-strike vector — so the gap is asserted to lie inside a MEASURED
    [abs_bias_band], not asserted to be zero.

    The band is checked in BOTH directions, and the two directions do NOT do
    equal work. An earlier version of this comment said the upper bound catches
    the scheme drifting; a review pointed out that it cannot, and that is
    right. [expected.price] is pinned to this engine at 1e-9 while every band
    upper bound is 1e-4 or wider, so any real drift trips the pin first and
    never reaches the band. The upper bound fires in exactly one situation:
    somebody regenerated the pin from a changed scheme and left the band
    behind. That is a process check, and worth having, but it is not a drift
    detector.

    The LOWER bound is the one that does new work. Regenerate [adams_2000] from
    this engine instead of the Python oracle and the gap collapses to zero — at
    which point a one-sided bound would pass more easily than ever while
    testing nothing. Adams self-convergence (1000->2000) is at most 6.0e-6 on
    every vector, one order below the narrowest band bound of 6.0e-5 (an
    earlier version of this line said two), so the band still measures the
    OCaml scheme rather than the reference's own noise.

    Correctness is additionally anchored by a closed-form limit in
    tests/unit/trading/hedging/test_rough_heston_parity.py (h→0.5 approaches
    classical Heston, at the Adams-discretization tolerance ~3e-2).
    Never loosen a tolerance to hide drift (ADR-009). *)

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
    then Alcotest.failf "vector %d price: expected %.15f got %.15f (tol %.3g)" idx expected price t;
    (* The pin above only says the engine still agrees with itself. This says
       it still agrees with something that does not share its code. *)
    let independent = vector |> member "independent" in
    let adams = independent |> member "adams_2000" |> to_number in
    let band = independent |> member "abs_bias_band" |> to_list |> List.map ~f:to_number in
    let lo, hi = match band with
      | [ lo; hi ] -> lo, hi
      | _ -> Alcotest.failf "vector %d: abs_bias_band must be [lo; hi]" idx
    in
    let bias = Float.abs (price -. adams) in
    if Float.(bias > hi)
    then
      Alcotest.failf
        "vector %d: the 200-step scheme is %.6e from the independent Adams@2000 \
         reference %.15f, above the measured band upper bound %.3g. Since the \
         1e-9 pin above still passed, the scheme did not drift — the pin was \
         regenerated from a changed scheme and this band was left behind. \
         Regenerate both together, deliberately; do not widen the band alone."
        idx bias adams hi;
    if Float.(bias < lo)
    then
      Alcotest.failf
        "vector %d: the 200-step scheme is only %.6e from the independent \
         Adams@2000 reference %.15f, BELOW the measured band lower bound %.3g. \
         Either the scheme genuinely improved (regenerate the pin and the band \
         together, deliberately) or adams_2000 was regenerated from this engine \
         and is no longer an independent oracle."
        idx bias adams lo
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
