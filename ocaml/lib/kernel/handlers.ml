(** Pure JSON request handlers for the Sibyl-DX quant kernel (ADR-007 A2).

    Each handler maps a JSON [params] object to a JSON result or an error
    string. They are PURE (no I/O), so the same code backs both the one-shot
    CLI subcommands and the persistent [serve] daemon, and so they are
    unit-testable without spawning a process. The [serve] loop in
    [bin/main.ml] is the only I/O layer; it dispatches every request through
    {!dispatch}. *)

open! Core
open Sibyl_pricing
open Sibyl_contract.Instrument

(* ── JSON param extraction ─────────────────────── *)

let req_float key json =
  match Yojson.Safe.Util.member key json with
  | `Null -> Error (sprintf "missing required field: %s" key)
  | j ->
    (match Or_error.try_with (fun () -> Yojson.Safe.Util.to_number j) with
     | Ok v -> Ok v
     | Error _ -> Error (sprintf "field %s is not numeric" key))

let opt_float key ~default json =
  match Yojson.Safe.Util.member key json with
  | `Null -> default
  | j ->
    (match Or_error.try_with (fun () -> Yojson.Safe.Util.to_number j) with
     | Ok v -> v
     | Error _ -> default)

let opt_bool key ~default json =
  match Yojson.Safe.Util.member key json with
  | `Bool b -> b
  | _ -> default

(* ── Handlers ──────────────────────────────────── *)

(** Methods this kernel understands — also returned by [ping] for discovery. *)
let methods =
  [ "ping"; "nn.forward"; "price.bs"; "iv.bs"; "price.heston"; "iv.heston"
  ; "svi.total_variance"; "svi.iv"; "price.sabr"; "iv.sabr"; "price.american"
  ; "price.bates"; "price.rough_heston"
  ; "perp.funding"; "perp.liq_assess"
  ; "futures.carry"; "futures.spread_fairvalue"
  ]

let handle_ping (_params : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  Ok
    (`Assoc
       [ "pong", `Bool true
       ; "version", `String "0.3.0"
       ; "methods", `List (List.map methods ~f:(fun m -> `String m))
       ])

(** Deep-hedger / policy NN forward pass — the A0 boundary, now reachable over
    the persistent daemon. params: \{weights, normalizer?, inputs:[[float]]\}. *)
