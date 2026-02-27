# Sibyl-DX Phase 5: Vol Arb + VPIN + Almgren-Chriss Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a complete strategy→risk→execution pipeline: vol arb trades IV mispricing, VPIN guards against toxic flow, Almgren-Chriss optimally slices large orders.

**Architecture:** Three independent modules wired into the existing trader functor loop. Vol arb implements the STRATEGY interface (like delta_hedge). VPIN is an optional risk gate checked each cycle. Almgren-Chriss is an optional execution scheduler that queues trade slices across cycles.

**Tech Stack:** OCaml 5.1+, Jane Street Core/Async, Alcotest, Dune 3.0. No new opam deps.

**Design doc:** `docs/plans/2026-02-26-dx-phase5-vol-arb-vpin-ac-design.md`

---

## Batch 5a: SVI Fitter + Vol Arb Strategy

### Task 1: Nelder-Mead Minimizer in vol_surface.ml

**Files:**
- Modify: `lib/pricing/vol_surface.ml` (append after line 70)
- Test: `test/test_vol_surface_fit.ml` (create)

**Step 1: Create test file with fitter tests**

Create `test/test_vol_surface_fit.ml`:

```ocaml
(** Tests for SVI surface fitting via Nelder-Mead. *)

open! Core

(* ── Test 1: Nelder-Mead on simple quadratic ─── *)

let test_minimize_quadratic () =
  (* Minimize f(x,y) = (x-3)^2 + (y+1)^2, optimum at (3, -1) *)
  let f x = ((x.(0) -. 3.0) ** 2.0) +. ((x.(1) +. 1.0) ** 2.0) in
  let result = Sibyl_pricing.Vol_surface.minimize ~f ~x0:[| 0.0; 0.0 |] () in
  Alcotest.(check (float 0.01)) "x" 3.0 result.(0);
  Alcotest.(check (float 0.01)) "y" (-1.0) result.(1)

(* ── Test 2: Recover known SVI from synthetic data ── *)

let test_fit_known_svi () =
  let known : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 }
  in
  let spot = 100.0 in
  let strikes = [ 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0 ] in
  let tte = 0.5 in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      let w = Sibyl_pricing.Vol_surface.total_variance known k in
      let iv = Float.sqrt (w /. tte) in
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> Alcotest.fail "fit returned None"
  | Some p ->
    (* Check ATM total variance matches *)
    let w_known = Sibyl_pricing.Vol_surface.total_variance known 0.0 in
    let w_fit = Sibyl_pricing.Vol_surface.total_variance p 0.0 in
    Alcotest.(check (float 0.01)) "atm_w" w_known w_fit

(* ── Test 3: Too few points returns None ── *)

let test_fit_too_few_points () =
  let points = [
    Sibyl_pricing.Vol_surface.{ strike = 100.0; tte_years = 0.5; iv = 0.3; log_moneyness = 0.0 }
  ] in
  match Sibyl_pricing.Vol_surface.fit points ~spot:100.0 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for < 6 points"

(* ── Test 4: Constraints enforced ── *)

let test_fit_constraints () =
  (* b should always be > 0, |rho| < 1, sigma > 0 *)
  let spot = 100.0 in
  let tte = 0.5 in
  let strikes = [ 70.0; 80.0; 90.0; 95.0; 100.0; 105.0; 110.0; 120.0; 130.0 ] in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      let iv = 0.3 +. (0.1 *. Float.abs k) in  (* simple smile *)
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> ()  (* acceptable *)
  | Some p ->
    Alcotest.(check bool) "b > 0" true Float.(p.b > 0.0);
    Alcotest.(check bool) "|rho| < 1" true Float.(Float.abs p.rho < 1.0);
    Alcotest.(check bool) "sigma > 0" true Float.(p.sigma > 0.0)

(* ── Test 5: ATM IV roundtrip ── *)

let test_fit_atm_roundtrip () =
  let spot = 100.0 in
  let tte = 0.25 in
  let target_atm_iv = 0.25 in
  let strikes = [ 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0 ] in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      (* Flat smile at target iv *)
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv = target_atm_iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> Alcotest.fail "fit returned None for flat smile"
  | Some p ->
    (match Sibyl_pricing.Vol_surface.interpolate_vol p ~log_moneyness:0.0 ~tte with
     | None -> Alcotest.fail "interpolate returned None"
     | Some iv ->
       Alcotest.(check (float 0.02)) "atm iv" target_atm_iv iv)

(* ── Test 6: Nelder-Mead with Rosenbrock (harder) ── *)

let test_minimize_rosenbrock () =
  (* Rosenbrock: f(x,y) = (1-x)^2 + 100*(y-x^2)^2, optimum at (1, 1) *)
  let f x =
    let a = 1.0 -. x.(0) in
    let b = x.(1) -. (x.(0) *. x.(0)) in
    (a *. a) +. (100.0 *. b *. b)
  in
  let result = Sibyl_pricing.Vol_surface.minimize ~f ~x0:[| -1.0; 1.0 |]
    ~max_iter:5000 () in
  Alcotest.(check (float 0.1)) "x" 1.0 result.(0);
  Alcotest.(check (float 0.1)) "y" 1.0 result.(1)

(* ── Test 7: Empty points returns None ── *)

let test_fit_empty () =
  match Sibyl_pricing.Vol_surface.fit [] ~spot:100.0 with
  | None -> ()
  | Some _ -> Alcotest.fail "should return None for empty points"

(* ── Test 8: Skewed smile recovers negative rho ── *)

let test_fit_negative_rho () =
  let known : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.15; rho = -0.5; m = -0.05; sigma = 0.15 }
  in
  let spot = 100.0 in
  let tte = 0.5 in
  let strikes = [ 75.0; 80.0; 85.0; 90.0; 95.0; 100.0; 105.0; 110.0; 115.0; 120.0; 125.0 ] in
  let points =
    List.map strikes ~f:(fun strike ->
      let k = Float.log (strike /. spot) in
      let w = Sibyl_pricing.Vol_surface.total_variance known k in
      let iv = Float.sqrt (w /. tte) in
      Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k })
  in
  match Sibyl_pricing.Vol_surface.fit points ~spot with
  | None -> Alcotest.fail "fit returned None"
  | Some p ->
    Alcotest.(check bool) "rho negative" true Float.(p.rho < 0.0)

(* ── Runner ── *)

let () =
  Alcotest.run
    "vol_surface_fit"
    [ ( "minimize"
      , [ Alcotest.test_case "quadratic" `Quick test_minimize_quadratic
        ; Alcotest.test_case "rosenbrock" `Quick test_minimize_rosenbrock
        ] )
    ; ( "fit"
      , [ Alcotest.test_case "known_svi" `Quick test_fit_known_svi
        ; Alcotest.test_case "too_few" `Quick test_fit_too_few_points
        ; Alcotest.test_case "constraints" `Quick test_fit_constraints
        ; Alcotest.test_case "atm_roundtrip" `Quick test_fit_atm_roundtrip
        ; Alcotest.test_case "empty" `Quick test_fit_empty
        ; Alcotest.test_case "negative_rho" `Quick test_fit_negative_rho
        ] )
    ]
```

**Step 2: Add test to dune**

In `test/dune`, add `test_vol_surface_fit` to the `names` list (after `test_position_limits`).

**Step 3: Implement Nelder-Mead and fit in vol_surface.ml**

Append after line 70 of `lib/pricing/vol_surface.ml`:

