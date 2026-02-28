(** Strategy interface — closure-based strategy record.

    Each strategy module exports [create_strategy] which returns this record.
    State is encapsulated in closures — the trader never sees it. *)

open! Core
open Sibyl_contract.Instrument

(** A trading signal produced by a strategy. *)
type signal =
  { instrument : instrument
  ; side : side
  ; price_cents : int
  ; quantity : int
  ; reason : string
  }
[@@deriving sexp]

(** Vol arb z-score summary for IPC export. *)
type vol_arb_summary =
  { mean_zscore : float
  ; net_skew : float
  ; n_expiries : int
  }

(** A strategy instance. State lives inside the closures. *)
type strategy =
  { name : string
  ; on_tick : orderbook list -> Regime.regime_state option -> signal list
  ; on_fill : fill -> unit
  ; portfolio_greeks : unit -> Sibyl_contract.Greeks.t
  ; get_vol_arb_status : (unit -> vol_arb_summary option) option
  }
