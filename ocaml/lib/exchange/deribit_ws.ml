(** Deribit WebSocket transport — async JSON-RPC over WSS.

    Handles connection, request correlation via Ivar table,
    subscription dispatch, and reconnection with exponential backoff.

    Uses conduit-async for TLS, async_websocket for frame handling. *)

open! Core
open! Async

type connection_state =
  | Connected
  | Reconnecting of int    (** attempt number *)
  | Failed
  | RestFallback
[@@deriving sexp]

type t =
  { url : string
  ; mutable ws_read : string Pipe.Reader.t option
  ; mutable ws_write : string Pipe.Writer.t option
  ; mutable next_id : int
  ; pending : (int, Deribit_jsonrpc.response Ivar.t) Hashtbl.t
  ; subscriptions : (string, Yojson.Safe.t -> unit) Hashtbl.t
  ; mutable connected : bool
  ; mutable on_reconnect : (unit -> unit Deferred.t) option
  ; mutable state : connection_state
  ; mutable last_message_at : Time_ns.t
  ; mutable max_reconnect_attempts : int
  ; mutable heartbeat_timeout_s : float
  ; mutable on_state_change : (connection_state -> unit) option
  }

let default_timeout = sec 10.

(** Parse WSS URL into host + path. *)
let parse_url url =
  let uri = Uri.of_string url in
  let host = Uri.host uri |> Option.value ~default:"test.deribit.com" in
  let path = Uri.path uri in
  let path = if String.is_empty path then "/ws/api/v2" else path in
  (host, path)

(** Perform WebSocket upgrade handshake over an established reader/writer.
    Returns Ok () on 101 Switching Protocols, Error on failure. *)
let websocket_upgrade ~host ~path reader writer =
  let key_bytes = String.init 16 ~f:(fun _ -> Char.of_int_exn (Random.int 256)) in
  let ws_key = Base64.encode_exn key_bytes in
  let request =
    sprintf
      "GET %s HTTP/1.1\r\n\
       Host: %s\r\n\
       Upgrade: websocket\r\n\
       Connection: Upgrade\r\n\
       Sec-WebSocket-Key: %s\r\n\
       Sec-WebSocket-Version: 13\r\n\
       \r\n"
      path host ws_key
  in
  Writer.write writer request;
  let%bind () = Writer.flushed writer in
  let%bind response_line = Reader.read_line reader in
  match response_line with
  | `Eof -> return (Error "Connection closed during WebSocket upgrade")
  | `Ok line ->
    if String.is_substring line ~substring:"101"
    then (
      (* Drain remaining HTTP headers until empty line *)
      let rec drain () =
        let%bind hdr = Reader.read_line reader in
        match hdr with
        | `Eof | `Ok "" -> return ()
        | `Ok _ -> drain ()
      in
      let%bind () = drain () in
      return (Ok ()))
    else return (Error (sprintf "WebSocket upgrade failed: %s" line))

(** Establish WSS connection: TCP → TLS (with SNI) → WebSocket upgrade → pipes.

    conduit-async's [V3.connect_uri] creates [Ssl.Config.create ()] without
    [~hostname], so no SNI is sent.  Cloudflare-fronted hosts (like Deribit)
    reject the handshake without SNI.  We resolve the URI ourselves and pass
    [~hostname] explicitly via [Ssl.Config]. *)
let connect_ws t =
  let host, path = parse_url t.url in
  let uri = Uri.of_string t.url in
  let port = Uri.port uri |> Option.value ~default:443 in
  try_with (fun () ->
    (* Resolve hostname to inet address *)
    let%bind addrs =
      Unix.Addr_info.get ~host ~service:(string_of_int port)
        [ Unix.Addr_info.AI_FAMILY PF_INET ]
    in
    match addrs with
    | [] -> return (Error (sprintf "Unable to resolve host: %s" host))
    | { Unix.Addr_info.ai_addr; _ } :: _ ->
      let inet_addr =
        match ai_addr with
        | ADDR_INET (h, p) -> `Inet (h, p)
        | ADDR_UNIX _ -> failwith "Expected inet address"
      in
      (* Create SSL config WITH hostname for SNI *)
      let ssl_cfg =
        Conduit_async.V3.Ssl.Config.create
          ~hostname:host
          ~allowed_ciphers:`Openssl_default
          ()
      in
      let addr = Conduit_async.V3.OpenSSL (inet_addr, ssl_cfg) in
      let%bind (_sock, reader, writer) = Conduit_async.V3.connect addr in
      let%bind upgrade_result = websocket_upgrade ~host ~path reader writer in
      match upgrade_result with
      | Error e -> return (Error e)
      | Ok () ->
        let ws =
          Websocket.create
            ~role:Client
            reader writer
        in
        let (pipe_r, pipe_w) = Websocket.pipes ws in
        t.ws_read <- Some pipe_r;
        t.ws_write <- Some pipe_w;
        t.connected <- true;
        return (Ok ()))
  >>| function
  | Ok result -> result
  | Error exn -> Error (sprintf "Connection error: %s" (Exn.to_string exn))

(** Background receive loop — dispatches responses to Ivars,
    notifications to subscription callbacks. *)
let start_receive_loop t =
  match t.ws_read with
  | None -> ()
  | Some pipe_r ->
    don't_wait_for (
      Pipe.iter_without_pushback pipe_r ~f:(fun raw ->
        t.last_message_at <- Time_ns.now ();
        match Deribit_jsonrpc.decode_incoming raw with
        | Error _ -> ()
        | Ok (Response resp) ->
          (match Hashtbl.find_and_remove t.pending resp.id with
           | Some ivar -> Ivar.fill_exn ivar resp
           | None -> ())
        | Ok (Notification notif) ->
          (match Hashtbl.find t.subscriptions notif.channel with
           | Some f -> f notif.data
           | None -> ()))
      >>| fun () ->
      t.connected <- false;
      t.ws_read <- None;
      t.ws_write <- None)

(** Create a new transport (not yet connected). *)
let create ~url =
  return
    { url
    ; ws_read = None
    ; ws_write = None
    ; next_id = 1
    ; pending = Hashtbl.create (module Int)
    ; subscriptions = Hashtbl.create (module String)
    ; connected = false
    ; on_reconnect = None
    ; state = Failed
    ; last_message_at = Time_ns.epoch
    ; max_reconnect_attempts = 5
    ; heartbeat_timeout_s = 30.0
    ; on_state_change = None
    }

(** Notify state change callback if set. *)
let notify_state_change t =
  match t.on_state_change with
  | Some f -> f t.state
  | None -> ()

(** Establish connection and start receive loop. *)
let connect t =
  let%bind result = connect_ws t in
  (match result with
   | Ok () ->
     start_receive_loop t;
     t.state <- Connected;
     notify_state_change t
   | Error _ -> ());
  return result

(** Send a JSON-RPC call and wait for correlated response.
    Uses Deferred.choose to race Ivar vs timeout. *)
let call t ~method_ ~params ?(timeout = default_timeout) () =
  match t.ws_write with
  | None -> return (Error "Not connected")
  | Some pipe_w ->
    let id = t.next_id in
    t.next_id <- t.next_id + 1;
    let req = Deribit_jsonrpc.make_request ~id ~method_ ~params in
    let raw = Deribit_jsonrpc.encode_request req in
    let ivar = Ivar.create () in
    Hashtbl.set t.pending ~key:id ~data:ivar;
    if Pipe.is_closed pipe_w
    then (
      Hashtbl.remove t.pending id;
      return (Error "Write pipe closed"))
    else (
      Pipe.write_without_pushback pipe_w raw;
      match%bind
        Deferred.choose
          [ Deferred.choice (Ivar.read ivar) (fun r -> `Response r)
          ; Deferred.choice (after timeout) (fun () -> `Timeout)
          ]
      with
      | `Timeout ->
        Hashtbl.remove t.pending id;
        return (Error (sprintf "Timeout: %s (id=%d)" method_ id))
      | `Response resp ->
        (match resp.error with
         | Some err ->
           return (Error (sprintf "RPC error %d: %s" err.code err.message))
         | None ->
           let result = Option.value resp.result ~default:`Null in
           return (Ok result)))

