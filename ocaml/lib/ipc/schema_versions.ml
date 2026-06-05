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
  ; order_request : int            (** order_request *)
  ; order_response : int           (** order_response *)
  ; signal_queue : int             (** signal_queue *)
  ; regime_ipc : int               (** regime_ipc *)
  ; vol_regime_ipc : int           (** vol_regime_ipc *)
  ; instrument : int               (** canonical instrument_id encoder
                                       version. v1 (2026-05-18): initial
                                       — Python's EXPECTED_VERSIONS had
                                       "instrument" since the
                                       ``Sibyl_pricing.instrument_id``
                                       canonical encoder landed, but the
                                       OCaml registry never tracked it,
                                       so every Python reader logged
                                       "IPC schema missing for
                                       instrument" warnings at startup.
                                       Closes Phase C6 of plan
                                       2026-05-18_v17-stack-comprehensive-fix-plan.md. *)
  ; option_intent : int            (** OptionIntent (Phase 3 WS-D, PR #798):
                                       OCaml→Python Intent-Ack execution
                                       intent. v1 initial. *)
  ; option_ack : int               (** OptionAck (Phase 3 WS-D, PR #798):
                                       Python→OCaml execution ack. v1. *)
  ; written_at : string
  }
[@@deriving yojson]

(** Canonical versions — bump when you change message.ml types. *)
let current : registry =
  { options_chain = 1
  ; options_market_data = 1
  ; portfolio_greeks = 1
  ; earnings_calendar = 1
  (* v2 (2026-05-10): position_entry adds optional [asset_class : string
     option [@yojson.option]] so per-broker reconcilers can tag exposures
     (us_equity / us_option / crypto / ...) for downstream OCaml-DX
     consumers without having to infer from the instrument string. v1
     payloads still parse cleanly because the field is omitted entirely
     when [None]. *)
  (* v3 (2026-05-15, R-P1-2): position_ledger adds optional
     [correlation_id : string option [@yojson.option]] for cross-language
     trace propagation. v2 payloads still parse cleanly. *)
  ; positions = 3
  (* R-P1-2 bumps: halt_state + heartbeat add optional [correlation_id]. *)
  ; halt = 2
  ; heartbeat = 2
  ; contract_edges = 1
  ; leader_signals = 1
  ; order_request = 1
  ; order_response = 1
  (* R-P1-2 (2026-05-15): three message types not previously tracked in
     the registry now opt in so version drift is visible at startup. All
     three add only the optional [correlation_id] field. *)
  ; signal_queue = 2
  ; regime_ipc = 2
  ; vol_regime_ipc = 2
  ; instrument = 1  (* Phase C6 (2026-05-18): match Python's EXPECTED_VERSIONS *)
  ; option_intent = 1  (* Phase 3 WS-D (2026-06-05): Intent-Ack wire contract, PR #798 *)
  ; option_ack = 1
  ; written_at = ""  (* filled at write time *)
  }

(** Serialize to JSON string with current timestamp. *)
let to_json_string () =
  let reg = { current with
    written_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc) }
  in
  Yojson.Safe.pretty_to_string (yojson_of_registry reg) ^ "\n"
