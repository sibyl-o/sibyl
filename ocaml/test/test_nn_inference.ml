(** Tests for neural network inference engine. *)

open! Core

(* ── JSON helpers ─────────────────────────────── *)

(** Format float as valid JSON number (avoids OCaml's trailing-dot "1." issue). *)
let json_float f = sprintf "%.17g" f

(** Build a layer JSON string. *)
let layer_json ~weights ~biases ~activation =
  let w_str =
    weights
    |> List.map ~f:(fun row ->
      let elts = List.map row ~f:json_float |> String.concat ~sep:", " in
      sprintf "[%s]" elts)
    |> String.concat ~sep:", "
  in
  let b_str = List.map biases ~f:json_float |> String.concat ~sep:", " in
  sprintf {|{"weights": [%s], "biases": [%s], "activation": "%s"}|}
    w_str b_str activation

(** Build a full network JSON string. *)
let network_json layers =
  let ls = String.concat ~sep:", " layers in
  sprintf {|{"layers": [%s]}|} ls

(** Write a string to a temp file and return the path. *)
let write_temp ~dir ~name ~content =
  let path = dir ^/ name in
  Out_channel.write_all path ~data:content;
  path

(* ── Load tests ───────────────────────────────── *)

let test_load_valid () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l1 = layer_json
    ~weights:[ [1.0; 0.0]; [0.0; 1.0] ]
    ~biases:[0.0; 0.0]
    ~activation:"relu"
  in
  let l2 = layer_json
    ~weights:[ [1.0; 1.0] ]
    ~biases:[0.0]
    ~activation:"linear"
  in
  let path = write_temp ~dir ~name:"net.json" ~content:(network_json [l1; l2]) in
  match Sibyl_nn.Nn_inference.load path with
  | Ok net ->
    Alcotest.(check int) "input_dim" 2 net.input_dim;
    Alcotest.(check int) "output_dim" 1 net.output_dim;
    Alcotest.(check int) "num_layers" 2 (List.length net.layers)
  | Error e -> Alcotest.fail (sprintf "load failed: %s" e)

let test_load_missing_file () =
  match Sibyl_nn.Nn_inference.load "/tmp/nonexistent_nn_weights.json" with
  | Ok _ -> Alcotest.fail "should have failed"
  | Error _ -> ()  (* expected *)

let test_load_dim_mismatch () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  (* Layer 1: 2→3, Layer 2 expects 2 inputs but gets 3 *)
  let l1 = layer_json
    ~weights:[ [1.0; 0.0]; [0.0; 1.0]; [1.0; 1.0] ]
    ~biases:[0.0; 0.0; 0.0]
    ~activation:"relu"
  in
  let l2 = layer_json
    ~weights:[ [1.0; 1.0] ]  (* expects 2 inputs *)
    ~biases:[0.0]
    ~activation:"linear"
  in
  let path = write_temp ~dir ~name:"bad.json" ~content:(network_json [l1; l2]) in
  match Sibyl_nn.Nn_inference.load path with
  | Ok _ -> Alcotest.fail "should have caught dim mismatch"
  | Error msg ->
    Alcotest.(check bool) "mentions dim" true (String.is_substring msg ~substring:"dim")

let test_load_empty_layers () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let path = write_temp ~dir ~name:"empty.json" ~content:{|{"layers": []}|} in
  match Sibyl_nn.Nn_inference.load path with
  | Ok _ -> Alcotest.fail "should have failed on empty"
  | Error _ -> ()

let test_load_malformed () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let path = write_temp ~dir ~name:"bad.json" ~content:"{not valid json" in
  match Sibyl_nn.Nn_inference.load path with
  | Ok _ -> Alcotest.fail "should have failed on malformed"
  | Error _ -> ()

(* ── Forward pass tests ──────────────────────── *)

let test_forward_identity () =
  (* 2→2 identity network: W=I, b=0, linear activation *)
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [1.0; 0.0]; [0.0; 1.0] ]
    ~biases:[0.0; 0.0]
    ~activation:"linear"
  in
  let path = write_temp ~dir ~name:"id.json" ~content:(network_json [l]) in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let out = Sibyl_nn.Nn_inference.forward net [| 3.0; 7.0 |] in
    Alcotest.(check (float 1e-10)) "x[0]" 3.0 out.(0);
    Alcotest.(check (float 1e-10)) "x[1]" 7.0 out.(1)

let test_forward_single_relu () =
  (* 2→2 with bias, ReLU: out = relu([1,0;0,1] * x + [-1, 2]) *)
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [1.0; 0.0]; [0.0; 1.0] ]
    ~biases:[-1.0; 2.0]
    ~activation:"relu"
  in
  let path = write_temp ~dir ~name:"relu.json" ~content:(network_json [l]) in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let out = Sibyl_nn.Nn_inference.forward net [| 0.5; -3.0 |] in
    (* 0.5 + (-1.0) = -0.5 → relu → 0.0 *)
    Alcotest.(check (float 1e-10)) "relu clips" 0.0 out.(0);
    (* -3.0 + 2.0 = -1.0 → relu → 0.0 *)
    Alcotest.(check (float 1e-10)) "relu clips neg" 0.0 out.(1)