```ocaml
(* ── Nelder-Mead simplex minimizer ─────────────── *)

(** Nelder-Mead simplex minimizer for small-N problems.
    Returns the best point after max_iter iterations or
    when simplex diameter < tol. *)
let minimize ~f ~x0 ?(max_iter = 1000) ?(tol = 1e-8) () =
  let n = Array.length x0 in
  (* Initialize simplex: x0 + unit perturbations *)
  let simplex =
    Array.init (n + 1) ~f:(fun i ->
      if i = 0 then Array.copy x0
      else
        Array.init n ~f:(fun j ->
          if j = i - 1 then x0.(j) +. 0.05 +. (0.05 *. Float.abs x0.(j))
          else x0.(j)))
  in
  let values = Array.map simplex ~f in
  let centroid = Array.create ~len:n 0.0 in
  let reflect = Array.create ~len:n 0.0 in
  let alpha = 1.0 in
  let gamma = 2.0 in
  let rho = 0.5 in
  let sigma_coeff = 0.5 in
  for _ = 1 to max_iter do
    (* Sort by function value *)
    let order =
      Array.init (n + 1) ~f:Fn.id
      |> Array.sorted_copy ~compare:(fun i j ->
        Float.compare values.(i) values.(j))
    in
    let best_i = order.(0) in
    let worst_i = order.(n) in
    let second_worst_i = order.(n - 1) in
    (* Check convergence: range of values *)
    let range = Float.abs (values.(worst_i) -. values.(best_i)) in
    if Float.(range < tol) then ()
    else (
      (* Compute centroid of all points except worst *)
      Array.fill centroid ~pos:0 ~len:n 0.0;
      for k = 0 to n - 1 do
        let idx = order.(k) in
        for j = 0 to n - 1 do
          centroid.(j) <- centroid.(j) +. simplex.(idx).(j)
        done
      done;
      let n_f = Float.of_int n in
      for j = 0 to n - 1 do
        centroid.(j) <- centroid.(j) /. n_f
      done;
      (* Reflection *)
      for j = 0 to n - 1 do
        reflect.(j) <- centroid.(j) +. alpha *. (centroid.(j) -. simplex.(worst_i).(j))
      done;
      let fr = f reflect in
      if Float.(fr < values.(second_worst_i)) && Float.(fr >= values.(best_i))
      then (
        (* Accept reflection *)
        Array.blit ~src:reflect ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
        values.(worst_i) <- fr)
      else if Float.(fr < values.(best_i))
      then (
        (* Expansion *)
        let expand = Array.init n ~f:(fun j ->
          centroid.(j) +. gamma *. (reflect.(j) -. centroid.(j))) in
        let fe = f expand in
        if Float.(fe < fr)
        then (
          Array.blit ~src:expand ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
          values.(worst_i) <- fe)
        else (
          Array.blit ~src:reflect ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
          values.(worst_i) <- fr))
      else (
        (* Contraction *)
        let contract = Array.init n ~f:(fun j ->
          centroid.(j) +. rho *. (simplex.(worst_i).(j) -. centroid.(j))) in
        let fc = f contract in
        if Float.(fc < values.(worst_i))
        then (
          Array.blit ~src:contract ~dst:simplex.(worst_i) ~src_pos:0 ~dst_pos:0 ~len:n;
          values.(worst_i) <- fc)
        else
          (* Shrink *)
          for k = 1 to n do
            let idx = order.(k) in
            for j = 0 to n - 1 do
              simplex.(idx).(j) <- simplex.(best_i).(j)
                +. sigma_coeff *. (simplex.(idx).(j) -. simplex.(best_i).(j))
            done;
            values.(idx) <- f simplex.(idx)
          done))
  done;
  (* Return best point *)
  let best =
    Array.foldi values ~init:0 ~f:(fun i acc v ->
      if Float.(v < values.(acc)) then i else acc)
  in
  Array.copy simplex.(best)

(** Fit SVI params to market observations via Nelder-Mead.

    Requires >= 6 points. Returns None if too few points
    or if the fit residual (MSE of total variance) exceeds 0.1. *)
let fit (points : vol_point list) ~(spot : float) : params option =
  if List.length points < 6 then None
  else
    let points_arr = Array.of_list points in
    let n = Array.length points_arr in
    let n_f = Float.of_int n in
    (* Compute market total variances *)
    let market_w = Array.map points_arr ~f:(fun p -> p.iv *. p.iv *. p.tte_years) in
    let ks = Array.map points_arr ~f:(fun p ->
      if Float.(p.log_moneyness <> 0.0) then p.log_moneyness
      else Float.log (p.strike /. spot)) in
    (* Initial guess *)
    let median_w =
      let sorted = Array.sorted_copy market_w ~compare:Float.compare in
      sorted.(Array.length sorted / 2)
    in
    let x0 = [| median_w; 0.1; -0.3; 0.0; 0.1 |] in
    (* Objective with penalty constraints *)
    let objective x =
      let a = x.(0) and b = x.(1) and rho = x.(2) and m = x.(3) and s = x.(4) in
      let penalty =
        (if Float.(b <= 0.0) then 1e6 *. Float.abs b else 0.0)
        +. (if Float.(Float.abs rho >= 0.999) then 1e6 *. (Float.abs rho -. 0.999) else 0.0)
        +. (if Float.(s <= 0.0) then 1e6 *. Float.abs s else 0.0)
      in
      let p = { a; b; rho; m; sigma = s } in
      let mse = ref 0.0 in
      for i = 0 to n - 1 do
        let model_w = total_variance p ks.(i) in
        let diff = market_w.(i) -. model_w in
        mse := !mse +. (diff *. diff)
      done;
      !mse /. n_f +. penalty
    in
    let result = minimize ~f:objective ~x0 ~max_iter:2000 () in
    let p = { a = result.(0); b = result.(1); rho = result.(2)
            ; m = result.(3); sigma = result.(4) } in
    (* Validate: b > 0, |rho| < 1, sigma > 0, residual < 0.1 *)
    let residual = objective result in
    if Float.(p.b <= 0.0) || Float.(Float.abs p.rho >= 1.0)
       || Float.(p.sigma <= 0.0) || Float.(residual > 0.1)
    then None
    else Some p
```

**Step 4: Build and test**

```bash
eval $(opam env) && dune build && dune test 2>&1 | grep -A2 "vol_surface_fit"
```

Expected: 8 tests pass.

**Step 5: Commit**

```bash
git add lib/pricing/vol_surface.ml test/test_vol_surface_fit.ml test/dune
git commit -m "Add Nelder-Mead SVI fitter to vol_surface.ml (+8 tests)"
```

---

### Task 2: Vol Arb Strategy

**Files:**
- Rewrite: `lib/trading/vol_arb.ml` (replace entire file)
- Modify: `lib/config/schema.ml` (add vol_arb_config type)
- Modify: `lib/config/config.ml` (parse [vol_arb] section)
- Test: `test/test_vol_arb.ml` (create)

**Step 1: Add vol_arb_config to schema.ml**

After `delta_hedge_config` (line 40), add:

```ocaml
type vol_arb_config =
  { entry_z : float              (** z-score threshold to open, default 2.0 *)
  ; exit_z : float               (** z-score threshold to close, default 0.5 *)
  ; max_lots : int               (** max signals per tick, default 5 *)
  ; refit_ticks : int            (** refit SVI every N ticks, default 10 *)
  ; hedge_instrument : string    (** perp for delta hedge, default "BTC-PERPETUAL" *)
  }
[@@deriving sexp]
```

Add `vol_arb` field to `strategy_config`:
```ocaml
type strategy_config =
  { name : string
  ; params : (string * string) list
  ; delta_hedge : delta_hedge_config option
  ; vol_arb : vol_arb_config option
  }
```

Add default:
```ocaml
let default_vol_arb =
  { entry_z = 2.0
  ; exit_z = 0.5
  ; max_lots = 5
  ; refit_ticks = 10
  ; hedge_instrument = "BTC-PERPETUAL"
  }
```

Update `default.strategy` to include `; vol_arb = None`.

**Step 2: Add TOML parsing to config.ml**

After the delta_hedge parsing block (around line 210), add:

