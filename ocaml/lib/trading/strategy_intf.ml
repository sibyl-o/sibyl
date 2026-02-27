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

(** A strategy instance. State lives inside the closures. *)
type strategy =
  { name : string
  ; on_tick : orderbook list -> Regime.regime_state option -> signal list
  ; on_fill : fill -> unit
  ; portfolio_greeks : unit -> Sibyl_contract.Greeks.t
  }
