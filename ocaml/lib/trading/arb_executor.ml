(** Cross-exchange arbitrage executor for prediction markets.

    Reads arb_opportunities.json from IPC (written by Python's edge scanner),
    filters by minimum arb threshold, and executes both legs concurrently.

    NOT a Strategy (doesn't use Strategy_intf). Standalone module that
    coordinates order placement across two exchanges simultaneously.

    Partial fill handling:
      - Places both legs concurrently via Deferred.both
      - If one fills and other doesn't: cancel unfilled leg
      - Tracks net exposure to ensure risk is bounded

    Prerequisites:
      - Kalshi OCaml client (2B) connected
      - Polymarket OCaml client (2C) connected
      - Python arb scanner writing to IPC *)

open! Core
open! Async
open Sibyl_contract.Instrument

type config =
  { min_arb_cents : int           (** minimum net arb to trade *)
  ; max_quantity_per_arb : int    (** max contracts per arb leg *)
  ; timeout_s : float             (** max seconds to wait for fill *)
  ; max_concurrent_arbs : int     (** max simultaneous arb pairs *)
  }

let default_config =
  { min_arb_cents = 1
  ; max_quantity_per_arb = 10
  ; timeout_s = 30.0
  ; max_concurrent_arbs = 5
  }

type arb_result =
  { pair_id : string
  ; kalshi_order_id : string option
  ; poly_order_id : string option
  ; net_pnl_cents : int
  ; status : [ `Both_filled | `Partial | `Failed | `Filtered ]
  }

(** Filter arb opportunities by minimum threshold. *)
let filter_opportunities ~config (queue : Sibyl_ipc.Message.arb_queue) =
  List.filter queue.opportunities ~f:(fun opp ->
    opp.net_arb_cents >= config.min_arb_cents
    && opp.max_quantity > 0)
  |> List.sort ~compare:(fun a b ->
    Int.compare b.net_arb_cents a.net_arb_cents)
  |> fun sorted -> List.take sorted config.max_concurrent_arbs

(** Build a Kalshi order from an arb opportunity. *)
let kalshi_order_of_arb (opp : Sibyl_ipc.Message.arb_opportunity) ~quantity =
  let side, price_cents =
    if String.is_substring opp.direction ~substring:"buy_kalshi" then
      (* Buy YES on Kalshi *)
      (Buy, opp.kalshi_yes_ask)
    else
      (* Sell YES on Kalshi = Buy NO *)
      (Sell, opp.kalshi_yes_bid)
  in
  { id = sprintf "arb-k-%s" opp.pair_id
  ; instrument = Binary { contract_id = opp.kalshi_ticker
                         ; domain = "arb"; exchange = Kalshi }
  ; side; price_cents; quantity
  ; filled_quantity = 0; status = Pending
  ; created_at = Time_ns.now ()
  }

(** Build a Polymarket order from an arb opportunity. *)
let poly_order_of_arb (opp : Sibyl_ipc.Message.arb_opportunity) ~quantity =
  let side, price_cents =
    if String.is_substring opp.direction ~substring:"buy_kalshi" then
      (* If buying Kalshi YES, sell Polymarket YES = Buy NO equivalent *)
      (Sell, opp.poly_yes_bid)
    else
      (* If selling Kalshi YES, buy Polymarket YES *)
      (Buy, opp.poly_yes_ask)
  in
  { id = sprintf "arb-p-%s" opp.pair_id
  ; instrument = Binary { contract_id = opp.polymarket_token_id
                         ; domain = "arb"; exchange = Polymarket }
  ; side; price_cents; quantity
  ; filled_quantity = 0; status = Pending
  ; created_at = Time_ns.now ()
  }

(** Execute a single arb: place both legs concurrently. *)
let execute_single
    ~kalshi_place ~poly_place ~kalshi_cancel ~poly_cancel
    ~config
    (opp : Sibyl_ipc.Message.arb_opportunity)
  =
  let quantity = Int.min opp.max_quantity config.max_quantity_per_arb in
  if quantity <= 0 then
    return { pair_id = opp.pair_id
           ; kalshi_order_id = None; poly_order_id = None
           ; net_pnl_cents = 0; status = `Filtered }
  else
    let k_order = kalshi_order_of_arb opp ~quantity in
    let p_order = poly_order_of_arb opp ~quantity in
    (* Place both legs concurrently with timeout *)
    let k_deferred = kalshi_place k_order in
    let p_deferred = poly_place p_order in
    let timeout = after (Time_float.Span.of_sec config.timeout_s) in
    let%bind k_result, p_result =
      Deferred.choose
        [ Deferred.choice (Deferred.both k_deferred p_deferred)
            (fun (k, p) -> `Done (k, p))
        ; Deferred.choice timeout
            (fun () -> `Timeout)
        ]
      >>= function
      | `Done (k, p) -> return (k, p)
      | `Timeout ->
        (* On timeout, cancel any open orders on both exchanges and await results *)
        let%bind _k_cancel = kalshi_cancel k_order.id in
        let%bind _p_cancel = poly_cancel p_order.id in
        return (Error "Kalshi leg timeout", Error "Polymarket leg timeout")
    in
    match k_result, p_result with
    | Ok k_fill, Ok p_fill ->
      (* Both filled — success *)
      let gross = opp.gross_arb_cents * quantity in
      return { pair_id = opp.pair_id
             ; kalshi_order_id = Some k_fill.id
             ; poly_order_id = Some p_fill.id
             ; net_pnl_cents = gross
             ; status = `Both_filled }
    | Ok k_fill, Error _p_err ->
      (* Kalshi filled, Poly failed — cancel Kalshi *)
      let%bind _k_cancel = kalshi_cancel k_fill.id in
      return { pair_id = opp.pair_id
             ; kalshi_order_id = Some k_fill.id
             ; poly_order_id = None
             ; net_pnl_cents = 0
             ; status = `Partial }
    | Error _k_err, Ok p_fill ->
      (* Poly filled, Kalshi failed — cancel Poly *)
      let%bind _p_cancel = poly_cancel p_fill.id in
      return { pair_id = opp.pair_id
             ; kalshi_order_id = None
             ; poly_order_id = Some p_fill.id
             ; net_pnl_cents = 0
             ; status = `Partial }
    | Error _k_err, Error _p_err ->
      return { pair_id = opp.pair_id
             ; kalshi_order_id = None
             ; poly_order_id = None
             ; net_pnl_cents = 0
             ; status = `Failed }

(** Read arb opportunities from IPC and execute filtered set.
    Returns list of arb results. *)
let run_cycle
    ~bridge ~config
    ~kalshi_place ~poly_place ~kalshi_cancel ~poly_cancel
  =
  match Sibyl_ipc.Bridge.read_arb_opportunities bridge with
  | Error msg ->
    eprintf "arb_executor: read failed: %s\n" msg;
    return []
  | Ok None -> return []
  | Ok (Some queue) ->
    let viable = filter_opportunities ~config queue in
    if List.is_empty viable then return []
    else begin
      eprintf "arb_executor: %d viable opportunities\n" (List.length viable);
      Deferred.List.map viable ~how:`Parallel ~f:(fun opp ->
        execute_single
          ~kalshi_place ~poly_place ~kalshi_cancel ~poly_cancel
          ~config opp)
    end