let test_forward_multi_layer () =
  (* 2→2→1: hand-computed result *)
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  (* Layer 1: [[1,1],[1,-1]], bias=[0,0], relu *)
  let l1 = layer_json
    ~weights:[ [1.0; 1.0]; [1.0; -1.0] ]
    ~biases:[0.0; 0.0]
    ~activation:"relu"
  in
  (* Layer 2: [[1,1]], bias=[0], linear *)
  let l2 = layer_json
    ~weights:[ [1.0; 1.0] ]
    ~biases:[0.0]
    ~activation:"linear"
  in
  let path = write_temp ~dir ~name:"multi.json" ~content:(network_json [l1; l2]) in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let out = Sibyl_nn.Nn_inference.forward_scalar net [| 2.0; 3.0 |] in
    (* L1: [2+3, 2-3] = [5, -1] → relu → [5, 0] *)
    (* L2: [5+0] = [5] *)
    Alcotest.(check (float 1e-10)) "multi-layer" 5.0 out

let test_forward_relu_clips_negative () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [1.0]; [-1.0] ]
    ~biases:[0.0; 0.0]
    ~activation:"relu"
  in
  let path = write_temp ~dir ~name:"clip.json" ~content:(network_json [l]) in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let out = Sibyl_nn.Nn_inference.forward net [| -5.0 |] in
    Alcotest.(check (float 1e-10)) "positive" 0.0 out.(0);
    Alcotest.(check (float 1e-10)) "negative clipped" 5.0 out.(1)

let test_forward_tanh_bounded () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [1.0] ]
    ~biases:[0.0]
    ~activation:"tanh"
  in
  let path = write_temp ~dir ~name:"tanh.json" ~content:(network_json [l]) in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let out1 = Sibyl_nn.Nn_inference.forward_scalar net [| 100.0 |] in
    let out2 = Sibyl_nn.Nn_inference.forward_scalar net [| -100.0 |] in
    Alcotest.(check bool) "tanh upper" true Float.(out1 > 0.99 && out1 <= 1.0);
    Alcotest.(check bool) "tanh lower" true Float.(out2 < -0.99 && out2 >= -1.0)

let test_forward_multi_output () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [1.0; 0.0]; [0.0; 1.0]; [1.0; 1.0] ]
    ~biases:[0.0; 0.0; 0.0]
    ~activation:"linear"
  in
  let path = write_temp ~dir ~name:"multi_out.json" ~content:(network_json [l]) in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let out = Sibyl_nn.Nn_inference.forward net [| 2.0; 3.0 |] in
    Alcotest.(check int) "3 outputs" 3 (Array.length out);
    Alcotest.(check (float 1e-10)) "out[0]" 2.0 out.(0);
    Alcotest.(check (float 1e-10)) "out[1]" 3.0 out.(1);
    Alcotest.(check (float 1e-10)) "out[2]" 5.0 out.(2)

