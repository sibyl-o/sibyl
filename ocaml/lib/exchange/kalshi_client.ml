(** Kalshi exchange client — async EXCHANGE implementation for binary contracts.

    Implements the EXCHANGE module type for Kalshi prediction markets.
    Binary contracts only (YES/NO). No short selling — Sell = Buy NO.

    Order dispatch:
      - Buy signal  → action="buy", side="yes"
      - Sell signal → action="buy", side="no"  (buying NO is equivalent to selling)

    Endpoints:
      - GET /portfolio/balance      → connect validation + get_balance
      - POST /portfolio/orders      → place_order
      - DELETE /portfolio/orders/ID → cancel_order
      - GET /portfolio/positions    → get_positions
      - GET /markets/TICKER/orderbook → get_orderbook *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection =
  { rest : Kalshi_rest.t
  ; credentials : Kalshi_auth.credentials
  ; mutable connected : bool
  ; mutable balance_cents : int
  }

let exchange_id = Kalshi

(** Connect to Kalshi. Validates credentials by fetching balance. *)
let connect () =
  match Kalshi_auth.from_env () with
  | Error e -> return (Error (Exchange_error.tag Auth_failed e))
  | Ok credentials ->
    let demo =
      match Sys.getenv "KALSHI_DEMO" with
      | Some "true" -> true
      | _ -> false  (* default to production, matching Python *)
    in
    let rest = Kalshi_rest.create ~credentials ~demo () in
    let%bind balance_result = Kalshi_rest.get rest "/portfolio/balance" in
    (match balance_result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let balance_cents = json |> member "balance" |> to_int in
         return (Ok { rest; credentials; connected = true; balance_cents })
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse balance response: %s" (Exn.to_string exn)))))

let disconnect conn =
  conn.connected <- false;
  return ()

(** Build order JSON body for Kalshi's POST /portfolio/orders endpoint.

    Kalshi semantics:
      action = "buy" | "sell" (sell = exit existing position)
      side = "yes" | "no"

    For edge harvester:
      Buy signal (positive edge)  → action="buy", side="yes", yes_price=price
      Sell signal (negative edge) → action="buy", side="no", no_price=100-price *)
let order_body (ord : order) : Yojson.Safe.t =
  let ticker = match ord.instrument with
    | Binary b -> b.contract_id
    | _ -> instrument_to_string ord.instrument
  in
  let action, side_str, price_field, price_val =
    match ord.side with
    | Buy ->
      ("buy", "yes", "yes_price", ord.price_cents)
    | Sell ->
      (* Kalshi has no short selling — buying NO is the equivalent *)
      let no_price = 100 - ord.price_cents in
      if no_price < 1 || no_price > 99 then
        failwith (sprintf "Invalid sell price: price_cents=%d → no_price=%d (must be 1-99)"
          ord.price_cents no_price)
      else
        ("buy", "no", "no_price", no_price)
  in
  let base =
    [ "ticker", `String ticker
    ; "action", `String action
    ; "side", `String side_str
    ; "type", `String "limit"
    ; "count", `Int ord.quantity
    ; price_field, `Int price_val
    ]
  in
  let with_client_id =
    if String.is_empty ord.id then base
    else ("client_order_id", `String ord.id) :: base
  in
  `Assoc with_client_id

(** Parse Kalshi order status string. *)
let parse_status = function
  | "resting" -> Open
  | "pending" -> Pending
  | "canceled" | "cancelled" -> Cancelled
  | "executed" -> Filled
  | "partial" -> Partially_filled
  | _ -> Pending

(** Place an order on Kalshi. *)
let place_order conn (ord : order) =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    (* order_body raises Failure on invalid sell prices — catch before entering Async *)
    match
      try Ok (order_body ord)
      with Failure msg -> Error msg
    with
    | Error msg ->
      return (Error (Exchange_error.tag Fatal msg))
    | Ok body ->
    let%bind result = Kalshi_rest.post conn.rest "/portfolio/orders" ~body in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let order_json = json |> member "order" in
         let server_id = order_json |> member "order_id" |> to_string in
         let status_str = order_json |> member "status" |> to_string in
         let status = parse_status status_str in
         (* Kalshi returns remaining_count; filled = original - remaining *)
         let remaining =
           order_json |> member "remaining_count" |> to_int_option
           |> Option.value ~default:ord.quantity
         in
         let filled = ord.quantity - remaining in
         return (Ok { ord with id = server_id; status; filled_quantity = filled })
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse order response: %s" (Exn.to_string exn)))))

(** Cancel an order by ID. *)
let cancel_order conn order_id =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let path = sprintf "/portfolio/orders/%s" order_id in
    let%bind result = Kalshi_rest.delete conn.rest path () in
    (match result with
     | Error e -> return (Error e)
     | Ok _ -> return (Ok ()))

(** Get current positions. *)
let get_positions conn =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let%bind result = Kalshi_rest.get conn.rest "/portfolio/positions" in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let positions =
           json |> member "market_positions" |> to_list
           |> List.filter_map ~f:(fun pos_json ->
             let ticker = pos_json |> member "ticker" |> to_string in
             let raw_position = pos_json |> member "position" |> to_int in
             if raw_position = 0 then None
             else
               (* Kalshi: positive = YES, negative = NO.
                  Mirror Python parse_position: abs(quantity) for NO side. *)
               let quantity = Int.abs raw_position in
               let exposure =
                 pos_json |> member "market_exposure" |> to_int_option
                 |> Option.value ~default:0
               in
               let _realized =
                 pos_json |> member "realized_pnl" |> to_int_option
                 |> Option.value ~default:0
               in
               let avg_price =
                 if exposure = 0 then begin
                   eprintf "kalshi_client: market_exposure missing/zero for %s, using 50c fallback\n%!" ticker;
                   50  (* conservative mid-price fallback *)
                 end else
                   Float.iround_nearest_exn
                     (Float.of_int exposure /. Float.of_int quantity)
               in
               Some
                 { instrument = Binary { contract_id = ticker
                                       ; domain = "unknown"
                                       ; exchange = Kalshi }
                 ; quantity
                 ; avg_price_cents = avg_price
                 ; unrealized_pnl_cents = 0  (* Kalshi API does not provide mark-to-market; use 0 *)
                 })
         in
         return (Ok positions)
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse positions: %s" (Exn.to_string exn)))))

(** Get orderbook for a binary contract.
    Kalshi returns: {"orderbook": {"yes": [[price, qty], ...], "no": [...]}}
    YES side sorted descending = bids. NO side → asks at (100-price). *)
let get_orderbook conn inst =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let ticker = match inst with
      | Binary b -> b.contract_id
      | _ -> instrument_to_string inst
    in
    let path = sprintf "/markets/%s/orderbook" ticker in
    let%bind result = Kalshi_rest.get conn.rest path in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let ob = json |> member "orderbook" in
         (* YES side: [[price, qty], ...] sorted descending = bids *)
         let bids =
           ob |> member "yes" |> to_list
           |> List.map ~f:(fun level ->
             match to_list level with
             | [price; qty] ->
               { price_cents = to_int price; quantity = to_int qty }
             | _ -> { price_cents = 0; quantity = 0 })
           |> List.filter ~f:(fun l -> l.quantity > 0)
         in
         (* NO side: [[price, qty], ...] → convert to asks at (100 - no_price) *)
         let asks =
           ob |> member "no" |> to_list
           |> List.map ~f:(fun level ->
             match to_list level with
             | [price; qty] ->
               { price_cents = 100 - to_int price; quantity = to_int qty }
             | _ -> { price_cents = 100; quantity = 0 })
           |> List.filter ~f:(fun l -> l.quantity > 0)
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

(** Get account balance. *)
let get_balance conn =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let%bind result = Kalshi_rest.get conn.rest "/portfolio/balance" in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let balance_cents = json |> member "balance" |> to_int in
         conn.balance_cents <- balance_cents;
         return (Ok
           { available_cents = balance_cents
           ; total_equity_cents = balance_cents
           ; margin_used_cents = 0  (* Kalshi is fully collateralized *)
           ; currency = USD
           })
       with exn ->
         return (Error (Exchange_error.tag Fatal
           (sprintf "Parse balance: %s" (Exn.to_string exn)))))
