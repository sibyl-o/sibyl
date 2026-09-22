(** Backtest exchange — replays a pre-loaded timeline of orderbook snapshots.

    Implements the EXCHANGE module type for backtesting. The timeline is a
    chronologically ordered array of snapshots. Each call to [advance] moves
    the cursor forward, updating the orderbook state and current time.

    Uses the global ref pattern (same as Deribit_client) to parameterize the
    EXCHANGE functor — call [set_active] before [connect].

    Fill logic mirrors Paper exchange: buy fills at best ask, sell fills at
    best bid, with fallback to the order's own price. *)

open! Core
open! Async
open Sibyl_contract.Instrument

(** A single point in time with orderbook data. *)
type snapshot =
  { time : Time_ns.t
  ; orderbooks : orderbook list
  ; spot_price : float
  }

(** A chronologically ordered sequence of snapshots. *)
type timeline = snapshot array

type trade_entry =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; at : Time_ns.t
  }

type connection =
  { timeline : timeline
  ; mutable cursor : int
  ; mutable positions : (string, position) Hashtbl.t
  ; mutable balance : balance
  ; mutable orders : order list
  ; mutable next_id : int
  ; orderbooks : (string, orderbook) Hashtbl.t
  ; initial_balance_cents : int
  ; mutable current_time : Time_ns.t
  ; mutable trade_log : trade_entry list  (** reverse-chronological *)
  }

(* ------------------------------------------------------------------ *)
(* Connection management                                               *)
(* ------------------------------------------------------------------ *)

let create_connection ~timeline ~initial_balance_cents () =
  { timeline
  ; cursor = 0
  ; positions = Hashtbl.create (module String)
  ; balance =
      { available_cents = initial_balance_cents
      ; total_equity_cents = initial_balance_cents
      ; margin_used_cents = 0
      ; currency = USD
      }
  ; orders = []
  ; next_id = 1
  ; orderbooks = Hashtbl.create (module String)
  ; initial_balance_cents
  ; current_time = Time_ns.epoch
  ; trade_log = []
  }

(** Advance the cursor by one snapshot. Updates orderbooks and current_time.
    Returns [false] when the timeline is exhausted. *)
let advance conn =
  if conn.cursor >= Array.length conn.timeline
  then false
  else begin
    let snap = conn.timeline.(conn.cursor) in
    conn.current_time <- snap.time;
    (* Replace all orderbooks from this snapshot *)
    List.iter snap.orderbooks ~f:(fun ob ->
      let key = instrument_to_string ob.instrument in
      Hashtbl.set conn.orderbooks ~key ~data:ob);
    conn.cursor <- conn.cursor + 1;
    true
  end

let is_exhausted conn =
  conn.cursor >= Array.length conn.timeline

let current_time conn = conn.current_time

let spot_price conn =
  if conn.cursor = 0
  then 0.0
  else conn.timeline.(conn.cursor - 1).spot_price

let trade_log conn = conn.trade_log

let remaining conn =
  Array.length conn.timeline - conn.cursor

(* ------------------------------------------------------------------ *)
(* EXCHANGE implementation via global ref                               *)
(* ------------------------------------------------------------------ *)

let exchange_id = Deribit  (* backtest simulates Deribit *)

let active : connection option ref = ref None

let set_active conn = active := Some conn

let connect () =
  match !active with
  | Some c -> return (Ok c)
  | None -> return (Error "No backtest connection configured — call set_active first")

let disconnect _conn = return ()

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

(** Update unrealized PnL for all positions using current orderbook mid prices,
    then recompute total equity. *)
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

let place_order conn (ord : order) =
  let id = sprintf "BT-%d" conn.next_id in
  conn.next_id <- conn.next_id + 1;
  let price = fill_price_cents conn ord in
  let filled_order =
    { ord with
      id
    ; price_cents = price
    ; status = Filled
    ; filled_quantity = ord.quantity
    }
  in
  conn.orders <- filled_order :: conn.orders;
  let key = instrument_to_string ord.instrument in
  let signed_qty = ord.quantity * side_sign ord.side in
  let multiplier = match ord.instrument with
    | Option o -> o.multiplier | Future f -> f.multiplier | Binary _ -> 1 in
  let cost_cents = price * ord.quantity * multiplier in
  (* Update balance: subtract cost for buys, add proceeds for sells *)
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
      let old_qty = p.quantity in
      let new_total = old_qty + signed_qty in
      let increasing =
        (old_qty >= 0 && signed_qty > 0) || (old_qty <= 0 && signed_qty < 0)
      in
      let new_avg =
        if increasing then
          let abs_old = Float.abs (Float.of_int old_qty) in
          let abs_new = Float.of_int (abs signed_qty) in
          if Float.(abs_old +. abs_new > 0.0)
          then Float.to_int (Float.round_nearest
                 ((Float.of_int p.avg_price_cents *. abs_old
                   +. Float.of_int price *. abs_new)
                  /. (abs_old +. abs_new)))
          else price
        else if (old_qty > 0 && new_total < 0)
                || (old_qty < 0 && new_total > 0) then price
        else
          p.avg_price_cents
      in
      { p with
        quantity = new_total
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
  (* Record trade *)
  conn.trade_log <-
    { instrument = ord.instrument
    ; side = ord.side
    ; price_cents = price
    ; quantity = ord.quantity
    ; at = conn.current_time
    }
    :: conn.trade_log;
  (* Recompute unrealized PnL *)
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
         ; timestamp = conn.current_time
         })

let get_balance conn =
  return (Ok conn.balance)
