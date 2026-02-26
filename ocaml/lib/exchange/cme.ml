(** CME Futures client — stub.

    Phase 6: full implementation via broker API (CQG, Rithmic, or TT)
    or direct FIX 4.4 connection. *)

open! Core
open Sibyl_contract.Instrument

type connection = unit

let exchange_id = CME
let connect () = Error "CME client not yet implemented (Phase 6)"
let disconnect _conn = ()
let place_order _conn _order = Error "CME: not implemented"
let cancel_order _conn _id = Error "CME: not implemented"
let get_positions _conn = Error "CME: not implemented"
let get_orderbook _conn _inst = Error "CME: not implemented"
let get_balance _conn = Error "CME: not implemented"
