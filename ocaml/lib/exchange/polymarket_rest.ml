(** Polymarket REST transport — HTTP client with retry and rate limiting.

    Three base URLs:
      CLOB  — authenticated (orders, balances)
      Gamma — unauthenticated (market discovery)
      Data  — unauthenticated (positions, historical) *)

open! Core
open! Async

type t =
  { credentials : Polymarket_auth.credentials
  ; rate_limiter : Rate_limiter.t
  }

let create ~credentials =
  let rate_limiter =
    Rate_limiter.create ~matching_rate:8.0 ~non_matching_rate:18.0 ()
  in
  { credentials; rate_limiter }

(** Build cohttp headers with Polymarket auth (for CLOB endpoints).
    Includes Connection: keep-alive for TCP connection reuse. *)
let make_auth_headers creds ~method_ ~path ?(body = "") () =
  let auth = Polymarket_auth.auth_headers creds ~method_ ~path ~body () in
  let headers =
    ("Content-Type", "application/json")
    :: ("Accept", "application/json")
    :: ("Connection", "keep-alive")
    :: auth
  in
  Cohttp.Header.of_list headers

(** Build cohttp headers without auth (for Gamma/Data endpoints).
    Includes Connection: keep-alive for TCP connection reuse. *)
let make_headers () =
  Cohttp.Header.of_list
    [ "Content-Type", "application/json"
    ; "Accept", "application/json"
    ; "Connection", "keep-alive"
    ]

(** Execute an HTTP request with retry logic.
    Retries on 429 and 5xx, exponential backoff. *)
let request_with_retry t ~meth ~url ~headers ?body () =
  let max_retries = 3 in
  let rec loop attempt backoff_ms =
    if attempt > max_retries then
      return (Error (sprintf "Max retries (%d) exceeded for %s" max_retries url))
    else begin
      let%bind () = match meth with
        | `POST | `DELETE -> Rate_limiter.acquire_matching t.rate_limiter
        | _ -> Rate_limiter.acquire_non_matching t.rate_limiter
      in
      let uri = Uri.of_string url in
      let body_cohttp = match body with
        | Some json ->
          Some (Cohttp_async.Body.of_string (Yojson.Safe.to_string json))
        | None -> None
      in
      let%bind response, resp_body =
        match meth, body_cohttp with
        | `GET, _ ->
          Cohttp_async.Client.get ~headers uri
        | `POST, Some b ->
          Cohttp_async.Client.post ~headers ~body:b uri
        | `POST, None ->
          Cohttp_async.Client.post ~headers uri
        | `DELETE, Some b ->
          Cohttp_async.Client.delete ~headers ~body:b uri
        | `DELETE, None ->
          Cohttp_async.Client.delete ~headers uri
        | _ ->
          Cohttp_async.Client.get ~headers uri
      in
      let status = Cohttp.Response.status response in
      let code = Cohttp.Code.code_of_status status in
      let%bind body_str = Cohttp_async.Body.to_string resp_body in
      if code >= 200 && code < 300 then begin
        if String.is_empty body_str then
          return (Ok (`Assoc []))
        else
          match Yojson.Safe.from_string body_str with
          | json -> return (Ok json)
          | exception exn ->
            return (Error (sprintf "JSON parse error: %s" (Exn.to_string exn)))
      end
      else if code = 429 || (code >= 500 && code < 600) then begin
        let%bind () = after (Time_float.Span.of_ms (Float.of_int backoff_ms)) in
        loop (attempt + 1) (backoff_ms * 2)
      end
      else if code = 403 || code = 401 then
        return (Error (Exchange_error.tag Auth_failed
          (sprintf "Polymarket %d: %s" code body_str)))
      else
        return (Error (Exchange_error.tag Fatal
          (sprintf "Polymarket HTTP %d: %s" code body_str)))
    end
  in
  loop 1 200

(** Strip query parameters from path for signing.
    Polymarket HMAC signs only the path prefix, not query string. *)
let sign_path path =
  match String.lsplit2 path ~on:'?' with
  | Some (prefix, _) -> prefix
  | None -> path

(** Authenticated GET to CLOB API. *)
let get_clob t path =
  let url = sprintf "%s%s" Polymarket_auth.clob_url path in
  let headers = make_auth_headers t.credentials ~method_:"GET" ~path:(sign_path path) () in
  request_with_retry t ~meth:`GET ~url ~headers ()

(** Authenticated POST to CLOB API. *)
let post_clob t path ~body =
  let body_str = Yojson.Safe.to_string body in
  let url = sprintf "%s%s" Polymarket_auth.clob_url path in
  let headers =
    make_auth_headers t.credentials ~method_:"POST" ~path:(sign_path path) ~body:body_str ()
  in
  request_with_retry t ~meth:`POST ~url ~headers ~body ()

(** Authenticated DELETE to CLOB API. *)
let delete_clob t path ~body =
  let body_str = Yojson.Safe.to_string body in
  let url = sprintf "%s%s" Polymarket_auth.clob_url path in
  let headers =
    make_auth_headers t.credentials ~method_:"DELETE" ~path:(sign_path path) ~body:body_str ()
  in
  request_with_retry t ~meth:`DELETE ~url ~headers ~body ()

(** Unauthenticated GET to Gamma API (market discovery). *)
let get_gamma t path =
  let url = sprintf "%s%s" Polymarket_auth.gamma_url path in
  let headers = make_headers () in
  request_with_retry t ~meth:`GET ~url ~headers ()

(** Unauthenticated GET to Data API (positions, historical). *)
let get_data t path =
  let url = sprintf "%s%s" Polymarket_auth.data_url path in
  let headers = make_headers () in
  request_with_retry t ~meth:`GET ~url ~headers ()
