(** Phantom-typed gate pipeline for the per-signal risk ladder.

    The risk hierarchy — Greeks → position-limits → VPIN-scale → data-quality →
    CVaR → execute — is enforced by the TYPE SYSTEM rather than by convention.
    An order acquires a type-level proof token from each gate, and {!to_order}
    (the only way to turn a reviewed signal into an executable {!order}) demands
    the fully-staged type. Therefore:

    - skipping a gate is a COMPILE error (the next gate's input names the
      previous gate's output marker, so the chain cannot be short-circuited);
    - reordering gates is a COMPILE error (same reason — the nested phantom
      records the exact order);
    - building an executable order from a raw signal is a COMPILE error
      ([to_order] does not accept an [unchecked t]).

    Each gate also folds its size effect — a quantity replacement
    (position-limits) or a multiplicative scale (data-quality, CVaR, and the
    cycle-level base scale) — into the carried payload, so "forgot to apply the
    CVaR scale to the executed quantity" is likewise unrepresentable: the scale
    is advanced by the same call that advances the phantom stage.

    What is NOT proven: the numeric correctness of a gate's own decision (is the
    spread too wide, is VPIN toxic). The types prove every gate {e ran, in
    order, and contributed its size effect}; the threshold logic inside each
    gate stays a runtime check.

    Runtime cost: zero. The stage parameters are phantom (erased at compile
    time); the payload is just the signal plus an int quantity and a float
    scale. *)

open! Core
open Sibyl_contract.Instrument

(** {2 Stage markers}

    Abstract and uninhabited — only the functions below advance them, so a
    caller cannot fabricate a later stage. *)

type unchecked
type 'a greeks_checked
type 'a poslimit_checked
type 'a vpin_scaled
type 'a dq_checked
type 'a cvar_checked

(** A signal under risk review. ['stage] records which gates have run. *)
type 'stage t

(** Start the pipeline. [base_scale] folds in the cycle-level scales already
    decided before the per-signal loop (liquidity × margin-gate); pass [1.0]
    when none apply. *)
val of_signal : Strategy_intf.signal -> base_scale:float -> unchecked t

(** Layer: Greeks risk. Calls {!Sibyl_risk.Greeks_risk.check_greeks}; a
    non-empty violation list blocks the signal ([Error] carries the same
    human-readable summary the legacy loop logged). *)
val greeks
  :  'a t
  -> Sibyl_contract.Greeks.t
  -> Sibyl_risk.Greeks_risk.limits
  -> ('a greeks_checked t, string) result

(** Layer: position limits. [None] = no limit configured (pass through at the
    current quantity). [Some r] consumes the gate's own result record: on
    approval the allowed quantity REPLACES the carried quantity; otherwise the
    signal is blocked with the gate's layer + reason. *)
val position_limits
  :  'a greeks_checked t
  -> Sibyl_risk.Position_limits.check_result option
  -> ('a poslimit_checked t, string) result

(** VPIN toxicity size scale. [scale] is the cycle-level VPIN scale applied per
    signal. Matches the legacy rounding exactly: when [scale] < 1.0 the carried
    quantity is re-rounded (floored at 1); otherwise it is unchanged. Never
    blocks (a VPIN {e block} is a cycle-level decision taken before the loop). *)
val scale_vpin : 'a poslimit_checked t -> scale:float -> 'a vpin_scaled t

(** Layer: data-quality gate. [None] gate, or a gate with no matching orderbook,
    passes at scale 1.0 (legacy behaviour). An approved gate folds its scale in;
    a rejected gate blocks. *)
val data_quality
  :  'a vpin_scaled t
  -> Sibyl_risk.Data_quality_gate.t option
  -> orderbook:orderbook option
  -> ('a dq_checked t, string) result

(** Layer: CVaR gate. [None] gate passes at scale 1.0; an approved gate folds
    its scale in; a rejected gate blocks. *)
val cvar
  :  'a dq_checked t
  -> Sibyl_risk.Cvar_gate.t option
  -> ('a cvar_checked t, string) result

(** The final executable quantity = [max 1 (round (quantity × scale))]. Accepts
    only a fully-staged order, so it cannot be computed before every gate has
    run. Exposed separately from {!to_order} for metrics/logging (e.g. the
    partial-fill comparison). *)
val final_quantity : _ cvar_checked t -> int

(** The ONLY way to obtain an executable {!order} from a reviewed signal.
    Accepts only a fully-staged order; the quantity is {!final_quantity}. *)
val to_order : _ cvar_checked t -> order
