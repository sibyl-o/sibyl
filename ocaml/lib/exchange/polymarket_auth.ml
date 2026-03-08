(** Polymarket CLOB API authentication — HMAC-SHA256 signing.

    Polymarket L2 authentication requires five headers:
      POLY_ADDRESS    — Polygon wallet address
      POLY_SIGNATURE  — HMAC-SHA256 signature (base64url-encoded)
      POLY_TIMESTAMP  — Unix timestamp in seconds (string)
      POLY_API_KEY    — API key (UUID)
      POLY_PASSPHRASE — Passphrase

    Signature construction:
      secret_bytes = base64url_decode(api_secret)
      message = "{timestamp}{METHOD}{path}" [+ body for POST/PUT]
      signature = base64url_encode(hmac_sha256(secret_bytes, message))

    Dependencies: digestif (HMAC-SHA256), base64 *)

open! Core

type credentials =
  { api_key : string      (** UUID *)
  ; api_secret : string   (** base64url-encoded HMAC secret *)
  ; passphrase : string
  ; address : string      (** Polygon wallet address *)
  }

(** Read credentials from environment variables. *)
let from_env () : (credentials, string) Result.t =
  let get_required name =
    match Sys.getenv name with
    | Some v when not (String.is_empty v) -> Ok v
    | _ -> Error (sprintf "%s environment variable not set" name)
  in
  match
    get_required "POLYMARKET_API_KEY",
    get_required "POLYMARKET_API_SECRET",
    get_required "POLYMARKET_PASSPHRASE",
    get_required "POLYMARKET_ADDRESS"
  with
  | Ok api_key, Ok api_secret, Ok passphrase, Ok address ->
    Ok { api_key; api_secret; passphrase; address }
  | Error e, _, _, _ | _, Error e, _, _ | _, _, Error e, _ | _, _, _, Error e ->
    Error e

(** Base64url decode (URL-safe base64 with padding). *)
let base64url_decode s =
  (* Add padding if needed *)
  let padded = match String.length s mod 4 with
    | 2 -> s ^ "=="
    | 3 -> s ^ "="
    | _ -> s
  in
  (* Replace URL-safe chars with standard base64 *)
  let standard =
    String.map padded ~f:(fun c ->
      match c with '-' -> '+' | '_' -> '/' | c -> c)
  in
  Base64.decode_exn standard

(** Base64url encode (URL-safe base64 without padding). *)
let base64url_encode s =
  let encoded = Base64.encode_exn s in
  (* Replace standard base64 chars with URL-safe *)
  let url_safe =
    String.map encoded ~f:(fun c ->
      match c with '+' -> '-' | '/' -> '_' | c -> c)
  in
  (* Strip padding *)
  String.rstrip url_safe ~drop:(Char.equal '=')

(** Sign a message for Polymarket API authentication.
    message = "{timestamp}{METHOD}{path}" [+ body for POST/PUT]
    Returns base64url-encoded HMAC-SHA256 signature. *)
let sign creds ~method_ ~path ~timestamp ?(body = "") () =
  let message = sprintf "%s%s%s" timestamp (String.uppercase method_) path in
  (* Append body if non-empty (for POST/PUT) *)
  let full_message =
    if String.is_empty body then message
    else message ^ body
  in
  (* Decode the base64url-encoded secret *)
  let secret_bytes = base64url_decode creds.api_secret in
  (* Compute HMAC-SHA256 *)
  let hmac = Digestif.SHA256.hmac_string ~key:secret_bytes full_message in
  let hmac_bytes = Digestif.SHA256.to_raw_string hmac in
  base64url_encode hmac_bytes

(** Generate authentication headers for a Polymarket API request.
    Returns [(header_name, header_value)] list with 5 entries. *)
let auth_headers creds ~method_ ~path ?(body = "") () : (string * string) list =
  let timestamp = Int.to_string (Float.to_int (Core_unix.gettimeofday ())) in
  let signature = sign creds ~method_ ~path ~timestamp ~body () in
  [ "POLY_ADDRESS", creds.address
  ; "POLY_SIGNATURE", signature
  ; "POLY_TIMESTAMP", timestamp
  ; "POLY_API_KEY", creds.api_key
  ; "POLY_PASSPHRASE", creds.passphrase
  ]

(** Base URLs. *)
let clob_url = "https://clob.polymarket.com"
let gamma_url = "https://gamma-api.polymarket.com"
let data_url = "https://data-api.polymarket.com"
