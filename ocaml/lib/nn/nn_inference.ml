(** Pure OCaml neural network inference engine.

    Loads MLP weights from JSON, runs forward passes using float arrays.
    No external ML dependencies — just matrix-vector multiplication with
    ReLU/Tanh/Linear activations.

    Design: 80→64→32→1 (deep hedging) = 7,265 params ≈ 150KB JSON.
    Inference runs in <100μs per tick — fast enough for trading loops. *)

open! Core

(** Activation function applied element-wise after affine transform. *)
type activation = Relu | Tanh | Linear

(** A single dense layer: out[i] = activation(sum_j(W[i][j] * in[j]) + bias[i]). *)
type layer =
  { weights : float array array   (** (out_dim, in_dim) row-major *)
  ; biases : float array           (** (out_dim,) *)
  ; activation : activation
  }

(** A feedforward network — list of layers applied sequentially. *)
type t =
  { layers : layer list
  ; input_dim : int
  ; output_dim : int
  }

(** Feature normalizer: z-score with division-by-zero protection. *)
type normalizer =
  { means : float array
  ; stds : float array
  }

(* ── Activation helpers ───────────────────────── *)

let apply_activation act x =
  match act with
  | Relu -> Float.max 0.0 x
  | Tanh -> Float.tanh x
  | Linear -> x

let activation_of_string = function
  | "relu" -> Ok Relu
  | "tanh" -> Ok Tanh
  | "linear" -> Ok Linear
  | s -> Error (sprintf "unknown activation: %s" s)

(* ── JSON loading ─────────────────────────────── *)

