(** Configuration loader.

    Phase 1: returns defaults with environment overrides.
    Phase 3: TOML file parsing. *)

open! Core

let load _path =
  let default = Schema.default in
  (* Override exchange config from environment *)
  let api_key = Sys.getenv "DERIBIT_CLIENT_ID" in
  let api_secret = Sys.getenv "DERIBIT_CLIENT_SECRET" in
  let testnet =
    match Sys.getenv "DERIBIT_TESTNET" with
    | Some "false" -> false
    | _ -> true
  in
  { default with
    exchange =
      { default.exchange with
        api_key
      ; api_secret
      ; testnet
      }
  }

let default = Schema.default
