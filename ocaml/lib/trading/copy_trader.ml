(** Copy Trader strategy — reads leader signals from Python IPC,
    filters by convergence/quality, generates signals for copy trades.

    Mirrors the EdgeHarvester pattern: Python wallet monitor polls
    Polymarket Data API, detects leader trades, writes to
    /tmp/sibyl-dx/leader_signals.json. This strategy reads those
    signals and generates trading signals for the trader loop.

    Three modes:
    - Mirror: copy every trade proportionally
    - Convergence: only trade when N+ leaders converge (default)
    - Selective: filter by leader bucket + convergence *)

open! Core
open Sibyl_contract.Instrument

type copy_mode =
  | Mirror          (** copy every trade proportionally *)
  | Convergence     (** only trade when N+ leaders converge — DEFAULT *)
  | Selective       (** filter by leader bucket + market criteria *)

type config =
  { mode : copy_mode
  ; min_convergence : int           (** min leaders on same side; default 3 *)
  ; leader_buckets : string list    (** which buckets to follow *)
  ; min_leader_roi : float          (** minimum leader ROI to copy *)
  ; max_leader_rank : int           (** only copy top N leaders; default 200 *)
  ; position_scale : float          (** fraction of leader size: 0.1 = 10% *)
  ; kelly_fraction_cap : float      (** max Kelly allocation per trade *)
  ; bankroll_cents : int            (** total capital *)
  ; max_simultaneous_positions : int
  ; max_position_per_market : int   (** max contracts per market *)
  ; max_slippage_cents : int        (** reject if price moved > N cents *)
  ; min_time_to_resolution_hours : float
  ; max_time_to_resolution_hours : float
  ; scan_stale_seconds : float      (** max age of leader signal data *)
  ; exit_on_leader_exit : bool      (** mirror leader exits; default true *)
  ; convergence_weight : float      (** extra kelly multiplier per converging leader *)
  }

let default_config =
  { mode = Convergence
  ; min_convergence = 3
  ; leader_buckets = ["conviction"; "specialist"; "active_trader"; "grinder"]
  ; min_leader_roi = 0.0
  ; max_leader_rank = 200
  ; position_scale = 0.10
  ; kelly_fraction_cap = 0.12
  ; bankroll_cents = 10_000
  ; max_simultaneous_positions = 20
  ; max_position_per_market = 10
  ; max_slippage_cents = 3
  ; min_time_to_resolution_hours = 24.0
  ; max_time_to_resolution_hours = 5000.0
  ; scan_stale_seconds = 120.0
  ; exit_on_leader_exit = true
  ; convergence_weight = 0.3
  }

(** Kelly fraction for copy trade.
    Uses leader's implied probability as our model probability estimate.
    Adjusts by convergence count and leader quality. *)
let copy_kelly ~leader_confidence ~convergence_count ~convergence_weight
    ~entry_price_cents ~cap =
  let model_prob_cents =
    Float.iround_nearest_exn (leader_confidence *. 100.0)
  in
  let base_f =
    Edge_harvester.kelly_fraction ~model_prob_cents ~entry_price_cents ~cap
  in
  (* Boost for convergence: each additional leader adds convergence_weight *)
  let boost =
    1.0 +. (Float.of_int (Int.max 0 (convergence_count - 1)) *. convergence_weight)
  in
  Float.min (base_f *. boost) cap

(** Convert a leader signal into a trading signal. *)
let signal_of_leader_signal (config : config) (ls : Sibyl_ipc.Message.leader_signal) =
  let side_val = if String.equal ls.side "BUY" then Buy else Sell in
  let entry_price_cents = match side_val with
    | Buy -> ls.current_yes_ask
    | Sell -> ls.current_yes_bid
  in
  if entry_price_cents <= 0 || entry_price_cents >= 100 then None
  else
    let f = copy_kelly
      ~leader_confidence:ls.leader_confidence
      ~convergence_count:ls.convergence_count
      ~convergence_weight:config.convergence_weight
      ~entry_price_cents
      ~cap:config.kelly_fraction_cap
    in
    if Float.(f <= 0.0) then None
    else
      let position_value = Float.of_int config.bankroll_cents *. f in
      let quantity =
        Int.min
          (Float.to_int (position_value /. Float.of_int entry_price_cents))
          config.max_position_per_market
      in
      if quantity <= 0 then None
      else
        let domain = if String.is_empty ls.domain then "general" else ls.domain in
        let exchange = exchange_of_string ls.source_exchange in
        let instrument =
          Binary
            { contract_id = ls.token_id
            ; domain
            ; exchange
            }
        in
        Some
          { Strategy_intf.instrument
          ; side = side_val
          ; price_cents = entry_price_cents
          ; quantity
          ; reason =
              sprintf "copy_trade leader=%s rank=%d roi=%.2f conv=%d kelly=%.3f bucket=%s domain=%s"
                ls.leader_name ls.leader_rank ls.leader_roi
                ls.convergence_count f ls.leader_bucket domain
          }

