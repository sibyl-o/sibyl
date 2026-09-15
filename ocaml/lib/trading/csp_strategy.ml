(** Cash-secured put (CSP) strategy — systematic put selling for value entry.

    Sells OTM puts on high-conviction stocks not currently held, acting as
    a paid limit buy order.  Part of the "wheel" cycle:
    CSP → assignment → covered call → call away → repeat.

    SOTA parameters (PUT Index research, WisdomTree 2025):
    - Delta: 0.20-0.30 (10-15% OTM)
    - DTE: 30-45 days
    - IV Rank min: 50 (sell rich premium)
    - Max 5% portfolio per position (cash-secured) *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_contract.Greeks

type config =
  { iv_rank_min : float          (** Min IV rank, default 50.0 *)
  ; conviction_min : float       (** Min Festina composite to sell CSP, default 0.60 *)
  ; delta_target : float         (** Target put delta (absolute), default 0.25 *)
  ; target_dte_days : int        (** Target DTE, default 45 *)
  ; max_dte_days : int           (** Max DTE, default 60 *)
  ; min_dte_days : int           (** Min DTE, default 21 *)
  ; profit_target_pct : float    (** Take profit at this %, default 0.50 *)
  ; max_positions : int          (** Max concurrent CSPs, default 5 *)
  ; max_portfolio_pct : float    (** Max % of portfolio per CSP, default 0.05 *)
  ; min_premium_cents : int      (** Min premium per contract, default 75 *)
  ; max_csp_per_sector : int     (** Max concurrent CSPs per GICS sector, default 2 *)
  ; festina_max_age_hours : float (** Conviction IPC staleness threshold, default 168.0 (1wk) *)
  ; require_festina : bool       (** When true, refuse CSPs if IPC missing/stale. Default true. *)
  ; earnings_premium_mult : float (** Premium-floor multiplier applied when a confirmed earnings
                                      date falls inside the put's tenor — event-risk widening
                                      (ADR-018 P1). Default 1.5; set 1.0 to disable. *)
  }

let default_config =
  { iv_rank_min = 50.0
  ; conviction_min = 0.60
  ; delta_target = 0.25
  ; target_dte_days = 45
  ; max_dte_days = 60
  ; min_dte_days = 21
  ; profit_target_pct = 0.50
  ; max_positions = 5
  ; max_portfolio_pct = 0.05
  ; min_premium_cents = 75
  ; max_csp_per_sector = 2
  ; festina_max_age_hours = 168.0
  ; require_festina = true
  ; earnings_premium_mult = 1.5
  }

type csp_position =
  { underlying : string
  ; strike : float
  ; premium_received_cents : int
  ; contracts : int
  ; opened_at : string
  ; sector : string  (** Captured at open time from festina_conviction IPC; used
                         for the sector-cap count even if the IPC later goes stale. *)
  }

(** Compute put strike from spot and target delta.
    Approximate: strike ≈ spot × (1 - delta × σ × √τ × factor) *)
let compute_put_strike ~spot ~sigma ~tau ~delta_target =
  let otm_distance = delta_target *. sigma *. Float.sqrt tau *. 2.0 in
  spot *. (1.0 -. otm_distance)

let create_strategy ~(config : config) ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active_csps : (string, csp_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:16
  in

  let on_tick _orderbooks _regime =
    let _stale = Stale_position_sweeper.purge_by_field
      ~active:active_csps ~get_opened_at:(fun p -> p.opened_at)
      ~max_age_days:Stale_position_sweeper.default_max_age_days () in
    (* ADR-018 P1: earnings calendar for event-risk premium widening. When a
       name has a confirmed earnings date inside the chosen put's tenor, require
       a richer premium (config.earnings_premium_mult ×) — sell the put only if
       paid for the gap risk. Fail-open: a missing/empty calendar widens nothing
       (a dead feed degrades to base behaviour, never freezes the book). *)
    let today = Date.today ~zone:Time_float.Zone.utc in
    let earnings_days : (string, int) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_earnings_calendar bridge with
       | Ok (Some cal) ->
         List.iter cal.earnings ~f:(fun e ->
           try
             let days = Date.diff (Date.of_string e.date) today in
             if days >= 0 then Hashtbl.set tbl ~key:e.ticker ~data:days
           with _ -> ())
       | _ -> ());
      tbl
    in
    (* Read options market data (UW/FMP signals per ticker) *)
    let market_data : (string, Sibyl_ipc.Message.options_market_data) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_market_data bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun omd ->
           Hashtbl.set tbl ~key:omd.ticker ~data:omd)
       | _ -> ());
      tbl
    in

    (* Read live options chain from Alpaca (contracts with greeks) *)
    let chain_data : (string, Sibyl_ipc.Message.options_chain_contract list) Hashtbl.t =
      let tbl = Hashtbl.create (module String) ~size:32 in
      (match Sibyl_ipc.Bridge.read_options_chain bridge with
       | Ok (Some queue) ->
         List.iter queue.tickers ~f:(fun ticker_data ->
           Hashtbl.set tbl ~key:ticker_data.underlying ~data:ticker_data.contracts)
       | _ -> ());
      tbl
    in

    (* ADR-002 overlay discipline: only sell CSPs on Festina's HOLD/WATCH
       set, and only when conviction IPC is fresh.  A missing or stale
       IPC means Python hasn't run a festina-execute recently; fail closed
       when `require_festina = true` (default) rather than write puts on
       stale alpha. *)
    let festina_map : (string, Sibyl_ipc.Message.festina_conviction) Hashtbl.t option =
      match Sibyl_ipc.Bridge.read_festina_conviction bridge with
      | Ok (Some queue) when not (Sibyl_ipc.Bridge.festina_conviction_stale_p queue
                                    ~max_age_hours:config.festina_max_age_hours) ->
        let tbl = Hashtbl.create (module String) ~size:32 in
        List.iter queue.tickers ~f:(fun fc ->
          Hashtbl.set tbl ~key:fc.ticker ~data:fc);
        Some tbl
      | _ -> None
    in
    let n_active = Hashtbl.length active_csps in
    if n_active >= config.max_positions then []
    else if config.require_festina && Option.is_none festina_map then begin
      eprintf "[csp_strategy] Festina conviction IPC missing or stale — skipping CSP cycle (require_festina=true)\n%!";
      []
    end
    else begin
      (* Per-sector CSP count (includes already-active positions).  Only
         meaningful when festina_map is present — otherwise every ticker
         resolves to "_unmapped" and the cap silently collapses to a
         global limit.  We disable the sector cap when festina_map is None
         and fall through to max_positions as the sole size limit. *)
      let sector_cap_active = Option.is_some festina_map in
      (* Sector attribution for ACTIVE positions uses the sector captured
         at open time (stored on csp_position), so the count is stable
         across IPC staleness.  Prior bug: if festina_map goes stale,
         all active positions re-attributed to "_unmapped". *)
      let sector_counts : (string, int) Hashtbl.t =
        let tbl = Hashtbl.create (module String) ~size:8 in
        if sector_cap_active then
          Hashtbl.iter active_csps ~f:(fun p ->
            Hashtbl.update tbl p.sector
              ~f:(function Some n -> n + 1 | None -> 1));
        tbl
      in
      (* Scan all tickers with market data — no ML signals needed *)
      let candidates =
        Hashtbl.fold market_data ~init:[] ~f:(fun ~key:ticker ~data:omd acc ->
          if Hashtbl.mem active_csps ticker then acc  (* already have CSP on this *)
          else if omd.gex_sign = -1 then acc  (* don't sell puts in trending regime *)
          else if Float.(omd.iv_rank < config.iv_rank_min) then acc
          (* ADR-002: gate on Festina conviction.  If festina_map is None,
             require_festina=false let us through via the branch above —
             treat the whole universe as eligible (backward-compat). *)
          else
            let conviction_pass, sector =
              match festina_map with
              (* require_festina=false + no IPC: conviction gate is
                 disabled (the escape hatch), sector is unknown so the
                 cap is disabled too via sector_cap_active above. *)
              | None -> (true, "_unmapped")
              | Some m ->
                (match Hashtbl.find m ticker with
                 | None -> (false, "_unmapped")  (* not in Festina set *)
                 | Some fc ->
                   Float.(fc.composite >= config.conviction_min), fc.sector)
            in
            if not conviction_pass then acc
            (* Sector cap: don't stack more than max_csp_per_sector CSPs
               in the same GICS sector — prevents the AXON/VRSK/ZTS pattern
               (three healthcare names blowing up in unison on IV expansion).
               Only enforced when we actually know the sector (festina_map
               present); otherwise we'd collapse to a global cap. *)
            else if sector_cap_active
                 && (Hashtbl.find sector_counts sector |> Option.value ~default:0)
                    >= config.max_csp_per_sector then acc
            else begin
            let spot = Float.of_int omd.spot_price_cents /. 100.0 in
            if Float.(spot <= 0.0) then acc
            else begin
              (* Find the best put from the live chain *)
              match Hashtbl.find chain_data ticker with
              | None -> acc  (* no chain data = skip *)
              | Some contracts ->
                (* Filter: OTM puts with delta in target range *)
                let puts = List.filter contracts ~f:(fun c ->
                  String.equal c.contract_type "put"
                  && Float.(c.delta < -0.15 && c.delta > -0.40)
                  && Float.(c.bid > 0.30)
                ) in
                (* Sort by closeness to target delta (-0.25) *)
                let sorted = List.sort puts ~compare:(fun a b ->
                  Float.compare
                    (Float.abs (a.delta +. config.delta_target))
                    (Float.abs (b.delta +. config.delta_target))
                ) in
                match sorted with
                | [] -> acc
                | best :: _ ->
                  let premium_cents = Float.to_int (best.bid *. 100.0) in
                  let expiry_date = Date.of_string best.expiry in
                  (* ADR-018 P1: event-risk widening. If earnings falls inside
                     this put's tenor, require premium ≥ base × mult — otherwise
                     the gap risk isn't paid for, so skip. *)
                  let eff_min_premium_cents =
                    match Hashtbl.find earnings_days ticker with
                    | Some d when d <= Date.diff expiry_date today ->
                      Float.to_int
                        (Float.of_int config.min_premium_cents *. config.earnings_premium_mult)
                    | _ -> config.min_premium_cents
                  in
                  if premium_cents < eff_min_premium_cents then acc
                  else begin
                    let sig_ = Strategy_intf.{
                      instrument = Option {
                        underlying = ticker;
                        strike_cents = Float.to_int (best.strike *. 100.0);
                        expiry = expiry_date;
                        option_type = Put; style = American; multiplier = 100;
                        exchange = Alpaca;
                      };
                      side = Sell;
                      price_cents = premium_cents;
                      quantity = 1;
                      reason = sprintf "CSP: %s %s Δ=%.2f bid=$%.2f IV=%.0f%% IVR=%.0f"
                        ticker best.occ_symbol best.delta best.bid
                        (best.iv *. 100.0) omd.iv_rank;
                    } in
                    sig_ :: acc
                  end
            end
          end
        )
      in
      (* Sort by IV rank descending (sell highest IV first), then walk the
         list applying the sector cap so multiple same-sector names in one
         cycle can't collectively breach the limit.  The pre-filter above
         only sees already-active CSPs; this second pass enforces the cap
         across new signals in the same cycle. *)
      let sorted = List.sort candidates ~compare:(fun a b ->
        let iv_a = match Hashtbl.find market_data (match a.instrument with Option o -> o.underlying | _ -> "") with
          | Some omd -> omd.iv_rank | None -> 0.0 in
        let iv_b = match Hashtbl.find market_data (match b.instrument with Option o -> o.underlying | _ -> "") with
          | Some omd -> omd.iv_rank | None -> 0.0 in
        Float.compare iv_b iv_a
      ) in
      let ticker_sector t = match festina_map with
        | Some m ->
          (match Hashtbl.find m t with Some fc -> fc.sector | None -> "_unmapped")
        | None -> "_unmapped"
      in
      let slot_budget = config.max_positions - n_active in
      let kept, _ =
        List.fold sorted ~init:([], 0) ~f:(fun (acc, taken) sig_ ->
          if taken >= slot_budget then (acc, taken)
          else if not sector_cap_active then
            (* No sector map → can't enforce a per-sector cap sensibly;
               max_positions is the sole limit via slot_budget. *)
            (sig_ :: acc, taken + 1)
          else begin
            let ticker = match sig_.Strategy_intf.instrument with
              | Option o -> o.underlying | _ -> ""
            in
            let sector = ticker_sector ticker in
            let n_in_sector =
              Hashtbl.find sector_counts sector |> Option.value ~default:0
            in
            if n_in_sector >= config.max_csp_per_sector then (acc, taken)
            else begin
              Hashtbl.update sector_counts sector
                ~f:(function Some n -> n + 1 | None -> 1);
              (sig_ :: acc, taken + 1)
            end
          end)
      in
      List.rev kept
    end
  in

  let lookup_sector_from_ipc ticker =
    (* Read festina_conviction.json at fill time to stamp the position's
       sector.  If the IPC is gone or the ticker absent, stamp "_unmapped" —
       the position still opens, it just won't contribute to the sector
       cap.  Called only from on_fill (rare, not the hot path). *)
    match Sibyl_ipc.Bridge.read_festina_conviction bridge with
    | Ok (Some queue) ->
      (match List.find queue.tickers ~f:(fun fc -> String.equal fc.ticker ticker) with
       | Some fc -> fc.sector
       | None -> "_unmapped")
    | _ -> "_unmapped"
  in

  let on_fill (fill : fill) =
    let ticker = match fill.instrument with
      | Option { underlying; _ } -> underlying | _ -> "" in
    if String.length ticker > 0 then
      match fill.side with
      | Sell ->
        (* Opening fill — track new CSP position.  Use Hashtbl.set (not
           "only if absent") so a double-SELL fill replaces stale state
           rather than silently dropping the update. *)
        Hashtbl.set active_csps ~key:ticker ~data:{
          underlying = ticker;
          strike = (match fill.instrument with Option { strike_cents; _ } -> Float.of_int strike_cents /. 100.0 | _ -> 0.0);
          premium_received_cents = fill.price_cents * fill.quantity * 100;
          contracts = fill.quantity;
          opened_at = Time_float.(to_string_iso8601_basic (now ()) ~zone:Zone.utc);
          sector = lookup_sector_from_ipc ticker;
        }
      | Buy ->
        (* Closing fill — remove position so ticker is available again *)
        Hashtbl.remove active_csps ticker
  in

  let portfolio_greeks () =
    let n = Float.of_int (Hashtbl.fold active_csps ~init:0
      ~f:(fun ~key:_ ~data:p count -> count + p.contracts)) in
    (* A short put reverses the long put's negative delta. *)
    { delta = 0.25 *. n *. 100.0; gamma = 0.0; theta = n *. 2.0;
      vega = 0.0; rho = 0.0 }
  in

  { Strategy_intf.name = "csp_wheel"; on_tick; on_fill;
    portfolio_greeks; get_vol_arb_status = None }
