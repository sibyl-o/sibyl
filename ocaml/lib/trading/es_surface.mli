(** ES futures options vol surface. See {!Es_surface} (the module body)
    for full design rationale. *)

(** Calibration result for the ES front-month, shaped exactly like the
    equities surface from [Live_surface] so downstream consumers can
    accept either via the same record type. *)
type underlying_surface = Live_surface.underlying_surface

type contract_zscore = Live_surface.contract_zscore

(** [normalize_expiry "20260619"] = ["2026-06-19"]. Idempotent on
    already-ISO inputs. *)
val normalize_expiry : string -> string

(** IPC read for the ES chain artifact. *)
val read_chain
  :  Sibyl_ipc.Bridge.t
  -> (Sibyl_ipc.Message.options_chain_queue option, string) Result.t

(** Calibrate the front-month ES surface from the latest IPC artifact.

    Returns [None] when the chain is missing, the IV sample is too
    sparse, or SVI fit residual exceeds the diagnostic threshold (see
    [Vol_surface.fit_with_diagnostics]). *)
val calibrate : bridge:Sibyl_ipc.Bridge.t -> underlying_surface option

(** ATM IV at the given horizon (in days). Returns [None] when the
    surface failed to fit or [term_days <= 0]. *)
val atm_vol_at_term : underlying_surface -> term_days:int -> float option

(** Risk-reversal-style skew at the given horizon: put-IV at
    log-moneyness=-0.1 minus call-IV at +0.1. Positive = downside-
    skewed (the typical ES regime). Returns [None] under the same
    conditions as {!atm_vol_at_term}. *)
val skew_at_term : underlying_surface -> term_days:int -> float option
