(** Deribit authentication — client_credentials grant + token refresh.

    Deribit uses a simple JSON-RPC auth flow:
    1. Send public/auth with client_id + client_secret
    2. Receive access_token + refresh_token + expires_in
    3. Background loop refreshes 60s before expiry *)

open! Core
open! Async

type credentials =
  { client_id : string
  ; client_secret : string
  }

type token =
  { access_token : string
  ; expires_at : Time_float.t
  ; refresh_token : string
  }

(** Parse auth response JSON into a token. *)
let parse_token_response (json : Yojson.Safe.t) : (token, string) Result.t =
  let open Yojson.Safe.Util in
  try
    let access_token = json |> member "access_token" |> to_string in
    let expires_in = json |> member "expires_in" |> to_int in
    let refresh_token = json |> member "refresh_token" |> to_string in
    let expires_at =
      Time_float.add
        (Time_float.now ())
        (Time_float.Span.of_int_sec expires_in)
    in
    Ok { access_token; expires_at; refresh_token }
  with
  | exn -> Error (sprintf "Failed to parse auth response: %s" (Exn.to_string exn))

(** Authenticate with Deribit using client credentials. *)
let authenticate (ws : Deribit_ws.t) (creds : credentials)
    : (token, string) Result.t Deferred.t =
  let%bind result =
    Deribit_ws.call ws
      ~method_:"public/auth"
      ~params:
        [ "grant_type", `String "client_credentials"
        ; "client_id", `String creds.client_id
        ; "client_secret", `String creds.client_secret
        ]
      ()
  in
  match result with
  | Error e -> return (Error e)
  | Ok json -> return (parse_token_response json)

(** Refresh an existing token. *)
let refresh (ws : Deribit_ws.t) (tok : token)
    : (token, string) Result.t Deferred.t =
  let%bind result =
    Deribit_ws.call ws
      ~method_:"public/auth"
      ~params:
        [ "grant_type", `String "client_credentials"
        ; "refresh_token", `String tok.refresh_token
        ]
      ()
  in
  match result with
  | Error e -> return (Error e)
  | Ok json -> return (parse_token_response json)

(** Start a background loop that refreshes the token 60s before expiry.
    Stores latest token in the mutable ref. *)
let start_refresh_loop (ws : Deribit_ws.t) (creds : credentials)
    (token_ref : token ref) =
  don't_wait_for (
    Deferred.repeat_until_finished () (fun () ->
      let tok = !token_ref in
      (* Schedule refresh 60s before expiry *)
      let refresh_at =
        Time_float.sub tok.expires_at (Time_float.Span.of_int_sec 60)
      in
      let now = Time_float.now () in
      let delay =
        if Time_float.( >= ) now refresh_at
        then Time_float.Span.of_int_sec 5  (* already past — refresh soon *)
        else Time_float.diff refresh_at now
      in
      let%bind () = after delay in
      if not (Deribit_ws.is_connected ws)
      then return (`Finished ())
      else (
        let%bind result = refresh ws tok in
        match result with
        | Ok new_token ->
          token_ref := new_token;
          return (`Repeat ())
        | Error _ ->
          (* Refresh failed — try full re-auth *)
          let%bind result2 = authenticate ws creds in
          match result2 with
          | Ok new_token ->
            token_ref := new_token;
            return (`Repeat ())
          | Error _ ->
            (* Both failed — wait and retry *)
            let%bind () = after (sec 30.) in
            return (`Repeat ()))))
