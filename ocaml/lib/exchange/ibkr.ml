(** IBKR (Interactive Brokers) TWS client — stub.

    Phase 6: full implementation via TWS socket API or FIX 4.4.
    US equity options on CBOE. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection = unit

let exchange_id = IBKR
let connect () = return (Error "IBKR client not yet implemented (Phase 6)")
let disconnect _conn = return ()
let place_order _conn _order = return (Error "IBKR: not implemented")
let cancel_order _conn _id = return (Error "IBKR: not implemented")
let get_positions _conn = return (Error "IBKR: not implemented")
let get_orderbook _conn _inst = return (Error "IBKR: not implemented")
let get_balance _conn = return (Error "IBKR: not implemented")
