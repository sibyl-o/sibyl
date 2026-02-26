(** CME Futures client — stub.

    Phase 6: full implementation via broker API (CQG, Rithmic, or TT)
    or direct FIX 4.4 connection. *)

open! Core
open! Async
open Sibyl_contract.Instrument

type connection = unit

let exchange_id = CME
let connect () = return (Error "CME client not yet implemented (Phase 6)")
let disconnect _conn = return ()
let place_order _conn _order = return (Error "CME: not implemented")
let cancel_order _conn _id = return (Error "CME: not implemented")
let get_positions _conn = return (Error "CME: not implemented")
let get_orderbook _conn _inst = return (Error "CME: not implemented")
let get_balance _conn = return (Error "CME: not implemented")