(* ── Normalize tests ──────────────────────────── *)

let test_normalize_standard () =
  let norm : Sibyl_nn.Nn_inference.normalizer =
    { means = [| 10.0; 20.0 |]; stds = [| 2.0; 5.0 |] }
  in
  let out = Sibyl_nn.Nn_inference.normalize norm [| 12.0; 25.0 |] in
  Alcotest.(check (float 1e-10)) "z[0]" 1.0 out.(0);
  Alcotest.(check (float 1e-10)) "z[1]" 1.0 out.(1)

let test_normalize_zero_std () =
  let norm : Sibyl_nn.Nn_inference.normalizer =
    { means = [| 5.0 |]; stds = [| 0.0 |] }
  in
  let out = Sibyl_nn.Nn_inference.normalize norm [| 10.0 |] in
  (* (10 - 5) / 1e-8 = 5e8 — very large but finite *)
  Alcotest.(check bool) "finite" true (Float.is_finite out.(0));
  Alcotest.(check bool) "large" true Float.(Float.abs out.(0) > 1e6)

let test_normalize_identity () =
  let norm : Sibyl_nn.Nn_inference.normalizer =
    { means = [| 0.0; 0.0 |]; stds = [| 1.0; 1.0 |] }
  in
  let out = Sibyl_nn.Nn_inference.normalize norm [| 3.14; -2.71 |] in
  Alcotest.(check (float 1e-10)) "pass-through[0]" 3.14 out.(0);
  Alcotest.(check (float 1e-10)) "pass-through[1]" (-2.71) out.(1)

(* ── Roundtrip tests ──────────────────────────── *)

let test_roundtrip_construct_reload () =
  (* Build weights in OCaml, write JSON, reload, verify forward matches *)
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l1 = layer_json
    ~weights:[ [0.5; 0.3]; [-0.2; 0.8] ]
    ~biases:[0.1; -0.1]
    ~activation:"relu"
  in
  let l2 = layer_json
    ~weights:[ [1.0; -0.5] ]
    ~biases:[0.2]
    ~activation:"tanh"
  in
  let json_str = network_json [l1; l2] in
  let path = write_temp ~dir ~name:"rt.json" ~content:json_str in
  match Sibyl_nn.Nn_inference.load path with
  | Error e -> Alcotest.fail e
  | Ok net ->
    let input = [| 1.0; 2.0 |] in
    let out1 = Sibyl_nn.Nn_inference.forward_scalar net input in
    (* Manually compute expected:
       L1: [0.5*1+0.3*2+0.1, -0.2*1+0.8*2-0.1] = [1.2, 1.3] → relu → [1.2, 1.3]
       L2: [1.0*1.2 + (-0.5)*1.3 + 0.2] = [0.75] → tanh → tanh(0.75) ≈ 0.6351 *)
    let expected = Float.tanh 0.75 in
    Alcotest.(check (float 1e-6)) "roundtrip" expected out1

let test_roundtrip_reload_forward_same () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [2.0; -1.0]; [0.0; 3.0] ]
    ~biases:[1.0; -2.0]
    ~activation:"relu"
  in
  let path = write_temp ~dir ~name:"rt2.json" ~content:(network_json [l]) in
  (match Sibyl_nn.Nn_inference.load path with
   | Error e -> Alcotest.fail e
   | Ok net1 ->
     (* Load again *)
     match Sibyl_nn.Nn_inference.load path with
     | Error e -> Alcotest.fail e
     | Ok net2 ->
       let inp = [| 4.0; 5.0 |] in
       let o1 = Sibyl_nn.Nn_inference.forward net1 inp in
       let o2 = Sibyl_nn.Nn_inference.forward net2 inp in
       Alcotest.(check (float 1e-10)) "same[0]" o1.(0) o2.(0);
       Alcotest.(check (float 1e-10)) "same[1]" o1.(1) o2.(1))

