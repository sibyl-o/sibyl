(** JSON-RPC 2.0 codec for Deribit WebSocket API.

    Deribit uses JSON-RPC 2.0 over WebSocket. Each request has an integer ID
    that the server echoes back in the response, enabling request correlation.
    Subscription data arrives as notifications (no ID, has channel + data). *)

open! Core

(** Outgoing request. *)
type request =
  { id : int
  ; method_ : string
  ; params : Yojson.Safe.t
  }

(** RPC error from the server. *)
type rpc_error =
  { code : int
  ; message : string
  }

(** Server response (has ID, matches a pending request). *)
type response =
  { id : int
  ; result : Yojson.Safe.t option
  ; error : rpc_error option
  }

(** Subscription notification (no ID, has channel + data). *)
type notification =
  { channel : string
  ; data : Yojson.Safe.t
  }

(** Discriminated incoming message. *)
type incoming =
  | Response of response
  | Notification of notification

(** Build a request with an assoc-list of params. *)
let make_request ~id ~method_ ~params =
  { id; method_; params = `Assoc params }

(** Encode a request to a JSON string for sending over WebSocket. *)
let encode_request (req : request) : string =
  let json =
    `Assoc
      [ "jsonrpc", `String "2.0"
      ; "id", `Int req.id
      ; "method", `String req.method_
      ; "params", req.params
      ]
  in
  Yojson.Safe.to_string json

(** Decode an incoming message from the server.

    Responses have an "id" field; notifications have "params.channel". *)
let decode_incoming (raw : string) : (incoming, string) Result.t =
  match Yojson.Safe.from_string raw with
  | exception Yojson.Json_error msg -> Error (sprintf "Invalid JSON: %s" msg)
  | json ->
    let open Yojson.Safe.Util in
    (* Check if this is a response (has "id" field) or notification *)
    (match member "id" json with
     | `Null ->
       (* No id → must be a notification with params.channel + params.data *)
       let params = member "params" json in
       (match member "channel" params, member "data" params with
        | `String channel, data when not (Yojson.Safe.equal data `Null) ->
          (* Also check top-level "method" = "subscription" for validation *)
          Ok (Notification { channel; data })
        | _ -> Error "Notification missing params.channel or params.data")
     | `Int id ->
       (* Has integer id → response *)
       let error =
         match member "error" json with
         | `Null -> None
         | err ->
           let code =
             match member "code" err with
             | `Int c -> c
             | _ -> 0
           in
           let message =
             match member "message" err with
             | `String m -> m
             | _ -> "Unknown error"
           in
           Some { code; message }
       in
       let result =
         match member "result" json with
         | `Null -> None
         | r -> Some r
       in
       Ok (Response { id; result; error })
     | _ -> Error "Response 'id' field must be an integer")