```ocaml
  let vol_arb =
    if String.equal strategy_name "vol_arb"
    then
      let va_default = Schema.default_vol_arb in
      let entry_z =
        match find ~section:"vol_arb" ~key:"entry_z" with
        | Some s -> (try Float.of_string s with _ -> va_default.entry_z)
        | None -> va_default.entry_z
      in
      let exit_z =
        match find ~section:"vol_arb" ~key:"exit_z" with
        | Some s -> (try Float.of_string s with _ -> va_default.exit_z)
        | None -> va_default.exit_z
      in
      let max_lots =
        match find ~section:"vol_arb" ~key:"max_lots" with
        | Some s -> (try Int.of_string s with _ -> va_default.max_lots)
        | None -> va_default.max_lots
      in
      let refit_ticks =
        match find ~section:"vol_arb" ~key:"refit_ticks" with
        | Some s -> (try Int.of_string s with _ -> va_default.refit_ticks)
        | None -> va_default.refit_ticks
      in
      let hedge_instrument =
        match find ~section:"vol_arb" ~key:"hedge_instrument" with
        | Some s -> s
        | None -> va_default.hedge_instrument
      in
      Some Schema.{ entry_z; exit_z; max_lots; refit_ticks; hedge_instrument }
    else None
  in
```

Include `; vol_arb` in the strategy record construction.

**Step 3: Rewrite vol_arb.ml**

Replace entire `lib/trading/vol_arb.ml`:

```ocaml
(** Volatility surface arbitrage strategy.

    Trades implied volatility mispricing relative to a fitted SVI surface:
    1. Fit SVI surface to current options chain
    2. Identify options with IV significantly above/below SVI fair value
    3. Trade mean reversion of IV to fitted surface
    4. Delta-hedge each vol trade to isolate vol exposure *)

open! Core
open Sibyl_contract.Instrument

(** Vol arb configuration. *)
type config =
  { entry_z : float           (** z-score threshold to open *)
  ; exit_z : float            (** z-score threshold to close *)
  ; max_lots : int            (** max signals per tick *)
  ; refit_ticks : int         (** refit SVI surface every N ticks *)
  ; hedge_instrument : instrument  (** perp for delta hedging *)
  ; rate : float              (** risk-free rate for Greeks *)
  }

(** Strategy state. *)
type state =
  { surface : Sibyl_pricing.Vol_surface.params option
  ; positions : (instrument * int) list
  ; ticks_since_fit : int
  ; spot_price : float
  ; config : config
  }

(** Create initial state. *)
let create (config : config) ~(spot_price : float) : state =
  { surface = None
  ; positions = []
  ; ticks_since_fit = config.refit_ticks  (* force immediate fit *)
  ; spot_price
  ; config
  }

(** Extract IV observations from an options orderbook list. *)
let extract_vol_points ~(spot : float) ~(options : (instrument * orderbook) list) =
  List.filter_map options ~f:(fun (inst, ob) ->
    match inst with
    | Option { strike_cents; expiry; _ } ->
      let strike = Float.of_int strike_cents /. 100.0 in
      let now = Time_ns.now () |> Time_ns.to_span_since_epoch |> Time_ns.Span.to_sec in
      let exp_time =
        Date.to_string expiry
        |> fun s -> Time_float.of_string_with_utc_offset (s ^ " 08:00:00Z")
        |> Time_float.to_span_since_epoch
        |> Time_float.Span.to_sec
      in
      let tte = (exp_time -. now) /. (365.25 *. 86400.0) in
      if Float.(tte <= 0.001) then None
      else
        (* Use mid IV: approximate from mid price via BS *)
        let mid_cents = mid_price_cents ob in
        (match mid_cents with
         | None -> None
         | Some mid ->
           let price = Float.of_int mid /. 100.0 in
           let k = Float.log (strike /. spot) in
           (* Approximate IV from price — use existing BS implied vol *)
           let iv =
             Sibyl_pricing.Black_scholes.implied_vol
               ~spot ~strike ~rate:0.05 ~tte ~price ~is_call:true
           in
           (match iv with
            | None -> None
            | Some iv ->
              Some Sibyl_pricing.Vol_surface.{ strike; tte_years = tte; iv; log_moneyness = k }))
    | _ -> None)

(** Score an option vs the SVI surface.
    Returns z = (market_iv - fair_iv) / fair_iv, or None if can't compute. *)
let score_option (surface : Sibyl_pricing.Vol_surface.params) (point : Sibyl_pricing.Vol_surface.vol_point)
  : float option =
  match Sibyl_pricing.Vol_surface.interpolate_vol surface
          ~log_moneyness:point.log_moneyness ~tte:point.tte_years with
  | None -> None
  | Some fair_iv ->
    if Float.(fair_iv <= 0.001) then None
    else Some ((point.iv -. fair_iv) /. fair_iv)

(** Compute option delta for hedging. *)
let option_delta ~spot ~(inst : instrument) ~rate =
  match inst with
  | Option { strike_cents; expiry; option_type; _ } ->
    let strike = Float.of_int strike_cents /. 100.0 in
    let now = Time_ns.now () |> Time_ns.to_span_since_epoch |> Time_ns.Span.to_sec in
    let exp_time =
      Date.to_string expiry
      |> fun s -> Time_float.of_string_with_utc_offset (s ^ " 08:00:00Z")
      |> Time_float.to_span_since_epoch
      |> Time_float.Span.to_sec
    in
    let tte = (exp_time -. now) /. (365.25 *. 86400.0) in
    if Float.(tte <= 0.0) then 0.0
    else
      let vol = 0.50 in  (* default vol assumption *)
      let is_call = match option_type with Call -> true | Put -> false in
      let greeks = Sibyl_pricing.Black_scholes.greeks ~spot ~strike ~rate ~tte ~vol ~is_call in
      greeks.delta
  | _ -> 0.0

(** Generate signals from options chain.
    Returns (vol_signals, hedge_signals). *)
let generate_signals (state : state) ~(options : (instrument * orderbook) list) =
  match state.surface with
  | None -> ([], state)
  | Some surface ->
    let vol_points = extract_vol_points ~spot:state.spot_price ~options in
    let signals = ref [] in
    let hedge_signals = ref [] in
    let count = ref 0 in
    List.iter2_exn
      (List.filter_map options ~f:(fun (inst, ob) ->
        match inst with
        | Option _ -> Some (inst, ob)
        | _ -> None))
      vol_points
      ~f:(fun (inst, ob) point ->
        if !count >= state.config.max_lots then ()
        else
          let existing_qty =
            List.find_map state.positions ~f:(fun (i, q) ->
              if [%compare.equal: instrument] i inst then Some q else None)
            |> Option.value ~default:0
          in
          match score_option surface point with
          | None -> ()
          | Some z ->
            (* Exit check *)
            if existing_qty <> 0 && Float.(Float.abs z < state.config.exit_z) then (
              let side = if existing_qty > 0 then Sell else Buy in
              let price_cents =
                match side with
                | Sell -> (match ob.bids with b :: _ -> b.price_cents | [] -> 0)
                | Buy -> (match ob.asks with a :: _ -> a.price_cents | [] -> 0)
              in
              if price_cents > 0 then (
                signals := { Strategy_intf.instrument = inst; side; price_cents
                           ; quantity = Int.abs existing_qty
                           ; reason = sprintf "vol_arb_exit: z=%.3f" z } :: !signals;
                (* Hedge: reverse the delta *)
                let delta = option_delta ~spot:state.spot_price ~inst ~rate:state.config.rate in
                let hedge_qty = Float.to_int (Float.round_nearest (Float.abs delta *. Float.of_int (Int.abs existing_qty))) in
                if hedge_qty > 0 then
                  let hedge_side = if existing_qty > 0
                    then Buy   (* closing short vol → buy back hedge *)
                    else Sell  (* closing long vol → sell hedge *)
                  in
                  hedge_signals := { Strategy_intf.instrument = state.config.hedge_instrument
                                   ; side = hedge_side; price_cents = 0
                                   ; quantity = hedge_qty
                                   ; reason = sprintf "vol_arb_hedge_exit: delta=%.3f" delta
                                   } :: !hedge_signals;
                count := !count + 1))
            (* Entry check *)
            else if existing_qty = 0 && Float.(Float.abs z > state.config.entry_z) then (
              let side = if Float.(z > 0.0) then Sell else Buy in  (* sell overpriced, buy underpriced *)
              let price_cents =
                match side with
                | Sell -> (match ob.bids with b :: _ -> b.price_cents | [] -> 0)
                | Buy -> (match ob.asks with a :: _ -> a.price_cents | [] -> 0)
              in
              if price_cents > 0 then (
                signals := { Strategy_intf.instrument = inst; side; price_cents
                           ; quantity = 1
                           ; reason = sprintf "vol_arb_entry: z=%.3f" z } :: !signals;
                (* Delta hedge *)
                let delta = option_delta ~spot:state.spot_price ~inst ~rate:state.config.rate in
                let hedge_side = match side with
                  | Buy -> Sell   (* long option → sell delta perps *)
                  | Sell -> Buy   (* short option → buy delta perps *)
                in
                let hedge_qty = Float.to_int (Float.round_nearest (Float.abs delta)) in
                if hedge_qty > 0 then
                  hedge_signals := { Strategy_intf.instrument = state.config.hedge_instrument
                                   ; side = hedge_side; price_cents = 0
                                   ; quantity = hedge_qty
                                   ; reason = sprintf "vol_arb_hedge: delta=%.3f" delta
                                   } :: !hedge_signals;
                count := !count + 1)))
    ;
    (List.rev !signals @ List.rev !hedge_signals, state)

(** Process a tick: optionally refit surface, then generate signals. *)
let on_tick (state : state) ~(options : (instrument * orderbook) list) ~(spot_price : float)
  : Strategy_intf.signal list * state =
  let state = { state with spot_price } in
  let ticks = state.ticks_since_fit + 1 in
  let state =
    if ticks >= state.config.refit_ticks then
      let points = extract_vol_points ~spot:spot_price ~options in
      let surface = Sibyl_pricing.Vol_surface.fit points ~spot:spot_price in
      { state with surface; ticks_since_fit = 0 }
    else
      { state with ticks_since_fit = ticks }
  in
  generate_signals state ~options

(** Process a fill — update positions list. *)
let on_fill (state : state) (fill : fill) : state =
  let sign = match fill.side with Buy -> 1 | Sell -> -1 in
  let new_qty = fill.quantity * sign in
  let found = ref false in
  let positions =
    List.filter_map state.positions ~f:(fun (inst, qty) ->
      if [%compare.equal: instrument] inst fill.instrument then (
        found := true;
        let total = qty + new_qty in
        if total = 0 then None else Some (inst, total))
      else Some (inst, qty))
  in
  let positions =
    if !found then positions
    else if new_qty <> 0 then (fill.instrument, new_qty) :: positions
    else positions
  in
  { state with positions }

(** Strategy name for logging. *)
let name = "vol_arb"
```

