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

(** SVI implied vol iv = sqrt(max(0,w) / tte). Twin of
    crypto/vol_surface.py:VolSurfaceFitter.interpolate_vol. [tte_years] is in
    YEARS (SVI works in year-fraction directly, unlike the BS handlers' days).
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
  | None -> Error "svi.iv: tte must be > 0"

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

(** Barone-Adesi-Whaley American-call price (the early-close model crypto uses
    for prediction-market contracts). OCaml port of crypto/american_pricer.py,
    validated cross-language at ~1e-9. params: \{spot, strike, vol, tte_days?,
    rate?\}. Returns european_price / american_price / early_exercise_premium /
    critical_price. Call-only. *)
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
         ; "critical_price", `Float r.critical_price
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
  | other -> Error (sprintf "unknown method: %s" other)
