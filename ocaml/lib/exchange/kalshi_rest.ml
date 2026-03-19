(** Kalshi REST transport — HTTP client with retry and rate limiting.

    Uses cohttp-async for HTTP. Provides GET/POST/DELETE with:
      - RSA-PSS auth headers injected automatically
      - JSON request/response bodies
      - Retry on 429 (rate limit) and 5xx (server error), up to 3 attempts
      - Rate limiter: 20 read/sec, 10 write/sec *)

open! Core
open! Async

type t =
  { credentials : Kalshi_auth.credentials
  ; rate_limiter : Rate_limiter.t
  ; demo : bool
  }

let create ~credentials ?(demo = true) () =
  (* Kalshi: 20 non-matching/sec, 10 matching/sec *)
  let rate_limiter =
    Rate_limiter.create ~matching_rate:8.0 ~non_matching_rate:18.0 ()
  in
  { credentials; rate_limiter; demo }

(** Build full URL from base + path. *)
let build_url t path =
  sprintf "%s%s" (Kalshi_auth.api_url ~demo:t.demo) path

(** Build cohttp headers with Kalshi auth.
    Includes Connection: keep-alive for TCP connection reuse. *)
let make_headers creds ~method_ ~path =
  let auth = Kalshi_auth.auth_headers creds ~method_ ~path in
  let headers =
    ("Content-Type", "application/json")
    :: ("Accept", "application/json")
    :: ("Connection", "keep-alive")
    :: auth
  in
  Cohttp.Header.of_list headers

(** Execute an HTTP request with retry logic.
    Retries on 429 and 5xx, exponential backoff 200ms → 400ms → 800ms. *)
let request_with_retry t ~meth ~path ?body () =
  let url = build_url t path in
  let method_str = match meth with
    | `GET -> "GET" | `POST -> "POST" | `DELETE -> "DELETE" | _ -> "GET"
  in
  let max_retries = 3 in
  let rec loop attempt backoff_ms =
    if attempt > max_retries then
      return (Error (sprintf "Max retries (%d) exceeded for %s" max_retries url))
    else begin
      (* Rate limit: POST/DELETE = matching, GET = non-matching *)
      let%bind () = match meth with
        | `POST | `DELETE -> Rate_limiter.acquire_matching t.rate_limiter
        | _ -> Rate_limiter.acquire_non_matching t.rate_limiter
      in
      let headers = make_headers t.credentials ~method_:method_str ~path in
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
          (sprintf "Kalshi %d: %s" code body_str)))
      else
        return (Error (Exchange_error.tag Fatal
          (sprintf "Kalshi HTTP %d: %s" code body_str)))
    end
  in
  loop 1 200

(** GET request. *)
let get t path =
  request_with_retry t ~meth:`GET ~path ()

(** POST request with JSON body. *)
let post t path ~body =
  request_with_retry t ~meth:`POST ~path ~body ()

(** DELETE request with optional JSON body. *)
let delete t path ?body () =
  request_with_retry t ~meth:`DELETE ~path ?body ()
