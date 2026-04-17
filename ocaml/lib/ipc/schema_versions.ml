(** IPC schema version registry — canonical source of truth for message versions.

    Bump the version when you add, remove, rename, or retype a field in a
    message record in [message.ml]. Python readers check compatibility at
    startup via [schema_versions.json].

    Rules:
    - Additive changes (new optional field): bump minor — Python should read
      compatibly with older versions.
    - Breaking changes (rename, remove, retype): bump major — Python MUST
      also update to match.

    We encode as a single int for now (no semver complexity): readers check
    `my_expected >= written` for forward compat, log warning on mismatch. *)

open! Core
open Ppx_yojson_conv_lib.Yojson_conv.Primitives

(** Version of each message type. Bump when record schema changes. *)
type registry =
  { options_chain : int            (** options_chain_queue *)
  ; options_market_data : int      (** options_market_data_queue *)
  ; portfolio_greeks : int         (** portfolio_greeks_ipc *)
  ; earnings_calendar : int        (** earnings_calendar_ipc *)
  ; positions : int                (** position_ledger *)
  ; halt : int                     (** halt_state *)
  ; heartbeat : int                (** heartbeat *)
  ; contract_edges : int           (** contract_edges list *)
  ; leader_signals : int           (** leader_signals *)
  ; copy_fills : int               (** copy_fills *)
  ; order_request : int            (** order_request *)
  ; order_response : int           (** order_response *)
  ; written_at : string
  }
[@@deriving yojson]

(** Canonical versions — bump when you change message.ml types. *)
let current : registry =
  { options_chain = 1
  ; options_market_data = 1
  ; portfolio_greeks = 1
  ; earnings_calendar = 1
  ; positions = 1
  ; halt = 1
  ; heartbeat = 1
  ; contract_edges = 1
  ; leader_signals = 1
  ; copy_fills = 1
  ; order_request = 1
  ; order_response = 1
  ; written_at = ""  (* filled at write time *)
  }

(** Serialize to JSON string with current timestamp. *)
let to_json_string () =
  let reg = { current with
    written_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc) }
  in
  Yojson.Safe.pretty_to_string (yojson_of_registry reg) ^ "\n"
