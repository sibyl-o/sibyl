(** IBKR (Interactive Brokers) TWS client — stub.

    Phase 6: full implementation via TWS socket API or FIX 4.4.
    US equity options on CBOE. *)

open! Core
open Sibyl_contract.Instrument

type connection = unit

let exchange_id = IBKR
let connect () = Error "IBKR client not yet implemented (Phase 6)"
let disconnect _conn = ()
let place_order _conn _order = Error "IBKR: not implemented"
let cancel_order _conn _id = Error "IBKR: not implemented"
let get_positions _conn = Error "IBKR: not implemented"
let get_orderbook _conn _inst = Error "IBKR: not implemented"
let get_balance _conn = Error "IBKR: not implemented"
