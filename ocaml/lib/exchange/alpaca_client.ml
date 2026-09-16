(** Alpaca exchange client — full async EXCHANGE implementation.

    Implements the EXCHANGE module type for US equity options and equities
    via Alpaca's REST API v2.

    Order dispatch:
      - Option instrument → POST /v2/orders with class=oco, symbol=OCC
      - Future (equity hedge) → POST /v2/orders with class=us_equity

    Account requirements:
      - Paper mode: any account
      - Live mode: options_trading_level >= 1 for covered calls/puts *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection =
  { rest : Alpaca_rest.t
  ; credentials : Alpaca_auth.credentials
  ; mutable connected : bool
  }

let exchange_id = Alpaca

(** Connect to Alpaca. Validates credentials by fetching account info. *)
let connect () =
  match Alpaca_auth.from_env () with
  | Error e -> return (Error (Exchange_error.tag Auth_failed e))
  | Ok credentials ->
    let rest = Alpaca_rest.create ~credentials () in
    let base_url = Alpaca_auth.trading_url credentials in
    let%bind account_result = Alpaca_rest.get rest ~base_url "/v2/account" in
    (match account_result with
     | Error e -> return (Error e)
     | Ok json ->
       let open Yojson.Safe.Util in
       let status = json |> member "status" |> to_string_option in
       (match status with
        | Some "ACTIVE" | Some "APPROVED" ->
          return (Ok { rest; credentials; connected = true })
        | Some s ->
          return (Error (Exchange_error.tag Fatal
            (sprintf "Alpaca account not active: %s" s)))
        | None ->
          (* Paper accounts may not have status field — accept *)
          return (Ok { rest; credentials; connected = true })))

let disconnect conn =
  conn.connected <- false;
  return ()

(** Build order JSON body for Alpaca's /v2/orders endpoint. *)
let order_body (ord : order) : Yojson.Safe.t =
  let symbol = match ord.instrument with
    | Option o -> Alpaca.occ_symbol_of_option o
    | Future f when equal_exchange f.exchange Alpaca -> f.underlying
    | _ -> instrument_to_string ord.instrument
  in
  let side_str = match ord.side with Buy -> "buy" | Sell -> "sell" in
  let base =
    [ "symbol", `String symbol
    ; "qty", `String (Int.to_string ord.quantity)
    ; "side", `String side_str
    ; "type", `String "limit"
    ; "time_in_force", `String "day"
    ; "limit_price", `String (sprintf "%.2f" (Float.of_int ord.price_cents /. 100.0))
    ]
  in
  (* OWNERSHIP TAG. The sibyl-dx fleet shares ONE Alpaca account, and Alpaca's
     positions endpoint aggregates by symbol with no owner, so this tag is the
     only thing that can later say which strategy opened a position. Minted by
     {!Sibyl_trading.Gated.to_order} as `owner:ns:seq`.

     Same shape as kalshi_client.ml's guard, including the empty check: an
     untagged id must not be sent as an empty client_order_id. Before this,
     Alpaca sent no client_order_id at all, which is why every engine's
     checkpoint adopted every other engine's positions. *)
  let with_client_id =
    if String.is_empty ord.id then base else ("client_order_id", `String ord.id) :: base
  in
  `Assoc with_client_id

(** Parse Alpaca order status string. *)
let parse_status = function
  | "new" | "pending_new" -> Pending
  | "accepted" -> Open
  | "partially_filled" -> Partially_filled
  | "filled" -> Filled
  | "done_for_day" | "canceled" | "expired" -> Cancelled
  | "rejected" -> Rejected
  | _ -> Pending

(** Place an order on Alpaca. *)
let place_order conn (ord : order) =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let base_url = Alpaca_auth.trading_url conn.credentials in
    let body = order_body ord in
    let%bind result = Alpaca_rest.post conn.rest ~base_url "/v2/orders" ~body in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let server_id = json |> member "id" |> to_string in
         let status_str = json |> member "status" |> to_string in
         let status = parse_status status_str in
         let filled_qty =
           json |> member "filled_qty" |> to_string
           |> Float.of_string |> Float.iround_nearest_exn
         in
         return (Ok { ord with id = server_id; status; filled_quantity = filled_qty })
       with
       | exn -> return (Error (Exchange_error.tag Fatal
           (sprintf "Parse order response: %s" (Exn.to_string exn)))))

(** Cancel an order by ID. *)
let cancel_order conn order_id =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let base_url = Alpaca_auth.trading_url conn.credentials in
    let%bind result = Alpaca_rest.delete conn.rest ~base_url
      (sprintf "/v2/orders/%s" order_id) in
    (match result with
     | Error e -> return (Error e)
     | Ok _ -> return (Ok ()))

(** Parse instrument from Alpaca position JSON. *)
let parse_position_instrument (json : Yojson.Safe.t) : instrument option =
  let open Yojson.Safe.Util in
  let symbol = json |> member "symbol" |> to_string in
  let asset_class = json |> member "asset_class" |> to_string_option in
  match asset_class with
  | Some "us_option" -> Alpaca.parse_occ_symbol symbol
  | _ -> Some (Alpaca.parse_equity_ticker symbol)

(** Parse a single position JSON. Returns None if the instrument doesn't
    dispatch (unsupported asset class); raises on malformed numeric fields.
    Exposed as a top-level for unit testing. *)
let parse_position (pos_json : Yojson.Safe.t) : position option =
  let open Yojson.Safe.Util in
  match parse_position_instrument pos_json with
  | None -> None
  | Some inst ->
    let qty_str = pos_json |> member "qty" |> to_string in
    (* Alpaca returns qty as a string that can be fractional for equities
       ("19.123456"). Int.of_string would raise, causing the whole position
       list to be dropped. Mirror the filled_qty pattern used elsewhere and
       round to nearest whole quantity. *)
    let quantity = Float.iround_nearest_exn (Float.of_string qty_str) in
    let avg_price_str = pos_json |> member "avg_entry_price" |> to_string in
    let avg_price_cents =
      Float.iround_nearest_exn (Float.of_string avg_price_str *. 100.0)
    in
    let pnl_str = pos_json |> member "unrealized_pl" |> to_string in
    let unrealized_pnl_cents =
      Float.iround_nearest_exn (Float.of_string pnl_str *. 100.0)
    in
    Some { instrument = inst; quantity; avg_price_cents; unrealized_pnl_cents }

(** Parse a position paired with its broker-native asset_class ("us_equity" /
    "us_option" / "crypto"; [None] when Alpaca omits the field). The OCaml
    [position] record erases the asset_class (it survives only as the coarse
    Option/Future instrument variant, which cannot distinguish an explicit
    us_equity from a None/unknown), so the startup pre-flight — which must scope
    OUT the equities sleeve's us_equity holdings on the SHARED paper account
    while staying fail-closed on an unclassifiable position — needs the raw
    string kept alongside. *)
let parse_position_with_class (pos_json : Yojson.Safe.t)
  : (position * string option) option =
  match parse_position pos_json with
  | None -> None
  | Some pos ->
    let asset_class =
      Yojson.Safe.Util.(pos_json |> member "asset_class" |> to_string_option)
    in
    Some (pos, asset_class)

(** One raw /v2/positions row: the parsed position when the INSTRUMENT could be
    parsed, plus the broker-native asset_class either way.

    The distinction matters to exactly one caller. [parse_position] returns
    [None] when [parse_position_instrument] cannot dispatch the symbol — e.g. an
    [asset_class] of "us_option" whose OCC symbol [Alpaca.parse_occ_symbol]
    rejects (it requires length >= 16 and parseable YYMMDD/C-or-P/strike
    fields). Dropping such a row is right for every TRADING consumer — there is
    no instrument to act on — but it is exactly backwards for the STARTUP
    GUARD: a position the engine cannot even parse is the most unaccounted
    position there is, and dropping it silently turns a dirty account into an
    empty list, which the pre-flight would then read as proof of cleanliness.

    The [None] in the first slot is not itself what the guard reads — it reads
    the asset_class in the SECOND, via [Preflight.manages_asset_class]. What
    the [None] does is stop the row being dropped, so that asset_class is still
    there to be counted. Exposed as a top-level for unit testing. *)
let parse_position_row (pos_json : Yojson.Safe.t)
  : position option * string option =
  let asset_class =
    Yojson.Safe.Util.(pos_json |> member "asset_class" |> to_string_option)
  in
  (parse_position pos_json, asset_class)

(** The /v2/positions JSON array as one row per element: LENGTH-PRESERVING —
    [List.length (position_rows_of_json j) = List.length (to_list j)] whenever
    it returns. It is [List.map], so it can never drop or duplicate a row; it
    CAN raise, exactly where [parse_position] already did (a non-array body, a
    malformed [qty]/price, a non-string [asset_class]), and the caller's [try]
    then turns that into a Fatal read error — an [Error], never a short list.
    Fail-closed for the guard either way: an [Error] is [`Unavailable].

    Pure and exposed so the length-preservation is testable: the fetch below is
    an async network call no unit test can drive, and "does this mapping drop
    rows?" is exactly the property the startup guard depends on. *)
let position_rows_of_json (json : Yojson.Safe.t)
  : (position option * string option) list =
  Yojson.Safe.Util.to_list json |> List.map ~f:parse_position_row

(** Every raw /v2/positions row, parsed-or-not, paired with its asset_class.
    [get_positions_with_class] is the lossy view over this. *)
let get_positions_with_class_raw conn =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let base_url = Alpaca_auth.trading_url conn.credentials in
    let%bind result = Alpaca_rest.get conn.rest ~base_url "/v2/positions" in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try return (Ok (position_rows_of_json json))
       with
       | exn -> return (Error (Exchange_error.tag Fatal
           (sprintf "Parse positions: %s" (Exn.to_string exn)))))

(** Drop the rows whose instrument did not parse. *)
let keep_parsed_rows rows =
  List.filter_map rows ~f:(fun (pos, ac) -> Option.map pos ~f:(fun p -> (p, ac)))

(** Get current positions, each paired with its broker asset_class (single
    fetch). [get_positions] is the asset_class-erased view over this. *)
let get_positions_with_class conn =
  let%map result = get_positions_with_class_raw conn in
  Result.map result ~f:keep_parsed_rows

(** Get current positions. *)
let get_positions conn =
  let%map result = get_positions_with_class conn in
  Result.map result ~f:(List.map ~f:fst)

(** Get orderbook snapshot from options NBBO.
    Uses the snapshots endpoint for a single-level book. *)
let get_orderbook conn inst =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let data_url = Alpaca_auth.data_url conn.credentials in
    let path, parse_fn = match inst with
      | Option o ->
        let occ = Alpaca.occ_symbol_of_option o in
        (sprintf "/v1beta1/options/snapshots/%s" occ,
         fun json ->
           let open Yojson.Safe.Util in
           let quote = json |> member "latestQuote" in
           let to_number j = match j with
             | `Float f -> f | `Int i -> Float.of_int i | _ -> 0.0 in
           let bid_p = quote |> member "bp" |> to_number in
           let ask_p = quote |> member "ap" |> to_number in
           let to_int_safe j = match j with
             | `Int i -> i | `Float f -> Float.to_int f | _ -> 0 in
           let bid_s = to_int_safe (quote |> member "bs") in
           let ask_s = to_int_safe (quote |> member "as") in
           let bid_cents = Float.iround_nearest_exn (bid_p *. 100.0) in
           let ask_cents = Float.iround_nearest_exn (ask_p *. 100.0) in
           Ok { instrument = inst
              ; bids = [ { price_cents = bid_cents; quantity = bid_s } ]
              ; asks = [ { price_cents = ask_cents; quantity = ask_s } ]
              ; timestamp = Time_ns.now ()
              })
      | Future f when equal_exchange f.exchange Alpaca ->
        (sprintf "/v2/stocks/%s/quotes/latest" f.underlying,
         fun json ->
           let open Yojson.Safe.Util in
           let quote = json |> member "quote" in
           let to_number j = match j with
             | `Float f -> f | `Int i -> Float.of_int i | _ -> 0.0 in
           let bid_p = quote |> member "bp" |> to_number in
           let ask_p = quote |> member "ap" |> to_number in
           let to_int_safe j = match j with
             | `Int i -> i | `Float f -> Float.to_int f | _ -> 0 in
           let bid_s = to_int_safe (quote |> member "bs") in
           let ask_s = to_int_safe (quote |> member "as") in
           let bid_cents = Float.iround_nearest_exn (bid_p *. 100.0) in
           let ask_cents = Float.iround_nearest_exn (ask_p *. 100.0) in
           Ok { instrument = inst
              ; bids = [ { price_cents = bid_cents; quantity = bid_s } ]
              ; asks = [ { price_cents = ask_cents; quantity = ask_s } ]
              ; timestamp = Time_ns.now ()
              })
      | _ ->
        ("/v2/stocks/UNKNOWN/quotes/latest",
         fun _ -> Error "Unsupported instrument type for Alpaca orderbook")
    in
    let%bind result = Alpaca_rest.get conn.rest ~base_url:data_url path in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       (match parse_fn json with
        | Ok ob -> return (Ok ob)
        | Error e -> return (Error (Exchange_error.tag Fatal e))))

(** Get account balance. *)
let get_balance conn =
  if not conn.connected then
    return (Error (Exchange_error.tag Auth_failed "Not connected"))
  else
    let base_url = Alpaca_auth.trading_url conn.credentials in
    let%bind result = Alpaca_rest.get conn.rest ~base_url "/v2/account" in
    (match result with
     | Error e -> return (Error e)
     | Ok json ->
       try
         let open Yojson.Safe.Util in
         let equity_str = json |> member "equity" |> to_string in
         let equity_cents =
           Float.iround_nearest_exn (Float.of_string equity_str *. 100.0)
         in
         let buying_power_str = json |> member "buying_power" |> to_string in
         let available_cents =
           Float.iround_nearest_exn (Float.of_string buying_power_str *. 100.0)
         in
         let margin_str =
           json |> member "initial_margin" |> to_string_option
           |> Option.value ~default:"0"
         in
         let margin_cents =
           Float.iround_nearest_exn (Float.of_string margin_str *. 100.0)
         in
         return (Ok
           { available_cents
           ; total_equity_cents = equity_cents
           ; margin_used_cents = margin_cents
           ; currency = USD
           })
       with
       | exn -> return (Error (Exchange_error.tag Fatal
           (sprintf "Parse balance: %s" (Exn.to_string exn)))))