(** Convert a JSON number to float, handling both `Int and `Float. *)
let json_to_float (j : Yojson.Safe.t) : float =
  match j with
  | `Float f -> f
  | `Int i -> Float.of_int i
  | `Intlit s -> Float.of_string s
  | _ -> failwith "expected numeric value"

(** Parse a single layer from a Yojson value. *)
let parse_layer (json : Yojson.Safe.t) : (layer, string) result =
  try
    let assoc = Yojson.Safe.Util.to_assoc json in
    let get key = List.Assoc.find_exn assoc key ~equal:String.equal in
    (* Parse weights: list of lists of floats *)
    let weights =
      get "weights"
      |> Yojson.Safe.Util.to_list
      |> List.map ~f:(fun row ->
        row
        |> Yojson.Safe.Util.to_list
        |> List.map ~f:json_to_float
        |> Array.of_list)
      |> Array.of_list
    in
    (* Parse biases: list of floats *)
    let biases =
      get "biases"
      |> Yojson.Safe.Util.to_list
      |> List.map ~f:json_to_float
      |> Array.of_list
    in
    (* Parse activation *)
    let act_str = get "activation" |> Yojson.Safe.Util.to_string in
    match activation_of_string act_str with
    | Error e -> Error e
    | Ok activation ->
      if Array.length weights <> Array.length biases
      then Error "weights rows != biases length"
      else Ok { weights; biases; activation }
  with
  | exn -> Error (sprintf "parse_layer: %s" (Exn.to_string exn))

(** Parse a network from an already-decoded JSON value.
    Schema: \{ "layers": [\{ "weights": [[...]], "biases": [...], "activation": "relu" \}] \}.

    This is the single canonical parser. [load] (file), [load_from_string]
    (stdin / IPC payload / socket frame), and the `nn-forward` CLI subcommand
    all funnel through here so every input source shares one decoder — keep it
    that way when the persistent `serve` daemon lands. *)
let of_json (json : Yojson.Safe.t) : (t, string) result =
  try
    let layers_json =
      json
      |> Yojson.Safe.Util.member "layers"
      |> Yojson.Safe.Util.to_list
    in
    if List.is_empty layers_json
    then Error "empty layers list"
    else
      let rec parse_all acc = function
        | [] -> Ok (List.rev acc)
        | j :: rest ->
          (match parse_layer j with
           | Error e -> Error e
           | Ok layer -> parse_all (layer :: acc) rest)
      in
      match parse_all [] layers_json with
      | Error e -> Error e
      | Ok layers ->
        (* Validate dimension chain *)
        let rec check_dims = function
          | [] | [ _ ] -> Ok ()
          | a :: (b :: _ as rest) ->
            let a_out = Array.length a.weights in
            let b_in = if Array.length b.weights > 0 then Array.length b.weights.(0) else 0 in
            if a_out <> b_in
            then Error (sprintf "dim mismatch: layer out=%d, next in=%d" a_out b_in)
            else check_dims rest
        in
        (match check_dims layers with
         | Error e -> Error e
         | Ok () ->
           let first = List.hd_exn layers in
           let last = List.last_exn layers in
           let input_dim =
             if Array.length first.weights > 0 then Array.length first.weights.(0) else 0
           in
           let output_dim = Array.length last.weights in
           Ok { layers; input_dim; output_dim })
  with
  | exn -> Error (sprintf "of_json: %s" (Exn.to_string exn))

(** Parse a network from a JSON string (stdin, IPC payload, socket frame). *)
let load_from_string (content : string) : (t, string) result =
  match Or_error.try_with (fun () -> Yojson.Safe.from_string content) with
  | Error err -> Error (sprintf "load: invalid JSON: %s" (Error.to_string_hum err))
  | Ok json -> of_json json

(** Load a network from a JSON file. Thin wrapper over [load_from_string]. *)
let load (path : string) : (t, string) result =
  match Or_error.try_with (fun () -> In_channel.read_all path) with
  | Error err -> Error (sprintf "file error: %s" (Error.to_string_hum err))
  | Ok content -> load_from_string content

(* ── Forward pass ─────────────────────────────── *)

(** Run a single layer: affine transform + activation. *)
let forward_layer (layer : layer) (input : float array) : float array =
  let out_dim = Array.length layer.weights in
  Array.init out_dim ~f:(fun i ->
    let row = layer.weights.(i) in
    let in_dim = Array.length row in
    let sum = ref layer.biases.(i) in
    for j = 0 to in_dim - 1 do
      sum := !sum +. (row.(j) *. input.(j))
    done;
    apply_activation layer.activation !sum)

(** Forward pass through all layers.
    @raise Invalid_argument if input dimension mismatches. *)
let forward (net : t) (input : float array) : float array =
  if Array.length input <> net.input_dim
  then
    invalid_arg
      (sprintf "nn_inference.forward: expected %d inputs, got %d"
         net.input_dim (Array.length input));
  List.fold net.layers ~init:input ~f:(fun acc layer ->
    forward_layer layer acc)

(** Convenience: forward pass returning a scalar (for single-output networks). *)
let forward_scalar (net : t) (input : float array) : float =
  let output = forward net input in
  if Array.length output <> 1
  then
    invalid_arg
      (sprintf "forward_scalar: expected 1 output, got %d" (Array.length output));
  output.(0)

(* ── Normalization ────────────────────────────── *)

(** Z-score normalize: (x - mean) / max(std, 1e-8). *)
let normalize (norm : normalizer) (input : float array) : float array =
  Array.mapi input ~f:(fun i x ->
    let std = Float.max norm.stds.(i) 1e-8 in
    (x -. norm.means.(i)) /. std)

(** Parse a normalizer from an already-decoded JSON value:
    \{ "means": [...], "stds": [...] \}. Canonical decoder (see [of_json]). *)
let normalizer_of_json (json : Yojson.Safe.t) : (normalizer, string) result =
  try
    let means =
      json
      |> Yojson.Safe.Util.member "means"
      |> Yojson.Safe.Util.to_list
      |> List.map ~f:json_to_float
      |> Array.of_list
    in
    let stds =
      json
      |> Yojson.Safe.Util.member "stds"
      |> Yojson.Safe.Util.to_list
      |> List.map ~f:json_to_float
      |> Array.of_list
    in
    if Array.length means <> Array.length stds
    then Error "means and stds length mismatch"
    else Ok { means; stds }
  with
  | exn -> Error (sprintf "load_normalizer: %s" (Exn.to_string exn))

(** Parse a normalizer from a JSON string (stdin / IPC payload). *)
let load_normalizer_from_string (content : string) : (normalizer, string) result =
  match Or_error.try_with (fun () -> Yojson.Safe.from_string content) with
  | Error err -> Error (sprintf "load_normalizer: invalid JSON: %s" (Error.to_string_hum err))
  | Ok json -> normalizer_of_json json

(** Load normalizer from a JSON file. Thin wrapper over [load_normalizer_from_string]. *)
let load_normalizer (path : string) : (normalizer, string) result =
  match Or_error.try_with (fun () -> In_channel.read_all path) with
  | Error err -> Error (sprintf "load_normalizer file error: %s" (Error.to_string_hum err))
  | Ok content -> load_normalizer_from_string content
