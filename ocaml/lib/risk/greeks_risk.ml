(** Greeks-based risk limits (Layers 3-5 of the risk hierarchy).

    Mirrors Sibyl's 6-layer risk pattern but derivatives-specific:
      Layer 1: Kill Switch (kill_switch.ml)
      Layer 2: Margin Check (margin.ml)
      Layer 3: Delta Limits — net portfolio delta within bounds
      Layer 4: Gamma Limits — portfolio gamma exposure cap
      Layer 5: Vega Limits — portfolio vega exposure cap
      Layer 6: Concentration — max % in single underlying *)

open! Core
open Sibyl_contract

type limits =
  { max_abs_delta : float   (** Layer 3: absolute delta cap *)
  ; max_abs_gamma : float   (** Layer 4: absolute gamma cap *)
  ; max_abs_vega : float    (** Layer 5: absolute vega cap *)
  ; max_concentration : float  (** Layer 6: max fraction in one underlying *)
  }
[@@deriving sexp]

let default_limits =
  { max_abs_delta = 100.0
  ; max_abs_gamma = 50.0
  ; max_abs_vega = 10000.0
  ; max_concentration = 0.30
  }

type violation =
  | Delta_exceeded of { current : float; limit : float }
  | Gamma_exceeded of { current : float; limit : float }
  | Vega_exceeded of { current : float; limit : float }
  | Concentration_exceeded of { underlying : string; fraction : float; limit : float }
[@@deriving sexp]

(** Check portfolio Greeks against limits. Returns list of violations (empty = pass). *)
let check_greeks (portfolio_greeks : Greeks.t) (limits : limits) : violation list =
  let violations = ref [] in
  if Float.(Float.abs portfolio_greeks.delta > limits.max_abs_delta)
  then
    violations :=
      Delta_exceeded
        { current = portfolio_greeks.delta; limit = limits.max_abs_delta }
      :: !violations;
  if Float.(Float.abs portfolio_greeks.gamma > limits.max_abs_gamma)
  then
    violations :=
      Gamma_exceeded
        { current = portfolio_greeks.gamma; limit = limits.max_abs_gamma }
      :: !violations;
  if Float.(Float.abs portfolio_greeks.vega > limits.max_abs_vega)
  then
    violations :=
      Vega_exceeded
        { current = portfolio_greeks.vega; limit = limits.max_abs_vega }
      :: !violations;
  List.rev !violations

(** Check concentration across positions. *)
let check_concentration
  (positions : Instrument.position list)
  (total_equity_cents : int)
  (limits : limits)
  : violation list
  =
  if total_equity_cents <= 0
  then []
  else (
    let by_underlying = Hashtbl.create (module String) in
    List.iter positions ~f:(fun p ->
      let key = Instrument.underlying_of p.instrument in
      (* Apply per-instrument multiplier so option notional = price × qty × 100,
         not price × qty. Previously option concentration was reported at 1/100th
         of true exposure, letting large options positions pass the check. *)
      let mult = match p.instrument with
        | Instrument.Option opt -> opt.multiplier
        | Instrument.Future f -> f.multiplier
        | Instrument.Binary _ -> 1
      in
      let notional = Int.abs (p.quantity * p.avg_price_cents * mult) in
      Hashtbl.update by_underlying key ~f:(fun existing ->
        (Option.value existing ~default:0) + notional));
    Hashtbl.fold by_underlying ~init:[] ~f:(fun ~key ~data acc ->
      let fraction = Float.of_int data /. Float.of_int total_equity_cents in
      if Float.(fraction > limits.max_concentration)
      then
        Concentration_exceeded
          { underlying = key; fraction; limit = limits.max_concentration }
        :: acc
      else acc))
