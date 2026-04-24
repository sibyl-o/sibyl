(** Pure OCaml loader for the compact deep-hedger weights binary (T1.3).

    Binary format (little-endian, v1) — must stay byte-for-byte in sync with
    [scripts/train_deep_hedger.py]'s [write_ocaml_binary]:

    {v
      offset  type      field              notes
      0       char[4]   magic              ascii 'SBDH'
      4       u16       version            currently 1
      6       u16       n_layers           number of (W, b) layers
      -- repeated n_layers times --
      +0      u32       in_dim
      +4      u32       out_dim
      +8      f32[in_dim*out_dim]
                        weights            ROW-MAJOR, shape (out_dim, in_dim)
      +       f32[out_dim]
                        biases
    v}

    Activation convention (fixed by the Python trainer): ReLU between hidden
    layers, identity on the final layer. *)

(** A single dense layer. [weights_flat] is row-major of length
    [in_dim * out_dim]; row [i] is the weights for output neuron [i]. *)
type layer =
  { in_dim : int
  ; out_dim : int
  ; weights_flat : float array  (** length in_dim * out_dim, row-major *)
  ; biases : float array         (** length out_dim *)
  }

(** A feedforward network — the ordered list of dense layers. *)
type t = { layers : layer list }

(** Raised when the binary file is malformed or uses an unsupported version. *)
exception Invalid_format of string

(** Load a weights file. Raises [Invalid_format] on bad magic, unsupported
    version, truncation, or dim mismatch between consecutive layers. *)
val load : string -> t

(** Forward pass on a single input vector.
    - ReLU is applied between hidden layers, identity on the final layer.
    - Raises [Invalid_argument] if [Array.length input <> first_layer.in_dim]. *)
val forward : t -> float array -> float array

(** Convenience: forward then return the scalar output of a single-output network.
    Raises [Invalid_argument] if the final layer has [out_dim <> 1]. *)
val forward_scalar : t -> float array -> float

(** Accessors — useful for tests and diagnostics. *)
val input_dim : t -> int

val output_dim : t -> int
val num_layers : t -> int