let test_roundtrip_normalizer () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let content = {|{"means": [1.0, 2.0, 3.0], "stds": [0.5, 1.0, 2.0]}|} in
  let path = write_temp ~dir ~name:"norm.json" ~content in
  match Sibyl_nn.Nn_inference.load_normalizer path with
  | Error e -> Alcotest.fail e
  | Ok norm ->
    Alcotest.(check int) "means len" 3 (Array.length norm.means);
    Alcotest.(check int) "stds len" 3 (Array.length norm.stds);
    Alcotest.(check (float 1e-10)) "mean[1]" 2.0 norm.means.(1);
    Alcotest.(check (float 1e-10)) "std[2]" 2.0 norm.stds.(2)

let test_roundtrip_normalize_then_forward () =
  let dir = Core_unix.mkdtemp "/tmp/nn_test_" in
  let l = layer_json
    ~weights:[ [1.0; 1.0] ]
    ~biases:[0.0]
    ~activation:"linear"
  in
  let net_path = write_temp ~dir ~name:"net.json" ~content:(network_json [l]) in
  let norm_content = {|{"means": [10.0, 20.0], "stds": [5.0, 10.0]}|} in
  let norm_path = write_temp ~dir ~name:"norm.json" ~content:norm_content in
  match Sibyl_nn.Nn_inference.load net_path, Sibyl_nn.Nn_inference.load_normalizer norm_path with
  | Ok net, Ok norm ->
    let raw = [| 15.0; 30.0 |] in
    let normed = Sibyl_nn.Nn_inference.normalize norm raw in
    (* (15-10)/5 = 1.0, (30-20)/10 = 1.0 *)
    let out = Sibyl_nn.Nn_inference.forward_scalar net normed in
    (* 1.0 + 1.0 = 2.0 *)
    Alcotest.(check (float 1e-10)) "normalize+forward" 2.0 out
  | Error e, _ | _, Error e -> Alcotest.fail e

(* ── Runner ───────────────────────────────────── *)

let () =
  Alcotest.run
    "nn_inference"
    [ ( "load"
      , [ Alcotest.test_case "valid" `Quick test_load_valid
        ; Alcotest.test_case "missing_file" `Quick test_load_missing_file
        ; Alcotest.test_case "dim_mismatch" `Quick test_load_dim_mismatch
        ; Alcotest.test_case "empty_layers" `Quick test_load_empty_layers
        ; Alcotest.test_case "malformed" `Quick test_load_malformed
        ] )
    ; ( "forward"
      , [ Alcotest.test_case "identity" `Quick test_forward_identity
        ; Alcotest.test_case "single_relu" `Quick test_forward_single_relu
        ; Alcotest.test_case "multi_layer" `Quick test_forward_multi_layer
        ; Alcotest.test_case "relu_clips" `Quick test_forward_relu_clips_negative
        ; Alcotest.test_case "tanh_bounded" `Quick test_forward_tanh_bounded
        ; Alcotest.test_case "multi_output" `Quick test_forward_multi_output
        ] )
    ; ( "normalize"
      , [ Alcotest.test_case "standard" `Quick test_normalize_standard
        ; Alcotest.test_case "zero_std" `Quick test_normalize_zero_std
        ; Alcotest.test_case "identity" `Quick test_normalize_identity
        ] )
    ; ( "roundtrip"
      , [ Alcotest.test_case "construct_reload" `Quick test_roundtrip_construct_reload
        ; Alcotest.test_case "reload_same" `Quick test_roundtrip_reload_forward_same
        ; Alcotest.test_case "normalizer" `Quick test_roundtrip_normalizer
        ; Alcotest.test_case "normalize_forward" `Quick test_roundtrip_normalize_then_forward
        ] )
    ]