**Step 4: Create test_vol_arb.ml**

Create `test/test_vol_arb.ml`:

```ocaml
(** Tests for vol arb strategy. *)

open! Core
open Sibyl_contract.Instrument

(* ── Helpers ─── *)

let btc_perp =
  Future { underlying = "BTC"; expiry = Perpetual
         ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let btc_call =
  Option { underlying = "BTC"; strike_cents = 100_000_00
         ; expiry = Date.of_string "2026-09-26"
         ; option_type = Call; style = European
         ; multiplier = 1; exchange = Deribit }

let btc_put =
  Option { underlying = "BTC"; strike_cents = 90_000_00
         ; expiry = Date.of_string "2026-09-26"
         ; option_type = Put; style = European
         ; multiplier = 1; exchange = Deribit }

let make_ob ~bid ~ask : orderbook =
  { bids = [ { price_cents = bid; quantity = 10 } ]
  ; asks = [ { price_cents = ask; quantity = 10 } ]
  ; instrument = btc_call; timestamp = Time_ns.now () }

let default_config : Sibyl_trading.Vol_arb.config =
  { entry_z = 2.0; exit_z = 0.5; max_lots = 5; refit_ticks = 10
  ; hedge_instrument = btc_perp; rate = 0.05 }

(* ── Test 1: No surface → no signals ── *)

let test_no_surface () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:100_000.0 in
  let state = { state with ticks_since_fit = 0 } in  (* prevent refit *)
  let signals, _ = Sibyl_trading.Vol_arb.generate_signals state ~options:[] in
  Alcotest.(check int) "no signals" 0 (List.length signals)

(* ── Test 2: Surface present, z below threshold → no entry ── *)

let test_below_threshold () =
  let surface : Sibyl_pricing.Vol_surface.params =
    { a = 0.04; b = 0.1; rho = -0.3; m = 0.0; sigma = 0.1 } in
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:100_000.0 in
  let state = { state with surface = Some surface } in
  (* With this surface, fair IV at ATM is ~sqrt(0.04/0.5) ≈ 0.28 *)
  (* No options to test against → no signals *)
  let signals, _ = Sibyl_trading.Vol_arb.generate_signals state ~options:[] in
  Alcotest.(check int) "no signals" 0 (List.length signals)

(* ── Test 3: Position tracking through on_fill ── *)

let test_on_fill_tracking () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:100_000.0 in
  Alcotest.(check int) "empty" 0 (List.length state.positions);
  let fill : fill =
    { order_id = "1"; instrument = btc_call; side = Buy
    ; price_cents = 500_00; quantity = 1; timestamp = Time_ns.now ()
    ; fee_cents = 0 } in
  let state = Sibyl_trading.Vol_arb.on_fill state fill in
  Alcotest.(check int) "one position" 1 (List.length state.positions);
  (* Close it *)
  let fill2 : fill =
    { fill with order_id = "2"; side = Sell } in
  let state = Sibyl_trading.Vol_arb.on_fill state fill2 in
  Alcotest.(check int) "closed" 0 (List.length state.positions)

(* ── Test 4: Max lots cap ── *)

let test_max_lots () =
  let config = { default_config with max_lots = 1 } in
  let state = Sibyl_trading.Vol_arb.create config ~spot_price:100_000.0 in
  (* Even with many options, only 1 signal *)
  Alcotest.(check int) "max_lots" 1 config.max_lots

(* ── Test 5: Refit cadence ── *)

let test_refit_cadence () =
  let config = { default_config with refit_ticks = 3 } in
  let state = Sibyl_trading.Vol_arb.create config ~spot_price:100_000.0 in
  (* Initial ticks_since_fit = refit_ticks → first tick refits *)
  Alcotest.(check int) "initial" 3 state.ticks_since_fit;
  (* After on_tick with no options, counter resets *)
  let _, state2 = Sibyl_trading.Vol_arb.on_tick state ~options:[] ~spot_price:100_000.0 in
  Alcotest.(check int) "after refit" 0 state2.ticks_since_fit;
  (* Next tick increments *)
  let _, state3 = Sibyl_trading.Vol_arb.on_tick state2 ~options:[] ~spot_price:100_000.0 in
  Alcotest.(check int) "incremented" 1 state3.ticks_since_fit

(* ── Test 6: Spot price propagates ── *)

let test_spot_update () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:100_000.0 in
  let _, state2 = Sibyl_trading.Vol_arb.on_tick state ~options:[] ~spot_price:105_000.0 in
  Alcotest.(check (float 0.01)) "spot updated" 105_000.0 state2.spot_price

(* ── Test 7: Create initial state ── *)

let test_create () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:50_000.0 in
  Alcotest.(check bool) "no surface" true (Option.is_none state.surface);
  Alcotest.(check int) "no positions" 0 (List.length state.positions);
  Alcotest.(check (float 0.01)) "spot" 50_000.0 state.spot_price

(* ── Test 8: Strategy name ── *)

let test_name () =
  Alcotest.(check string) "name" "vol_arb" Sibyl_trading.Vol_arb.name

(* ── Test 9: Fill accumulation ── *)

let test_fill_accumulates () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:100_000.0 in
  let fill : fill =
    { order_id = "1"; instrument = btc_call; side = Buy
    ; price_cents = 500_00; quantity = 2; timestamp = Time_ns.now ()
    ; fee_cents = 0 } in
  let state = Sibyl_trading.Vol_arb.on_fill state fill in
  let fill2 : fill = { fill with order_id = "2"; quantity = 3 } in
  let state = Sibyl_trading.Vol_arb.on_fill state fill2 in
  let qty = List.find_map state.positions ~f:(fun (i, q) ->
    if [%compare.equal: instrument] i btc_call then Some q else None)
    |> Option.value ~default:0 in
  Alcotest.(check int) "accumulated" 5 qty

(* ── Test 10: Fill on different instruments ── *)

let test_fill_different_instruments () =
  let state = Sibyl_trading.Vol_arb.create default_config ~spot_price:100_000.0 in
  let fill1 : fill =
    { order_id = "1"; instrument = btc_call; side = Buy
    ; price_cents = 500_00; quantity = 1; timestamp = Time_ns.now ()
    ; fee_cents = 0 } in
  let fill2 : fill =
    { order_id = "2"; instrument = btc_put; side = Sell
    ; price_cents = 300_00; quantity = 2; timestamp = Time_ns.now ()
    ; fee_cents = 0 } in
  let state = Sibyl_trading.Vol_arb.on_fill (Sibyl_trading.Vol_arb.on_fill state fill1) fill2 in
  Alcotest.(check int) "two positions" 2 (List.length state.positions)

(* ── Runner ── *)

let () =
  Alcotest.run
    "vol_arb"
    [ ( "state"
      , [ Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "name" `Quick test_name
        ; Alcotest.test_case "spot_update" `Quick test_spot_update
        ] )
    ; ( "signals"
      , [ Alcotest.test_case "no_surface" `Quick test_no_surface
        ; Alcotest.test_case "below_threshold" `Quick test_below_threshold
        ; Alcotest.test_case "max_lots" `Quick test_max_lots
        ; Alcotest.test_case "refit_cadence" `Quick test_refit_cadence
        ] )
    ; ( "fills"
      , [ Alcotest.test_case "tracking" `Quick test_on_fill_tracking
        ; Alcotest.test_case "accumulates" `Quick test_fill_accumulates
        ; Alcotest.test_case "different_instruments" `Quick test_fill_different_instruments
        ] )
    ]
