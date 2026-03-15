(** Deribit exchange client — full async EXCHANGE implementation.

    Delegates to Deribit_ws (transport), Deribit_auth (credentials),
    and Deribit_price (crypto ↔ USD cents conversion).

    Implements the EXCHANGE module type for the trading loop,
    plus Deribit-specific subscription methods. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection =
  { transport : Deribit_ws.t
  ; mutable token : Deribit_auth.token option
  ; price_conv : Deribit_price.t
  ; testnet : bool
  ; credentials : Deribit_auth.credentials option
  ; rate_limiter : Rate_limiter.t
  ; mutable auth_failed_on_reconnect : bool
  }

let exchange_id = Deribit

let testnet_url = "wss://test.deribit.com/ws/api/v2"
let prod_url = "wss://www.deribit.com/ws/api/v2"

(** Connect to Deribit. Reads credentials from environment.
    Defaults to testnet if DERIBIT_TESTNET=true or no prod creds. *)
let connect () =
  let testnet =
    match Sys.getenv "DERIBIT_TESTNET" with
    | Some "false" -> false
    | _ -> true  (* default to testnet for safety *)
  in
  let url = if testnet then testnet_url else prod_url in
  let%bind ws = Deribit_ws.create ~url in
  let%bind connect_result = Deribit_ws.connect ws in
  match connect_result with
  | Error e -> return (Error (sprintf "Deribit connect failed: %s" e))
  | Ok () ->
    let credentials =
      match Sys.getenv "DERIBIT_CLIENT_ID", Sys.getenv "DERIBIT_CLIENT_SECRET" with
      | Some id, Some secret ->
        Some Deribit_auth.{ client_id = id; client_secret = secret }
      | _ -> None
    in
    (* WARNING: hardcoded fallback prices for BTC/ETH. These are only used
       until real ticker prices arrive via subscription. If the ticker
       subscription fails, these stale values will cause incorrect
       USD conversions. Monitor logs for "using fallback price" warnings. *)
    let price_conv =
      Deribit_price.create
        ~btc_usd_cents:9_500_000  (* fallback; updated via ticker *)
        ~eth_usd_cents:350_000
    in
    let conn =
      { transport = ws
      ; token = None
      ; price_conv
      ; testnet
      ; credentials
      ; rate_limiter = Rate_limiter.create ()
      ; auth_failed_on_reconnect = false
      }
    in
    (* Shared mutable ref so refresh loop and reconnect handler stay in sync *)
    let token_ref = ref None in
    (* Authenticate if credentials available *)
    let%bind () =
      match credentials with
      | None -> return ()
      | Some creds ->
        let%bind auth_result = Deribit_auth.authenticate ws creds in
        (match auth_result with
         | Ok tok ->
           conn.token <- Some tok;
           let tr = ref tok in
           token_ref := Some tr;
           Deribit_auth.start_refresh_loop ws creds tr;
           return ()
         | Error _ -> return ())
    in
    (* Set up reconnect handler *)
    Deribit_ws.set_on_reconnect ws ~f:(fun () ->
      match conn.credentials with
      | None -> return ()
      | Some creds ->
        let%bind auth_result = Deribit_auth.authenticate ws creds in
        (match auth_result with
         | Ok tok ->
           conn.token <- Some tok;
           (* Update the shared token_ref so refresh loop picks up new token *)
           (match !token_ref with
            | Some tr -> tr := tok
            | None ->
              let tr = ref tok in
              token_ref := Some tr;
              Deribit_auth.start_refresh_loop ws creds tr);
           conn.auth_failed_on_reconnect <- false;
           return ()
         | Error _e ->
           conn.token <- None;
           conn.auth_failed_on_reconnect <- true;
           return ()));
    return (Ok conn)

let disconnect conn =
  Deribit_ws.close conn.transport

(** Parse a Deribit orderbook response into our orderbook type. *)
let parse_orderbook (conn : connection) (inst : instrument) (json : Yojson.Safe.t)
    : (orderbook, string) Result.t =
  let open Yojson.Safe.Util in
  try
    let underlying = underlying_of inst in
    let parse_levels levels_json =
      levels_json
      |> to_list
      |> List.filter_map ~f:(fun level ->
        match to_list level with
        | [ _; price_json; qty_json ] | [ price_json; qty_json ] ->
          let price_crypto = to_float price_json in
          let price_cents =
            Deribit_price.to_usd_cents conn.price_conv
              ~underlying ~crypto_price:price_crypto
          in
          let quantity = Float.iround_nearest_exn (to_float qty_json) in
          Some { price_cents; quantity }
        | _ -> None)
    in
    let bids = parse_levels (json |> member "bids") in
    let asks = parse_levels (json |> member "asks") in
    Ok { instrument = inst; bids; asks; timestamp = Time_ns.now () }
  with
  | exn -> Error (sprintf "Parse orderbook: %s" (Exn.to_string exn))

(** Get orderbook snapshot for an instrument. *)
let get_orderbook conn inst =
  let%bind () = Rate_limiter.acquire_non_matching conn.rate_limiter in
  let inst_name = instrument_to_string inst in
  let%bind result =
    Deribit_ws.call conn.transport
      ~method_:"public/get_order_book"
      ~params:[ "instrument_name", `String inst_name ]
      ()
  in
  match result with
  | Error e -> return (Error (Exchange_error.tag (Exchange_error.classify_string e) e))
  | Ok json -> return (parse_orderbook conn inst json)

(** Place an order on Deribit. *)
let place_order conn (ord : order) =
  if conn.auth_failed_on_reconnect then
    return (Error (Exchange_error.tag Auth_failed
      "Auth failed during reconnect — trip kill switch"))
  else
  match conn.token with
  | None -> return (Error (Exchange_error.tag Auth_failed
      "Not authenticated — cannot place orders"))
  | Some _tok ->
    let%bind () = Rate_limiter.acquire_matching conn.rate_limiter in
    let inst_name = instrument_to_string ord.instrument in
    let underlying = underlying_of ord.instrument in
    let price_crypto =
      Deribit_price.from_usd_cents conn.price_conv
        ~underlying ~usd_cents:ord.price_cents
    in
    let method_ =
      match ord.side with
      | Buy -> "private/buy"
      | Sell -> "private/sell"
    in
    let%bind result =
      Deribit_ws.call conn.transport
        ~method_
        ~params:
          [ "instrument_name", `String inst_name
          ; "amount", `Float (Float.of_int ord.quantity)
          ; "price", `Float price_crypto
          ; "type", `String "limit"
          ]
        ()
    in
    (match result with
     | Error e -> return (Error (Exchange_error.tag (Exchange_error.classify_string e) e))
     | Ok json ->
       let open Yojson.Safe.Util in
       try
         let order_json = json |> member "order" in
         let server_id = order_json |> member "order_id" |> to_string in
         let status_str = order_json |> member "order_state" |> to_string in
         let status =
           match status_str with
           | "open" -> Open
           | "filled" -> Filled
           | "cancelled" -> Cancelled
           | "rejected" -> Rejected
           | _ -> Pending
         in
         let filled_qty =
           Float.iround_nearest_exn
             (order_json |> member "filled_amount" |> to_float)
         in
         return (Ok { ord with id = server_id; status; filled_quantity = filled_qty })
       with
       | exn -> return (Error (Exchange_error.tag Fatal
           (sprintf "Parse order response: %s" (Exn.to_string exn)))))

(** Cancel an order by ID. *)
let cancel_order conn order_id =
  if conn.auth_failed_on_reconnect then
    return (Error (Exchange_error.tag Auth_failed
      "Auth failed during reconnect — trip kill switch"))
  else
  match conn.token with
  | None -> return (Error (Exchange_error.tag Auth_failed "Not authenticated"))
  | Some _tok ->
    let%bind () = Rate_limiter.acquire_matching conn.rate_limiter in
    let%bind result =
      Deribit_ws.call conn.transport
        ~method_:"private/cancel"
        ~params:[ "order_id", `String order_id ]
        ()
    in
    (match result with
     | Error e -> return (Error (Exchange_error.tag (Exchange_error.classify_string e) e))
     | Ok _ -> return (Ok ()))

(** Get current positions. *)
let get_positions conn =
  if conn.auth_failed_on_reconnect then
    return (Error (Exchange_error.tag Auth_failed
      "Auth failed during reconnect — trip kill switch"))
  else
  match conn.token with
  | None -> return (Error (Exchange_error.tag Auth_failed "Not authenticated"))
  | Some _tok ->
    let%bind () = Rate_limiter.acquire_non_matching conn.rate_limiter in
    let%bind result =
      Deribit_ws.call conn.transport
        ~method_:"private/get_positions"
        ~params:[ "currency", `String "BTC" ]
        ()
    in
    (match result with
     | Error e -> return (Error (Exchange_error.tag (Exchange_error.classify_string e) e))
     | Ok json ->
       try
         let positions =
           Yojson.Safe.Util.to_list json
           |> List.filter_map ~f:(fun pos_json ->
             let open Yojson.Safe.Util in
             let inst_name = pos_json |> member "instrument_name" |> to_string in
             match Deribit.parse_instrument_name inst_name with
             | None -> None
             | Some inst ->
               let quantity =
                 Float.iround_nearest_exn (pos_json |> member "size" |> to_float)
               in
               let avg_price_crypto = pos_json |> member "average_price" |> to_float in
               let underlying = underlying_of inst in
               let avg_price_cents =
                 Deribit_price.to_usd_cents conn.price_conv
                   ~underlying ~crypto_price:avg_price_crypto
               in
               let pnl_crypto = pos_json |> member "floating_profit_loss" |> to_float in
               let unrealized_pnl_cents =
                 Deribit_price.to_usd_cents conn.price_conv
                   ~underlying ~crypto_price:pnl_crypto
               in
               Some { instrument = inst; quantity; avg_price_cents; unrealized_pnl_cents })
         in
         return (Ok positions)
       with
       | exn -> return (Error (Exchange_error.tag Fatal
           (sprintf "Parse positions: %s" (Exn.to_string exn)))))

(** Get account balance. *)
let get_balance conn =
  if conn.auth_failed_on_reconnect then
    return (Error (Exchange_error.tag Auth_failed
      "Auth failed during reconnect — trip kill switch"))
  else
  match conn.token with
  | None -> return (Error (Exchange_error.tag Auth_failed "Not authenticated"))
  | Some _tok ->
    let%bind () = Rate_limiter.acquire_non_matching conn.rate_limiter in
    let%bind result =
      Deribit_ws.call conn.transport
        ~method_:"private/get_account_summary"
        ~params:[ "currency", `String "BTC" ]
        ()
    in
    (match result with
     | Error e -> return (Error (Exchange_error.tag (Exchange_error.classify_string e) e))
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let equity_btc = json |> member "equity" |> to_float in
         let available_btc = json |> member "available_funds" |> to_float in
         let margin_btc = json |> member "initial_margin" |> to_float in
         let equity_cents =
           Deribit_price.to_usd_cents conn.price_conv
             ~underlying:"BTC" ~crypto_price:equity_btc
         in
         let available_cents =
           Deribit_price.to_usd_cents conn.price_conv
             ~underlying:"BTC" ~crypto_price:available_btc
         in
         let margin_cents =
           Deribit_price.to_usd_cents conn.price_conv
             ~underlying:"BTC" ~crypto_price:margin_btc
         in
         return (Ok
           { available_cents
           ; total_equity_cents = equity_cents
           ; margin_used_cents = margin_cents
           ; currency = BTC
           })
       with
       | exn -> return (Error (Exchange_error.tag Fatal
           (sprintf "Parse balance: %s" (Exn.to_string exn)))))

(** Subscribe to real-time orderbook updates for an instrument. *)
let subscribe_orderbook conn inst ~f =
  let inst_name = instrument_to_string inst in
  let channel = sprintf "book.%s.100ms" inst_name in
  Deribit_ws.subscribe conn.transport ~channel
    ~f:(fun json ->
      match parse_orderbook conn inst json with
      | Ok ob -> f ob
      | Error _ -> ())

(** Subscribe to real-time trade feed for an instrument. *)
let subscribe_trades conn inst ~f =
  let inst_name = instrument_to_string inst in
  let channel = sprintf "trades.%s.raw" inst_name in
  Deribit_ws.subscribe conn.transport ~channel
    ~f:(fun json ->
      let open Yojson.Safe.Util in
      try
        let trades = to_list json in
        List.iter trades ~f:(fun trade_json ->
          let underlying = underlying_of inst in
          let price_crypto = trade_json |> member "price" |> to_float in
          let price_cents =
            Deribit_price.to_usd_cents conn.price_conv
              ~underlying ~crypto_price:price_crypto
          in
          let quantity =
            Float.iround_nearest_exn (trade_json |> member "amount" |> to_float)
          in
          let direction = trade_json |> member "direction" |> to_string in
          let side = if String.equal direction "buy" then Buy else Sell in
          let fill =
            { order_id = ""
            ; instrument = inst
            ; side
            ; price_cents
            ; quantity
            ; timestamp = Time_ns.now ()
            ; fee_cents = 0
            }
          in
          f fill)
      with
      | _ -> ())

(** Update the spot price cache (call periodically or on ticker update). *)
let update_spot conn ~underlying ~usd_cents =
  Deribit_price.update_spot conn.price_conv ~underlying ~usd_cents

(** Subscribe to ticker for spot price updates. *)
let subscribe_ticker conn ~underlying =
  let inst_name = sprintf "%s-PERPETUAL" (String.uppercase underlying) in
  let channel = sprintf "ticker.%s.100ms" inst_name in
  Deribit_ws.subscribe conn.transport ~channel
    ~f:(fun json ->
      let open Yojson.Safe.Util in
      try
        let last_price = json |> member "last_price" |> to_float in
        let usd_cents = Float.iround_nearest_exn (last_price *. 100.0) in
        Deribit_price.update_spot conn.price_conv ~underlying ~usd_cents
      with
      | _ -> ())
