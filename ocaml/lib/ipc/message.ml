(** IPC message types for Sibyl ↔ DX communication.

    JSON-line protocol over Unix domain socket.
    Phase 5: full implementation. Phase 1: type definitions only. *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv

(** Messages from Sibyl (Python) to DX (OCaml). *)
type sibyl_message =
  | Signal of
      { instrument : string
      ; regime : int  (** 0=bull, 1=neutral, 2=bear *)
      ; vol_features : (string * float) list
      }
  | Heartbeat of { timestamp : float }
[@@deriving sexp, yojson]

(** Messages from DX (OCaml) to Sibyl (Python). *)
type dx_message =
  | Position_update of
      { instrument : string
      ; delta : float
      ; quantity : int
      }
  | Greeks_snapshot of
      { delta : float
      ; gamma : float
      ; theta : float
      ; vega : float
      }
  | Heartbeat of { timestamp : float }
[@@deriving sexp, yojson]