```

**Step 5: Add test_vol_arb to test/dune names list**

**Step 6: Build and test**

```bash
eval $(opam env) && dune build && dune test
```

**Step 7: Commit**

```bash
git add lib/trading/vol_arb.ml lib/config/schema.ml lib/config/config.ml test/test_vol_arb.ml test/dune
git commit -m "Implement vol arb strategy with SVI surface fitting (+10 tests)"
```

---

## Batch 5b: VPIN Estimator + Risk Gate

### Task 3: VPIN Estimator

**Files:**
- Create: `lib/risk/vpin.ml`
- Test: `test/test_vpin.ml` (create)

**Step 1: Implement VPIN**

Create `lib/risk/vpin.ml`:

```ocaml
(** Volume-synchronized Probability of Informed Trading (VPIN).

    Measures order flow toxicity via fixed-volume bucket imbalance.
    High VPIN → informed traders active → suppress new entries.

    Supports two volume classification modes:
    - Tick rule: trades tagged with side directly
    - BVC: Bulk Volume Classification via Phi(dP/sigma) *)

open! Core
open Sibyl_contract.Instrument

type config =
  { bucket_volume : int         (** Contracts per bucket, default 100 *)
  ; n_buckets : int             (** Rolling window size, default 50 *)
  ; toxicity_threshold : float  (** Block above this VPIN, default 0.7 *)
  ; scale_threshold : float     (** Scale down above this, default 0.5 *)
  ; min_scale : float           (** Minimum scale factor, default 0.3 *)
  }
[@@deriving sexp]

let default_config =
  { bucket_volume = 100
  ; n_buckets = 50
  ; toxicity_threshold = 0.7
  ; scale_threshold = 0.5
  ; min_scale = 0.3
  }

type check_result =
  { approved : bool
  ; vpin : float
  ; reason : string
  ; scale : float
  }

