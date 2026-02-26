(** Strategy module type — the interface all trading strategies implement.

    Phase 1: synchronous type definition.
    Phase 4: full strategy implementations (delta hedging, vol arb). *)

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

(** The strategy module type. Each strategy manages its own state. *)
module type STRATEGY = sig
  (** Opaque strategy state. *)
  type state

  (** Strategy name for logging. *)
  val name : string

  (** Initialize strategy state from config. *)
  val init : unit -> state

  (** Process a market data tick. Returns signals to execute and new state. *)
  val on_tick : state -> market_data -> signal list * state

  (** Process a fill notification. Returns updated state. *)
  val on_fill : state -> fill -> state
end
