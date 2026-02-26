(** Deribit exchange — re-exports and instrument parser.

    Phase 2: full async implementation lives in Deribit_client.
    This module re-exports the client and keeps the instrument parser. *)

open! Core
open! Async
open Sibyl_contract.Instrument

(** Stub connection for direct use — prefer Deribit_client. *)
type connection = { mutable connected : bool }

let exchange_id = Deribit

let connect () =
  return (Error "Deribit: use Deribit_client for full async implementation")

let disconnect conn =
  conn.connected <- false;
  return ()

let place_order _conn _order =
  return (Error "Deribit place_order: use Deribit_client")

let cancel_order _conn _id =
  return (Error "Deribit cancel_order: use Deribit_client")

let get_positions _conn =
  return (Error "Deribit get_positions: use Deribit_client")

let get_orderbook _conn _inst =
  return (Error "Deribit get_orderbook: use Deribit_client")

let get_balance _conn =
  return (Error "Deribit get_balance: use Deribit_client")

(** Deribit instrument name parser.

    Deribit names follow patterns like:
    - "BTC-28MAR26-100000-C" → BTC call option, strike 100000, expiry 28 Mar 2026
    - "BTC-PERPETUAL" → BTC perpetual future
    - "ETH-28MAR26" → ETH dated future *)
let parse_instrument_name (name : string) : instrument option =
  let parts = String.split name ~on:'-' in
  match parts with
  | [ underlying; "PERPETUAL" ] ->
    Some
      (Future
         { underlying
         ; expiry = Perpetual
         ; multiplier = 1
         ; tick_size_cents = 1
         ; exchange = Deribit
         })
  | [ underlying; expiry_str; strike_str; ot_str ] ->
    let option_type =
      match ot_str with
      | "C" -> Some Call
      | "P" -> Some Put
      | _ -> None
    in
    (match option_type with
     | None -> None
     | Some ot ->
       (match Date.of_string_iso8601_basic expiry_str ~pos:0 with
        | exception _ -> None
        | expiry ->
          let strike = Int.of_string_opt strike_str in
          (match strike with
           | None -> None
           | Some s ->
             Some
               (Option
                  { underlying
                  ; strike_cents = s * 100
                  ; option_type = ot
                  ; style = European
                  ; expiry
                  ; multiplier = 1
                  ; exchange = Deribit
                  }))))
  | [ underlying; expiry_str ] ->
    (match Date.of_string_iso8601_basic expiry_str ~pos:0 with
     | exception _ -> None
     | expiry ->
       Some
         (Future
            { underlying
            ; expiry = Fixed expiry
            ; multiplier = 1
            ; tick_size_cents = 1
            ; exchange = Deribit
            }))
  | _ -> None
