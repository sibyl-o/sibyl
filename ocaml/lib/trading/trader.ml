(** Async trading loop — exchange-parameterized functor.

    Orchestrates the poll cycle:
    1. Fetch ALL orderbooks for subscribed instruments
    2. Check kill switch / risk limits
    3. Run strategy.on_tick with collected orderbooks -> signals
    4. Slice large orders via Almgren-Chriss if configured
    5. Execute signals (or pending slices) via exchange client
    6. Call strategy.on_fill for each fill

    Architecture mirrors Sibyl's LiveTrader.run(). *)

(** Local alias — Async.Log shadows our Log module. *)
module Dx_log = Log

open! Core
open! Async
open Sibyl_contract.Instrument

(** Cycle result for monitoring. *)
type cycle_result =
  { orderbook_ok : bool
  ; signals_generated : int
  ; orders_placed : int
  ; errors : string list
  }

(** A pending execution slice from Almgren-Chriss scheduling. *)
type pending_slice =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; remaining : int list    (** Quantities for future cycles *)
  ; reason : string
  }

(** Execution algorithm selector for order slicing. *)
type exec_algorithm =
  | AC              (** Almgren-Chriss optimal execution *)
  | TWAP of int     (** Time-weighted, N steps *)
  | VWAP_uniform of int  (** Volume-weighted uniform profile, N steps *)

