(** Polymarket exchange client — async EXCHANGE implementation for binary contracts.

    Implements the EXCHANGE module type for Polymarket CLOB (Central Limit Order Book).
    Binary contracts with USDC collateral.

    Endpoints:
      - GET  clob:/balance-allowance → connect + get_balance
      - POST clob:/order             → place_order
      - DELETE clob:/order           → cancel_order
      - GET  data:/positions         → get_positions
      - GET  clob:/book              → get_orderbook

    Note: Polymarket US access is on waitlist. Implementation is paper-testable
    but live trading requires approved access. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection =
  { rest : Polymarket_rest.t
  ; credentials : Polymarket_auth.credentials
  ; mutable connected : bool
  }

let exchange_id = Polymarket

(** Connect to Polymarket. Validates credentials by fetching balance. *)
let connect () =
  match Polymarket_auth.from_env () with
  | Error e -> return (Error (Exchange_error.tag Auth_failed e))
  | Ok credentials ->
    let rest = Polymarket_rest.create ~credentials () in
    let%bind result =
      Polymarket_rest.get_clob rest
        "/balance-allowance?asset_type=COLLATERAL&signature_type=0"
    in
    (match result with
     | Error e -> return (Error e)
     | Ok _json ->
       return (Ok { rest; credentials; connected = true }))

let disconnect conn =
  conn.connected <- false;
  return ()

(** Build order JSON body for Polymarket's POST /order endpoint.
    Polymarket uses string prices as decimal fractions (e.g. "0.55"). *)
let order_body (ord : order) : Yojson.Safe.t =
  let token_id = match ord.instrument with
    | Binary b -> b.contract_id
    | _ -> instrument_to_string ord.instrument
  in
  let side_str = match ord.side with Buy -> "BUY" | Sell -> "SELL" in
  let price_str = sprintf "%.2f" (Float.of_int ord.price_cents /. 100.0) in
  `Assoc
    [ "tokenID", `String token_id
    ; "price", `String price_str
    ; "size", `String (Int.to_string ord.quantity)
    ; "side", `String side_str
    ; "orderType", `String "GTC"
    ]

(** Parse Polymarket order status. *)
let parse_status = function
  | "live" | "open" -> Open
  | "matched" | "filled" -> Filled
  | "cancelled" | "canceled" -> Cancelled
  | _ -> Pending

(** Place an order on Polymarket. *)
let place_order conn (ord : order) =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let body = order_body ord in
    let%bind result = Polymarket_rest.post_clob conn.rest "/order" ~body in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let server_id =
           json |> member "orderID" |> to_string_option
           |> Option.value ~default:(json |> member "id" |> to_string_option
             |> Option.value ~default:ord.id)
         in
         let status_str =
           json |> member "status" |> to_string_option
           |> Option.value ~default:"pending"
         in
         let status = parse_status status_str in
         return (Ok { ord with id = server_id; status })
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse order response: %s" (Exn.to_string exn)))))

(** Cancel an order by ID. *)
let cancel_order conn order_id =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let body = `Assoc [ "orderID", `String order_id ] in
    let%bind result = Polymarket_rest.delete_clob conn.rest "/order" ~body in
    (match result with
     | Error e -> return (Error e)
     | Ok _ -> return (Ok ()))

(** Get current positions. *)
let get_positions conn =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let path = sprintf "/positions?user=%s" conn.credentials.address in
    let%bind result = Polymarket_rest.get_data conn.rest path in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let positions =
           Yojson.Safe.Util.to_list json
           |> List.filter_map ~f:(fun pos_json ->
             let open Yojson.Safe.Util in
             let token_id =
               (* Try asset_id first, fall back to asset *)
               let aid = pos_json |> member "asset_id" |> to_string_option in
               (match aid with
                | Some id when not (String.is_empty id) -> id
                | _ ->
                  pos_json |> member "asset" |> to_string_option
                  |> Option.value ~default:"")
             in
             let size_str =
               pos_json |> member "size" |> to_string_option
               |> Option.value ~default:"0"
             in
             let quantity = Float.to_int (Float.of_string size_str) in
             if quantity = 0 || String.is_empty token_id then None
             else
               let avg_price_str =
                 pos_json |> member "avgPrice" |> to_string_option
                 |> Option.value ~default:"0"
               in
               let avg_price_cents =
                 Float.iround_nearest_exn (Float.of_string avg_price_str *. 100.0)
               in
               let pnl_str =
                 pos_json |> member "pnl" |> to_string_option
                 |> Option.value ~default:"0"
               in
               (* USDC: 6 decimals → cents conversion *)
               let unrealized_pnl_cents =
                 Float.iround_nearest_exn (Float.of_string pnl_str *. 100.0)
               in
               Some
                 { instrument = Binary { contract_id = token_id
                                       ; domain = "unknown"
                                       ; exchange = Polymarket }
                 ; quantity
                 ; avg_price_cents
                 ; unrealized_pnl_cents
                 })
         in
         return (Ok positions)
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse positions: %s" (Exn.to_string exn)))))

(** Get orderbook for a binary contract.
    Polymarket returns: {"bids": [...], "asks": [...]} *)
let get_orderbook conn inst =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let token_id = match inst with
      | Binary b -> b.contract_id
      | _ -> instrument_to_string inst
    in
    let path = sprintf "/book?token_id=%s" token_id in
    let%bind result = Polymarket_rest.get_clob conn.rest path in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let parse_levels side_json =
           to_list side_json
           |> List.filter_map ~f:(fun level ->
             let price_str =
               level |> member "price" |> to_string_option
               |> Option.value ~default:"0"
             in
             let size_str =
               level |> member "size" |> to_string_option
               |> Option.value ~default:"0"
             in
             let price_cents =
               Float.iround_nearest_exn (Float.of_string price_str *. 100.0)
             in
             let quantity = Float.to_int (Float.of_string size_str) in
             if quantity > 0 then
               Some { price_cents; quantity }
             else None)
         in
         let bids =
           json |> member "bids" |> parse_levels
           |> List.sort ~compare:(fun a b ->
             Int.compare b.price_cents a.price_cents)
         in
         let asks =
           json |> member "asks" |> parse_levels
           |> List.sort ~compare:(fun a b ->
             Int.compare a.price_cents b.price_cents)
         in
         return (Ok
           { instrument = inst
           ; bids
           ; asks
           ; timestamp = Time_ns.now ()
           })
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse orderbook: %s" (Exn.to_string exn)))))

(** Get account balance (USDC collateral). *)
let get_balance conn =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let%bind result =
      Polymarket_rest.get_clob conn.rest
        "/balance-allowance?asset_type=COLLATERAL&signature_type=0"
    in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         (* USDC has 6 decimals (1 USDC = 1_000_000 raw units).
            To convert to cents: raw / 10_000 (6 decimals -> 2 decimals).
            balance_str is the raw integer string from the API. *)
         let balance_str =
           json |> member "balance" |> to_string_option
           |> Option.value ~default:"0"
         in
         let balance_cents =
           Float.iround_nearest_exn (Float.of_string balance_str /. 10_000.0)
         in
         return (Ok
           { available_cents = balance_cents
           ; total_equity_cents = balance_cents
           ; margin_used_cents = 0  (* Polymarket is fully collateralized *)
           ; currency = USD
           })
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse balance: %s" (Exn.to_string exn)))))
