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
type 'a funding_checked
type 'a liq_checked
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

(** Gate enforcement mode. [Observe] never blocks (the would-reject is logged at
    the call site; the stage still advances); [Enforce] returns [Error] on a
    breach. The perp gates ship in [Observe] (crypto-derivatives-depth.md). *)
type gate_mode =
  | Observe
  | Enforce

(** Funding-cost-adjusted edge: [net_edge_cents] = gross model edge minus expected
    funding cost and fees (computed by the caller via {!Sibyl_pricing.Perp_math}).
    A perp whose edge is eaten by carry is rejected at/below [edge_hurdle_cents]. *)
type funding_check =
  { net_edge_cents : int
  ; edge_hurdle_cents : int
  }

(** Liquidation-distance buffer: [liq_distance_pct] = |mark-liq|/mark (primary from
    the exchange estimate, fallback {!Sibyl_pricing.Perp_math}); a position whose
    liquidation is within [min_buffer_pct] of mark is rejected. *)
type liq_check =
  { liq_distance_pct : float
  ; min_buffer_pct : float
  }

(** Layer: perp funding-cost gate. [None] (non-perp / no data) passes through.
    [Observe] always advances; [Enforce] blocks when net edge <= hurdle. *)
val funding_cost
  :  'a dq_checked t
  -> gate_mode
  -> funding_check option
  -> ('a funding_checked t, string) result

(** Layer: perp liquidation-distance gate. [None] passes through. [Observe] always
    advances; [Enforce] blocks when liquidation distance < buffer. *)
val liq_distance
  :  'a funding_checked t
  -> gate_mode
  -> liq_check option
  -> ('a liq_checked t, string) result

(** Layer: CVaR gate. [None] gate passes at scale 1.0; an approved gate folds
    its scale in; a rejected gate blocks. Consumes the perp-gated stage, so the
    funding + liquidation gates are unskippable for every signal. *)
val cvar
  :  'a liq_checked t
  -> Sibyl_risk.Cvar_gate.t option
  -> ('a cvar_checked t, string) result

(** The final executable quantity = [max 1 (round (quantity × scale))]. Accepts
    only a fully-staged order, so it cannot be computed before every gate has
    run. Exposed separately from {!to_order} for metrics/logging (e.g. the
    partial-fill comparison). *)
val final_quantity : _ cvar_checked t -> int

(** Raise if [owner] cannot be used as an ownership tag: empty, over
    {!max_owner_len} bytes, or containing a ':' (which would parse into the wrong
    tag field).

    Call this at STARTUP, once per engine, before any order can be placed. It is
    the LOUD half of the contract, and it is loud at the only moment that is
    safe. {!mint_order_id} is deliberately the quiet half: it is reached from
    `flatten_positions` during `graceful_shutdown`, where raising would abort the
    flatten and leave the venue holding the positions — trading a silent
    attribution merge for a refusal to CLOSE, which is strictly worse. *)
val validate_owner : owner:string -> unit

(** The byte budget an owner must fit, exposed so the Python config guard
    (tests/unit/config/test_dx_owner_uniqueness.py) can read the real value out
    of this source rather than mirroring a constant that drifts. *)
val max_owner_len : int

(** Mint a unique, ownership-tagged order id: [owner:process_salt:seq].

    TOTAL — never raises. An owner that fails {!validate_owner} degrades to an
    `invalid` sentinel rather than aborting: the id stays globally unique, the
    caller (including a shutdown flatten) completes, and the tag reads as an
    honest "unknown" instead of falsely claiming a real strategy.

    Unique across restarts and across the concurrently-running fleet: the salt is
    per-process, so a restarted engine does not re-mint ids the venue has already
    seen and rejects as duplicates. Budgeted to stay under 48 characters, the
    smaller of Alpaca's two documented client_order_id caps.

    Exposed because the gate-BYPASSING primitives (shutdown flatten,
    reconciliation fixes) build their orders directly and must carry the same
    tag — those are the destructive paths, so an untagged order there is worse,
    not better. Normal trading paths get this for free via {!to_order}. *)
val mint_order_id : owner:string -> string

(** The ONLY way to obtain an executable {!order} from a reviewed signal.
    Accepts only a fully-staged order; the quantity is {!final_quantity}.

    [owner] is the placing strategy's name, and it is REQUIRED on purpose. The
    sibyl-dx fleet shares ONE Alpaca account, and a position read back from that
    account carries no owner — {!Sibyl_contract.Instrument.position} has no such
    field and Alpaca aggregates by symbol — so ownership can only be recovered
    from the tag we put on the order going out. Because the phantom-type ladder
    already makes this function the sole route to an executable order, a required
    label here makes an UNTAGGED order unrepresentable rather than discouraged.

    The minted id is {!mint_order_id}'s [owner:process_salt:seq]; each exchange
    client forwards it as that venue's native client-order-id field. *)
val to_order : owner:string -> _ cvar_checked t -> order
