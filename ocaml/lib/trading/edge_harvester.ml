(** Edge Harvester strategy — reads contract edges from Python IPC,
    ranks by net_edge, generates signals for top-N opportunities.

    Unlike other strategies that react to orderbook ticks, EdgeHarvester
    reads pre-computed edges from /tmp/sibyl-dx/contract_edges.json
    (written by Python's edge scanner service).

    The strategy:
    1. Read contract_edges.json via IPC bridge
    2. Filter by min_net_edge and staleness
    3. Rank by net_edge_cents descending
    4. Generate Buy signals for top-N with Kelly sizing
    5. Track positions, exit when edge drops below exit threshold *)

open! Core
open Sibyl_contract.Instrument

type config =
  { min_net_edge_cents : int          (** minimum net edge to trade *)
  ; max_simultaneous_positions : int  (** max open positions *)
  ; max_position_per_contract : int   (** max contracts per ticker *)
  ; kelly_fraction_cap : float        (** max Kelly fraction *)
  ; bankroll_cents : int              (** total capital *)
  ; exit_edge_cents : int             (** exit when edge drops below *)
  ; scan_stale_seconds : float        (** max age of edge data *)
  }

let default_config =
  { min_net_edge_cents = 2
  ; max_simultaneous_positions = 20
  ; max_position_per_contract = 10
  ; kelly_fraction_cap = 0.10
  ; bankroll_cents = 10_000
  ; exit_edge_cents = 0
  ; scan_stale_seconds = 300.0
  }

(** Exchange type from IPC string. *)
let exchange_of_string = function
  | "kalshi" -> Kalshi
  | "polymarket" -> Polymarket
  | _ -> Kalshi  (* default *)

(** Kelly fraction for a binary contract.
    f* = (p*b - q) / b where b = (100-price)/price *)
let kelly_fraction ~model_prob_cents ~entry_price_cents ~cap =
  let p = Float.of_int model_prob_cents /. 100.0 in
  let price_frac = Float.of_int entry_price_cents /. 100.0 in
  if Float.(price_frac <= 0.0 || price_frac >= 1.0) then 0.0
  else
    let b = (1.0 -. price_frac) /. price_frac in
    if Float.(b <= 0.0) then 0.0
    else
      let q = 1.0 -. p in
      let f = (p *. b -. q) /. b in
      Float.max 0.0 (Float.min f cap)

(** Convert an IPC contract_edge into a trading signal. *)
let edge_to_signal (edge : Sibyl_ipc.Message.contract_edge) ~quantity =
  let side = if edge.gross_edge_cents > 0 then Buy else Sell in
  let price_cents =
    if edge.gross_edge_cents > 0 then edge.yes_ask_cents
    else edge.yes_bid_cents
  in
  let exchange = exchange_of_string edge.exchange in
  let instrument =
    Binary
      { contract_id = edge.contract_id
      ; domain = edge.domain
      ; exchange
      }
  in
  { Strategy_intf.instrument
  ; side
  ; price_cents
  ; quantity
  ; reason =
      sprintf "edge_harvest net=%d rt=%d kelly=%.3f %s"
        edge.net_edge_cents edge.rt_cost_cents
        edge.kelly_fraction edge.model_source
  }

(** Create an EdgeHarvester strategy instance.

    The strategy reads edges from the IPC bridge on each tick,
    filtering and ranking to produce trading signals. *)
let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () =
  (* Track known positions to avoid duplicates *)
  let active_positions : (string, int) Hashtbl.t =
    Hashtbl.create (module String) ~size:32
  in
  let on_tick _orderbooks _regime =
    match Sibyl_ipc.Bridge.read_edges bridge with
    | Error msg ->
      eprintf "edge_harvester: read failed: %s\n" msg;
      []
    | Ok None -> []  (* no edges file yet *)
    | Ok (Some queue) ->
      (* Check staleness — prefer epoch timestamp (machine-readable),
         fall back to ISO string parsing for backward compat *)
      let age =
        if Float.(queue.generated_at_epoch > 0.0) then
          Core_unix.gettimeofday () -. queue.generated_at_epoch
        else
          try
            let seen = Time_float.of_string_with_utc_offset queue.updated_at in
            Time_float.Span.to_sec (Time_float.diff (Time_float.now ()) seen)
          with _ -> Float.infinity
      in
      if Float.(age > config.scan_stale_seconds) then (
        eprintf "edge_harvester: stale edges (%.0fs old, max=%.0fs)\n" age config.scan_stale_seconds;
        [])
      else
        (* Filter edges *)
        let viable_edges =
          List.filter queue.edges ~f:(fun e ->
            e.net_edge_cents >= config.min_net_edge_cents
            && not (Hashtbl.mem active_positions e.contract_id)
          )
        in
        (* Sort by net_edge descending *)
        let sorted =
          List.sort viable_edges ~compare:(fun a b ->
            Int.compare b.net_edge_cents a.net_edge_cents
          )
        in
        (* Take top-N based on position limit *)
        let n_available =
          config.max_simultaneous_positions - Hashtbl.length active_positions
        in
        let top_n = List.take sorted (Int.max 0 n_available) in
        (* Generate signals — use pre-computed kelly_fraction from Python *)
        List.filter_map top_n ~f:(fun edge ->
          let f = Float.min edge.kelly_fraction config.kelly_fraction_cap in
          if Float.(f <= 0.0) then None
          else
            let position_value =
              Float.of_int config.bankroll_cents *. f
            in
            let entry_price_cents =
              if edge.gross_edge_cents > 0 then edge.yes_ask_cents
              else 100 - edge.yes_bid_cents
            in
            let quantity =
              if entry_price_cents <= 0 then 0
              else
                Int.min
                  (Float.to_int (position_value /. Float.of_int entry_price_cents))
                  config.max_position_per_contract
            in
            if quantity <= 0 then None
            else Some (edge_to_signal edge ~quantity)
        )
  in
  let on_fill (fill : fill) =
    let contract_id = underlying_of fill.instrument in
    match fill.side with
    | Buy ->
      let prev = Hashtbl.find active_positions contract_id |> Option.value ~default:0 in
      Hashtbl.set active_positions ~key:contract_id ~data:(prev + fill.quantity)
    | Sell ->
      let prev = Hashtbl.find active_positions contract_id |> Option.value ~default:0 in
      let remaining = prev - fill.quantity in
      if remaining <= 0
      then Hashtbl.remove active_positions contract_id
      else Hashtbl.set active_positions ~key:contract_id ~data:remaining
  in
  let portfolio_greeks () =
    Sibyl_contract.Greeks.zero
  in
  { Strategy_intf.name = "edge_harvester"
  ; on_tick
  ; on_fill
  ; portfolio_greeks
  ; get_vol_arb_status = None
  }
