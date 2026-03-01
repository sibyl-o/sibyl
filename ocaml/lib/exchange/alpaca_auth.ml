(** Alpaca API authentication — header-based key/secret.

    Reads credentials from environment variables:
      - ALPACA_API_KEY    (or APCA_API_KEY_ID)
      - ALPACA_API_SECRET (or APCA_API_SECRET_KEY)
      - ALPACA_PAPER      ("true" for paper trading, default true)

    Paper URL: https://paper-api.alpaca.markets
    Live URL:  https://api.alpaca.markets
    Data URL:  https://data.alpaca.markets *)

open! Core

type credentials =
  { api_key : string
  ; api_secret : string
  ; paper : bool
  }

(** Base URL for trading API. *)
let trading_url creds =
  if creds.paper then "https://paper-api.alpaca.markets"
  else "https://api.alpaca.markets"

(** Base URL for market data API. *)
let data_url _creds = "https://data.alpaca.markets"

(** HTTP headers for Alpaca authentication. *)
let auth_headers creds : (string * string) list =
  [ "APCA-API-KEY-ID", creds.api_key
  ; "APCA-API-SECRET-KEY", creds.api_secret
  ]

(** Read credentials from environment variables.
    Returns Error if required variables are missing. *)
let from_env () : (credentials, string) Result.t =
  let api_key =
    match Sys.getenv "ALPACA_API_KEY" with
    | Some k -> Some k
    | None -> Sys.getenv "APCA_API_KEY_ID"
  in
  let api_secret =
    match Sys.getenv "ALPACA_API_SECRET" with
    | Some s -> Some s
    | None -> Sys.getenv "APCA_API_SECRET_KEY"
  in
  let paper =
    match Sys.getenv "ALPACA_PAPER" with
    | Some "false" -> false
    | _ -> true  (* default to paper for safety *)
  in
  match api_key, api_secret with
  | Some key, Some secret ->
    Ok { api_key = key; api_secret = secret; paper }
  | None, _ -> Error "ALPACA_API_KEY (or APCA_API_KEY_ID) not set"
  | _, None -> Error "ALPACA_API_SECRET (or APCA_API_SECRET_KEY) not set"