(** Trading loop functor — parameterized over any EXCHANGE. *)
module Make (E : Sibyl_exchange.Exchange_intf.EXCHANGE) = struct

  type state =
    { conn : E.connection
    ; mutable cycle_count : int
    ; mutable total_orders : int
    ; mutable running : bool
    ; mutable shutdown_requested : unit Ivar.t
      (** Filled by {!request_shutdown} to interrupt the inter-cycle sleep in
          [run_with_strategy] immediately, instead of waiting out the full
          [interval] before the loop next checks [running]. *)
    ; mutable pending_slices : pending_slice list
    ; mutable last_regime : Regime.regime_state option
    ; mutable local_positions : position list  (** Locally tracked positions for reconciliation *)
    ; mutable consecutive_ipc_stale : int
      (** Cross-cycle count of consecutive stale/missing IPC cycles (roadmap D2
          staleness circuit-breaker). Reset to 0 on the first fresh cycle. *)
    ; mutable consecutive_cycle_timeouts : int
      (** Cross-cycle count of consecutive [cycle_timeout] outcomes (T2 Task 5
          zombie guard). Reset to 0 by any cycle that does NOT time out —
          counts [is_timeout] ONLY, never KILLED/error cycles, so an
          intentional kill-switch halt can never trip the guard. *)
    ; mutable generation : int
      (** Cycle generation counter (T3 Task 2). [run_with_strategy] captures
          this value before launching each cycle and passes it down as
          [cycle_generation]; a [`Timeout] outcome bumps [state.generation]
          WITHOUT cancelling the abandoned [run_strategy_cycle] Deferred
          (Async has no cancellation). If that orphaned cycle later resolves
          and reaches an order-placement site, [state.generation] no longer
          equals the [cycle_generation] it was launched with, so the stale
          order is discarded instead of double-trading against the next
          (already-running) cycle. *)
    ; mutable pnl_accumulator : Pnl_attribution.accumulator
      (** Running cumulative Greek-P&L attribution (roadmap D4 daily publish). *)
    ; mutable last_attr_date : string
      (** UTC YYYY-MM-DD of the last P&L-attribution publish; "" = never. *)
    ; mutable prev_attr_spot : float option
      (** Underlying spot (dollars) at the previous daily boundary, for dS. *)
    ; mutable prev_attr_vol : float option
      (** ATM implied vol at the previous daily boundary, for dVol (roadmap D4
          vega attribution). [None] = no prior/uncalibrated → vega stays in the
          residual that cycle. *)
    ; mutable day_open_equity_cents : int
      (** Equity (cents) at the previous daily boundary, for the day's total P&L. *)
    }

  (** Create initial state from a connection. *)
  let create_state conn =
    { conn
    ; cycle_count = 0
    ; total_orders = 0
    ; running = true
    ; shutdown_requested = Ivar.create ()
    ; pending_slices = []
    ; last_regime = None
    ; local_positions = []
    ; consecutive_ipc_stale = 0
    ; consecutive_cycle_timeouts = 0
    ; generation = 0
    ; pnl_accumulator = Pnl_attribution.create_accumulator ()
    ; last_attr_date = ""
    ; prev_attr_spot = None
    ; prev_attr_vol = None
    ; day_open_equity_cents = 0
    }

  (** Place a signal as an order, BYPASSING the per-signal risk gate ladder.

      This is the {e unchecked} primitive — reserved for paths that deliberately
      skip the gates (shutdown flatten, post-reconciliation fixes). The normal
      per-signal trading path must use {!execute_checked}, whose argument type
      can only be produced by threading the signal through every gate (see
      {!Gated}). Do not call this from new trading logic.

      [owner] is required here for the SAME reason as on {!Gated.to_order}, and
      matters more, not less: the paths that use this primitive are the
      destructive ones (shutdown flatten, reconciliation fixes). An untagged
      flatten order is precisely the sell that cannot be attributed afterwards. *)
  let execute_signal state ~(owner : string) (sig_ : Strategy_intf.signal) =
    let order =
      { id = Gated.mint_order_id ~owner
      ; instrument = sig_.instrument
      ; side = sig_.side
      ; price_cents = sig_.price_cents
      ; quantity = sig_.quantity
      ; filled_quantity = 0
      ; status = Pending
      ; created_at = Time_ns.now ()
      }
    in
    (* INVARIANT (T3 generation guard): there is NO async yield between the
       caller's `state.generation = cycle_generation` check and this send —
       the order is built synchronously above, so the check and the dispatch
       run in one scheduler turn and a cycle timeout cannot interleave to let a
       stale abandoned cycle slip an order through. If you EVER add a `let%bind`
       (fresh quote, rate-limit wait, etc.) before this line, move the
       generation check into this function, immediately before this send. *)
    let%bind result = E.place_order state.conn order in
    match result with
    | Ok filled ->
      state.total_orders <- state.total_orders + 1;
      return (Ok filled)
    | Error e ->
      return (Error e)

  (** Execute a fully-gated order. The argument's type ([_ Gated.cvar_checked])
      can only be obtained by passing a signal through every risk gate in order
      (see {!Gated}), so this is the type-enforced execution path used by the
      per-signal risk pipeline — skipping a gate is a compile error. The final
      quantity ([Gated.final_quantity], folding every gate's size effect) is
      baked into the order by {!Gated.to_order}. *)
  let execute_checked state ~(owner : string) (checked : _ Gated.cvar_checked Gated.t) =
    let order = Gated.to_order ~owner checked in
    (* INVARIANT (T3 generation guard): there is NO async yield between the
       caller's `state.generation = cycle_generation` check and this send —
       the order is built synchronously above, so the check and the dispatch
       run in one scheduler turn and a cycle timeout cannot interleave to let a
       stale abandoned cycle slip an order through. If you EVER add a `let%bind`
       (fresh quote, rate-limit wait, etc.) before this line, move the
       generation check into this function, immediately before this send. *)
    let%bind result = E.place_order state.conn order in
    match result with
    | Ok filled ->
      state.total_orders <- state.total_orders + 1;
      return (Ok filled)
    | Error e ->
      return (Error e)

  (** Collect orderbooks for all instruments. Returns (orderbooks, errors).
      Uses bounded parallelism (up to 5 concurrent) for ~5x speedup. *)
  let collect_orderbooks state ~instruments =
    let obs = ref [] in
    let errors = ref [] in
    let%bind () =
      Deferred.List.iter ~how:(`Max_concurrent_jobs 5) instruments ~f:(fun inst ->
        let%bind ob_result = E.get_orderbook state.conn inst in
        (match ob_result with
         | Ok ob -> obs := ob :: !obs
         | Error e -> errors := e :: !errors);
        return ())
    in
    return (List.rev !obs, List.rev !errors)

  (** Schedule a large order into slices using the configured algorithm. *)
  let schedule_slices ?(algorithm : exec_algorithm option) (exec_config : Almgren_chriss.config) (sig_ : Strategy_intf.signal)
    : Strategy_intf.signal * pending_slice option
    =
    if sig_.quantity <= exec_config.slice_threshold then
      (sig_, None)
    else
      let slices = match algorithm with
        | Some (TWAP n) ->
          Algo_execution.twap_schedule
            { n_steps = n; min_slice_quantity = 1 }
            ~total_quantity:sig_.quantity
        | Some (VWAP_uniform n) ->
          let profile = Array.create ~len:n 1.0 in
          Algo_execution.vwap_schedule
            Algo_execution.default_vwap
            ~total_quantity:sig_.quantity
            ~volume_profile:profile
        | Some AC | None ->
          Almgren_chriss.schedule exec_config ~total_quantity:sig_.quantity ()
      in
      match slices with
      | [] -> (sig_, None)
      | first :: rest ->
        let first_signal =
          { sig_ with
            quantity = first.quantity
          ; reason = sprintf "%s [slice 1/%d]" sig_.reason (List.length slices)
          }
        in
        let pending =
          if List.is_empty rest then None
          else
            Some { instrument = sig_.instrument
                 ; side = sig_.side
                 ; price_cents = sig_.price_cents
                 ; remaining = List.map rest ~f:(fun s -> s.quantity)
                 ; reason = sig_.reason
                 }
        in
        (first_signal, pending)

  (** Pop next slice from pending queue for an instrument, or None. *)
  let pop_pending_slice state ~instrument =
    let found = ref None in
    let updated =
      List.filter_map state.pending_slices ~f:(fun ps ->
        if Option.is_some !found then Some ps
        else if [%compare.equal: instrument] ps.instrument instrument then (
          match ps.remaining with
          | [] ->
            None  (* exhausted -- remove *)
          | qty :: rest ->
            found := Some (ps, qty);
            if List.is_empty rest then None
            else Some { ps with remaining = rest })
        else Some ps)
    in
    state.pending_slices <- updated;
    !found

  (** Greek-decomposed daily P&L attribution publish (roadmap D4).

      Pure observability — runs at the END of a cycle, reads net portfolio
      Greeks + the underlying spot + equity, and writes [pnl_attribution.json]
      once per UTC day. NEVER affects trading decisions; fail-soft (the IPC
      write returns a Result we ignore, [compute_daily] is total).

      Net [portfolio_greeks ()] already folds in qty x contract-multiplier
      (see portfolio.ml), so it is passed as ONE synthetic position (qty=1) and
      [compute_daily]'s multiplier does only the residual dollars->cents (=100).
      dVol is the day-over-day change in the underlying's 30d ATM implied vol,
      from a real SVI calibration ([today_atm_iv]); when that is unavailable
      (no chain, underlying absent, fit fails, or no prior reference) it is 0.0
      and vega lands in [residual_cents] — never fabricated. *)

  (** Today's 30d ATM implied vol for [underlying], or [None] if it can't be
      sourced cleanly. Reads the options chain already in IPC and runs the SAME
      SVI calibration + ATM sampling the festina writer uses ([effective_iv]
      BS-inverts free-Alpaca zero-IV chains). Runs once per UTC day from the
      attribution publish, so the calibration cost is negligible. Fail-soft:
      any gap returns [None] and the caller leaves vega in the residual. *)
  let today_atm_iv bridge ~underlying ~spot : float option =
    match Sibyl_ipc.Bridge.read_options_chain bridge with
    | Ok (Some chain) ->
      (match
         List.find chain.tickers
           ~f:(fun (td : Sibyl_ipc.Message.options_chain_ticker) ->
             String.equal td.underlying underlying)
       with
       | None -> None
       | Some td ->
         let surface =
           Live_surface.calibrate_underlying ~underlying ~spot ~contracts:td.contracts
         in
         Festina_writer.atm_iv_at_days surface ~tte_days:30.0)
    | _ -> None

  let maybe_publish_pnl_attribution state ~bridge ~strategy ~pnl_tracker
        ~primary_underlying ~logger =
    match bridge, pnl_tracker, primary_underlying with
    | Some b, Some (pt : Pnl_tracker.t), Some underlying ->
      let today = Date.today ~zone:Time_float.Zone.utc |> Date.to_string in
      if String.equal today state.last_attr_date
      then () (* already published for this UTC day *)
      else (
        let spot_opt =
          List.Assoc.find (Sibyl_ipc.Bridge.read_spot_prices b) underlying
            ~equal:String.equal
        in
        let equity = pt.last_equity_cents in
        match spot_opt, state.prev_attr_spot with
        | Some spot, Some prev_spot ->
          let ds = spot -. prev_spot in
          let today_vol = today_atm_iv b ~underlying ~spot in
          let dvol =
            match today_vol, state.prev_attr_vol with
            | Some t, Some p -> t -. p
            | _ -> 0.0 (* no clean current/prior ATM IV → vega stays in residual *)
          in
          let greeks = strategy.Strategy_intf.portfolio_greeks () in
          let total_pnl_cents = equity - state.day_open_equity_cents in
          let daily =
            Pnl_attribution.compute_daily
              ~positions:[ (greeks, ds, dvol, 1, false) ]
              ~total_pnl_cents
              ~date:today
              ()
          in
          Pnl_attribution.accumulate state.pnl_accumulator daily;
          let msg =
            Pnl_attribution.to_message_ipc state.pnl_accumulator daily
              ~updated_at:(Sibyl_ipc.Bridge.now_iso ())
          in
          ignore
            (Sibyl_ipc.Bridge.write_pnl_attribution b msg : (unit, string) Result.t);
          Option.iter logger ~f:(fun l ->
            Dx_log.log_event l ~level:Info ~event:"pnl_attribution_published"
              ~fields:[ "date", `String today
                      ; "total_cents", `Int total_pnl_cents
                      ; "theta_cents", `Int daily.theta_pnl_cents
                      ; "delta_cents", `Int daily.delta_pnl_cents
                      ; "vega_cents", `Int daily.vega_pnl_cents ]);
          state.prev_attr_spot <- Some spot;
          state.prev_attr_vol <- today_vol;
          state.day_open_equity_cents <- equity;
          state.last_attr_date <- today
        | Some spot, None ->
          (* First roll: record the reference snapshot (spot + ATM vol), skip
             the publish (no prior spot/equity -> no honest dS/dVol or day P&L
             yet). *)
          state.prev_attr_spot <- Some spot;
          state.prev_attr_vol <- today_atm_iv b ~underlying ~spot;
          state.day_open_equity_cents <- equity;
          state.last_attr_date <- today
        | None, _ ->
          (* Underlying spot absent from spot_prices.json: do NOT fabricate dS.
             Consume the day (record equity + date) so we don't publish a wrong
             value later in it; prev_attr_spot is left for the next real spot. *)
          state.day_open_equity_cents <- equity;
          state.last_attr_date <- today)
    | _ -> ()

  (** Run one strategy cycle with full risk pipeline.

      Flow: kill_switch -> VPIN -> collect OBs -> on_tick -> risk checks ->
            position limits -> VPIN scale -> execute -> on_fill *)
  let run_strategy_cycle
    state
    ~instruments
    ~(strategy : Strategy_intf.strategy)
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(risk_limits : Sibyl_risk.Greeks_risk.limits)
    ?(bridge : Sibyl_ipc.Bridge.t option)
    ?(position_limits : Sibyl_risk.Position_limits.config option)
    ?(get_margin : (unit -> int) option)
    ?(vpin : Sibyl_risk.Vpin.t option)
    ?(execution_config : Almgren_chriss.config option)
    ?(kyle_lambda : Kyle_lambda.t option)
    ?(propagator : Propagator.t option)
    ?(feed_metrics : Feed_metrics.t option)
    ?(exec_algorithm : exec_algorithm option)
    ?(slippage : Slippage.t option)
    ?(order_tracker : Order_tracker.t option)
    ?(margin_cache : Margin_cache.t option)
    ?(liquidity_config : Sibyl_risk.Liquidity_gate.config option)
    ?(data_quality_gate : Sibyl_risk.Data_quality_gate.t option)
    ?(cvar_gate : Sibyl_risk.Cvar_gate.t option)
    ?(flash_crash : Sibyl_risk.Flash_crash.t option)
    ?(vol_regime : Vol_regime.t option)
    ?(bridge_for_regime : Sibyl_ipc.Bridge.t option)
    ?(regime_max_stale_s : float option)
    ?(signal_consumer : Signal_consumer.t option)
    ?(reconciliation_config : Sibyl_config.Schema.reconciliation_config option)
    ?(margin_gate_config : Sibyl_risk.Margin_gate.config option)
    ?(pnl_tracker : Pnl_tracker.t option)
    ?(logger : Dx_log.t option)
    ?(ipc_heartbeat_timeout_s : float option)
    ?(ipc_staleness_max_consecutive : int option)
    ?(primary_underlying : string option)
    ?(metrics : Sibyl_monitoring.Metrics.t option)
    ?(cycle_generation = 0)
      (** Generation this cycle was launched under (T3 Task 2). Compared
          against [state.generation] at each order-placement site; a mismatch
          means this cycle was abandoned by a prior [Clock.with_timeout] and
          has since resolved late, so its order placement is discarded rather
          than risking a double-trade against the cycle that superseded it.
          Optional and defaulting to 0 so the backtest engine and the ~35
          direct-call tests (which run exactly one generation and never see a
          timeout) are unaffected. *)
    ()
    =
    (* cycle-count-at-entry: count this cycle the moment it begins, before the
       kill-switch check or any early return, so the counter advances even when
       the cycle is killed / times out / raises. This is the single increment
       site — every caller (the run_with_strategy loop, the backtest engine at
       backtesting/engine.ml, and the direct-call tests) gets it for free.
       The %50 metrics read below (:~939) is unchanged (it always read the
       post-increment value); the %10 (:~401) and %interval (:~901) reads shift
       by one cycle vs the old end-of-body increment — a cosmetic phase offset,
       and both are gated on optional args a backtest never passes. *)
    state.cycle_count <- state.cycle_count + 1;
    let cycle_start = Time_ns.now () in
    (* Propagator is threaded through for future impact-aware slicing *)
    ignore (propagator : Propagator.t option);
    let errors = ref [] in
    (* Sweep stale orders and attempt cancellation on exchange *)
    let%bind () = match order_tracker with
      | Some ot ->
        let stale_list = Order_tracker.sweep_stale ot in
        Deferred.List.iter ~how:`Sequential stale_list ~f:(fun (so : Order_tracker.stale_order) ->
          (* sweep_stale already transitioned Submitted→Stale;
             we cancel on exchange to prevent stale fills *)
          let%bind cancel_result = E.cancel_order state.conn so.order_id in
          (match cancel_result with
           | Ok () -> ()
           | Error e ->
             errors := (sprintf "cancel stale %s: %s" so.order_id e) :: !errors);
          return ())
      | None -> return ()
    in
    (* Refresh margin cache once per cycle *)
    let%bind () = match margin_cache with
      | Some mc when Margin_cache.is_stale mc ->
        let%bind bal_res = E.get_balance state.conn in
        (match bal_res with
         | Ok bal -> Margin_cache.refresh mc bal
         | Error _ -> ());
        return ()
      | _ -> return ()
    in
    (* IPC: check halt sentinel from other system — must come before kill
       switch so that an IPC halt trips the switch before we check it. *)
    (match bridge with
     | Some b ->
       (match Sibyl_ipc.Bridge.read_halt b with
        | Ok (Some halt) when halt.halted ->
          Sibyl_risk.Kill_switch.trip kill_switch
            ~reason:(sprintf "IPC halt from %s: %s" halt.source halt.reason)
        | _ -> ())
     | None -> ());
    (* IPC: heartbeat + file-presence staleness (roadmap D2). The per-cycle
       freshness verdict is produced by the [Sibyl_ipc.Staleness] effect handler
       — one [classify] = the single source of freshness policy, read sites just
       perform [read_ipc] and react to Some/None. Performed in this SYNCHRONOUS
       section (no Async bind) as the effect requires. The consecutive-stale
       count lives in [state] because the staleness concern spans cycles, not a
       single call. Default (ipc_staleness_max_consecutive = None) is unchanged:
       warn-only, no escalation. *)
    let stale_this_cycle = ref false in
    (match bridge with
     | Some b ->
       let module S = Sibyl_ipc.Staleness in
       let max_age = Option.value ipc_heartbeat_timeout_s ~default:60.0 in
       let check_files_now = state.cycle_count > 0 && state.cycle_count % 10 = 0 in
       let files_status = lazy (Sibyl_ipc.Bridge.check_files b) in
       let classify (key : string) : S.freshness =
         match key with
         | "heartbeat" ->
           if Sibyl_ipc.Bridge.check_sibyl_alive b ~max_age_s:max_age
           then S.Fresh `Null
           else S.Stale
         | "files" ->
           let s = Lazy.force files_status in
           if s.signals_present && s.regime_present then S.Fresh `Null else S.Missing
         | _ -> S.Missing
       in
       (* max_consecutive is intentionally huge: each read is classified
          independently within the cycle (never short-circuited); the
          cross-cycle count is carried in [state] below. *)
       S.with_circuit_breaker ~max_consecutive:Int.max_value ~classify
         ~on_trip:(fun () -> ())
         (fun () ->
            (match S.read_ipc "heartbeat" with
             | Some _ -> ()
             | None ->
               stale_this_cycle := true;
               Option.iter logger ~f:(fun l ->
                 Dx_log.log_event l ~level:Warn ~event:"ipc_heartbeat_stale"
                   ~fields:[ "max_age_s", `Float max_age ]));
            if check_files_now then
              (match S.read_ipc "files" with
               | Some _ -> ()
               | None ->
                 stale_this_cycle := true;
                 let s = Lazy.force files_status in
                 Option.iter logger ~f:(fun l ->
                   Dx_log.log_event l ~level:Warn ~event:"ipc_files_missing"
                     ~fields:[ "signals", `Bool s.signals_present
                             ; "regime", `Bool s.regime_present
                             ; "halt", `Bool s.halt_present
                             ; "heartbeat", `Bool s.heartbeat_present ])))
     | None -> ());
    (* roadmap D2: cross-cycle staleness circuit-breaker, gated default-off.
       After [n] consecutive stale/missing cycles, trip the kill switch (caught
       immediately below) instead of logging indefinitely. *)
    (if !stale_this_cycle
     then state.consecutive_ipc_stale <- state.consecutive_ipc_stale + 1
     else state.consecutive_ipc_stale <- 0);
    (match ipc_staleness_max_consecutive with
     | Some n when n > 0 && state.consecutive_ipc_stale >= n ->
       Sibyl_risk.Kill_switch.trip kill_switch
         ~reason:(sprintf "IPC stale %d consecutive cycles (>= %d)"
                    state.consecutive_ipc_stale n);
       Option.iter logger ~f:(fun l ->
         Dx_log.log_event l ~level:Error_ ~event:"ipc_staleness_breaker_tripped"
           ~fields:[ "consecutive", `Int state.consecutive_ipc_stale
                   ; "threshold", `Int n ])
     | _ -> ());
    (* Layer 1: kill switch — checked BEFORE margin gate (cheapest, highest severity) *)
    match Sibyl_risk.Kill_switch.check kill_switch with
    | Error reason ->
      (* Kill switch tripped -- clear pending slices *)
      state.pending_slices <- [];
      return
        { orderbook_ok = true
        ; signals_generated = 0
        ; orders_placed = 0
        ; errors = [ sprintf "KILLED: %s" reason ]
        }
    | Ok () ->
    (* Pre-cycle margin utilization gate *)
    let%bind margin_gate_scale = match margin_gate_config with
      | None -> return 1.0
      | Some mgc ->
        let%bind bal_res = match margin_cache with
          | Some mc -> return (Ok (Margin_cache.get mc))
          | None -> E.get_balance state.conn
        in
        (match bal_res with
         | Ok bal ->
           let r = Sibyl_risk.Margin_gate.check mgc
             ~margin_used_cents:bal.margin_used_cents
             ~total_equity_cents:bal.total_equity_cents
           in
           if not r.approved then begin
             errors := (sprintf "margin_gate: %s" r.reason) :: !errors;
             return 0.0
           end else
             return r.scale
         | Error _ -> return 1.0)
    in
    if Float.(margin_gate_scale <= 0.0) then
      return
        { orderbook_ok = true; signals_generated = 0
        ; orders_placed = 0; errors = List.rev !errors }
    else begin
      (* Layer 2.5: VPIN toxicity check *)
      let vpin_blocked, vpin_scale = match vpin with
        | None -> (false, 1.0)
        | Some v ->
          let result = Sibyl_risk.Vpin.check v in
          if not result.approved then (true, 0.0)
          else (false, result.scale)
      in
      if vpin_blocked then begin
        (* VPIN toxic -- pause but DON'T clear pending slices *)
        Option.iter metrics ~f:(fun m -> Sibyl_monitoring.Metrics.record_risk_block m ~layer:"vpin");
        return
          { orderbook_ok = true; signals_generated = 0
          ; orders_placed = 0
          ; errors = List.rev ("VPIN: toxic order flow, blocking" :: !errors) }
      end else
      (* Collect all orderbooks *)
      let%bind orderbooks, ob_errors = collect_orderbooks state ~instruments in
      let ob_ok = List.is_empty ob_errors in
      errors := !errors @ ob_errors;
      let orders_total = ref 0 in
      (* Flash crash detection — after OB, before strategy *)
      (match flash_crash with
       | None -> ()
       | Some fc ->
         let vpin_val = match vpin with
           | None -> 0.0
           | Some v -> (Sibyl_risk.Vpin.check v).vpin
         in
         let price, spread_bps = match orderbooks with
           | ob :: _ ->
             let mid = match mid_price_cents ob with
               | Some m -> Float.of_int m /. 100.0
               | None -> 0.0
             in
             let sp = match ob.bids, ob.asks with
               | b :: _, a :: _ ->
                 let mid_cents = (b.price_cents + a.price_cents) / 2 in
                 if mid_cents > 0 then
                   Float.of_int (a.price_cents - b.price_cents) /. Float.of_int mid_cents *. 10000.0
                 else 0.0
               | _ -> 0.0
             in
             (mid, sp)
           | [] -> (0.0, 0.0)
         in
         let fc_status = Sibyl_risk.Flash_crash.update fc ~price ~spread_bps ~vpin:vpin_val in
         (match fc_status.level with
          | Sibyl_risk.Flash_crash.Critical ->
            Sibyl_risk.Kill_switch.trip kill_switch
              ~reason:(sprintf "flash_crash: %s" (String.concat ~sep:"+" fc_status.active_signals))
          | _ -> ()));
      (* Layer 3: Liquidity gate — check all orderbooks *)
      let liq_scale = match liquidity_config with
        | None -> 1.0
        | Some lc ->
          List.fold orderbooks ~init:1.0 ~f:(fun acc ob ->
            let r = Sibyl_risk.Liquidity_gate.check lc ob in
            if not r.approved then begin
              errors := (sprintf "liquidity: %s for %s"
                r.reason (instrument_to_string ob.instrument)) :: !errors;
              0.0  (* any blocked instrument blocks all *)
            end else Float.min acc r.scale)
      in
      if Float.(liq_scale <= 0.0) then
        return { orderbook_ok = ob_ok; signals_generated = 0
               ; orders_placed = 0; errors = List.rev !errors }
      else
      (* Compute regime state if vol_regime is configured *)
      let regime_state =
        match vol_regime with
        | None -> None
        | Some vr ->
          (* Update vol regime with latest mid prices *)
          List.iter orderbooks ~f:(fun ob ->
            match mid_price_cents ob with
            | Some mid -> Vol_regime.update vr ~mid_price:(Float.of_int mid /. 100.0)
            | None -> ());
          let max_stale = Option.value regime_max_stale_s ~default:30.0 in
          (match bridge_for_regime with
           | Some b -> Some (Regime_router.resolve ~bridge:b ~vol_regime:vr ~max_stale_s:max_stale)
           | None ->
             (* No bridge → use native vol regime only, default direction *)
             let vol_level = Vol_regime.classify vr in
             Some { Regime.default_regime_state with
                    vol_level
                  ; realized_vol = Vol_regime.realized_vol vr
                  ; updated_at = Unix.gettimeofday ()
                  ; source = "native"
                  })
      in
      (* Log regime transition if changed *)
      (match regime_state, state.last_regime with
       | Some rs, Some prev
         when not (Regime.compare_vol_level rs.vol_level prev.vol_level = 0)
           || not (Regime.compare_direction rs.direction prev.direction = 0) ->
         Option.iter logger ~f:(fun l ->
           Dx_log.log_regime_transition l
             ~vol_level:(Sexp.to_string_hum (Regime.sexp_of_vol_level rs.vol_level))
             ~direction:(Sexp.to_string_hum (Regime.sexp_of_direction rs.direction))
             ~source:rs.source
             ~realized_vol:rs.realized_vol)
       | _ -> ());
      state.last_regime <- regime_state;
      (* IPC: export vol regime classification to Python *)
      (match bridge_for_regime, vol_regime with
       | Some b, Some vr ->
         let vol_str = match Vol_regime.classify vr with
           | Regime.Low_vol -> "low"
           | Regime.Normal_vol -> "medium"
           | Regime.High_vol -> "high"
         in
         let msg : Sibyl_ipc.Message.vol_regime_ipc =
           { vol_regime = vol_str
           ; vol_percentile = Vol_regime.current_percentile vr
           ; updated_at = Sibyl_ipc.Bridge.now_iso ()
           ; correlation_id = None  (* R-P1-2 *)
           }
         in
         ignore (Sibyl_ipc.Bridge.write_vol_regime b msg : (unit, string) Result.t)
       | _ -> ());
      (* Generate signals from strategy — catch exceptions to prevent engine crash *)
      let native_signals =
        try strategy.on_tick orderbooks regime_state
        with exn ->
          eprintf "strategy.on_tick raised: %s\n%!" (Exn.to_string exn);
          []
      in
      (* Merge with external IPC signals if signal consumer is configured *)
      let signals = match signal_consumer with
        | None -> native_signals
        | Some sc ->
          let external_signals =
            Signal_consumer.consume sc ~instruments ~orderbooks
          in
          Signal_consumer.merge_signals
            ~native:native_signals ~external_:external_signals
      in
      let signals_total = List.length signals in
      (* IPC: export vol arb z-score summary to Python *)
      (match bridge_for_regime with
       | Some b ->
         (match strategy.Strategy_intf.get_vol_arb_status with
          | Some get_status ->
            Option.iter (get_status ()) ~f:(fun status ->
              let msg : Sibyl_ipc.Message.vol_arb_ipc =
                { mean_zscore = status.mean_zscore
                ; net_skew = status.net_skew
                ; n_expiries = status.n_expiries
                ; updated_at = Sibyl_ipc.Bridge.now_iso ()
                }
              in
              ignore (Sibyl_ipc.Bridge.write_vol_arb b msg : (unit, string) Result.t))
          | None -> ())
       | None -> ());
      (* Merge new signals with pending slices.
         New signals for an instrument replace its pending slices. *)
      let new_instruments =
        List.map signals ~f:(fun s -> s.instrument)
        |> List.dedup_and_sort ~compare:compare_instrument
      in
      state.pending_slices <- List.filter state.pending_slices ~f:(fun ps ->
        not (List.exists new_instruments ~f:(fun inst ->
          [%compare.equal: instrument] inst ps.instrument)));
      (* Apply execution slicing to new signals *)
      let to_execute =
        List.concat_map signals ~f:(fun sig_ ->
          match execution_config with
          | None -> [ sig_ ]
          | Some ec ->
            let first, pending_opt = schedule_slices ?algorithm:exec_algorithm ec sig_ in
            Option.iter pending_opt ~f:(fun ps ->
              state.pending_slices <- ps :: state.pending_slices);
            [ first ])
      in
      (* Also execute any pending slices from previous cycles,
         but only for instruments that did NOT generate new signals *)
      let pending_signals =
        List.filter_map instruments ~f:(fun inst ->
          if List.exists new_instruments ~f:(fun ni ->
            [%compare.equal: instrument] ni inst)
          then None  (* new signal already handles this instrument *)
          else
            match pop_pending_slice state ~instrument:inst with
            | None -> None
            | Some (ps, qty) ->
              Some Strategy_intf.{ instrument = ps.instrument
                                 ; side = ps.side
                                 ; price_cents = ps.price_cents
                                 ; quantity = qty
                                 ; reason = sprintf "%s [slice cont.]" ps.reason
                                 })
      in
      let all_signals = to_execute @ pending_signals in
      (* Capture pre-execution positions for realized PnL on closes *)
      let%bind pre_positions =
        let%bind pos_res = E.get_positions state.conn in
        return (match pos_res with Ok p -> p | Error _ -> [])
      in
      (* Execute all signals through risk pipeline *)
      let%bind () =
        Deferred.List.iter ~how:`Sequential all_signals ~f:(fun (sig_ : Strategy_intf.signal) ->
          let pg = strategy.portfolio_greeks () in
          (* Position limits requires an async balance/positions fetch, so its
             gate result (if a limit is configured) is computed here, before the
             pure typed gate chain below. [None] = no limit configured. *)
          let%bind pl_result =
            match position_limits with
            | None -> return None
            | Some plc ->
              let%bind pos_res = E.get_positions state.conn in
              let positions = match pos_res with Ok p -> p | Error _ -> [] in
              let%bind equity, avail_margin =
                match margin_cache with
                | Some mc ->
                  let bal = Margin_cache.get mc in
                  let avail = match get_margin with
                    | Some f -> f ()
                    | None -> bal.available_cents
                  in
                  return (bal.total_equity_cents, avail)
                | None ->
                  let%bind bal_res = E.get_balance state.conn in
                  let equity = match bal_res with
                    | Ok b -> b.total_equity_cents | Error _ -> 0 in
                  let avail = match get_margin with
                    | Some f -> f ()
                    | None ->
                      (match bal_res with
                       | Ok b -> b.available_cents | Error _ -> 0)
                  in
                  return (equity, avail)
              in
              let order : order =
                { id = ""; instrument = sig_.instrument; side = sig_.side
                ; price_cents = sig_.price_cents; quantity = sig_.quantity
                ; filled_quantity = 0; status = Pending
                ; created_at = Time_ns.now () }
              in
              return
                (Some
                   (Sibyl_risk.Position_limits.check plc ~positions
                      ~total_equity_cents:equity ~available_margin_cents:avail_margin
                      ~order))
          in
          (* Typed risk ladder (greeks -> position-limits -> VPIN-scale ->
             data-quality -> CVaR). Each gate advances a phantom stage and folds
             in its size effect; [execute_checked]/[Gated.to_order] accept ONLY
             the fully-staged value, so skipping or reordering a gate, or
             executing a raw signal, is a COMPILE error. The cycle-level scales
             (liquidity x margin-gate) are seeded as the base scale. *)
          let chain =
            let g1 = Gated.of_signal sig_ ~base_scale:(liq_scale *. margin_gate_scale) in
            Result.bind (Gated.greeks g1 pg risk_limits) ~f:(fun g2 ->
              Result.bind (Gated.position_limits g2 pl_result) ~f:(fun g3 ->
                let g4 = Gated.scale_vpin g3 ~scale:vpin_scale in
                let ob =
                  List.find orderbooks ~f:(fun ob ->
                    [%compare.equal: instrument] ob.instrument sig_.instrument)
                in
                Result.bind (Gated.data_quality g4 data_quality_gate ~orderbook:ob)
                  ~f:(fun g5 ->
                    (* Perp funding + liquidation gates (observe-mode; live perp
                       data not yet wired => None pass-through). T2c. *)
                    Result.bind (Gated.funding_cost g5 Gated.Observe None) ~f:(fun g5a ->
                      Result.bind (Gated.liq_distance g5a Gated.Observe None) ~f:(fun g5b ->
                        Gated.cvar g5b cvar_gate)))))
          in
          (match chain with
           | Error msg ->
             errors := msg :: !errors;
             return ()
           | Ok _g6 when not (state.generation = cycle_generation) ->
             (* T3 Task 2: this cycle was abandoned by a prior timeout and has
                resolved late — discard the order rather than double-trade
                against the cycle that superseded it. Safe because
                execute_checked/execute_signal have no yield before
                E.place_order — see the INVARIANT note there. *)
             Option.iter logger ~f:(fun l ->
               Dx_log.log_event l ~level:Warn ~event:"stale_cycle_order_discarded"
                 ~fields:[ "cycle_generation", `Int cycle_generation
                         ; "current_generation", `Int state.generation ]);
             return ()
           | Ok g6 ->
              let final_qty = Gated.final_quantity g6 in
              (* Record order in feed metrics *)
              (match feed_metrics with
               | Some fm ->
                 Feed_metrics.record_order fm
                   ~instrument:(instrument_to_string sig_.instrument)
               | None -> ());
              let%bind exec_result = execute_checked state ~owner:strategy.name g6 in
              (match exec_result with
               | Ok filled ->
                 orders_total := !orders_total + 1;
                 Sibyl_risk.Kill_switch.record_success kill_switch;
                 let fill : fill =
                   { order_id = filled.id
                   ; instrument = filled.instrument
                   ; side = filled.side
                   ; price_cents = filled.price_cents
                   ; quantity = filled.filled_quantity
                   ; timestamp = Time_ns.now ()
                   ; fee_cents = 0
                   }
                 in
                 (try strategy.on_fill fill
                  with exn ->
                    eprintf "strategy.on_fill raised: %s\n%!" (Exn.to_string exn));
                 (* Phase-4 seed measurement: strategy-tagged placement → the
                    options trade log the per-strategy sleeve ledger replays.
                    Env-gated (SIBYL_DX_TRADE_LOG) + fail-soft — a no-op in
                    every deployment that does not set the variable. *)
                 let static_book =
                   (* W1-C: same preflight-book lookup the data-quality gate uses
                      above — no new state through the trader. *)
                   List.find orderbooks ~f:(fun ob ->
                     [%compare.equal: instrument] ob.instrument sig_.instrument)
                 in
                 (* Wave-3 (2026-07-09 launch guard): options signals carry the
                    CONTRACT instrument while the subscribed books are the
                    underlyings, so the exact-match lookup above structurally
                    never hits for an options arm — 21h of fills logged with
                    every NBBO field Null, starving the §6 fill-calibration
                    corpus AND the D1 NBBO-mid booking. When the tap is enabled
                    and the static lookup misses, fetch the TRADED instrument's
                    book directly (Alpaca serves option snapshots); one bounded
                    call per FILL (fills are rare), fail-soft to None — the
                    honest-null path is unchanged. The quote is seconds
                    post-fill; the logged quote_ts discloses exactly when. *)
                 let%bind book =
                   match static_book with
                   | Some _ -> return static_book
                   | None ->
                     if Trade_log.enabled () then
                       (* Latency is BOUNDED: get_orderbook rides Alpaca_rest's
                          request_with_retry -> run_attempt_with_deadline (the
                          #1214 T2 transport hardening) — per-attempt deadline,
                          raised exceptions converted to Error, <=3 attempts.
                          Worst case is a few bounded seconds on a path that
                          only runs when the tap is on AND the static lookup
                          missed, for rare fills. *)
                       (match%map E.get_orderbook state.conn sig_.instrument with
                        | Ok ob -> Some ob
                        | Error e ->
                          (* Observable failure: without this line, "lookup
                             missed + fetch failed" is indistinguishable from
                             "tap disabled" in a Null-NBBO postmortem. *)
                          eprintf
                            "[trade_log] fallback book fetch failed (non-fatal): %s\n%!" e;
                          None)
                     else return None
                 in
                 Trade_log.append ?book ~strategy:strategy.name ~order:filled ();
                 (* Record fill in monitoring metrics *)
                 Option.iter metrics ~f:(fun m ->
                   Sibyl_monitoring.Metrics.record_fill m
                     ~partial:(filled.filled_quantity < final_qty));
                 (* Record execution slippage *)
                 (match slippage with
                  | Some sl ->
                    Slippage.record sl ~signal:sig_ ~fill
                  | None -> ());
                 (* Update Kyle Lambda with fill data *)
                 (match kyle_lambda with
                  | Some kl ->
                    let signed_vol = Float.of_int fill.quantity
                      *. (if equal_side fill.side Buy then 1.0 else -1.0) in
                    Kyle_lambda.update kl
                      ~price_change:(Float.of_int fill.price_cents *. 0.01)
                      ~signed_volume:signed_vol
                  | None -> ());
                 (* Record fill in feed metrics *)
                 (match feed_metrics with
                  | Some fm ->
                    Feed_metrics.record_fill fm
                      ~instrument:(instrument_to_string fill.instrument)
                      ~latency_ms:0.0
                  | None -> ());
                 (* Feed fills into VPIN estimator for toxicity tracking *)
                 (match vpin with
                  | Some v ->
                    Sibyl_risk.Vpin.update v
                      ~price_cents:fill.price_cents
                      ~volume:fill.quantity
                      ~side:(Some fill.side)
                  | None -> ());
                 (* Track order lifecycle *)
                 (match order_tracker with
                  | Some ot ->
                    Order_tracker.submit ot ~order_id:filled.id
                      ~instrument:filled.instrument ~side:filled.side
                      ~price_cents:filled.price_cents ~quantity:filled.quantity
                      ~reason:sig_.reason;
                    Order_tracker.confirm_fill ot ~order_id:filled.id
                      ~fill_price_cents:filled.price_cents
                      ~fill_quantity:filled.filled_quantity
                  | None -> ());
                 (* Log fill event *)
                 (match logger with
                  | Some l ->
                    let slip_bps =
                      if sig_.price_cents > 0 then
                        Float.abs (Float.of_int (filled.price_cents - sig_.price_cents))
                        /. Float.of_int sig_.price_cents *. 10_000.0
                      else 0.0
                    in
                    Dx_log.log_fill l
                      ~instrument:(instrument_to_string filled.instrument)
                      ~side:(match filled.side with Buy -> "BUY" | Sell -> "SELL")
                      ~quantity:filled.filled_quantity
                      ~fill_price_cents:filled.price_cents
                      ~signal_reason:sig_.reason
                      ~slippage_bps:slip_bps
                      ~partial:(filled.filled_quantity < final_qty)
                  | None -> ());
                 (* Record realized P&L from position closes *)
                 (match pnl_tracker with
                  | Some pt ->
                    (* Matched STRUCTURALLY. `instrument_to_string` renders
                       `strike_cents / 100`, so $100 and $100.50 options share a
                       display string (the audit's deferred identity-collision
                       finding), and realized P&L is written once, never
                       recomputed.

                       This is NOT a fix for that collision and must not be read
                       as one. `Paper`/`Backtest` key their position tables by
                       the same string (`paper.ml:86,121,187`), so two colliding
                       strikes are already merged into ONE position before
                       `pre_positions` is built. In that state this structural
                       compare finds no match and realizes 0, where the string
                       compare found the merged position and realized against
                       whichever basis it happened to hold. Both are wrong; they
                       are wrong differently.

                       What it does buy: for every non-colliding instrument —
                       all of them today — identity here no longer rests on a
                       lossy display format, so this site will not need
                       revisiting when the collision is fixed at its source.
                       That fix is a stable structural key separated from the
                       display/IPC string across the exchange and portfolio
                       maps, and it is out of scope here. *)
                    let realized =
                      match List.find pre_positions ~f:(fun p ->
                        equal_instrument p.instrument sig_.instrument) with
                      | Some position -> Pnl_tracker.realized_on_fill ~position fill
                      | None -> 0
                    in
                    Pnl_tracker.record_fill pt ~realized_cents:realized
                  | None -> ());
                 (* Log partial fills as warnings *)
                 (if filled.filled_quantity < final_qty then
                    errors := (sprintf "partial fill %s: got %d/%d"
                      filled.id filled.filled_quantity final_qty) :: !errors);
                 return ()
               | Error e ->
                 if Sibyl_exchange.Exchange_error.is_insufficient_funds e then
                   (* Expected economic condition: this order is unaffordable right now.
                      Skip it — do NOT count toward the kill-switch fault trip, so a
                      starved account can't halt the whole book. The Python
                      trade-starvation tripwire (separate) surfaces a persistently-dry
                      loop. *)
                   errors := (sprintf "SKIP insufficient_funds: %s" e) :: !errors
                 else begin
                   ignore (Sibyl_risk.Kill_switch.record_error kill_switch : Sibyl_risk.Kill_switch.event option);
                   Option.iter metrics ~f:(fun m -> Sibyl_monitoring.Metrics.record_error m);
                   errors := e :: !errors
                 end;
                 return ())))
      in
      (* Ack consumed IPC signals after execution *)
      (match signal_consumer with
       | Some sc -> Signal_consumer.ack sc
       | None -> ());
      (* Periodic reconciliation *)
      let%bind () = match reconciliation_config with
        | None -> return ()
        | Some rc ->
          if state.cycle_count > 0 && state.cycle_count % rc.interval = 0 then begin
            let%bind pos_res = E.get_positions state.conn in
            let exchange_positions = match pos_res with Ok p -> p | Error _ -> [] in
            let mismatches =
              Reconciliation.reconcile ~local:state.local_positions ~exchange:exchange_positions
            in
            (* Update local positions from exchange after reconciliation *)
            state.local_positions <- exchange_positions;
            if not (List.is_empty mismatches) then begin
              let fixes =
                Reconciliation.report_and_fix ~mismatches ~flatten:rc.flatten_mismatches
              in
              let%bind () =
                Deferred.List.iter ~how:`Sequential fixes ~f:(fun fix_sig ->
                  (* T3 Task 2: same stale-cycle discard as the per-signal guard
                     above — a reconciliation fix generated by an abandoned,
                     late-resolving cycle must not fire against the cycle that
                     superseded it. Safe because execute_checked/execute_signal
                     have no yield before E.place_order — see the INVARIANT
                     note there. *)
                  if state.generation = cycle_generation
                  then (let%bind _result = execute_signal state ~owner:strategy.name fix_sig in return ())
                  else (Option.iter logger ~f:(fun l ->
                          Dx_log.log_event l ~level:Warn ~event:"stale_cycle_order_discarded"
                            ~fields:[ "cycle_generation", `Int cycle_generation
                                    ; "current_generation", `Int state.generation ]);
                        return ()))
              in
              return ()
            end else return ()
          end else return ()
      in
      (* cycle_count is incremented at the TOP of run_strategy_cycle's own body
         (cycle-count-at-entry), not here — so it advances for every caller
         (the run_with_strategy loop, the backtest engine, the direct-call
         tests) and even when this cycle is killed/times-out/raises before
         reaching this point. That moves the modular reads above (:401 %10,
         :901 %rc.interval) by one cycle relative to the old post-increment
         scheme (they used to read pre-increment values; now they read this
         cycle's already-incremented count); the shift is intended. The %50
         metrics-export read below is unaffected — the old increment site
         textually preceded it too, so it read the post-increment value under
         both schemes. *)
      (* Record cycle metrics *)
      let elapsed_ms =
        Time_ns.Span.to_ms (Time_ns.diff (Time_ns.now ()) cycle_start) in
      Option.iter metrics ~f:(fun m ->
        Sibyl_monitoring.Metrics.record_cycle m
          ~duration_ms:elapsed_ms ~signals:signals_total);
      (* IPC: export metrics snapshot every 50 cycles *)
      (match metrics, bridge_for_regime with
       | Some m, Some b when state.cycle_count % 50 = 0 ->
         let snap = Sibyl_monitoring.Metrics.snapshot m in
         let msg : Sibyl_ipc.Message.metrics_ipc =
           { metrics_json = Yojson.Safe.to_string snap
           ; updated_at = Sibyl_ipc.Bridge.now_iso ()
           } in
         ignore (Sibyl_ipc.Bridge.write_metrics b msg : (unit, string) Result.t)
       | _ -> ());
      (* P&L snapshot *)
      (match pnl_tracker, logger with
       | Some pt, Some l ->
         Dx_log.log_pnl l
           ~realized_cents:0
           ~unrealized_cents:pt.session_unrealized_cents
           ~session_realized_cents:pt.session_realized_cents
           ~equity_cents:pt.last_equity_cents
       | _ -> ());
      (* IPC: daily Greek-P&L attribution (roadmap D4) — pure observability *)
      maybe_publish_pnl_attribution state ~bridge ~strategy ~pnl_tracker
        ~primary_underlying ~logger;
      return
        { orderbook_ok = ob_ok
        ; signals_generated = signals_total
        ; orders_placed = !orders_total
        ; errors = List.rev !errors
        }
    end  (* margin_gate else *)

  (** {1 Preflight smoke test} *)

  type check_result =
    { name : string
    ; passed : bool
    ; latency_ms : float
    ; detail : string
    }

  type preflight_result =
    { all_passed : bool
    ; checks : check_result list
    ; total_latency_ms : float
    }

  (** Run preflight checks: balance, orderbooks, positions.
      Measures latency per check. *)
  let run_preflight state ~instruments =
    let checks = ref [] in
    let record name passed latency_ms detail =
      checks := { name; passed; latency_ms; detail } :: !checks
    in
    (* Check 1: Balance *)
    let t0 = Time_float.now () in
    let%bind bal_res = E.get_balance state.conn in
    let dt = Time_float.Span.to_ms (Time_float.diff (Time_float.now ()) t0) in
    (match bal_res with
     | Ok bal ->
       if bal.total_equity_cents > 0 then
         record "balance" true dt
           (sprintf "equity=%d cents" bal.total_equity_cents)
       else
         record "balance" false dt "zero equity"
     | Error e ->
       record "balance" false dt e);
    (* Check 2: Orderbooks (one per instrument) *)
    let%bind () =
      Deferred.List.iter ~how:`Sequential instruments ~f:(fun inst ->
        let t1 = Time_float.now () in
        let%bind ob_res = E.get_orderbook state.conn inst in
        let dt1 = Time_float.Span.to_ms (Time_float.diff (Time_float.now ()) t1) in
        let inst_str = instrument_to_string inst in
        (match ob_res with
         | Ok ob ->
           let has_depth = not (List.is_empty ob.bids && List.is_empty ob.asks) in
           record (sprintf "orderbook:%s" inst_str) has_depth dt1
             (if has_depth then "has depth"
              else "empty book")
         | Error e ->
           record (sprintf "orderbook:%s" inst_str) false dt1 e);
        return ())
    in
    (* Check 3: Positions *)
    let t2 = Time_float.now () in
    let%bind pos_res = E.get_positions state.conn in
    let dt2 = Time_float.Span.to_ms (Time_float.diff (Time_float.now ()) t2) in
    (match pos_res with
     | Ok positions ->
       record "positions" true dt2
         (sprintf "%d open" (List.length positions))
     | Error e ->
       record "positions" false dt2 e);
    let all_checks = List.rev !checks in
    let total = List.fold all_checks ~init:0.0
      ~f:(fun acc c -> acc +. c.latency_ms) in
    let all_passed = List.for_all all_checks ~f:(fun c -> c.passed) in
    return { all_passed; checks = all_checks; total_latency_ms = total }

  (** Watchdog-aware inter-cycle wait.

      An [interval] >= the unit's WatchdogSec starves WATCHDOG=1 mid-sleep and
      systemd SIGABRTs the arm EVERY cycle: earnings_straddle and dispersion
      (tick 300s vs sibyl-strat@'s WatchdogSec=300) crash-looped 58 restarts/day
      from first deploy (2026-07-09 diagnosis — "Started" to "Watchdog timeout"
      was exactly 301s). Sleep in [slice_s] slices and pet between slices: a
      deliberate sleep is progress, while a genuinely hung CYCLE is still
      caught by the per-cycle timeout + zombie guard in the loop above, so the
      watchdog's hang-detection contract is preserved. Shutdown stays
      responsive at slice granularity via the same handler-releasing
      [Deferred.choose] race as before (see the loop-tail comment). [notify]
      is injectable for tests only. *)
  let watchdog_slice_s = 60.0

  (** The slice actually used: the module default, CLAMPED to half the
      supervisor's real watchdog window when systemd provides it
      ([$WATCHDOG_USEC], set iff WatchdogSec is configured). The original bug
      was two uncoupled numbers that had to agree (tick 300s vs WatchdogSec
      300s, nothing relating them); this closes the same footgun one level up
      — an operator lowering WatchdogSec below 2x60s can no longer silently
      re-introduce the flap. Unparseable / absent env → the default. *)
  let effective_slice_s ~slice_s ~watchdog_usec_env =
    match watchdog_usec_env with
    | None -> slice_s
    | Some us ->
      (match Option.try_with (fun () -> Float.of_string us) with
       | Some us when Float.(us > 0.) -> Float.min slice_s (us /. 1e6 /. 2.)
       | Some _ | None -> slice_s)

  let inter_cycle_wait
    ?(slice_s = watchdog_slice_s)
    ?(notify = fun () -> Sibyl_ipc.Sd_notify.notify "WATCHDOG=1")
    ~(shutdown : unit Ivar.t)
    interval
    =
    if Float.(slice_s <= 0.)
    then invalid_arg "inter_cycle_wait: slice_s must be positive";
    let slice_s =
      effective_slice_s ~slice_s ~watchdog_usec_env:(Sys.getenv "WATCHDOG_USEC")
    in
    (* <= epsilon (not 0): repeated float subtraction on a non-binary-exact
       interval/slice pair can leave a ~1e-18 remainder — that must not
       schedule a zero-length sixth slice. *)
    let rec go remaining_s =
      if Float.(remaining_s <= 1e-9)
      then return ()
      else (
        let this_s = Float.min slice_s remaining_s in
        match%bind
          Deferred.choose
            [ Deferred.choice (after (sec this_s)) (fun () -> `Slept)
            ; Deferred.choice (Ivar.read shutdown) (fun () -> `Shutdown) ]
        with
        | `Shutdown -> return ()
        | `Slept ->
          notify ();
          go (remaining_s -. this_s))
    in
    go (Time_float.Span.to_sec interval)

  (** Strategy-aware trading loop with kill switch, risk checks, and checkpointing.

      Mirrors Sibyl's LiveTrader.run() pattern. *)
  let run_with_strategy
    state
    ~instruments
    ~(strategy : Strategy_intf.strategy)
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(risk_limits : Sibyl_risk.Greeks_risk.limits)
    ~interval
    ?(on_cycle = fun _result -> return ())
    ?(on_checkpoint = fun () -> return ())
    ?(bridge : Sibyl_ipc.Bridge.t option)
    ?(position_limits : Sibyl_risk.Position_limits.config option)
    ?(get_margin : (unit -> int) option)
    ?(vpin : Sibyl_risk.Vpin.t option)
    ?(execution_config : Almgren_chriss.config option)
    ?(kyle_lambda : Kyle_lambda.t option)
    ?(propagator : Propagator.t option)
    ?(feed_metrics : Feed_metrics.t option)
    ?(exec_algorithm : exec_algorithm option)
    ?(slippage : Slippage.t option)
    ?(order_tracker : Order_tracker.t option)
    ?(margin_cache : Margin_cache.t option)
    ?(liquidity_config : Sibyl_risk.Liquidity_gate.config option)
    ?(data_quality_gate : Sibyl_risk.Data_quality_gate.t option)
    ?(cvar_gate : Sibyl_risk.Cvar_gate.t option)
    ?(flash_crash : Sibyl_risk.Flash_crash.t option)
    ?(vol_regime : Vol_regime.t option)
    ?(bridge_for_regime : Sibyl_ipc.Bridge.t option)
    ?(regime_max_stale_s : float option)
    ?(signal_consumer : Signal_consumer.t option)
    ?(reconciliation_config : Sibyl_config.Schema.reconciliation_config option)
    ?(margin_gate_config : Sibyl_risk.Margin_gate.config option)
    ?(preflight = false)
    ?(logger : Dx_log.t option)
    ?(pnl_tracker : Pnl_tracker.t option)
    ?(cycle_timeout_s : float option)
    ?(ipc_heartbeat_timeout_s : float option)
    ?(ipc_staleness_max_consecutive : int option)
    ?(primary_underlying : string option)
    ?(on_zombie = fun () -> Core.exit 1)
    ?(max_consecutive_cycle_timeouts = 3)
    ()
    =
    (* Ownership tag: fail HERE, before a single order exists, if this engine's
       name cannot be used as one. `Gated.mint_order_id` is deliberately total —
       it is reached from `flatten_positions` during `graceful_shutdown`, where
       raising would abort the flatten and leave the venue holding the positions.
       So the loud check lives at startup, which is the only moment it is safe to
       be loud, and the hot path degrades to an honest `invalid` sentinel instead
       of crashing. *)
    Gated.validate_owner ~owner:strategy.name;
    (* Preflight: run connectivity checks before trading loop *)
    let%bind () =
      if preflight then begin
        let%bind result = run_preflight state ~instruments in
        List.iter result.checks ~f:(fun c ->
          let level = if c.passed then Dx_log.Info else Dx_log.Error_ in
          Option.iter logger ~f:(fun l ->
            Dx_log.log_event l ~level ~event:"preflight"
              ~fields:[ "check", `String c.name
                      ; "passed", `Bool c.passed
                      ; "latency_ms", `Float c.latency_ms
                      ; "detail", `String c.detail ]));
        if not result.all_passed then begin
          Option.iter logger ~f:(fun l ->
            Dx_log.log_error l ~message:"preflight failed, not starting");
          state.running <- false
        end;
        return ()
      end else return ()
    in
    (* Cycle is ALWAYS time-bounded: an explicit [cycle_timeout_s] wins, else
       this default. Prevents the orphaned-Deferred wedge (the confirmed
       cold-start hang) from ever running unbounded again. This in-process
       bound (60s) is deliberately well below the systemd WatchdogSec
       (300s, Task 4) — a slow cycle recovers GRACEFULLY here (log
       [cycle_timeout] and continue) long before the watchdog would preempt
       with a process restart. The two are complementary: cycle_timeout is
       the graceful per-cycle bound, WatchdogSec is the true-hang backstop. *)
    let default_cycle_timeout_s = 60.0 in
    (* Tell systemd (Type=notify) the engine is up; no-op off-systemd/tests.
       Gated on state.running: if preflight above tripped it false, the loop
       below never runs a cycle (the `Finished path fires immediately), so
       READY=1 must not fire — otherwise systemd briefly sees the service
       "active" before the clean exit. *)
    if state.running then Sibyl_ipc.Sd_notify.notify "READY=1";
    Deferred.repeat_until_finished () (fun () ->
      if not state.running
      then return (`Finished ())
      else (
        (* Carries [is_timeout] out of the [Monitor.try_with] closure below (T2
           Task 5 zombie guard needs to read it after the closure returns, at
           the WATCHDOG=1 ping site). Reset each iteration: an exception path
           (never reaching the [is_timeout_ref := ...] write) correctly leaves
           this [false], so a caught exception is never miscounted as a
           timeout. *)
        let is_timeout_ref = ref false in
        let%bind cycle_outcome =
          (* Monitor.try_with is the crash safety net: an uncaught exception
             anywhere in the cycle body (strategy, risk gates, IPC, execution)
             is caught and logged here instead of propagating to — and
             killing — the Async scheduler. [~rest:`Log] extends the same
             treatment to errors surfacing after the body's Deferred.t is
             already determined (background jobs it spawned), so nothing this
             cycle can start crashes the process. *)
          Monitor.try_with ~rest:`Log (fun () ->
            (* T3 Task 2: capture the generation this cycle is launched under
               BEFORE the cycle runs. Async never cancels an abandoned
               Deferred, so a cycle that times out below can still resolve
               later and reach an order-placement site; comparing its captured
               [cycle_generation] against [state.generation] at that site
               (bumped on the `Timeout branch just below) lets the stale
               order be discarded instead of racing the next cycle. *)
            let cycle_generation = state.generation in
            let cycle_deferred =
              run_strategy_cycle state ~instruments ~strategy ~kill_switch ~risk_limits
                ?bridge ?position_limits ?get_margin ?vpin ?execution_config
                ?kyle_lambda ?propagator ?feed_metrics ?exec_algorithm ?slippage
                ?order_tracker ?margin_cache ?liquidity_config ?data_quality_gate
                ?cvar_gate ?flash_crash ?vol_regime ?bridge_for_regime
                ?regime_max_stale_s ?signal_consumer ?reconciliation_config
                ?margin_gate_config ?pnl_tracker ?logger ?ipc_heartbeat_timeout_s
                ?ipc_staleness_max_consecutive ?primary_underlying ~cycle_generation ()
            in
            let timeout_cycle_result ~timeout_s =
              Option.iter logger ~f:(fun l ->
                Dx_log.log_event l ~level:Error_ ~event:"cycle_timeout"
                  ~fields:[ "cycle", `Int state.cycle_count
                          ; "timeout_s", `Float timeout_s ]);
              { orderbook_ok = false; signals_generated = 0
              ; orders_placed = 0
              ; errors = [ sprintf "cycle %d timed out after %.0fs"
                             state.cycle_count timeout_s ] }
            in
            let timeout_s = Option.value cycle_timeout_s ~default:default_cycle_timeout_s in
            let%bind result, is_timeout =
              match%bind Clock.with_timeout (sec timeout_s) cycle_deferred with
              | `Result r -> return (r, false)
              | `Timeout ->
                (* T3 Task 2: this cycle is being abandoned — bump the
                   generation counter so that if [cycle_deferred] later
                   resolves (Async cannot cancel it), the guarded
                   order-placement sites in [run_strategy_cycle] see a
                   mismatched [cycle_generation] and discard the stale
                   order instead of double-trading against the next cycle. *)
                state.generation <- state.generation + 1;
                return (timeout_cycle_result ~timeout_s, true)
            in
            is_timeout_ref := is_timeout;
            let%bind () = on_cycle result in
            (* Skip checkpoint on timed-out cycles to prevent stale state *)
            let%bind () = if is_timeout then return () else on_checkpoint () in
            (* IPC: write heartbeat *)
            (match bridge with
             | Some b -> ignore (Sibyl_ipc.Bridge.write_heartbeat b : (unit, string) Result.t)
             | None -> ());
            return ())
        in
        (match cycle_outcome with
         | Ok () -> ()
         | Error exn ->
           Option.iter logger ~f:(fun l ->
             Dx_log.log_event l ~level:Error_ ~event:"cycle_exception"
               ~fields:
                 [ "cycle", `Int state.cycle_count
                 ; "exn", `String (Exn.to_string exn)
                 ]));
        (* Watchdog: pet unconditionally on success, timeout, AND
           caught-exception paths — anything that reaches here means the loop
           progressed. Only a genuine hang (an orphaned Deferred inside
           run_strategy_cycle that never resolves, which Monitor.try_with
           cannot catch) stops the pings and lets systemd's WatchdogSec
           restart the unit. *)
        Sibyl_ipc.Sd_notify.notify "WATCHDOG=1";
        (* Zombie guard (T2 Task 5): a cycle that keeps TIMING OUT still reaches
           the WATCHDOG=1 ping above every loop tail, so systemd's watchdog can
           never catch it — it's "progressing" into a wall. After
           [max_consecutive_cycle_timeouts] consecutive timeouts, self-restart
           via [on_zombie] (default [Core.exit 1]; systemd Restart=always
           recovers a fresh process). Counts [is_timeout] ONLY — never
           KILLED/error cycles — so an intentional kill-switch halt (which
           returns quickly with a KILLED error, not a timeout) can NEVER trip
           this guard. Any non-timeout cycle resets the counter. *)
        if !is_timeout_ref
        then begin
          state.consecutive_cycle_timeouts <- state.consecutive_cycle_timeouts + 1;
          if state.consecutive_cycle_timeouts >= max_consecutive_cycle_timeouts then begin
            Option.iter logger ~f:(fun l ->
              Dx_log.log_event l ~level:Error_ ~event:"zombie_exit"
                ~fields:[ "consecutive_cycle_timeouts", `Int state.consecutive_cycle_timeouts ]);
            Out_channel.flush Out_channel.stdout;
            Out_channel.flush Out_channel.stderr;
            on_zombie ()
          end
        end
        else state.consecutive_cycle_timeouts <- 0;
        (* Deferred.choose unregisters the losing handler on resolution
           (async_kernel v0.17 — the 2-choice list dispatches to [choose2],
           which [remove_handler]s BOTH deferreds when one fires; verified in
           deferred1.ml:167-168 + ivar0.ml:319-337), so re-racing the
           persistent [shutdown_requested] Ivar each slice does NOT accumulate
           handlers on it. Sliced (not one [after interval]) so a tick
           interval >= WatchdogSec keeps petting the watchdog mid-sleep —
           see [inter_cycle_wait]. *)
        let%bind () = inter_cycle_wait ~shutdown:state.shutdown_requested interval in
        return (`Repeat ())))

  (** Run one poll cycle: fetch data -> generate signals -> execute.
      Simple version without risk checks (kept for backward compat). *)
  let run_cycle state ~instruments ~(strategy : Strategy_intf.strategy) =
    let errors = ref [] in
    let orders_total = ref 0 in
    let%bind orderbooks, ob_errors = collect_orderbooks state ~instruments in
    errors := ob_errors;
    let ob_ok = List.is_empty ob_errors in
    let signals = strategy.on_tick orderbooks None in
    let signals_total = List.length signals in
    let%bind () =
      Deferred.List.iter ~how:`Sequential signals ~f:(fun sig_ ->
        let%bind exec_result = execute_signal state ~owner:strategy.name sig_ in
        (match exec_result with
         | Ok _filled ->
           orders_total := !orders_total + 1
         | Error e ->
           errors := e :: !errors);
        return ())
    in
    state.cycle_count <- state.cycle_count + 1;
    return
      { orderbook_ok = ob_ok
      ; signals_generated = signals_total
      ; orders_placed = !orders_total
      ; errors = List.rev !errors
      }

  (** Main trading loop.
      Polls at [interval], calls strategy each cycle.
      Runs until [state.running] is set to false. *)
  let run state ~instruments ~(strategy : Strategy_intf.strategy) ~interval
      ?(on_cycle = fun _result -> return ()) () =
    Deferred.repeat_until_finished () (fun () ->
      if not state.running
      then return (`Finished ())
      else (
        let%bind result = run_cycle state ~instruments ~strategy in
        let%bind () = on_cycle result in
        let%bind () = after interval in
        return (`Repeat ())))

  (** Stop the trading loop gracefully. *)
  let stop state =
    state.running <- false

  (** Request a prompt shutdown: sets [running <- false] AND wakes the
      [run_with_strategy] loop immediately if it is parked in the
      inter-cycle sleep, instead of leaving it to wait out the full
      [interval]. Safe to call more than once (idempotent: only the first
      call actually fills the Ivar). *)
  let request_shutdown state =
    state.running <- false;
    Ivar.fill_if_empty state.shutdown_requested ()

  (** Get pending slice count (for monitoring/testing). *)
  let pending_slice_count state =
    List.length state.pending_slices

  (** Clear all pending slices (for emergency stop). *)
  let clear_pending_slices state =
    state.pending_slices <- []

  (** Flatten all positions by generating closing orders.
      Called during graceful shutdown.

      [?fetch_with_class] is for shared-account venues (Alpaca): the Python
      equities sleeve books its own holdings on the SAME paper account, so a
      blind "close every broker position" (the pre-#1545 behavior) placed
      real closing orders against Festina's equity shares. When supplied,
      [fetch_with_class] must return each position paired with its
      broker-native asset_class, and only the ones
      {!Preflight.flattenable_asset_class} allows (currently: "us_option"
      only) are closed. Venues with a dedicated account (Deribit/Kalshi/Paper)
      pass [None] (the default) and flatten everything, unchanged.

      [?logger], when supplied, records a single "flatten_scope" event on the
      scoped path with the kept/skipped counts and the distinct skipped
      asset-class labels — the filter itself is otherwise silent, so a
      stranded own-position or an Alpaca class-string change would leave no
      trace. *)
  (* WARNING: omitting [?fetch_with_class] means flatten EVERY position on the
     account. That is correct only for dedicated-account venues
     (Deribit/Kalshi/Paper). Any Alpaca call site MUST pass it — the account is
     shared, and a blind flatten is exactly issue #1545. *)
  let flatten_positions
    ?(fetch_with_class :
        (unit -> ((position * string option) list, string) Result.t Deferred.t)
        option)
    ?(logger : Dx_log.t option)
    state
    ~kill_switch
    ~(owner : string)
    =
    let%bind to_flatten =
      match fetch_with_class with
      | None ->
        (* Venues with a dedicated account (Deribit/Kalshi/Paper): unchanged —
           flatten everything. *)
        let%bind r = E.get_positions state.conn in
        return (match r with Error _ -> [] | Ok ps -> ps)
      | Some fetch ->
        (* Shared-account venue (Alpaca): close ONLY our own asset classes. *)
        let%bind r = fetch () in
        (match r with
         | Error _ -> return []
         | Ok pcs ->
           let kept_pairs, skipped_pairs =
             List.partition_tf pcs ~f:(fun (_, ac) ->
               Preflight.flattenable_asset_class ac)
           in
           let kept = List.map kept_pairs ~f:fst in
           Option.iter logger ~f:(fun l ->
             let skipped_classes =
               List.map skipped_pairs ~f:(fun (_, ac) ->
                 Option.value ac ~default:"(none)")
               |> List.dedup_and_sort ~compare:String.compare
               |> String.concat ~sep:","
             in
             Dx_log.log_event l ~level:Info ~event:"flatten_scope"
               ~fields:[ "kept", `Int (List.length kept)
                       ; "skipped", `Int (List.length skipped_pairs)
                       ; "skipped_classes", `String skipped_classes
                       ]);
           return kept)
    in
    match to_flatten with
    | [] -> return ()
    | positions ->
      let%bind () =
        Deferred.List.iter ~how:`Sequential positions ~f:(fun (pos : position) ->
          if pos.quantity = 0 then return ()
          else
            let close_side = if pos.quantity > 0 then Sell else Buy in
            let close_qty = Int.abs pos.quantity in
            (* Use current mid price for emergency flatten to ensure fills,
               falling back to avg_price if orderbook is unavailable. *)
            let%bind price_cents =
              let%bind ob_res = E.get_orderbook state.conn pos.instrument in
              match ob_res with
              | Ok ob ->
                (match mid_price_cents ob with
                 | Some mid -> return mid
                 | None -> return pos.avg_price_cents)
              | Error _ -> return pos.avg_price_cents
            in
            let sig_ : Strategy_intf.signal =
              { instrument = pos.instrument
              ; side = close_side
              ; price_cents
              ; quantity = close_qty
              ; reason = "flatten: graceful shutdown"
              }
            in
            let%bind result = execute_signal state ~owner sig_ in
            (match result with
             | Ok _filled ->
               Sibyl_risk.Kill_switch.record_success kill_switch
             | Error _e ->
               (* No insufficient-funds exemption here (reverted, panel review):
                  at shutdown the kill switch tripping is moot (we're already
                  stopping), so exempting bought no value while silently
                  swallowing a failed flatten. Record every error. *)
               ignore (Sibyl_risk.Kill_switch.record_error kill_switch
                 : Sibyl_risk.Kill_switch.event option));
            return ())
      in
      return ()

  (** Cancel all in-flight (Submitted) orders via exchange.
      Returns (cancelled_count, error_list). *)
  let cancel_all_open state ~(order_tracker : Order_tracker.t) =
    let cancelled = ref 0 in
    let cancel_errors = ref [] in
    let in_flight =
      Hashtbl.fold order_tracker.orders ~init:[] ~f:(fun ~key:_ ~data acc ->
        match data.Order_tracker.state with
        | Order_tracker.Submitted _ -> data :: acc
        | Order_tracker.Filled _ | Order_tracker.Cancelled _
        | Order_tracker.Stale _ -> acc)
    in
    let%bind () =
      Deferred.List.iter ~how:`Sequential in_flight
        ~f:(fun (entry : Order_tracker.tracked_order) ->
          let%bind result = E.cancel_order state.conn entry.order_id in
          (match result with
           | Ok () ->
             Order_tracker.mark_cancelled order_tracker
               ~order_id:entry.order_id ~reason:"shutdown";
             cancelled := !cancelled + 1
           | Error e ->
             cancel_errors :=
               (sprintf "cancel %s: %s" entry.order_id e) :: !cancel_errors);
          return ())
    in
    return (!cancelled, List.rev !cancel_errors)

  (** Full graceful shutdown: cancel orders, flatten, checkpoint, halt IPC, log. *)
  (* WARNING: [~fetch_with_class] here is what scopes Step 2's flatten to our
     own asset classes. Omitting it flattens EVERY position on the account —
     correct only for dedicated-account venues (Deribit/Kalshi/Paper). Any
     Alpaca call site MUST pass it — the account is shared, and a blind
     flatten is exactly issue #1545. *)
  let graceful_shutdown
    state
    ~(owner : string)
    ~(kill_switch : Sibyl_risk.Kill_switch.t)
    ~(order_tracker : Order_tracker.t option)
    ~(bridge : Sibyl_ipc.Bridge.t option)
    ~(checkpoint_path : string)
    ~(logger : Dx_log.t option)
    ~(reason : string)
    ?(pnl_tracker : Pnl_tracker.t option)
    ?(strategy : Strategy_intf.strategy option)
    ?(fetch_with_class :
        (unit -> ((position * string option) list, string) Result.t Deferred.t)
        option)
    ()
    =
    let all_errors = ref [] in
    (* Step 1: Cancel all open orders *)
    let%bind cancelled_count = match order_tracker with
      | Some ot ->
        let%bind (count, errs) = cancel_all_open state ~order_tracker:ot in
        all_errors := !all_errors @ errs;
        return count
      | None -> return 0
    in
    (* Step 2: Flatten positions *)
    let%bind () = flatten_positions state ~owner ~kill_switch ?fetch_with_class ?logger in
    (* Step 3: Save final checkpoint *)
    let%bind positions_at_shutdown, final_equity =
      let%bind pos_res = E.get_positions state.conn in
      let%bind bal_res = E.get_balance state.conn in
      let positions = match pos_res with Ok p -> p | Error _ -> [] in
      let balance = match bal_res with
        | Ok b -> b
        | Error _ ->
          { available_cents = 0; total_equity_cents = 0
          ; margin_used_cents = 0; currency = USD }
      in
      let pnl_snapshot = Option.map pnl_tracker ~f:Pnl_tracker.snapshot in
      let greeks_snap = Option.map strategy ~f:(fun s ->
        let g = s.Strategy_intf.portfolio_greeks () in
        `Assoc
          [ ("delta", `Float g.delta)
          ; ("gamma", `Float g.gamma)
          ; ("theta", `Float g.theta)
          ; ("vega", `Float g.vega)
          ; ("rho", `Float g.rho)
          ])
      in
      let ckpt = Checkpoint.from_paper_state
        ~positions ~balance
        ~cycle_count:state.cycle_count
        ~total_orders:state.total_orders
        ?order_tracker_state:(Option.map order_tracker ~f:Order_tracker.snapshot)
        ?pnl_tracker_state:pnl_snapshot
        ?greeks_snapshot:greeks_snap
        ()
      in
      (match Checkpoint.save ckpt ~path:checkpoint_path with
       | Ok () -> ()
       | Error e -> all_errors := e :: !all_errors);
      return (List.length positions, balance.total_equity_cents)
    in
    (* Step 4: Write halt sentinel for Python *)
    (match bridge with
     | Some b ->
       (match Sibyl_ipc.Bridge.write_halt b ~reason:(sprintf "shutdown: %s" reason) with
        | Ok () -> ()
        | Error e -> all_errors := e :: !all_errors)
     | None -> ());
    (* Step 5: Log shutdown summary *)
    Option.iter logger ~f:(fun l ->
      Dx_log.log_shutdown l ~reason ~orders_cancelled:cancelled_count
        ~positions_at_shutdown ~final_equity_cents:final_equity
        ~total_cycles:state.cycle_count ~total_orders:state.total_orders
        ~errors:(List.rev !all_errors));
    state.running <- false;
    return ()

end
