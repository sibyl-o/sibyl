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
  ; target_dte_days : int        (** NOT ENFORCED — see the note below. Default 45 *)
  ; max_dte_days : int           (** NOT ENFORCED — see the note below. Default 60 *)
  ; min_dte_days : int           (** NOT ENFORCED — see the note below. Default 21 *)
  ; profit_target_pct : float    (** NOT ENFORCED here — default 0.50 *)
  ; max_positions : int          (** Max concurrent CSPs, default 5 *)
  ; max_portfolio_pct : float    (** NOT ENFORCED here — default 0.05 *)
  ; min_premium_cents : int      (** Min premium per contract, default 75 *)
  ; max_csp_per_sector : int     (** Max concurrent CSPs per GICS sector, default 2 *)
  ; festina_max_age_hours : float (** Conviction IPC staleness threshold, default 168.0 (1wk) *)
  ; require_festina : bool       (** When true, refuse CSPs if IPC missing/stale. Default true. *)
  ; earnings_premium_mult : float (** Premium-floor multiplier applied when a confirmed earnings
                                      date falls inside the put's tenor — event-risk widening
                                      (ADR-018 P1). Default 1.5; set 1.0 to disable. *)
  }

(* NOT ENFORCED (audited 2026-09-17, #2249): [target_dte_days],
   [max_dte_days], [min_dte_days], [profit_target_pct] and [max_portfolio_pct]
   appear on this record and nowhere in [create_strategy].  The candidate fold
   filters on contract type, the delta band and [bid > 0.30] only — there is no
   DTE window at all, so the header's "DTE: 30-45 days" is aspiration, not
   behaviour, and this strategy will sell a 2-DTE or a 400-DTE put.  They are
   deliberately NOT exposed in [Schema.csp_config]: shipping a TOML key that
   configures nothing is the bug #2249 is about.  Enforce them and expose them
   in the same change. *)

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

(** Fold the TOML's [[csp]] overrides onto a base config.

    [default_config] above stays the single source of the default VALUES — the
    schema carries only [option]s, so an absent key means "keep the compiled
    default" and behaviour is unchanged on deploy for any config file that does
    not add a [[csp]] section.  A parallel defaults table in the config layer
    would have been free to drift; this cannot.

    Before #2249 this function did not exist: [bin/main.ml] passed
    [default_config] verbatim, so every CSP gate was frozen in OCaml source and
    [configs/paper_alpaca_delta_hedge.toml]'s [[strategy]] block — prose
    describing "composite >= conviction_min=0.60" — configured nothing.  The
    file even instructed the operator to edit [csp_strategy.default_config] and
    rebuild, because there was no other route to the gate. *)
let config_of_schema (schema : Sibyl_config.Schema.t) (base : config) : config =
  match schema.strategy.csp with
  | None -> base
  | Some o ->
    let v = Option.value in
    { iv_rank_min = v o.iv_rank_min ~default:base.iv_rank_min
    ; conviction_min = v o.conviction_min ~default:base.conviction_min
    ; delta_target = v o.delta_target ~default:base.delta_target
    (* target/min/max_dte_days, profit_target_pct and max_portfolio_pct are
       NOT overridable: [on_tick] never reads them (there is no DTE filter in
       the candidate fold), so a TOML key for them would do nothing.  See the
       [Schema.csp_config] comment. *)
    ; target_dte_days = base.target_dte_days
    ; max_dte_days = base.max_dte_days
    ; min_dte_days = base.min_dte_days
    ; profit_target_pct = base.profit_target_pct
    ; max_positions = v o.max_positions ~default:base.max_positions
    ; max_portfolio_pct = base.max_portfolio_pct
    ; min_premium_cents = v o.min_premium_cents ~default:base.min_premium_cents
    ; max_csp_per_sector = v o.max_csp_per_sector ~default:base.max_csp_per_sector
    ; festina_max_age_hours =
        v o.festina_max_age_hours ~default:base.festina_max_age_hours
    ; require_festina = v o.require_festina ~default:base.require_festina
    ; earnings_premium_mult =
        v o.earnings_premium_mult ~default:base.earnings_premium_mult
    }

(** Emit the EFFECTIVE gates once, at Info.

    A threshold nobody can see is a threshold nobody re-examines:
    conviction_min = 0.60 sat above the 99th percentile of the composite it
    gates (p99 ~ 0.40-0.47; 4 of 8,784 ticker-runs ever cleared 0.60) for
    months without appearing in a single log line. *)
let log_config (logger : Log.t) (c : config) =
  Log.log_event logger ~level:Info ~event:"csp_config"
    ~fields:
      [ "iv_rank_min", `Float c.iv_rank_min
      ; "conviction_min", `Float c.conviction_min
      ; "delta_target", `Float c.delta_target
      ; "max_positions", `Int c.max_positions
      ; "min_premium_cents", `Int c.min_premium_cents
      ; "max_csp_per_sector", `Int c.max_csp_per_sector
      ; "festina_max_age_hours", `Float c.festina_max_age_hours
      ; "require_festina", `Bool c.require_festina
      ; "earnings_premium_mult", `Float c.earnings_premium_mult
      ]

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

(** Gate names, in the order the candidate filter applies them.  Order is
    load-bearing for the 100%-rejection diagnostic below: it derives how many
    candidates each gate SAW from how many its predecessors rejected. *)
let gate_order =
  [ "already_active"
  ; "gex_sign"
  ; "iv_rank"
  ; "not_in_festina"
  ; "conviction"
  ; "sector_cap"
  ; "no_spot"
  ; "no_chain"
  ; "no_qualifying_put"
  ; "premium_floor"
  ]

(** The single gate that rejected 100% of what reached it, if any.

    Because the gates apply in sequence, at most one can qualify: once a gate
    rejects everything it saw, every later gate sees zero.  So this names
    exactly the gate that ate the universe — the difference between "a gate is
    silently rejecting everything" and "this gate is never reached", which is
    otherwise invisible from outside the process. *)
let gate_that_rejected_everything ~considered ~(rejected : string -> int) : string option =
  let _, found =
    List.fold gate_order ~init:(considered, None) ~f:(fun (seen, found) gate ->
      let r = rejected gate in
      let found = if Option.is_none found && seen > 0 && r = seen then Some gate else found in
      (seen - r, found))
  in
  found

let create_strategy ~(config : config) ?logger
    ~(bridge : Sibyl_ipc.Bridge.t) () : Strategy_intf.strategy =
  let active_csps : (string, csp_position) Hashtbl.t =
    Hashtbl.create (module String) ~size:16
  in
  (* No logger passed (backtests, unit tests) → a stderr logger, which is what
     [Log.create] with no path already is.  The decision summary must not be
     conditional on wiring: it going missing is the failure mode this exists to
     end (#2249 — 199 cycles with zero [csp_strategy] lines of any kind). *)
  let logger : Log.t = match logger with Some l -> l | None -> Log.create () in
  (* Highest festina run_id this process has accepted.  The OCaml engine has no
     Postgres client — it cannot ask festina_runs what the newest run is — but
     run ids ARE a monotonic PG sequence, so a queue whose run_id goes BACKWARDS
     cannot have come from Festina.  That is exactly the 2026-09-16 clobber: the
     live queue carried run_id=102 and was replaced by a unit test's run_id=9
     fixture (a 2026-05-05 allocation) bearing a three-hour-old write stamp.
     In-process only, so it resets on restart; the [run_at] allocation stamp in
     the payload is the half that survives one. *)
  let festina_high_water_run_id = ref 0 in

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
    let festina_map, festina_reject_reason, festina_run_id =
      match Sibyl_ipc.Bridge.read_festina_conviction bridge with
      | Error msg -> (None, Some (sprintf "festina_conviction.json unreadable: %s" msg), 0)
      | Ok None -> (None, Some "festina_conviction.json absent", 0)
      | Ok (Some queue) ->
        (match Sibyl_ipc.Bridge.festina_conviction_staleness_reason queue
                 ~max_age_hours:config.festina_max_age_hours with
         | Some reason -> (None, Some reason, queue.run_id)
         | None ->
           if queue.run_id < !festina_high_water_run_id then
             (* A REGRESSION, not staleness: festina_runs.run_id is a monotonic
                PG sequence, so a lower id than one already served means some
                other writer overwrote the file. *)
             ( None
             , Some
                 (sprintf
                    "run_id regressed %d -> %d: this queue did not come from the \
                     Festina executor (run ids only increase)"
                    !festina_high_water_run_id queue.run_id)
             , queue.run_id )
           else begin
             festina_high_water_run_id := Int.max !festina_high_water_run_id queue.run_id;
             let tbl = Hashtbl.create (module String) ~size:32 in
             List.iter queue.tickers ~f:(fun fc ->
               Hashtbl.set tbl ~key:fc.ticker ~data:fc);
             (Some tbl, None, queue.run_id)
           end)
    in
    let festina_n_tickers =
      match festina_map with Some m -> Hashtbl.length m | None -> 0
    in
    (* Per-gate rejection counters.  The whole point of #2249's third defect:
       a gate that rejects everything looks identical, from the log, to a gate
       that is never reached — both emit nothing. *)
    let rejections : (string, int) Hashtbl.t = Hashtbl.create (module String) ~size:12 in
    let reject gate acc =
      Hashtbl.update rejections gate ~f:(function Some n -> n + 1 | None -> 1);
      acc
    in
    let rejected gate = Hashtbl.find rejections gate |> Option.value ~default:0 in
    let log_decision ~considered ~candidates ~skipped =
      let blocking = gate_that_rejected_everything ~considered ~rejected in
      Log.log_event logger ~level:Info ~event:"csp_decision"
        ~fields:
          ([ "strategy", `String "csp_wheel"
           ; "considered", `Int considered
           ; "candidates", `Int candidates
           ; "active_positions", `Int (Hashtbl.length active_csps)
           ; "festina_run_id", `Int festina_run_id
           ; "festina_tickers", `Int festina_n_tickers
           ; "festina_reject_reason",
             (match festina_reject_reason with Some r -> `String r | None -> `Null)
           ; "skipped", (match skipped with Some s -> `String s | None -> `Null)
           ; "conviction_min", `Float config.conviction_min
           ; "iv_rank_min", `Float config.iv_rank_min
           ; "min_premium_cents", `Int config.min_premium_cents
           ]
           @ List.map gate_order ~f:(fun g -> ("rejected_" ^ g, `Int (rejected g))));
      (* The 100%-rejection alarm.  Warn, not Info: "this gate ate the whole
         universe" is the signal that a threshold has drifted off the far end
         of its own distribution — which is how conviction_min=0.60 sat above
         a composite whose p99 is ~0.42 for 8,784 ticker-runs unnoticed. *)
      (match blocking with
       | Some gate ->
         Log.log_event logger ~level:Warn ~event:"csp_gate_rejected_all"
           ~fields:
             [ "strategy", `String "csp_wheel"
             ; "gate", `String gate
             ; "considered", `Int considered
             ; "rejected", `Int (rejected gate)
             ; "conviction_min", `Float config.conviction_min
             ; "iv_rank_min", `Float config.iv_rank_min
             ; "min_premium_cents", `Int config.min_premium_cents
             ]
       | None -> ());
      (* A rejected conviction IPC skips the candidate loop entirely, so
         [considered] is 0 and [gate_that_rejected_everything] can never name a
         gate — meaning the Warn above structurally CANNOT fire on the failure
         class that motivated all of this (#2249's clobbered file).  Warn on it
         explicitly.  Not for [max_positions reached], which is a healthy book
         and would page every 60 seconds. *)
      (match festina_reject_reason with
       | Some reason ->
         Log.log_event logger ~level:Warn ~event:"csp_festina_ipc_rejected"
           ~fields:
             [ "strategy", `String "csp_wheel"
             ; "reason", `String reason
             ; "festina_run_id", `Int festina_run_id
             ; "require_festina", `Bool config.require_festina
             ; "festina_max_age_hours", `Float config.festina_max_age_hours
             ]
       | None -> ());
      if considered = 0 && Option.is_none skipped then
        Log.log_event logger ~level:Warn ~event:"csp_no_universe"
          ~fields:
            [ "strategy", `String "csp_wheel"
            ; "detail",
              `String
                "options_market_data.json held no tickers — the CSP scan domain \
                 is that file, not the config's instruments list"
            ]
    in
    let n_active = Hashtbl.length active_csps in
    if n_active >= config.max_positions then begin
      log_decision ~considered:0 ~candidates:0
        ~skipped:(Some (sprintf "max_positions reached (%d)" n_active));
      []
    end
    else if config.require_festina && Option.is_none festina_map then begin
      let reason = Option.value festina_reject_reason ~default:"unknown" in
      eprintf "[csp_strategy] Festina conviction IPC rejected — skipping CSP cycle \
               (require_festina=true): %s\n%!" reason;
      log_decision ~considered:0 ~candidates:0
        ~skipped:(Some (sprintf "festina IPC rejected: %s" reason));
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
          if Hashtbl.mem active_csps ticker then reject "already_active" acc
          else if omd.gex_sign = -1 then reject "gex_sign" acc  (* trending regime *)
          else if Float.(omd.iv_rank < config.iv_rank_min) then reject "iv_rank" acc
          (* ADR-002: gate on Festina conviction.  If festina_map is None,
             require_festina=false let us through via the branch above —
             treat the whole universe as eligible (backward-compat). *)
          else
            (* Two DIFFERENT rejections that the old code collapsed into one
               boolean: "absent from the Festina set" and "in the set but under
               conviction_min".  They point at opposite causes — a broken IPC
               versus a mis-set threshold — and #2249 was the first while every
               reader assumed the second. *)
            let conviction_gate =
              match festina_map with
              (* require_festina=false + no IPC: conviction gate is
                 disabled (the escape hatch), sector is unknown so the
                 cap is disabled too via sector_cap_active above. *)
              | None -> `Pass "_unmapped"
              | Some m ->
                (match Hashtbl.find m ticker with
                 | None -> `Reject "not_in_festina"
                 | Some fc ->
                   if Float.(fc.composite >= config.conviction_min)
                   then `Pass fc.sector
                   else `Reject "conviction")
            in
            match conviction_gate with
            | `Reject gate -> reject gate acc
            | `Pass sector ->
            (* Sector cap: don't stack more than max_csp_per_sector CSPs
               in the same GICS sector — prevents the AXON/VRSK/ZTS pattern
               (three healthcare names blowing up in unison on IV expansion).
               Only enforced when we actually know the sector (festina_map
               present); otherwise we'd collapse to a global cap. *)
            if sector_cap_active
                 && (Hashtbl.find sector_counts sector |> Option.value ~default:0)
                    >= config.max_csp_per_sector then reject "sector_cap" acc
            else begin
            let spot = Float.of_int omd.spot_price_cents /. 100.0 in
            if Float.(spot <= 0.0) then reject "no_spot" acc
            else begin
              (* Find the best put from the live chain *)
              match Hashtbl.find chain_data ticker with
              | None -> reject "no_chain" acc  (* no chain data = skip *)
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
                | [] -> reject "no_qualifying_put" acc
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
                  if premium_cents < eff_min_premium_cents then
                    reject "premium_floor" acc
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
      (* [considered] is the scan domain: every ticker in options_market_data.json.
         [candidates] is what survived the per-ticker gates; [kept] is what
         survived the slot/sector budget on top. *)
      log_decision
        ~considered:(Hashtbl.length market_data)
        ~candidates:(List.length candidates)
        ~skipped:None;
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