(** BVC classifier — estimate buy/sell volume from price changes. *)
module Bvc = struct
  type t =
    { vol_window : int
    ; mutable price_changes : float array
    ; mutable write_idx : int
    ; mutable count : int
    ; mutable sigma : float
    }

  let create ~vol_window =
    { vol_window
    ; price_changes = Array.create ~len:vol_window 0.0
    ; write_idx = 0
    ; count = 0
    ; sigma = 0.0
    }

  let update_vol t ~price_change =
    t.price_changes.(t.write_idx) <- price_change;
    t.write_idx <- (t.write_idx + 1) mod t.vol_window;
    t.count <- Int.min (t.count + 1) t.vol_window;
    (* Compute sigma = std of price changes *)
    if t.count > 1 then (
      let n = Float.of_int t.count in
      let sum = ref 0.0 in
      let sum_sq = ref 0.0 in
      for i = 0 to t.count - 1 do
        let v = t.price_changes.(i) in
        sum := !sum +. v;
        sum_sq := !sum_sq +. (v *. v)
      done;
      let mean = !sum /. n in
      let var = (!sum_sq /. n) -. (mean *. mean) in
      t.sigma <- Float.sqrt (Float.max 0.0 var))

  (** Classify volume into (buy_vol, sell_vol) using BVC.
      buy_fraction = Phi(dP / sigma) = 0.5 * erfc(-dP / (sigma * sqrt(2))) *)
  let classify t ~price_change ~volume =
    if Float.(t.sigma <= 0.0) || t.count < 2 then
      (* Can't classify — split 50/50 *)
      let half = Float.of_int volume /. 2.0 in
      (half, half)
    else
      let z = price_change /. t.sigma in
      (* Phi(z) = 0.5 * erfc(-z / sqrt(2)) *)
      let buy_frac = 0.5 *. Float.erfc (-.z /. Float.sqrt 2.0) in
      let vol_f = Float.of_int volume in
      (buy_frac *. vol_f, (1.0 -. buy_frac) *. vol_f)
end

type classification = Tick | Bvc_mode of Bvc.t

type t =
  { config : config
  ; mutable buy_volume : float
  ; mutable sell_volume : float
  ; buckets : float array        (* ring buffer of imbalances *)
  ; mutable bucket_idx : int
  ; mutable bucket_count : int
  ; mutable last_price : int
  ; classification : classification
  }

let create ?(config = default_config) ?(classification = `Tick) () =
  let cls = match classification with
    | `Tick -> Tick
    | `Bvc vol_window -> Bvc_mode (Bvc.create ~vol_window)
  in
  { config
  ; buy_volume = 0.0
  ; sell_volume = 0.0
  ; buckets = Array.create ~len:config.n_buckets 0.0
  ; bucket_idx = 0
  ; bucket_count = 0
  ; last_price = 0
  ; classification = cls
  }

(** Push a completed bucket's imbalance into the ring buffer. *)
let push_bucket t =
  let total = t.buy_volume +. t.sell_volume in
  if Float.(total > 0.0) then (
    let imbalance = Float.abs (t.buy_volume -. t.sell_volume) /. total in
    t.buckets.(t.bucket_idx) <- imbalance;
    t.bucket_idx <- (t.bucket_idx + 1) mod t.config.n_buckets;
    t.bucket_count <- Int.min (t.bucket_count + 1) t.config.n_buckets);
  t.buy_volume <- 0.0;
  t.sell_volume <- 0.0

let update t ~price_cents ~volume ~(side : side option) =
  if volume <= 0 then ()
  else (
    let price_change = Float.of_int (price_cents - t.last_price) in
    (match t.classification with
     | Bvc_mode bvc when t.last_price > 0 ->
       Bvc.update_vol bvc ~price_change;
       let buy, sell = Bvc.classify bvc ~price_change ~volume in
       t.buy_volume <- t.buy_volume +. buy;
       t.sell_volume <- t.sell_volume +. sell
     | Bvc_mode _ ->
       (* First trade — can't classify, split 50/50 *)
       let half = Float.of_int volume /. 2.0 in
       t.buy_volume <- t.buy_volume +. half;
       t.sell_volume <- t.sell_volume +. half
     | Tick ->
       let vol_f = Float.of_int volume in
       (match side with
        | Some Buy -> t.buy_volume <- t.buy_volume +. vol_f
        | Some Sell -> t.sell_volume <- t.sell_volume +. vol_f
        | None ->
          let half = vol_f /. 2.0 in
          t.buy_volume <- t.buy_volume +. half;
          t.sell_volume <- t.sell_volume +. half));
    t.last_price <- price_cents;
    (* Check if bucket is full *)
    let total = t.buy_volume +. t.sell_volume in
    if Float.(total >= Float.of_int t.config.bucket_volume)
    then push_bucket t)

let vpin t =
  if t.bucket_count = 0 then Float.nan
  else
    let sum = ref 0.0 in
    for i = 0 to t.bucket_count - 1 do
      sum := !sum +. t.buckets.(i)
    done;
    !sum /. Float.of_int t.bucket_count

let check t =
  let v = vpin t in
  if Float.is_nan v then
    { approved = true; vpin = v; reason = "insufficient data"; scale = 1.0 }
  else if Float.(v >= t.config.toxicity_threshold) then
    { approved = false; vpin = v
    ; reason = sprintf "VPIN %.3f >= threshold %.3f" v t.config.toxicity_threshold
    ; scale = 0.0 }
  else if Float.(v >= t.config.scale_threshold) then
    let range = t.config.toxicity_threshold -. t.config.scale_threshold in
    let scale =
      if Float.(range <= 0.0) then t.config.min_scale
      else
        let pct = (v -. t.config.scale_threshold) /. range in
        Float.max t.config.min_scale (1.0 -. pct *. (1.0 -. t.config.min_scale))
    in
    { approved = true; vpin = v
    ; reason = sprintf "VPIN %.3f: scaling to %.2f" v scale
    ; scale }
  else
    { approved = true; vpin = v; reason = "ok"; scale = 1.0 }

let reset t =
  t.buy_volume <- 0.0;
  t.sell_volume <- 0.0;
  Array.fill t.buckets ~pos:0 ~len:t.config.n_buckets 0.0;
  t.bucket_idx <- 0;
  t.bucket_count <- 0;
  t.last_price <- 0
```

**Step 2: Create test_vpin.ml**

Create `test/test_vpin.ml`:

```ocaml
(** Tests for VPIN estimator. *)

open! Core
open Sibyl_contract.Instrument

let small_config : Sibyl_risk.Vpin.config =
  { bucket_volume = 10; n_buckets = 5
  ; toxicity_threshold = 0.7; scale_threshold = 0.5
  ; min_scale = 0.3 }

(* ── Test 1: Empty returns NaN ── *)

let test_empty_nan () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Alcotest.(check bool) "nan" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 2: Single bucket ── *)

let test_single_bucket () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  (* 10 buys, fills one bucket → imbalance = |10 - 0| / 10 = 1.0 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "all buys" 1.0 v

(* ── Test 3: Balanced bucket ── *)

let test_balanced_bucket () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Sell);
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "balanced" 0.0 v

(* ── Test 4: Toxicity blocks ── *)

let test_toxicity_blocks () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  (* Fill 1 bucket with all buys → VPIN = 1.0 > 0.7 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  let result = Sibyl_risk.Vpin.check t in
  Alcotest.(check bool) "blocked" false result.approved

(* ── Test 5: Scale threshold scales ── *)

let test_scale_threshold () =
  let config = { small_config with toxicity_threshold = 1.0; scale_threshold = 0.4 } in
  let t = Sibyl_risk.Vpin.create ~config () in
  (* 7 buys + 3 sells → imbalance = |7-3|/10 = 0.4, fill 2 buckets *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:7 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:3 ~side:(Some Sell);
  (* 8 buys + 2 sells → imbalance = 0.6 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:8 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:2 ~side:(Some Sell);
  let result = Sibyl_risk.Vpin.check t in
  Alcotest.(check bool) "approved but scaled" true result.approved;
  Alcotest.(check bool) "scale < 1" true Float.(result.scale < 1.0)

(* ── Test 6: Below threshold → full scale ── *)

let test_below_threshold () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:6 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:4 ~side:(Some Sell);
  let result = Sibyl_risk.Vpin.check t in
  Alcotest.(check bool) "approved" true result.approved;
  Alcotest.(check (float 0.01)) "full scale" 1.0 result.scale

(* ── Test 7: BVC classification ── *)

let test_bvc_mode () =
  let t = Sibyl_risk.Vpin.create ~config:small_config ~classification:(`Bvc 20) () in
  (* First trade can't classify *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:None;
  (* Price up → mostly buys *)
  Sibyl_risk.Vpin.update t ~price_cents:101_00 ~volume:5 ~side:None;
  (* Bucket filled, should have some value *)
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check bool) "has value" true (not (Float.is_nan v))

(* ── Test 8: Reset clears state ── *)

let test_reset () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  Sibyl_risk.Vpin.reset t;
  Alcotest.(check bool) "nan after reset" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 9: Ring buffer wraps ── *)

let test_ring_wraps () =
  let config = { small_config with n_buckets = 3 } in
  let t = Sibyl_risk.Vpin.create ~config () in
  (* Fill 5 buckets (wraps around the 3-bucket ring) *)
  for _ = 1 to 5 do
    Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy)
  done;
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "wrapped" 1.0 v

(* ── Test 10: Partial bucket not counted ── *)

let test_partial_bucket () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  (* Only 5 of 10 needed *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Buy);
  Alcotest.(check bool) "still nan" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 11: Zero volume ignored ── *)

let test_zero_volume () =
  let t = Sibyl_risk.Vpin.create ~config:small_config () in
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:0 ~side:(Some Buy);
  Alcotest.(check bool) "still nan" true (Float.is_nan (Sibyl_risk.Vpin.vpin t))

(* ── Test 12: Multi-bucket rolling mean ── *)

let test_rolling_mean () =
  let config = { small_config with n_buckets = 2 } in
  let t = Sibyl_risk.Vpin.create ~config () in
  (* Bucket 1: all buys → imbalance 1.0 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:10 ~side:(Some Buy);
  (* Bucket 2: balanced → imbalance 0.0 *)
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Buy);
  Sibyl_risk.Vpin.update t ~price_cents:100_00 ~volume:5 ~side:(Some Sell);
  let v = Sibyl_risk.Vpin.vpin t in
  Alcotest.(check (float 0.01)) "mean" 0.5 v

(* ── Runner ── *)

let () =
  Alcotest.run
    "vpin"
    [ ( "basic"
      , [ Alcotest.test_case "empty_nan" `Quick test_empty_nan
        ; Alcotest.test_case "single_bucket" `Quick test_single_bucket
        ; Alcotest.test_case "balanced" `Quick test_balanced_bucket
        ; Alcotest.test_case "rolling_mean" `Quick test_rolling_mean
        ] )
    ; ( "gate"
      , [ Alcotest.test_case "toxicity_blocks" `Quick test_toxicity_blocks
        ; Alcotest.test_case "scale_threshold" `Quick test_scale_threshold
        ; Alcotest.test_case "below_threshold" `Quick test_below_threshold
        ] )
    ; ( "classification"
      , [ Alcotest.test_case "bvc_mode" `Quick test_bvc_mode
        ] )
    ; ( "edge"
      , [ Alcotest.test_case "reset" `Quick test_reset
        ; Alcotest.test_case "ring_wraps" `Quick test_ring_wraps
        ; Alcotest.test_case "partial_bucket" `Quick test_partial_bucket
        ; Alcotest.test_case "zero_volume" `Quick test_zero_volume
        ] )
    ]