let handle_nn_forward (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind net =
    match Sibyl_nn.Nn_inference.of_json (Yojson.Safe.Util.member "weights" json) with
    | Ok n -> Ok n
    | Error e -> Error (sprintf "weights: %s" e)
  in
  let%bind normalizer =
    match Yojson.Safe.Util.member "normalizer" json with
    | `Null -> Ok None
    | nj ->
      (match Sibyl_nn.Nn_inference.normalizer_of_json nj with
       | Ok n -> Ok (Some n)
       | Error e -> Error (sprintf "normalizer: %s" e))
  in
  let%bind rows =
    match
      Or_error.try_with (fun () ->
        json
        |> Yojson.Safe.Util.member "inputs"
        |> Yojson.Safe.Util.to_list
        |> List.map ~f:(fun row ->
          row
          |> Yojson.Safe.Util.to_list
          |> List.map ~f:Sibyl_nn.Nn_inference.json_to_float
          |> Array.of_list))
    with
    | Ok r -> Ok r
    | Error e -> Error (sprintf "inputs: %s" (Error.to_string_hum e))
  in
  let%bind outputs =
    match
      Or_error.try_with (fun () ->
        List.map rows ~f:(fun raw ->
          let x =
            match normalizer with
            | Some n -> Sibyl_nn.Nn_inference.normalize n raw
            | None -> raw
          in
          `List
            (Sibyl_nn.Nn_inference.forward net x
             |> Array.to_list
             |> List.map ~f:(fun f -> `Float f))))
    with
    | Ok o -> Ok o
    | Error e -> Error (sprintf "forward: %s" (Error.to_string_hum e))
  in
  Ok (`Assoc [ "outputs", `List outputs ])

(** Black-Scholes price + Greeks. params: \{spot, strike, vol, tte_days?, rate?,
    is_put?\}. *)
let handle_price (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind vol = req_float "vol" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let option_type = if opt_bool "is_put" ~default:false json then Put else Call in
  match
    Black_scholes.price_and_greeks
      Black_scholes.{ spot; strike; tte; vol; rate; option_type }
  with
  | Error e -> Error (Sexp.to_string_hum (Black_scholes.sexp_of_error e))
  | Ok r ->
    let g = r.greeks in
    Ok
      (`Assoc
         [ "price", `Float r.price
         ; "delta", `Float g.delta
         ; "gamma", `Float g.gamma
         ; "theta", `Float g.theta
         ; "vega", `Float g.vega
         ; "rho", `Float g.rho
         ])

(** Black-Scholes implied vol from a market price. params: \{spot, strike,
    price, tte_days?, rate?, is_put?\}. *)
let handle_iv (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind market_price = req_float "price" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let option_type = if opt_bool "is_put" ~default:false json then Put else Call in
  match
    Black_scholes.implied_vol ~spot ~strike ~tte ~rate ~option_type ~market_price ()
  with
  | Some iv -> Ok (`Assoc [ "iv", `Float iv ])
  | None -> Error "IV solver did not converge"

(** Heston semi-closed-form price — a genuine exotic pricer reachable from
    Python only through the kernel. params: \{spot, strike, v0, kappa, theta,
    sigma, rho, tte_days?, rate?, is_put?\}. *)
let handle_heston (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind v0 = req_float "v0" json in
  let%bind kappa = req_float "kappa" json in
  let%bind theta = req_float "theta" json in
  let%bind sigma = req_float "sigma" json in
  let%bind rho = req_float "rho" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let option_type = if opt_bool "is_put" ~default:false json then Put else Call in
  match
    Heston.price Heston.{ v0; kappa; theta; sigma; rho } ~spot ~strike ~tte ~rate ~option_type
  with
  | Some price -> Ok (`Assoc [ "price", `Float price ])
  | None -> Error "heston.price returned None (check params / tte)"

(** Heston BS-implied vol: price the Heston call, invert to a BS vol. params:
    same as price.heston (forward F = spot·e^{rT} is computed internally).
    params: \{spot, strike, v0, kappa, theta, sigma, rho, tte_days?, rate?\}. *)
let handle_iv_heston (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind v0 = req_float "v0" json in
  let%bind kappa = req_float "kappa" json in
  let%bind theta = req_float "theta" json in
  let%bind sigma = req_float "sigma" json in
  let%bind rho = req_float "rho" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let f = spot *. Float.exp (rate *. tte) in
  match
    Heston.implied_vol Heston.{ v0; kappa; theta; sigma; rho } ~f ~k:strike ~tte ~rate
  with
  | Some iv -> Ok (`Assoc [ "iv", `Float iv ])
  | None -> Error "iv.heston: price/IV inversion failed (check params / tte)"

(** SVI total variance w(k) = a + b·(rho·(k-m) + sqrt((k-m)²+sigma²)). The one
    exotic with an EXACT Python twin (crypto/vol_surface.py:_svi_total_variance),
    so this is a genuine two-sided parity contract at 1e-12 (pure arithmetic, no
    transcendentals). params: \{a, b, rho, m, sigma, log_moneyness\}. *)
let handle_svi_total_variance (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind a = req_float "a" json in
  let%bind b = req_float "b" json in
  let%bind rho = req_float "rho" json in
  let%bind m = req_float "m" json in
  let%bind sigma = req_float "sigma" json in
  let%bind k = req_float "log_moneyness" json in
  let w = Vol_surface.total_variance Vol_surface.{ a; b; rho; m; sigma } k in
  Ok (`Assoc [ "total_variance", `Float w ])

(** SVI implied vol iv = sqrt(w / tte), an [Error] where w < 0 or any input or
    the result is non-finite. Twin of
    crypto/vol_surface.py:VolSurfaceFitter.interpolate_vol for w >= 0 ONLY:
    the Python side still clamps with [max(w, 0.0)] and returns iv = 0.0 where
    this refuses (a negative total variance is a broken surface, not a zero
    vol). test_svi_parity.py's grid has no w < 0 point, so nothing crosses
    that edge. [tte_years] is in YEARS (SVI works in year-fraction directly,
    unlike the BS handlers' days).
    params: \{a, b, rho, m, sigma, log_moneyness, tte_years\}. *)
let handle_svi_iv (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind a = req_float "a" json in
  let%bind b = req_float "b" json in
  let%bind rho = req_float "rho" json in
  let%bind m = req_float "m" json in
  let%bind sigma = req_float "sigma" json in
  let%bind k = req_float "log_moneyness" json in
  let%bind tte = req_float "tte_years" json in
  match
    Vol_surface.interpolate_vol Vol_surface.{ a; b; rho; m; sigma } ~log_moneyness:k ~tte
  with
  | Some iv -> Ok (`Assoc [ "iv", `Float iv ])
  | None -> Error "svi.iv: requires finite inputs, positive tte, and nonnegative finite variance"

(** SABR (Hagan β=1) BS price. params: \{alpha, rho, nu, spot, strike,
    tte_days?, rate?, is_put?\}. No Python twin — validated by the OCaml-self
    golden + closed-form limits (ν→0 ⇒ flat-α IV; put-call parity). *)
let handle_sabr_price (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind alpha = req_float "alpha" json in
  let%bind rho = req_float "rho" json in
  let%bind nu = req_float "nu" json in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let option_type = if opt_bool "is_put" ~default:false json then Put else Call in
  match Sabr.price Sabr.{ alpha; rho; nu } ~spot ~strike ~tte ~rate ~option_type with
  | Some price -> Ok (`Assoc [ "price", `Float price ])
  | None -> Error "sabr.price returned None (check params / tte)"

(** SABR (Hagan β=1) implied vol. params: \{alpha, rho, nu, forward, strike,
    tte_days?\} — SABR IV is naturally forward-space, so [forward] is passed
    directly (no rate). *)
let handle_sabr_iv (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind alpha = req_float "alpha" json in
  let%bind rho = req_float "rho" json in
  let%bind nu = req_float "nu" json in
  let%bind f = req_float "forward" json in
  let%bind k = req_float "strike" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  match Sabr.implied_vol Sabr.{ alpha; rho; nu } ~f ~k ~tte with
  | Some iv -> Ok (`Assoc [ "iv", `Float iv ])
  | None -> Error "sabr.iv returned None (check params / tte)"

(** Non-dividend American-call price. Nonnegative rates reduce to European
    BS; negative rates use a convergence-checked CRR tree. The critical_price
    field is JSON null when no finite exercise boundary is available. *)
let handle_american (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind vol = req_float "vol" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  match American.price_call American.{ spot; strike; tte; vol; rate } with
  | Ok r ->
    Ok
      (`Assoc
         [ "european_price", `Float r.european_price
         ; "american_price", `Float r.american_price
         ; "early_exercise_premium", `Float r.early_exercise_premium
         ; "critical_price", (if Float.is_finite r.critical_price then `Float r.critical_price else `Null)
         ])
  | Error e -> Error (Sexp.to_string_hum (American.sexp_of_error e))

(** Bates (1996) SV-with-jumps price — Heston + lognormal Poisson jumps. params:
    \{spot, strike, v0, kappa, theta, sigma, rho, intensity, jump_mean,
    jump_vol, tte_days?, rate?, is_put?\}. intensity=0 collapses to Heston (a
    closed-form limit the parity test checks). No Python twin. *)
let handle_bates (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind v0 = req_float "v0" json in
  let%bind kappa = req_float "kappa" json in
  let%bind theta = req_float "theta" json in
  let%bind sigma = req_float "sigma" json in
  let%bind rho = req_float "rho" json in
  let%bind intensity = req_float "intensity" json in
  let%bind jump_mean = req_float "jump_mean" json in
  let%bind jump_vol = req_float "jump_vol" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let option_type = if opt_bool "is_put" ~default:false json then Put else Call in
  let p : Bates.params =
    { heston = { v0; kappa; theta; sigma; rho }
    ; jump = { intensity; mean = jump_mean; vol_jump = jump_vol }
    }
  in
  match Bates.price p ~spot ~strike ~tte ~rate ~option_type with
  | Some price -> Ok (`Assoc [ "price", `Float price ])
  | None -> Error "bates.price returned None (check params / tte)"

(** Rough Heston (fractional-volatility) price via the fractional Riccati /
    Adams solver. params: \{spot, strike, v0, kappa, theta, sigma, rho, h,
    tte_days?, rate?, is_put?, n_steps?\}. h is the Hurst exponent (0 < h < 0.5);
    h→0.5 approaches classical Heston (a limit the parity test checks, at the
    Adams-discretization tolerance). No Python twin. *)
let handle_rough_heston (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot = req_float "spot" json in
  let%bind strike = req_float "strike" json in
  let%bind v0 = req_float "v0" json in
  let%bind kappa = req_float "kappa" json in
  let%bind theta = req_float "theta" json in
  let%bind sigma = req_float "sigma" json in
  let%bind rho = req_float "rho" json in
  let%bind h = req_float "h" json in
  let tte = opt_float "tte_days" ~default:30.0 json /. 365.0 in
  let rate = opt_float "rate" ~default:0.05 json in
  let n_steps = Int.of_float (opt_float "n_steps" ~default:200.0 json) in
  let option_type = if opt_bool "is_put" ~default:false json then Put else Call in
  match
    Rough_heston.price Rough_heston.{ v0; kappa; theta; sigma; rho; h } ~spot ~strike ~tte ~rate
      ~option_type ~n_steps ()
  with
  | Some price -> Ok (`Assoc [ "price", `Float price ])
  | None -> Error "rough_heston.price returned None (check params / tte)"

(** Perpetual funding (Deribit premium-with-dampener). params: \{mark_cents,
    index_cents, damp?, interest_8h?, cap?, notional_cents?, hold_hours?, is_long?\}.
    Returns \{funding_8h\}, plus \{expected_funding_cents\} when notional_cents is
    given (positive funding => longs pay). Pure (T2a). *)
let handle_perp_funding (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind mark_cents = req_float "mark_cents" json in
  let%bind index_cents = req_float "index_cents" json in
  let damp = opt_float "damp" ~default:0.0005 json in
  let interest_8h = opt_float "interest_8h" ~default:0.0 json in
  let cap = opt_float "cap" ~default:0.05 json in
  match
    Perp_math.deribit_funding_8h ~mark_cents:(Int.of_float mark_cents)
      ~index_cents:(Int.of_float index_cents) ~damp ~interest_8h ~cap
  with
  | None -> Error "perp.funding: index_cents must be non-zero"
  | Some funding_8h ->
    let extra =
      match Yojson.Safe.Util.member "notional_cents" json with
      | `Null -> []
      | _ ->
        let notional_cents = Int.of_float (opt_float "notional_cents" ~default:0.0 json) in
        let hold_hours = opt_float "hold_hours" ~default:8.0 json in
        let is_long = opt_bool "is_long" ~default:true json in
        [ ( "expected_funding_cents"
          , `Int (Perp_math.funding_pnl_cents ~funding_8h ~notional_cents ~hold_hours ~is_long) )
        ]
    in
    Ok (`Assoc (("funding_8h", `Float funding_8h) :: extra))

(** Perpetual liquidation assessment. params: \{entry_cents, mark_cents, lev,
    settlement?, is_long?, mm_base?, size_increment?, pos_coin?, taker_fee_rate?\}.
    Returns \{settlement, mmr_eff, liq_cents, bankruptcy_cents, liq_distance_pct\}
    (liq/bankruptcy/distance null when leverage is singular for the side, e.g.
    inverse short at L<=1 — caller must then source the exchange value). Pure (T2a);
    the gate thresholds live in T2b. *)
let handle_perp_liq_assess (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind entry_cents = req_float "entry_cents" json in
  let%bind mark_cents = req_float "mark_cents" json in
  let%bind lev = req_float "lev" json in
  let settlement =
    match Yojson.Safe.Util.member "settlement" json with
    | `String s -> Perp_math.settlement_of_string s
    | _ -> Perp_math.Linear
  in
  let is_long = opt_bool "is_long" ~default:true json in
  let mm_base = opt_float "mm_base" ~default:0.005 json in
  let size_increment = opt_float "size_increment" ~default:0.0 json in
  let pos_coin = opt_float "pos_coin" ~default:0.0 json in
  let taker_fee = opt_float "taker_fee_rate" ~default:0.0 json in
  let entry_c = Int.of_float entry_cents in
  let mark_c = Int.of_float mark_cents in
  let mmr_eff = Perp_math.mm_rate ~mm_base ~size_increment ~pos_coin +. taker_fee in
  let liq = Perp_math.liq_price_cents ~settlement ~entry_cents:entry_c ~lev ~mmr_eff ~is_long in
  let bank = Perp_math.bankruptcy_cents ~settlement ~entry_cents:entry_c ~lev ~is_long in
  let int_or_null = function
    | Some i -> `Int i
    | None -> `Null
  in
  let dist =
    match liq with
    | Some l -> `Float (Perp_math.liq_distance_pct ~mark_cents:mark_c ~liq_cents:l)
    | None -> `Null
  in
  Ok
    (`Assoc
       [ "settlement", `String (Perp_math.settlement_to_string settlement)
       ; "mmr_eff", `Float mmr_eff
       ; "liq_cents", int_or_null liq
       ; "bankruptcy_cents", int_or_null bank
       ; "liq_distance_pct", dist
       ])

(** Futures roll yield / carry between a near and a far maturity. params:
    \{near_cents, far_cents, near_days, far_days\}. Term-structure math OCaml owns;
    Python keeps the TSMOM/beta alpha model (futures-into-ocaml.md). *)
let handle_futures_carry (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind near_cents = req_float "near_cents" json in
  let%bind far_cents = req_float "far_cents" json in
  let%bind near_days = req_float "near_days" json in
  let%bind far_days = req_float "far_days" json in
  let near_cents = Int.of_float near_cents in
  let far_cents = Int.of_float far_cents in
  let near_days = Int.of_float near_days in
  let far_days = Int.of_float far_days in
  match Futures_curve.roll_yield_ann ~near_cents ~far_cents ~near_days ~far_days with
  | None -> Error "futures.carry: degenerate inputs (need far_days>near_days, prices>0)"
  | Some roll_yield_ann ->
    let regime = Futures_curve.regime_of ~near_cents ~far_cents in
    Ok
      (`Assoc
         [ "roll_yield_ann", `Float roll_yield_ann
         ; "regime", `String (Futures_curve.regime_to_string regime)
         ])

(** Calendar-spread cost-of-carry fair value. params: \{spot_cents, r_bps?, q_bps?,
    t1_days, t2_days\} with t1 < t2. Rates in basis points; days are calendar days.
    Returns \{fair_cents, slope\}. NB the flat-q discrete-dividend caveat documented
    in {!Calendar_spread}. *)
let handle_futures_spread_fairvalue (json : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  let open Result.Let_syntax in
  let%bind spot_cents = req_float "spot_cents" json in
  let%bind t1_days = req_float "t1_days" json in
  let%bind t2_days = req_float "t2_days" json in
  let r_bps = opt_float "r_bps" ~default:0.0 json in
  let q_bps = opt_float "q_bps" ~default:0.0 json in
  let spot_cents = Int.of_float spot_cents in
  let rate = r_bps /. 10000.0 in
  let div_yield = q_bps /. 10000.0 in
  let t1_years = t1_days /. 365.0 in
  let t2_years = t2_days /. 365.0 in
  match Calendar_spread.spread_fair_cents ~spot_cents ~rate ~div_yield ~t1_years ~t2_years with
  | None ->
    Error "futures.spread_fairvalue: degenerate inputs (need t2_days>t1_days, spot_cents>0)"
  | Some fair_cents ->
    let slope = Calendar_spread.slope ~rate ~div_yield ~t1_years ~t2_years in
    Ok (`Assoc [ "fair_cents", `Int fair_cents; "slope", `Float slope ])

(** Dispatch one request by method name. Unknown methods are a clean error,
    never an exception. *)
let dispatch (meth : string) (params : Yojson.Safe.t) : (Yojson.Safe.t, string) result =
  match meth with
  | "ping" -> handle_ping params
  | "nn.forward" -> handle_nn_forward params
  | "price.bs" -> handle_price params
  | "iv.bs" -> handle_iv params
  | "price.heston" -> handle_heston params
  | "iv.heston" -> handle_iv_heston params
  | "price.sabr" -> handle_sabr_price params
  | "iv.sabr" -> handle_sabr_iv params
  | "svi.total_variance" -> handle_svi_total_variance params
  | "svi.iv" -> handle_svi_iv params
  | "price.american" -> handle_american params
  | "price.bates" -> handle_bates params
  | "price.rough_heston" -> handle_rough_heston params
  | "perp.funding" -> handle_perp_funding params
  | "perp.liq_assess" -> handle_perp_liq_assess params
  | "futures.carry" -> handle_futures_carry params
  | "futures.spread_fairvalue" -> handle_futures_spread_fairvalue params
  | other -> Error (sprintf "unknown method: %s" other)