(** Subscribe to a Deribit channel. Callback fires on each notification. *)
let subscribe t ~channel ~f =
  Hashtbl.set t.subscriptions ~key:channel ~data:f;
  let%bind result =
    call t
      ~method_:"public/subscribe"
      ~params:[ "channels", `List [ `String channel ] ]
      ()
  in
  (match result with
   | Ok _ -> return ()
   | Error _ ->
     Hashtbl.remove t.subscriptions channel;
     return ())

(** Set reconnect callback (re-auth, re-subscribe). *)
let set_on_reconnect t ~f =
  t.on_reconnect <- Some f

(** Re-send subscribe RPCs for all tracked channels after reconnect. *)
let resubscribe_all t =
  let channels = Hashtbl.keys t.subscriptions in
  Deferred.List.iter ~how:`Sequential channels ~f:(fun channel ->
    let%bind _result =
      call t
        ~method_:"public/subscribe"
        ~params:[ "channels", `List [ `String channel ] ]
        ()
    in
    return ())

(** Reconnect with exponential backoff: 1s → 2s → 4s → ... → 60s max.
    Stops after [max_reconnect_attempts] failures and enters [Failed] state. *)
let reconnect t =
  let rec loop attempt delay_s =
    if attempt > t.max_reconnect_attempts
    then (
      t.state <- Failed;
      notify_state_change t;
      return ())
    else (
      t.state <- Reconnecting attempt;
      notify_state_change t;
      let%bind () = after (sec delay_s) in
      let%bind result = connect_ws t in
      match result with
      | Ok () ->
        start_receive_loop t;
        t.state <- Connected;
        notify_state_change t;
        let%bind () =
          match t.on_reconnect with
          | Some f -> f ()
          | None -> return ()
        in
        resubscribe_all t
      | Error _ ->
        loop (attempt + 1) (Float.min (delay_s *. 2.0) 60.0))
  in
  loop 1 1.0

(** Close the connection. *)
let close t =
  t.connected <- false;
  t.state <- Failed;
  notify_state_change t;
  (match t.ws_write with
   | Some pipe_w -> Pipe.close pipe_w
   | None -> ());
  t.ws_read <- None;
  t.ws_write <- None;
  (* Fill all pending Ivars with error before clearing — otherwise callers
     suspend indefinitely waiting for responses that will never arrive *)
  Hashtbl.iter t.pending ~f:(fun ivar ->
    Ivar.fill_if_empty ivar
      { Deribit_jsonrpc.id = -1
      ; result = None
      ; error = Some { code = -1; message = "WebSocket disconnected" }
      });
  Hashtbl.clear t.pending;
  return ()

let is_connected t = t.connected

(** Current connection state. *)
let connection_state t = t.state

(** Register a callback for state transitions. *)
let set_on_state_change t ~f =
  t.on_state_change <- Some f

(** True if no message received within heartbeat_timeout_s. *)
let is_stale t =
  Float.( > )
    (Time_ns.Span.to_sec (Time_ns.diff (Time_ns.now ()) t.last_message_at))
    t.heartbeat_timeout_s