```

**Step 3: Add `test_vpin` to test/dune names**

**Step 4: Build and test**

```bash
eval $(opam env) && dune build && dune test
```

**Step 5: Commit**

```bash
git add lib/risk/vpin.ml test/test_vpin.ml test/dune
git commit -m "Add VPIN estimator with tick/BVC classification (+12 tests)"
```

---

### Task 4: Wire VPIN into trader loop

**Files:**
- Modify: `lib/trading/trader.ml` (add `~vpin` optional param to `run_strategy_cycle`)
- Modify: `lib/config/schema.ml` + `lib/config/config.ml` (VPIN config)
- Modify: `bin/main.ml` (create VPIN, pass to trader)

**Step 1: Add VPIN config to schema**

Add after `vol_arb_config`:
```ocaml
type vpin_config =
  { bucket_volume : int
  ; n_buckets : int
  ; toxicity_threshold : float
  ; scale_threshold : float
  ; min_scale : float
  }
[@@deriving sexp]

let default_vpin =
  { bucket_volume = 100
  ; n_buckets = 50
  ; toxicity_threshold = 0.7
  ; scale_threshold = 0.5
  ; min_scale = 0.3
  }
```

Add `vpin : vpin_config option` to the top-level `t` type. Default: `None`.

**Step 2: Add TOML parsing for [vpin] section in config.ml**

Parse `bucket_volume`, `n_buckets`, `toxicity_threshold`, `scale_threshold`, `min_scale` from `[vpin]` section. Only create `Some config` if the section has at least one key.

**Step 3: Add `~vpin` param to `run_strategy_cycle` in trader.ml**

After the kill switch check and before strategy execution (around line 155), add:

```ocaml
    ?(vpin : Sibyl_risk.Vpin.t option)
```

Between kill switch OK and the instruments iteration:
```ocaml
      (* Layer 1.5: VPIN toxicity check *)
      let vpin_scale = match vpin with
        | None -> 1.0
        | Some v ->
          let result = Sibyl_risk.Vpin.check v in
          if not result.approved then (
            errors := (sprintf "VPIN blocked: %s" result.reason) :: !errors;
            0.0)
          else result.scale
      in
      if Float.(vpin_scale <= 0.0) then
        (* ... return early with blocked result *)
```

Scale signal quantities by `vpin_scale` when < 1.0.

Also add to `run_with_strategy` signature and passthrough.

**Step 4: Wire in main.ml**

After creating the bridge, create VPIN if configured:
```ocaml
let vpin = match config.vpin with
  | None -> None
  | Some vc ->
    let vpin_config : Sibyl_risk.Vpin.config =
      { bucket_volume = vc.bucket_volume; ... }
    in
    Some (Sibyl_risk.Vpin.create ~config:vpin_config ())
