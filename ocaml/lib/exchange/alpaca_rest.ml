(** Alpaca REST transport — HTTP client with retry and rate limiting.

    Uses cohttp-async for HTTP. Provides GET/POST/DELETE with:
      - Auth headers injected automatically
      - JSON request/response bodies
      - Retry on 429 (rate limit) and 5xx (server error), up to 3 attempts
      - Rate limiter (3 requests/sec) *)

open! Core
open! Async

type t =
  { credentials : Alpaca_auth.credentials
  ; rate_limiter : Rate_limiter.t
  ; http_timeout_s : float
  ; breaker : Circuit_breaker.t
  }

let create ?(http_timeout_s = Http_deadline.default_http_timeout_s) ~credentials () =
  { credentials
  ; rate_limiter = Rate_limiter.create ()
  ; http_timeout_s
  ; breaker = Circuit_breaker.create ()
  }

(** Guard the whole request (one breaker record per call, not per retry
    attempt): reject fast while the breaker is open, otherwise run [body]
    and record success/failure based on its outcome. *)
let with_breaker breaker ~now (body : unit -> ('a, string) Result.t Deferred.t)
  : ('a, string) Result.t Deferred.t =
  match Circuit_breaker.before_request breaker ~now:(now ()) with
  | `Reject reason -> return (Error (sprintf "alpaca: %s" reason))
  | `Allow ->
    let%bind r = body () in
    (match r with
     | Ok _ as ok -> Circuit_breaker.record_success breaker; return ok
     | Error _ as err -> Circuit_breaker.record_failure breaker ~now:(now ()); return err)

let for_testing_with_breaker = with_breaker

(** Build full URL from base + path. *)
let build_url ~base path =
  sprintf "%s%s" base path

(** Build cohttp headers from Alpaca auth + content type. *)
let make_headers creds =
  let auth = Alpaca_auth.auth_headers creds in
  let headers =
    ("Content-Type", "application/json")
    :: ("Accept", "application/json")
    :: auth
  in
  Cohttp.Header.of_list headers

(** Execute an HTTP request with retry logic.
    Retries on 429 (rate limit), 5xx (server error), and a per-attempt
    transport failure (deadline timeout or a raised connection exception —
    see [Http_deadline]), up to 3 attempts. *)
let request_with_retry t ~meth ~url ?body () =
  with_breaker t.breaker ~now:Time_ns.now (fun () ->
  let max_retries = 3 in
  let rec loop attempt backoff_ms =
    if attempt > max_retries then
      return (Error (sprintf "Max retries (%d) exceeded for %s" max_retries url))
    else begin
      let%bind () = Rate_limiter.acquire_non_matching t.rate_limiter in
      let headers = make_headers t.credentials in
      let uri = Uri.of_string url in
      let body_cohttp = match body with
        | Some json ->
          Some (Cohttp_async.Body.of_string (Yojson.Safe.to_string json))
        | None -> None
      in
      (* A transport failure (timeout or raised connection exception) is
         retried with the same exponential backoff as the 429/5xx path
         below; once [max_retries] attempts are exhausted it surfaces its
         own descriptive Error instead of falling through to the generic
         "Max retries exceeded" message above. *)
      let retry_or_give_up reason =
        if attempt >= max_retries then
          return (Error reason)
        else begin
          let%bind () = after (Time_float.Span.of_ms (Float.of_int backoff_ms)) in
          loop (attempt + 1) (backoff_ms * 2)
        end
      in
      let%bind attempt_result =
        Monitor.try_with ~run:`Now ~rest:`Log (fun () ->
          Clock.with_timeout (sec t.http_timeout_s)
            (* Read the response body INSIDE the deadline/breaker-protected
               region: a server that sends headers then stalls the body is
               bounded by [with_timeout], and any exception from [to_string]
               (e.g. the [~interrupt] tearing down the socket mid-transfer) is
               caught by [Monitor.try_with] and recorded/retried instead of
               escaping [request_with_retry]/[with_breaker]. *)
            (let%bind response, resp_body =
               (match meth, body_cohttp with
                | `GET, _ ->
                  Cohttp_async.Client.get ~interrupt:(Clock.after (sec t.http_timeout_s)) ~headers uri
                | `POST, Some b ->
                  Cohttp_async.Client.post ~interrupt:(Clock.after (sec t.http_timeout_s)) ~headers ~body:b uri
                | `POST, None ->
                  Cohttp_async.Client.post ~interrupt:(Clock.after (sec t.http_timeout_s)) ~headers uri
                | `DELETE, _ ->
                  Cohttp_async.Client.delete ~interrupt:(Clock.after (sec t.http_timeout_s)) ~headers uri
                | _ ->
                  Cohttp_async.Client.get ~interrupt:(Clock.after (sec t.http_timeout_s)) ~headers uri)
             in
             let%bind body_str = Cohttp_async.Body.to_string resp_body in
             return (response, body_str)))
      in
      match attempt_result with
      | Error exn ->
        (* Raised connection exception (e.g. connection refused/reset) —
           don't let it escape the retry loop; treat it like the other
           retryable transport failures. *)
        retry_or_give_up
          (sprintf "Alpaca connection error (max retries %d exceeded) for %s: %s"
             max_retries url (Exn.to_string exn))
      | Ok `Timeout ->
        retry_or_give_up
          (sprintf "Alpaca request timed out after %.1fs (max retries %d exceeded) for %s"
             t.http_timeout_s max_retries url)
      | Ok (`Result (response, body_str)) ->
        let status = Cohttp.Response.status response in
        let code = Cohttp.Code.code_of_status status in
        (* body_str was already read inside the deadline/breaker-protected
           region above; only the code dispatch + JSON parse remain here. *)
        if code >= 200 && code < 300 then begin
          (* Success — parse JSON *)
          match Yojson.Safe.from_string body_str with
          | json -> return (Ok json)
          | exception exn ->
            return (Error (sprintf "JSON parse error: %s" (Exn.to_string exn)))
        end
        else if code = 429 || (code >= 500 && code < 600) then begin
          (* Retriable — exponential backoff *)
          let%bind () = after (Time_float.Span.of_ms (Float.of_int backoff_ms)) in
          loop (attempt + 1) (backoff_ms * 2)
        end
        else if code = 403 then
          return (Error (Exchange_error.tag Auth_failed
            (sprintf "Alpaca 403 Forbidden: %s" body_str)))
        else if code = 401 then
          return (Error (Exchange_error.tag Auth_failed
            (sprintf "Alpaca 401 Unauthorized: %s" body_str)))
        else
          return (Error (Exchange_error.tag Fatal
            (sprintf "Alpaca HTTP %d: %s" code body_str)))
    end
  in
  loop 1 200)

(** GET request. *)
let get t ~base_url path =
  let url = build_url ~base:base_url path in
  request_with_retry t ~meth:`GET ~url ()

(** POST request with JSON body. *)
let post t ~base_url path ~body =
  let url = build_url ~base:base_url path in
  request_with_retry t ~meth:`POST ~url ~body ()

(** DELETE request. *)
let delete t ~base_url path =
  let url = build_url ~base:base_url path in
  request_with_retry t ~meth:`DELETE ~url ()
