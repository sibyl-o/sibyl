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

(** Update unrealized PnL for all positions using current orderbook mid prices,
    then recompute total equity.  Mirrors backtest.ml. *)
let update_unrealized_pnl conn =
  let total_market_value = ref 0 in
  (* Collect updates first to avoid mutating during iteration *)
  let updates = ref [] in
  Hashtbl.iteri conn.positions ~f:(fun ~key ~data:pos ->
    let mid_cents =
      match Hashtbl.find conn.orderbooks key with
      | Some ob ->
        (match mid_price_cents ob with
         | Some mid -> mid
         | None -> pos.avg_price_cents)
      | None -> pos.avg_price_cents
    in
    let multiplier = match pos.instrument with
      | Option o -> o.multiplier | Future f -> f.multiplier | Binary _ -> 1 in
    let pnl = (mid_cents - pos.avg_price_cents) * pos.quantity * multiplier in
    let updated = { pos with unrealized_pnl_cents = pnl } in
    updates := (key, updated) :: !updates;
    total_market_value := !total_market_value + mid_cents * pos.quantity * multiplier);
  (* Apply updates after iteration completes *)
  List.iter !updates ~f:(fun (key, data) ->
    Hashtbl.set conn.positions ~key ~data);
  conn.balance <-
    { conn.balance with
      (* Cash already paid/received full notional at execution. NAV restores
         signed marked position value, not just the unrealized price change. *)
      total_equity_cents = conn.balance.available_cents + !total_market_value
    }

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
  (* Update available balance: subtract cost for buys, add proceeds for sells *)
  let multiplier = match ord.instrument with
    | Option o -> o.multiplier | Future f -> f.multiplier | Binary _ -> 1 in
  let cost_cents = price * fill_qty * multiplier in
  (match ord.side with
   | Buy ->
     conn.balance <-
       { conn.balance with
         available_cents = conn.balance.available_cents - cost_cents
       }
   | Sell ->
     conn.balance <-
       { conn.balance with
         available_cents = conn.balance.available_cents + cost_cents
       });
  let pos =
    match Hashtbl.find conn.positions key with
    | Some p ->
      (* NOTE for anyone diffing this against backtest.ml/portfolio.ml, which
         carry the same rule with a DIFFERENT set of clauses. A reviewer read
         the difference as a bug in the other two and asked for this file's
         `p.quantity = 0` to be copied there; it must not be. The two shapes are
         each correct for their own predicate:

           here            `same_direction` uses STRICT > and <, so a flat
                           position (quantity = 0) is NOT same_direction and
                           falls through — hence the explicit `p.quantity = 0`
                           arm below, which resets the basis on reopening.

           backtest.ml,    `increasing` uses >= and <=, so a flat position IS
           portfolio.ml    "increasing" for either sign, takes the weighted
                           average with abs_old = 0, and that already evaluates
                           to exactly `price`. Adding a zero clause there would
                           be dead code, not a fix.

         Both are pinned: `test_paper_nav` reopens after flat and asserts the
         basis resets (deleting the `p.quantity = 0` arm here turns it red). *)
      let same_direction =
        (p.quantity > 0 && signed_qty > 0) || (p.quantity < 0 && signed_qty < 0)
      in
      let new_avg =
        if same_direction then
          let old_qty = Int.abs p.quantity in
          let new_total = old_qty + fill_qty in
          if new_total = 0 then price
          else (p.avg_price_cents * old_qty + price * fill_qty) / new_total
        else if p.quantity = 0
                || (p.quantity > 0 && p.quantity + signed_qty < 0)
                || (p.quantity < 0 && p.quantity + signed_qty > 0) then price
        else p.avg_price_cents  (* reducing/closing: keep existing avg *)
      in
      { p with
        quantity = p.quantity + signed_qty
      ; avg_price_cents = new_avg
      }
    | None ->
      { instrument = ord.instrument
      ; quantity = signed_qty
      ; avg_price_cents = price
      ; unrealized_pnl_cents = 0
      }
  in
  Hashtbl.set conn.positions ~key ~data:pos;
  (* Recompute unrealized PnL after position change *)
  update_unrealized_pnl conn;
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
