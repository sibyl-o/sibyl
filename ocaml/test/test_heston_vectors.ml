(** Heston reference vectors — OCaml side.

    Loads tests/shared_test_vectors/heston_reference.json and verifies
    Sibyl_pricing.Heston reproduces the frozen price + BS-implied vol. Heston has
    NO Python twin, so the golden is FROZEN from this engine — it is a regression
    pin. Correctness is anchored separately by closed-form limits in
    tests/unit/trading/hedging/test_heston_parity.py (σ→0 ≈ BS, put-call parity).

    Never "fix" a failure by loosening the tolerance (ADR-009): a drift here means
    the Heston quadrature changed and the limit tests must be re-checked. *)

open! Core

let vectors_path =
  let candidates =
    [ "../../../../tests/shared_test_vectors/heston_reference.json"
    ; "../../../tests/shared_test_vectors/heston_reference.json"
    ; "tests/shared_test_vectors/heston_reference.json"
    ; "../tests/shared_test_vectors/heston_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "heston_reference.json not found in any candidate location"

let run_vector (vector : Yojson.Safe.t) (tolerances : Yojson.Safe.t) (idx : int) : unit =
  let open Yojson.Safe.Util in
  let inp = vector |> member "inputs" in
  let exp = vector |> member "expected" in
  let p : Sibyl_pricing.Heston.params =
    { v0 = inp |> member "v0" |> to_number
    ; kappa = inp |> member "kappa" |> to_number
    ; theta = inp |> member "theta" |> to_number
    ; sigma = inp |> member "sigma" |> to_number
    ; rho = inp |> member "rho" |> to_number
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
  let check field expected actual =
    let t = tolerances |> member field |> to_number in
    if Float.(Float.abs (actual -. expected) > t)
    then
      Alcotest.failf "vector %d %s: expected %.15f got %.15f (tol %.3g)" idx field expected actual t
  in
  (match Sibyl_pricing.Heston.price p ~spot ~strike ~tte ~rate ~option_type with
   | Some price -> check "price" (exp |> member "price" |> to_number) price
   | None -> Alcotest.failf "vector %d: Heston.price returned None" idx);
  let f = spot *. Float.exp (rate *. tte) in
  match Sibyl_pricing.Heston.implied_vol p ~f ~k:strike ~tte ~rate with
  | Some iv -> check "iv" (exp |> member "iv" |> to_number) iv
  | None -> Alcotest.failf "vector %d: Heston.implied_vol returned None" idx

let () =
  let spec = Yojson.Safe.from_string (In_channel.read_all vectors_path) in
  let open Yojson.Safe.Util in
  let tolerances = spec |> member "tolerances" in
  let vectors = spec |> member "vectors" |> to_list in
  Alcotest.run "Heston Shared Vectors"
    [ ( "reference_vectors"
      , List.mapi vectors ~f:(fun i v ->
          Alcotest.test_case (sprintf "vector_%d" i) `Quick (fun () -> run_vector v tolerances i))
      )
    ]
