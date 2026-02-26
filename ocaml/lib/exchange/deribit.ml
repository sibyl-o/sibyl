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

(** Parse Deribit's date format: "28MAR26" → Date.t (2026-03-28).
    Deribit uses dDMMMYY where day is 1-2 digits. *)
let parse_deribit_date (s : string) : Date.t option =
  let month_of_str = function
    | "JAN" -> Some Month.Jan | "FEB" -> Some Month.Feb
    | "MAR" -> Some Month.Mar | "APR" -> Some Month.Apr
    | "MAY" -> Some Month.May | "JUN" -> Some Month.Jun
    | "JUL" -> Some Month.Jul | "AUG" -> Some Month.Aug
    | "SEP" -> Some Month.Sep | "OCT" -> Some Month.Oct
    | "NOV" -> Some Month.Nov | "DEC" -> Some Month.Dec
    | _ -> None
  in
  let len = String.length s in
  if len < 5 || len > 7 then None
  else
    (* Year is always last 2 digits, month is 3 chars before that *)
    let yr_str = String.suffix s 2 in
    let mon_str = String.sub s ~pos:(len - 5) ~len:3 in
    let day_str = String.prefix s (len - 5) in
    match Int.of_string_opt day_str, month_of_str mon_str, Int.of_string_opt yr_str with
    | Some day, Some month, Some yr ->
      let year = 2000 + yr in
      let date_str = sprintf "%04d-%02d-%02d" year (Month.to_int month) day in
      (match Date.of_string date_str with
       | exception _ -> None
       | date -> Some date)
    | _ -> None

(** Try parsing a date as either Deribit format (28MAR26) or ISO8601 (20260328). *)
let parse_expiry_date s =
  match parse_deribit_date s with
  | Some d -> Some d
  | None ->
    (match Date.of_string_iso8601_basic s ~pos:0 with
     | exception _ -> None
     | d -> Some d)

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
       (match parse_expiry_date expiry_str with
        | None -> None
        | Some expiry ->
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
    (match parse_expiry_date expiry_str with
     | None -> None
     | Some expiry ->
       Some
         (Future
            { underlying
            ; expiry = Fixed expiry
            ; multiplier = 1
            ; tick_size_cents = 1
            ; exchange = Deribit
            }))
  | _ -> None
