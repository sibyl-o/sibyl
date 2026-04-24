(** Pure OCaml loader for the compact deep-hedger weights binary (T1.3).

    Binary format (little-endian, v1) — must stay byte-for-byte in sync with
    [scripts/train_deep_hedger.py]'s [write_ocaml_binary]:

    {v
      offset  type      field              notes
      0       char[4]   magic              ascii 'SBDH'
      4       u16       version            currently 1
      6       u16       n_layers
      -- repeated n_layers times --
      +0      u32       in_dim
      +4      u32       out_dim
      +8      f32[in_dim*out_dim]
                        weights            ROW-MAJOR (out_dim, in_dim)
      +       f32[out_dim]
                        biases
    v}

    Activation convention (fixed by the Python trainer): ReLU between hidden
    layers, identity on the final layer. *)

open! Core

type layer =
  { in_dim : int
  ; out_dim : int
  ; weights_flat : float array
  ; biases : float array
  }

type t = { layers : layer list }

exception Invalid_format of string

let magic_bytes = "SBDH"
let expected_version = 1

(* ── Little-endian readers ────────────────────── *)

let get_u16_le (buf : string) (off : int) : int =
  let b0 = Char.to_int buf.[off] in
  let b1 = Char.to_int buf.[off + 1] in
  b0 lor (b1 lsl 8)

let get_u32_le (buf : string) (off : int) : int =
  (* Result may exceed 2^30 on 64-bit OCaml; fits in an int comfortably. *)
  let b0 = Char.to_int buf.[off] in
  let b1 = Char.to_int buf.[off + 1] in
  let b2 = Char.to_int buf.[off + 2] in
  let b3 = Char.to_int buf.[off + 3] in
  b0 lor (b1 lsl 8) lor (b2 lsl 16) lor (b3 lsl 24)

let get_f32_le (buf : string) (off : int) : float =
  let bits =
    let b0 = Int32.of_int_exn (Char.to_int buf.[off]) in
    let b1 = Int32.of_int_exn (Char.to_int buf.[off + 1]) in
    let b2 = Int32.of_int_exn (Char.to_int buf.[off + 2]) in
    let b3 = Int32.of_int_exn (Char.to_int buf.[off + 3]) in
    Int32.bit_or
      (Int32.bit_or b0 (Int32.shift_left b1 8))
      (Int32.bit_or (Int32.shift_left b2 16) (Int32.shift_left b3 24))
  in
  Int32.float_of_bits bits

(* ── Loader ──────────────────────────────────── *)

let read_all_bytes (path : string) : string =
  try In_channel.read_all path with
  | Sys_error msg -> raise (Invalid_format (sprintf "file error: %s" msg))

let load (path : string) : t =
  let buf = read_all_bytes path in
  let total = String.length buf in
  if total < 8
  then raise (Invalid_format (sprintf "file too short: %d bytes" total));
  let magic_observed = String.sub buf ~pos:0 ~len:4 in
  if not (String.equal magic_observed magic_bytes)
  then
    raise
      (Invalid_format
         (sprintf "invalid magic: %S (expected %S)" magic_observed magic_bytes));
  let version = get_u16_le buf 4 in
  if version <> expected_version
  then
    raise
      (Invalid_format
         (sprintf "unsupported version: %d (expected %d)" version expected_version));
  let n_layers = get_u16_le buf 6 in
  if n_layers <= 0
  then raise (Invalid_format (sprintf "n_layers must be > 0, got %d" n_layers));
  (* Walk layers sequentially. *)
  let off = ref 8 in
  let layers = ref [] in
  for layer_idx = 0 to n_layers - 1 do
    if !off + 8 > total
    then
      raise
        (Invalid_format (sprintf "truncated layer header at layer %d" layer_idx));
    let in_dim = get_u32_le buf !off in
    let out_dim = get_u32_le buf (!off + 4) in
    if in_dim <= 0 || out_dim <= 0
    then
      raise
        (Invalid_format
           (sprintf "invalid dims at layer %d: in=%d out=%d" layer_idx in_dim out_dim));
    off := !off + 8;
    let n_weights = in_dim * out_dim in
    let w_bytes = n_weights * 4 in
    let b_bytes = out_dim * 4 in
    if !off + w_bytes + b_bytes > total
    then
      raise (Invalid_format (sprintf "truncated layer body at layer %d" layer_idx));
    let weights_flat = Array.create ~len:n_weights 0.0 in
    for i = 0 to n_weights - 1 do
      weights_flat.(i) <- get_f32_le buf (!off + (i * 4))
    done;
    off := !off + w_bytes;
    let biases = Array.create ~len:out_dim 0.0 in
    for i = 0 to out_dim - 1 do
      biases.(i) <- get_f32_le buf (!off + (i * 4))
    done;
    off := !off + b_bytes;
    layers := { in_dim; out_dim; weights_flat; biases } :: !layers
  done;
  let layers_rev = List.rev !layers in
  (* Validate dim chain. *)
  let rec check = function
    | [] | [ _ ] -> ()
    | a :: (b :: _ as rest) ->
      if a.out_dim <> b.in_dim
      then
        raise
          (Invalid_format
             (sprintf "dim mismatch: layer out=%d, next in=%d" a.out_dim b.in_dim));
      check rest
  in
  check layers_rev;
  { layers = layers_rev }

(* ── Forward pass ──────────────────────────────── *)

(** Apply one dense layer with optional ReLU. *)
let forward_layer (layer : layer) ~(apply_relu : bool) (input : float array) : float array =
  if Array.length input <> layer.in_dim
  then
    invalid_arg
      (sprintf
         "weights_loader.forward: layer expected %d inputs, got %d"
         layer.in_dim
         (Array.length input));
  Array.init layer.out_dim ~f:(fun i ->
    let sum = ref layer.biases.(i) in
    (* Row [i] of the (out_dim, in_dim) weight matrix is contiguous in
       [weights_flat] at offset [i * in_dim]. *)
    let row_off = i * layer.in_dim in
    for j = 0 to layer.in_dim - 1 do
      sum := !sum +. (layer.weights_flat.(row_off + j) *. input.(j))
    done;
    if apply_relu && Float.(!sum < 0.0) then 0.0 else !sum)

let input_dim (net : t) =
  match net.layers with
  | [] -> 0
  | l :: _ -> l.in_dim

let output_dim (net : t) =
  match List.last net.layers with
  | None -> 0
  | Some l -> l.out_dim

let num_layers (net : t) = List.length net.layers

let forward (net : t) (input : float array) : float array =
  if Array.length input <> input_dim net
  then
    invalid_arg
      (sprintf
         "weights_loader.forward: expected %d inputs, got %d"
         (input_dim net)
         (Array.length input));
  let n = List.length net.layers in
  let rec loop idx acc = function
    | [] -> acc
    | layer :: rest ->
      let apply_relu = idx < n - 1 in
      let next = forward_layer layer ~apply_relu acc in
      loop (idx + 1) next rest
  in
  loop 0 input net.layers

let forward_scalar (net : t) (input : float array) : float =
  let out = forward net input in
  if Array.length out <> 1
  then invalid_arg (sprintf "forward_scalar: expected 1 output, got %d" (Array.length out));
  out.(0)
