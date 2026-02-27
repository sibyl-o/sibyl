(** Paper trading client — local order matching against snapshots.

    Mirrors Sibyl's PaperMarketClient pattern. Orders are matched
    against the last known orderbook snapshot. No exchange credentials
    needed.

    Phase 1: basic IOC matching. Phase 2: resting orders, partial fills. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection =
  { mutable orders : order list
  ; mutable positions : (string, position) Hashtbl.t
  ; mutable balance : balance
  ; mutable next_id : int
  ; orderbooks : (string, orderbook) Hashtbl.t
  ; mutable partial_fill_pct : float  (** 1.0 = full fill (default), <1.0 = partial *)
  }

let exchange_id = Deribit  (* paper mode simulates Deribit by default *)

let connect () =
  return
    (Ok
       { orders = []
       ; positions = Hashtbl.create (module String)
       ; balance =
           { available_cents = 10_000_00  (* $10,000 default *)
           ; total_equity_cents = 10_000_00
           ; margin_used_cents = 0
           ; currency = USD
           }
       ; next_id = 1
       ; orderbooks = Hashtbl.create (module String)
       ; partial_fill_pct = 1.0
       })

(** Set partial fill percentage. 1.0 = full fill, 0.5 = 50% fill, etc. *)
let set_partial_fill_pct conn pct =
  conn.partial_fill_pct <- pct

let disconnect _conn = return ()

(** Inject a live orderbook snapshot for realistic fill pricing. *)
let inject_orderbook conn (ob : orderbook) =
  let key = instrument_to_string ob.instrument in
  Hashtbl.set conn.orderbooks ~key ~data:ob

(** Determine fill price from cached orderbook.
    Buy fills at best ask, Sell fills at best bid.
    Falls back to order's own price if no orderbook data. *)
let fill_price_cents conn (ord : order) =
  let key = instrument_to_string ord.instrument in
  match Hashtbl.find conn.orderbooks key with
  | Some ob ->
    (match ord.side with
     | Buy ->
       (match ob.asks with
        | a :: _ -> a.price_cents
        | [] -> ord.price_cents)
     | Sell ->
       (match ob.bids with
        | b :: _ -> b.price_cents
        | [] -> ord.price_cents))
  | None -> ord.price_cents

let place_order conn (ord : order) =
  let id = sprintf "PAPER-%d" conn.next_id in
  conn.next_id <- conn.next_id + 1;
  let price = fill_price_cents conn ord in
  let fill_qty =
    if Float.(conn.partial_fill_pct >= 1.0) then ord.quantity
    else Int.max 1 (Float.to_int (Float.round_down
           (Float.of_int ord.quantity *. conn.partial_fill_pct)))
  in
  let status =
    if fill_qty >= ord.quantity then Filled else Partially_filled
  in
  let filled_order =
    { ord with
      id
    ; price_cents = price
    ; status
    ; filled_quantity = fill_qty
    }
  in
  conn.orders <- filled_order :: conn.orders;
  let key = instrument_to_string ord.instrument in
  let signed_qty = fill_qty * side_sign ord.side in
  let pos =
    match Hashtbl.find conn.positions key with
    | Some p ->
      { p with
        quantity = p.quantity + signed_qty
      ; avg_price_cents = price
      }
    | None ->
      { instrument = ord.instrument
      ; quantity = signed_qty
      ; avg_price_cents = price
      ; unrealized_pnl_cents = 0
      }
  in
  Hashtbl.set conn.positions ~key ~data:pos;
  return (Ok filled_order)

let cancel_order conn order_id =
  let found = List.exists conn.orders ~f:(fun o -> String.equal o.id order_id) in
  if found
  then (
    conn.orders <-
      List.map conn.orders ~f:(fun o ->
        if String.equal o.id order_id
        then { o with status = Cancelled }
        else o);
    return (Ok ()))
  else return (Error (sprintf "Order %s not found" order_id))

let get_positions conn =
  return (Ok (Hashtbl.data conn.positions))

let get_orderbook conn instrument =
  let key = instrument_to_string instrument in
  match Hashtbl.find conn.orderbooks key with
  | Some ob -> return (Ok ob)
  | None ->
    return
      (Ok
         { instrument
         ; bids = []
         ; asks = []
         ; timestamp = Time_ns.now ()
         })

let get_balance conn =
  return (Ok conn.balance)
