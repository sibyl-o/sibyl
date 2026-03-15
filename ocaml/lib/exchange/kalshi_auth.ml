(** Kalshi API authentication — RSA-PSS signing.

    Kalshi requires three headers on every authenticated request:
      KALSHI-ACCESS-KEY       — API key ID
      KALSHI-ACCESS-TIMESTAMP — Unix timestamp in milliseconds (string)
      KALSHI-ACCESS-SIGNATURE — Base64-encoded RSA-PSS signature

    Signature construction:
      message = "{timestamp_ms}{METHOD}{path}"    (path stripped of query params)
      Sign with RSA-PSS (SHA-256, salt_length=32)
      Base64-encode the result

    PEM loading: reads KALSHI_PRIVATE_KEY env var (inline PEM or file path).

    Dependencies: mirage-crypto-pk, x509 (PEM parsing), base64 *)

open! Core

(* PSS with SHA-256, salt_length defaults to digest_size = 32 *)
module PSS_SHA256 = Mirage_crypto_pk.Rsa.PSS (Mirage_crypto.Hash.SHA256)

type credentials =
  { key_id : string
  ; private_key : Mirage_crypto_pk.Rsa.priv
  }

(** Load PEM-encoded RSA private key from string.
    Supports both "RSA PRIVATE KEY" (PKCS#1) and "PRIVATE KEY" (PKCS#8). *)
let load_pem_key (pem_data : string) : (Mirage_crypto_pk.Rsa.priv, string) Result.t =
  let cs = Cstruct.of_string pem_data in
  match X509.Private_key.decode_pem cs with
  | Ok (`RSA priv) -> Ok priv
  | Ok _ -> Error "Kalshi key must be RSA, got different key type"
  | Error (`Msg e) -> Error (sprintf "PEM decode failed: %s" e)

(** Read credentials from environment variables.
    KALSHI_KEY_ID       — API key ID
    KALSHI_PRIVATE_KEY  — PEM string (inline) or file path *)
let from_env () : (credentials, string) Result.t =
  let key_id =
    match Sys.getenv "KALSHI_KEY_ID" with
    | Some k when not (String.is_empty k) -> Ok k
    | _ -> Error "KALSHI_KEY_ID environment variable not set"
  in
  let private_key =
    match Sys.getenv "KALSHI_PRIVATE_KEY" with
    | Some data when not (String.is_empty data) ->
      (* If starts with "-----", treat as inline PEM; otherwise file path *)
      let pem_data =
        if String.is_prefix data ~prefix:"-----" then data
        else begin
          try In_channel.read_all data
          with exn ->
            failwith (sprintf "Cannot read key file '%s': %s" data (Exn.to_string exn))
        end
      in
      load_pem_key pem_data
    | _ -> Error "KALSHI_PRIVATE_KEY environment variable not set"
  in
  match key_id, private_key with
  | Ok kid, Ok pk -> Ok { key_id = kid; private_key = pk }
  | Error e, _ | _, Error e -> Error e

(** Sign a message for Kalshi API authentication.
    message = "{timestamp_ms}{METHOD}{path}"
    Returns base64-encoded RSA-PSS signature. *)
let sign creds ~method_ ~path ~timestamp_ms =
  (* Strip query parameters from path *)
  let clean_path =
    match String.lsplit2 path ~on:'?' with
    | Some (p, _) -> p
    | None -> path
  in
  (* Kalshi signs the full API path including /trade-api/v2 prefix.
     The caller passes relative paths like /portfolio/orders. *)
  let full_path = "/trade-api/v2" ^ clean_path in
  let message = sprintf "%s%s%s" timestamp_ms (String.uppercase method_) full_path in
  let msg_cs = Cstruct.of_string message in
  (* RSA-PSS sign with SHA-256, salt_length = digest_size = 32 bytes *)
  let signature = PSS_SHA256.sign ~key:creds.private_key (`Message msg_cs) in
  Base64.encode_exn (Cstruct.to_string signature)

(** Generate authentication headers for a Kalshi API request.
    Returns [(header_name, header_value)] list with 3 entries. *)
let auth_headers creds ~method_ ~path : (string * string) list =
  let timestamp_ms =
    Int63.to_string
      (Int63.of_float (Core_unix.gettimeofday () *. 1000.0))
  in
  let signature = sign creds ~method_ ~path ~timestamp_ms in
  [ "KALSHI-ACCESS-KEY", creds.key_id
  ; "KALSHI-ACCESS-TIMESTAMP", timestamp_ms
  ; "KALSHI-ACCESS-SIGNATURE", signature
  ]

(** Base URLs. *)
let api_url ~demo =
  if demo then "https://demo-api.kalshi.co/trade-api/v2"
  else "https://api.elections.kalshi.com/trade-api/v2"
