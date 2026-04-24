(** Tests for the deep-hedger weights loader (T1.3).

    Exercises the pure-OCaml binary loader and forward pass against
    synthetic weights files the test writes itself. The file format
    must stay in sync with [scripts/train_deep_hedger.py]. *)

open! Core

module WL = Sibyl_deep_hedger.Weights_loader

(* ── Binary-writing helpers ──────────────────── *)

(** Pack a little-endian u16 into a 2-byte string. *)
let u16_le (v : int) : string =
  let b0 = Char.of_int_exn (v land 0xff) in
  let b1 = Char.of_int_exn ((v lsr 8) land 0xff) in
  String.of_char_list [ b0; b1 ]

(** Pack a little-endian u32 into a 4-byte string. *)
let u32_le (v : int) : string =
  let b0 = Char.of_int_exn (v land 0xff) in
  let b1 = Char.of_int_exn ((v lsr 8) land 0xff) in
  let b2 = Char.of_int_exn ((v lsr 16) land 0xff) in
  let b3 = Char.of_int_exn ((v lsr 24) land 0xff) in
  String.of_char_list [ b0; b1; b2; b3 ]

(** Pack an IEEE-754 float32 little-endian into a 4-byte string. *)
let f32_le (f : float) : string =
  let bits = Int32.bits_of_float f in
  (* Extract each byte without overflowing int literals. *)
  let mask = Int32.of_int_exn 0xff in
  let byte shift =
    Char.of_int_exn (Int32.to_int_exn (Int32.bit_and (Int32.shift_right_logical bits shift) mask))
  in
  String.of_char_list [ byte 0; byte 8; byte 16; byte 24 ]

(** Encode a single layer: [u32 in_dim][u32 out_dim][f32 weights row-major][f32 biases]. *)
let encode_layer ~in_dim ~out_dim ~weights ~biases =
  let header = u32_le in_dim ^ u32_le out_dim in
  let w =
    weights
    |> Array.to_list
    |> List.map ~f:f32_le
    |> String.concat
  in
  let b =
    biases
    |> Array.to_list
    |> List.map ~f:f32_le
    |> String.concat
  in
  header ^ w ^ b

(** Encode a full network: [SBDH][u16 version][u16 n_layers][layer*]. *)
let encode_network ?(version = 1) ?(magic = "SBDH") layers =
  let header = magic ^ u16_le version ^ u16_le (List.length layers) in
  let body = String.concat layers in
  header ^ body

(** Write a buffer to a temp file and return the path. *)
let write_temp ~dir ~name content =
  let path = dir ^/ name in
  Out_channel.write_all path ~data:content;
  path

(* ── Test 1: load a synthetic 2-layer weights file ── *)

let test_load_valid () =
  let dir = Core_unix.mkdtemp "/tmp/wl_test_" in
  (* Tiny 2→3 ReLU → 3→2 linear network. *)
  let layer1 =
    encode_layer
      ~in_dim:2
      ~out_dim:3
      (* Row-major (out_dim, in_dim):
           row 0 = [1.0, 0.0]
           row 1 = [0.0, 1.0]
           row 2 = [1.0, 1.0] *)
      ~weights:[| 1.0; 0.0; 0.0; 1.0; 1.0; 1.0 |]
      ~biases:[| 0.0; 0.0; 0.0 |]
  in
  let layer2 =
    encode_layer
      ~in_dim:3
      ~out_dim:2
      (* row 0 = [1.0, 1.0, 1.0], row 1 = [-1.0, 0.0, 1.0] *)
      ~weights:[| 1.0; 1.0; 1.0; -1.0; 0.0; 1.0 |]
      ~biases:[| 0.5; 0.0 |]
  in
  let path = write_temp ~dir ~name:"net.bin" (encode_network [ layer1; layer2 ]) in
  let net = WL.load path in
  Alcotest.(check int) "num_layers" 2 (WL.num_layers net);
  Alcotest.(check int) "input_dim" 2 (WL.input_dim net);
  Alcotest.(check int) "output_dim" 2 (WL.output_dim net)

(* ── Test 2: invalid magic bytes ── *)