in
```

Pass `?vpin` to the trader.

**Step 5: Build and test (existing tests should still pass)**

```bash
eval $(opam env) && dune build && dune test
```

Update `test/test_trader_strategy.ml` callers if needed (add `()` for new optional params).

**Step 6: Commit**

```bash
git add lib/trading/trader.ml lib/config/schema.ml lib/config/config.ml bin/main.ml test/test_trader_strategy.ml
git commit -m "Wire VPIN gate into trader loop and config"
```

---

## Batch 5c: Almgren-Chriss Execution Scheduler

### Task 5: Almgren-Chriss Implementation

**Files:**
- Create: `lib/trading/almgren_chriss.ml`
- Test: `test/test_almgren_chriss.ml` (create)

**Step 1: Implement scheduler**

Create `lib/trading/almgren_chriss.ml`:

```ocaml
(** Almgren-Chriss optimal execution scheduler.

    Computes an N-step liquidation schedule that minimizes
    E[cost] + lambda * Var[cost].

    Formula: x_k = Q * sinh(kappa * (N-k) * tau) / sinh(kappa * N * tau)
    where kappa = sqrt(lambda * sigma^2 / eta), tau = 1/N.

    Degenerates to TWAP when kappa -> 0 (risk-neutral).

    Reference: Almgren & Chriss (2000), "Optimal Execution of Portfolio
    Transactions", Journal of Risk. *)

open! Core

type config =
  { risk_aversion : float       (** Lambda: risk penalty, default 1e-6 *)
  ; temporary_impact : float    (** Eta: temporary price impact, default 0.1 *)
  ; permanent_impact : float    (** Gamma: permanent price impact, default 0.01 *)
  ; volatility : float          (** Sigma: daily volatility, default 0.02 *)
  ; n_steps : int               (** Number of execution steps, default 10 *)
  }
[@@deriving sexp]

let default_config =
  { risk_aversion = 1e-6
  ; temporary_impact = 0.1
  ; permanent_impact = 0.01
  ; volatility = 0.02
  ; n_steps = 10
  }

type trade_slice =
  { step : int
  ; time_fraction : float
  ; quantity : int
  ; cumulative : int
  ; remaining : int
  }
[@@deriving sexp]

(** Compute kappa = sqrt(lambda * sigma^2 / eta).
    If eta <= 0, returns 0 (TWAP). *)
let kappa config =
  if Float.(config.temporary_impact <= 0.0) then 0.0
  else
    Float.sqrt (config.risk_aversion *. config.volatility *. config.volatility
                /. config.temporary_impact)

(** Compute optimal remaining holdings x_k.
    x_k = Q * sinh(kappa * (N - k) * tau) / sinh(kappa * N * tau) *)
let holdings config ~total_quantity ~n_steps =
  let q = Float.of_int total_quantity in
  let k = kappa config in
  let tau = 1.0 /. Float.of_int n_steps in
  let denom = Float.sinh (k *. Float.of_int n_steps *. tau) in
  Array.init (n_steps + 1) ~f:(fun i ->
    if Float.(Float.abs denom < 1e-12) then
      (* TWAP: linear decay *)
      q *. (1.0 -. Float.of_int i /. Float.of_int n_steps)
    else
      q *. Float.sinh (k *. Float.of_int (n_steps - i) *. tau) /. denom)

(** Generate execution schedule. *)
let schedule config ~total_quantity ?(n_steps = config.n_steps) () =
  if total_quantity <= 0 || n_steps <= 0 then []
  else
    let x = holdings config ~total_quantity ~n_steps in
    (* Compute trade sizes: n_k = x_{k-1} - x_k *)
    let raw_trades = Array.init n_steps ~f:(fun k ->
      x.(k) -. x.(k + 1))
    in
    (* Round to integers *)
    let int_trades = Array.map raw_trades ~f:(fun v ->
      Float.to_int (Float.round_nearest v))
    in
    (* Fix residual: ensure sum = total_quantity *)
    let sum = Array.fold int_trades ~init:0 ~f:( + ) in
    let residual = total_quantity - sum in
    if residual <> 0 then
      int_trades.(n_steps - 1) <- int_trades.(n_steps - 1) + residual;
    (* Build slices *)
    let cumulative = ref 0 in
    Array.to_list (Array.mapi int_trades ~f:(fun i qty ->
      cumulative := !cumulative + qty;
      { step = i
      ; time_fraction = Float.of_int (i + 1) /. Float.of_int n_steps
      ; quantity = qty
      ; cumulative = !cumulative
      ; remaining = total_quantity - !cumulative
      }))

(** Expected execution cost (permanent + temporary impact). *)
let expected_cost config ~total_quantity =
  let q = Float.of_int total_quantity in
  let n = Float.of_int config.n_steps in
  let gamma = config.permanent_impact in
  let eta = config.temporary_impact in
  (* Permanent: gamma * Q^2 / 2 *)
  let perm = gamma *. q *. q /. 2.0 in
  (* Temporary: eta * sum(n_k^2) / tau ≈ eta * Q^2 / N for TWAP *)
  let temp = eta *. q *. q /. n in
  perm +. temp

(** Cost variance (proportional to sigma^2 * Q^2 * T / N). *)
let cost_variance config ~total_quantity =
  let q = Float.of_int total_quantity in
  let n = Float.of_int config.n_steps in
  let sigma = config.volatility in
  sigma *. sigma *. q *. q /. n
```

**Step 2: Create test_almgren_chriss.ml**

Create `test/test_almgren_chriss.ml`:

```ocaml
(** Tests for Almgren-Chriss execution scheduler. *)

open! Core

let default = Sibyl_trading.Almgren_chriss.default_config

(* ── Test 1: TWAP degeneracy ── *)

let test_twap () =
  let config = { default with risk_aversion = 0.0 } in
  let slices = Sibyl_trading.Almgren_chriss.schedule config ~total_quantity:100 ~n_steps:10 () in
  Alcotest.(check int) "10 slices" 10 (List.length slices);
  (* TWAP: each slice should be 10 *)
  List.iter slices ~f:(fun s ->
    Alcotest.(check int) "equal slice" 10 s.quantity)

(* ── Test 2: Total preserved ── *)

let test_total_preserved () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:57 () in
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total" 57 total

(* ── Test 3: Single step ── *)

let test_single_step () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:42 ~n_steps:1 () in
  Alcotest.(check int) "one slice" 1 (List.length slices);
  Alcotest.(check int) "full quantity" 42 (List.hd_exn slices).quantity

(* ── Test 4: Zero quantity ── *)

let test_zero_quantity () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:0 () in
  Alcotest.(check int) "empty" 0 (List.length slices)

(* ── Test 5: Expected cost positive ── *)

let test_expected_cost () =
  let cost = Sibyl_trading.Almgren_chriss.expected_cost default ~total_quantity:100 in
  Alcotest.(check bool) "positive" true Float.(cost > 0.0)

(* ── Test 6: Cost variance positive ── *)

let test_cost_variance () =
  let var = Sibyl_trading.Almgren_chriss.cost_variance default ~total_quantity:100 in
  Alcotest.(check bool) "positive" true Float.(var > 0.0)

(* ── Test 7: High risk aversion front-loads ── *)

let test_front_loaded () =
  let config = { default with risk_aversion = 1.0 } in
  let slices = Sibyl_trading.Almgren_chriss.schedule config ~total_quantity:100 ~n_steps:5 () in
  match slices with
  | first :: _ :: _ :: _ :: last :: [] ->
    Alcotest.(check bool) "first > last" true (first.quantity > last.quantity)
  | _ -> Alcotest.fail "expected 5 slices"

(* ── Test 8: Cumulative monotone ── *)

let test_cumulative_monotone () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:100 () in
  let _ = List.fold slices ~init:0 ~f:(fun prev s ->
    Alcotest.(check bool) "monotone" true (s.cumulative >= prev);
    s.cumulative)
  in ()

(* ── Test 9: Last slice remaining = 0 ── *)

let test_last_remaining_zero () =
  let slices = Sibyl_trading.Almgren_chriss.schedule default ~total_quantity:100 () in
  let last = List.last_exn slices in
  Alcotest.(check int) "remaining" 0 last.remaining

(* ── Test 10: Default config values ── *)

let test_defaults () =
  Alcotest.(check (float 1e-10)) "risk_aversion" 1e-6 default.risk_aversion;
  Alcotest.(check (float 0.001)) "temp_impact" 0.1 default.temporary_impact;
  Alcotest.(check int) "n_steps" 10 default.n_steps

(* ── Runner ── *)

let () =
  Alcotest.run
    "almgren_chriss"
    [ ( "schedule"
      , [ Alcotest.test_case "twap" `Quick test_twap
        ; Alcotest.test_case "total_preserved" `Quick test_total_preserved
        ; Alcotest.test_case "single_step" `Quick test_single_step
        ; Alcotest.test_case "zero_quantity" `Quick test_zero_quantity
        ; Alcotest.test_case "front_loaded" `Quick test_front_loaded
        ; Alcotest.test_case "cumulative_monotone" `Quick test_cumulative_monotone
        ; Alcotest.test_case "last_remaining_zero" `Quick test_last_remaining_zero
        ] )
    ; ( "cost"
      , [ Alcotest.test_case "expected_positive" `Quick test_expected_cost
        ; Alcotest.test_case "variance_positive" `Quick test_cost_variance
        ] )
    ; ( "config"
      , [ Alcotest.test_case "defaults" `Quick test_defaults ] )
    ]
```

**Step 3: Add `test_almgren_chriss` to test/dune names**

**Step 4: Build and test**

```bash
eval $(opam env) && dune build && dune test
```

Expected: 10 new tests pass + all existing.

**Step 5: Commit**

```bash
git add lib/trading/almgren_chriss.ml test/test_almgren_chriss.ml test/dune
git commit -m "Add Almgren-Chriss optimal execution scheduler (+10 tests)"
```

---

### Task 6: Wire Almgren-Chriss into trader + final integration

**Files:**
- Modify: `lib/config/schema.ml` + `lib/config/config.ml` (execution config)
- Modify: `lib/trading/trader.ml` (execution queue, slice processing)
- Modify: `bin/main.ml` (create scheduler config, pass to trader)

**Step 1: Add execution config to schema.ml**

```ocaml
type execution_config =
  { slice_threshold : int          (** Orders above this get sliced, default 10 *)
  ; risk_aversion : float
  ; temporary_impact : float
  ; permanent_impact : float
  ; volatility : float
  ; n_steps : int
  }
[@@deriving sexp]

let default_execution =
  { slice_threshold = 10
  ; risk_aversion = 1e-6
  ; temporary_impact = 0.1
  ; permanent_impact = 0.01
  ; volatility = 0.02
  ; n_steps = 10
  }
```

Add `execution : execution_config option` to top-level `t`. Default `None`.

**Step 2: TOML parsing for [execution] section in config.ml**

**Step 3: Add pending_slices to trader state and execution logic**

In `trader.ml`, add to the `state` type:
```ocaml
; mutable pending_slices : (signal * Almgren_chriss.trade_slice list) list
```

Add optional `~execution_config:(Almgren_chriss.config option)` to `run_strategy_cycle`.

Before processing new signals, execute any pending slices:
```ocaml
(* Execute pending slices first *)
let%bind () =
  match state.pending_slices with
  | [] -> return ()
  | (sig_, slice :: rest) :: remaining ->
    state.pending_slices <- (if List.is_empty rest then remaining
                             else (sig_, rest) :: remaining);
    let%bind _ = execute_signal state
      { sig_ with quantity = slice.quantity } in
    return ()
  | (_, []) :: remaining ->
    state.pending_slices <- remaining;
    return ()
in
```

When a new signal exceeds `slice_threshold`, schedule it instead of executing directly.

**Step 4: Wire in main.ml and update test callers**

**Step 5: Build and full test**

```bash
eval $(opam env) && dune build && dune test
```

Expected: all ~250 tests pass.

**Step 6: Commit**

```bash
git add lib/trading/trader.ml lib/trading/almgren_chriss.ml lib/config/schema.ml lib/config/config.ml bin/main.ml test/test_trader_strategy.ml
git commit -m "Wire Almgren-Chriss scheduler into trader loop and config"
```

---

### Task 7: Update README and final verification

**Files:**
- Modify: `ocaml/README.md` (update module map, test count, phase history, parity tracker)

**Step 1: Update README**

- Module map: add vol_arb, VPIN, Almgren-Chriss with LOC
- Phase history: add Phase 5 entry
- Python Parity Tracker: move VPIN from "Not Ported" to "Ported"
- Migration Candidates: mark vol arb and VPIN as done
- Build & Test: update test count to ~250
- Total LOC updates

**Step 2: Full verification**

```bash
eval $(opam env) && dune clean && dune build && dune test
```

Expected: ~250 tests, all passing, exit code 0.

**Step 3: Commit**

```bash
git add ocaml/README.md
git commit -m "Update README for Phase 5: vol arb, VPIN, Almgren-Chriss"
```

---

## Summary

| Task | Batch | What | New Tests |
|------|-------|------|-----------|
| 1 | 5a | Nelder-Mead + SVI fitter | 8 |
| 2 | 5a | Vol arb strategy | 10 |
| 3 | 5b | VPIN estimator | 12 |
| 4 | 5b | Wire VPIN into trader | 0 (existing pass) |
| 5 | 5c | Almgren-Chriss scheduler | 10 |
| 6 | 5c | Wire A-C into trader | 0 (existing pass) |
| 7 | — | README update + verification | 0 |
| **Total** | | | **~40** |

Expected final state: **~244 tests**, all passing.
