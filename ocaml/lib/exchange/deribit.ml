(** Deribit exchange client — JSON-RPC over WebSocket.

    Phase 1: stub implementation (types + placeholders).
    Phase 2: full async implementation with authentication,
    orderbook subscription, and order management.

    API reference: Sibyl's options_fetcher.py + Deribit docs. *)

open! Core
open Sibyl_contract.Instrument

type connection = { mutable connected : bool }

let exchange_id = Deribit

let connect () =
  (* Phase 2: WebSocket connection to wss://www.deribit.com/ws/api/v2
     or wss://test.deribit.com/ws/api/v2 for testnet *)
  Error "Deribit client not yet implemented — use Paper for Phase 1"

let disconnect conn =
  conn.connected <- false

let place_order _conn _order =
  Error "Deribit place_order: not yet implemented"

let cancel_order _conn _id =
  Error "Deribit cancel_order: not yet implemented"

let get_positions _conn =
  Error "Deribit get_positions: not yet implemented"

let get_orderbook _conn _inst =
  Error "Deribit get_orderbook: not yet implemented"

let get_balance _conn =
  Error "Deribit get_balance: not yet implemented"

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