let test_invalid_magic () =
  let dir = Core_unix.mkdtemp "/tmp/wl_test_" in
  let layer1 =
    encode_layer
      ~in_dim:1
      ~out_dim:1
      ~weights:[| 1.0 |]
      ~biases:[| 0.0 |]
  in
  let path =
    write_temp ~dir ~name:"bad_magic.bin" (encode_network ~magic:"XXXX" [ layer1 ])
  in
  match WL.load path with
  | exception WL.Invalid_format msg ->
    Alcotest.(check bool)
      "mentions magic"
      true
      (String.is_substring msg ~substring:"magic")
  | _ -> Alcotest.fail "expected Invalid_format for bad magic"

(* ── Test 3: forward pass on a hand-computed network ──

   Network:
     layer 1 (2→3, ReLU): W = [[1,0],[0,1],[1,1]], b = [0,0,0]
     layer 2 (3→2, linear): W = [[1,1,1],[-1,0,1]], b = [0.5, 0]

   Input: [2.0, -1.0]
     pre-ReLU:  [1·2+0·(-1), 0·2+1·(-1), 1·2+1·(-1)] = [2, -1, 1]
     post-ReLU: [2, 0, 1]
     layer 2:   [1·2+1·0+1·1+0.5, (-1)·2+0·0+1·1+0] = [3.5, -1.0]
*)
let test_forward_hand_computed () =
  let dir = Core_unix.mkdtemp "/tmp/wl_test_" in
  let layer1 =
    encode_layer
      ~in_dim:2
      ~out_dim:3
      ~weights:[| 1.0; 0.0; 0.0; 1.0; 1.0; 1.0 |]
      ~biases:[| 0.0; 0.0; 0.0 |]
  in
  let layer2 =
    encode_layer
      ~in_dim:3
      ~out_dim:2
      ~weights:[| 1.0; 1.0; 1.0; -1.0; 0.0; 1.0 |]
      ~biases:[| 0.5; 0.0 |]
  in
  let path = write_temp ~dir ~name:"fwd.bin" (encode_network [ layer1; layer2 ]) in
  let net = WL.load path in
  let out = WL.forward net [| 2.0; -1.0 |] in
  Alcotest.(check int) "output length" 2 (Array.length out);
  let tol = Alcotest.float 1e-5 in
  Alcotest.(check tol) "out[0]" 3.5 out.(0);
  Alcotest.(check tol) "out[1]" (-1.0) out.(1)

(* ── Test 4: truncated file raises Invalid_format ── *)

let test_truncated () =
  let dir = Core_unix.mkdtemp "/tmp/wl_test_" in
  (* Header claims 1 layer but body is missing. *)
  let header = "SBDH" ^ u16_le 1 ^ u16_le 1 in
  let path = write_temp ~dir ~name:"truncated.bin" header in
  match WL.load path with
  | exception WL.Invalid_format _ -> ()
  | _ -> Alcotest.fail "expected Invalid_format on truncation"

(* ── Test 5: forward raises on wrong input shape ── *)

let test_forward_wrong_shape () =
  let dir = Core_unix.mkdtemp "/tmp/wl_test_" in
  let layer1 =
    encode_layer
      ~in_dim:2
      ~out_dim:1
      ~weights:[| 1.0; 1.0 |]
      ~biases:[| 0.0 |]
  in
  let path = write_temp ~dir ~name:"shape.bin" (encode_network [ layer1 ]) in
  let net = WL.load path in
  match WL.forward net [| 1.0; 2.0; 3.0 |] with
  | exception Invalid_argument _ -> ()
  | _ -> Alcotest.fail "expected Invalid_argument on wrong input shape"

let () =
  Alcotest.run
    "weights_loader"
    [ ( "loader"
      , [ Alcotest.test_case "load valid 2-layer file" `Quick test_load_valid
        ; Alcotest.test_case "invalid magic bytes" `Quick test_invalid_magic
        ; Alcotest.test_case "truncated file" `Quick test_truncated
        ] )
    ; ( "forward"
      , [ Alcotest.test_case "hand-computed network" `Quick test_forward_hand_computed
        ; Alcotest.test_case "wrong input shape" `Quick test_forward_wrong_shape
        ] )
    ]