(** Convert a leader exit into a sell signal. *)
let signal_of_leader_exit (ls : Sibyl_ipc.Message.leader_exit)
    ~(active_positions : (string, int) Hashtbl.t) =
  match Hashtbl.find active_positions ls.token_id with
  | None -> None
  | Some qty ->
    let side_val = if String.equal ls.exit_side "SELL" then Sell else Buy in
    let price_cents = ls.exit_price_cents in
    if price_cents <= 0 || price_cents >= 100 then None
    else
      let domain = if String.is_empty ls.domain then "general" else ls.domain in
      let exchange = exchange_of_string ls.source_exchange in
      let instrument =
        Binary
          { contract_id = ls.token_id
          ; domain
          ; exchange
          }
      in
      Some
        { Strategy_intf.instrument
        ; side = side_val
        ; price_cents
        ; quantity = qty
        ; reason =
            sprintf "copy_exit leader=%s conv_exit=%d domain=%s"
              ls.leader_name ls.convergence_exit_count domain
        }

(** Create a CopyTrader strategy instance.

    Reads leader signals from the IPC bridge on each tick,
    filtering and ranking to produce trading signals. *)
let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () =
  let active_positions : (string, int) Hashtbl.t =
    Hashtbl.create (module String) ~size:32
  in
  let on_tick _orderbooks _regime =
    match Sibyl_ipc.Bridge.read_leader_signals bridge with
    | Error msg ->
      eprintf "copy_trader: read failed: %s\n" msg;
      []
    | Ok None -> []
    | Ok (Some queue) ->
      (* Check staleness *)
      let age =
        try
          let seen = Time_float.of_string_with_utc_offset queue.updated_at in
          Time_float.Span.to_sec (Time_float.diff (Time_float.now ()) seen)
        with _ -> Float.infinity
      in
      if Float.(age > config.scan_stale_seconds) then (
        eprintf "copy_trader: stale signals (%.0fs old)\n" age;
        [])
      else
        (* Process exits first *)
        let exit_signals =
          if config.exit_on_leader_exit then
            List.filter_map queue.exits ~f:(fun ex ->
              signal_of_leader_exit ex ~active_positions)
          else []
        in
        (* Filter signals by config criteria *)
        let viable = List.filter queue.signals ~f:(fun s ->
          List.mem config.leader_buckets s.leader_bucket ~equal:String.equal
          && Float.(s.leader_roi >= config.min_leader_roi)
          && s.leader_rank <= config.max_leader_rank
          && not (Hashtbl.mem active_positions s.token_id)
          && Float.(s.time_to_resolution_hours >= config.min_time_to_resolution_hours)
          && Float.(s.time_to_resolution_hours <= config.max_time_to_resolution_hours)
        ) in
        (* Apply mode-specific filtering *)
        let selected = match config.mode with
          | Mirror -> viable
          | Convergence ->
            List.filter viable ~f:(fun s ->
              s.convergence_count >= config.min_convergence)
          | Selective ->
            List.filter viable ~f:(fun s ->
              List.mem ["conviction"; "specialist"] s.leader_bucket
                ~equal:String.equal
              && s.convergence_count >= 2)
        in
        (* Check slippage: reject if price moved too far from leader entry *)
        let no_slippage = List.filter selected ~f:(fun s ->
          let current_price = match String.equal s.side "BUY" with
            | true -> s.current_yes_ask
            | false -> s.current_yes_bid
          in
          abs (current_price - s.leader_price_cents) <= config.max_slippage_cents
        ) in
        (* Rank by convergence_count * leader_roi descending *)
        let ranked = List.sort no_slippage ~compare:(fun a b ->
          Float.compare
            (Float.of_int b.convergence_count *. b.leader_roi)
            (Float.of_int a.convergence_count *. a.leader_roi)
        ) in
        (* Take top-N, generate signals with Kelly sizing *)
        let n_available =
          config.max_simultaneous_positions - Hashtbl.length active_positions
        in
        let entry_signals =
          List.take ranked (Int.max 0 n_available)
          |> List.filter_map ~f:(fun ls ->
               signal_of_leader_signal config ls)
        in
        exit_signals @ entry_signals
  in
  let on_fill (fill : fill) =
    let contract_id = underlying_of fill.instrument in
    let prev =
      Hashtbl.find active_positions contract_id |> Option.value ~default:0
    in
    match fill.side with
    | Buy ->
      Hashtbl.set active_positions ~key:contract_id ~data:(prev + fill.quantity)
    | Sell ->
      if prev > 0 then begin
        (* Existing position — this is an exit/reduction *)
        let remaining = prev - fill.quantity in
        if remaining <= 0
        then Hashtbl.remove active_positions contract_id
        else Hashtbl.set active_positions ~key:contract_id ~data:remaining
      end else
        (* No existing position — this is a Sell entry (buying NO contracts) *)
        Hashtbl.set active_positions ~key:contract_id ~data:fill.quantity
  in
  let portfolio_greeks () =
    Sibyl_contract.Greeks.zero
  in
  { Strategy_intf.name = "copy_trader"
  ; on_tick
  ; on_fill
  ; portfolio_greeks
  ; get_vol_arb_status = None
  }
