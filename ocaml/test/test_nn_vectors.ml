(** Shared NN forward-pass reference vectors — OCaml side.

    Loads tests/shared_test_vectors/nn_reference.json and verifies the OCaml
    [Nn_inference] engine (the production Deep_hedger forward pass) reproduces
    the recorded outputs within the declared tolerance. The matching Python test
    is tests/unit/trading/hedging/test_nn_vectors.py. Both sides read the SAME
    file, so any drift between OCaml [Nn_inference.forward] and Python
    [policy_inference] breaks exactly one side — turning the "twin maintained by
    hope" into a CI-enforced cross-language contract.

    If you change the forward pass and this fails, fix the implementation OR
    regenerate the vectors (tests/shared_test_vectors/generate.py) and update
    BOTH sides — never "fix" by loosening the tolerance. *)

open! Core

let vectors_path =
  (* Look upward from cwd for the shared vectors file — works whether we run
     from _build/default/test or from project root. Mirrors test_bs_vectors.ml. *)
  let candidates =
    [ "../../../../tests/shared_test_vectors/nn_reference.json"
    ; "../../../tests/shared_test_vectors/nn_reference.json"
    ; "tests/shared_test_vectors/nn_reference.json"
    ; "../tests/shared_test_vectors/nn_reference.json"
    ]
  in
  match List.find candidates ~f:Sys_unix.file_exists_exn with
  | Some p -> p
  | None -> failwith "nn_reference.json not found in any candidate location"

let load_spec () =
  let content = In_channel.read_all vectors_path in
  Yojson.Safe.from_string content

let net_of_spec spec =
  let open Yojson.Safe.Util in
  match Sibyl_nn.Nn_inference.of_json (spec |> member "net") with
  | Ok net -> net
  | Error e -> failwithf "failed to load net from nn_reference.json: %s" e ()

let run_vector net (tol : float) (vector : Yojson.Safe.t) : unit =
  let open Yojson.Safe.Util in
  let id = vector |> member "id" |> to_string in
  let input =
    vector |> member "input" |> to_list |> List.map ~f:to_number |> Array.of_list
  in
  let expected =
    vector |> member "expected" |> to_list |> List.map ~f:to_number |> Array.of_list
  in
  let actual = Sibyl_nn.Nn_inference.forward net input in
  Alcotest.(check int) (sprintf "%s:len" id) (Array.length expected) (Array.length actual);
  Array.iteri expected ~f:(fun i exp ->
    let act = actual.(i) in
    let diff = Float.abs (act -. exp) in
    if Float.(diff > tol)
    then
      Alcotest.failf
        "%s[%d]: expected %.17g, got %.17g (diff %.3g > tol %.3g)"
        id i exp act diff tol)

let mk_test id =
  Alcotest.test_case id `Quick (fun () ->
    let spec = load_spec () in
    let open Yojson.Safe.Util in
    let tol = spec |> member "tolerances" |> member "output" |> to_number in
    let net = net_of_spec spec in
    let vectors = spec |> member "vectors" |> to_list in
    let vector =
      List.find_exn vectors ~f:(fun v ->
        String.equal (v |> member "id" |> to_string) id)
    in
    run_vector net tol vector)

let () =
  Alcotest.run "NN Shared Vectors"
    [ ( "reference_vectors"
      , [ mk_test "mixed_pos_neg"
        ; mk_test "both_positive"
        ; mk_test "both_negative"
        ; mk_test "origin"
        ; mk_test "small_positive"
        ; mk_test "asymmetric"
        ; mk_test "saturate_neg"
        ; mk_test "saturate_pos"
        ] )
    ]
