(** Exchange module type — the functor input signature.

    Every exchange (Deribit, IBKR, CME, Paper) implements this signature.
    The trading loop is parameterized over it:

      module Make_trader (E : EXCHANGE) : sig
        val run : Config.t -> unit Deferred.t
      end

    Phase 2 adds Async Deferred.t — for now, types are synchronous stubs. *)

open! Core
open Sibyl_contract.Instrument

(** The exchange module type. All exchange implementations must satisfy this.

    Note: In Phase 2, return types become [_ Deferred.t] once we add Async.
    For Phase 1, we define the types synchronously so the project compiles
    without the async dependency. *)
module type EXCHANGE = sig
  (** Opaque connection handle. *)
  type connection

  (** Exchange identifier. *)
  val exchange_id : exchange

  (** Connect to the exchange. *)
  val connect : unit -> (connection, string) Result.t

  (** Disconnect gracefully. *)
  val disconnect : connection -> unit

  (** Place an order. Returns the order with server-assigned ID and status. *)
  val place_order : connection -> order -> (order, string) Result.t

  (** Cancel an order by ID. *)
  val cancel_order : connection -> string -> (unit, string) Result.t

  (** Get current positions. *)
  val get_positions : connection -> (position list, string) Result.t

  (** Get orderbook snapshot for an instrument. *)
  val get_orderbook : connection -> instrument -> (orderbook, string) Result.t

  (** Get account balance. *)
  val get_balance : connection -> (balance, string) Result.t
end
