(** Alpaca exchange — OCC symbol parser and instrument utilities.

    OCC symbol format: AAPL250620C00150000
      - Ticker: variable length (1-6 chars), str[0..len-15]
      - Date: YYMMDD, str[len-15..len-9]
      - Type: C or P, str[len-9]
      - Strike: 8 digits, str[len-8..], value / 1000 = dollars

    Equity tickers are represented as Future { ...; exchange=Alpaca; expiry=Perpetual }
    so that delta = qty * 1.0 per share (correct for hedging). *)

open! Core
open! Async
open Sibyl_contract.Instrument

(** Stub connection — prefer Alpaca_client for full async implementation. *)
type connection = unit

let exchange_id = Alpaca
let connect () = return (Error "Alpaca: use Alpaca_client for full implementation")
let disconnect _conn = return ()
let place_order _conn _order = return (Error "Alpaca: use Alpaca_client")
let cancel_order _conn _id = return (Error "Alpaca: use Alpaca_client")
let get_positions _conn = return (Error "Alpaca: use Alpaca_client")
let get_orderbook _conn _inst = return (Error "Alpaca: use Alpaca_client")
let get_balance _conn = return (Error "Alpaca: use Alpaca_client")

(** Check if a string looks like an OCC option symbol.
    Must be at least 16 chars (1-char ticker + 15-char suffix). *)
let is_occ_symbol (s : string) : bool =
  let len = String.length s in
  if len < 16 then false
  else
    let type_char = String.get s (len - 9) in
    (Char.equal type_char 'C' || Char.equal type_char 'P')
    && String.for_all (String.sub s ~pos:(len - 15) ~len:6) ~f:Char.is_digit
    && String.for_all (String.sub s ~pos:(len - 8) ~len:8) ~f:Char.is_digit

(** Parse an OCC option symbol into an instrument.

    Example: "AAPL250620C00150000" →
      Option { underlying="AAPL"; strike_cents=15000000;
               option_type=Call; style=American;
               expiry=2025-06-20; multiplier=100; exchange=Alpaca } *)
let parse_occ_symbol (s : string) : instrument option =
  let len = String.length s in
  if len < 16 then None
  else
    let ticker = String.sub s ~pos:0 ~len:(len - 15) in
    let date_str = String.sub s ~pos:(len - 15) ~len:6 in
    let type_char = String.get s (len - 9) in
    let strike_str = String.sub s ~pos:(len - 8) ~len:8 in
    (* Parse date: YYMMDD *)
    let yr_str = String.sub date_str ~pos:0 ~len:2 in
    let mo_str = String.sub date_str ~pos:2 ~len:2 in
    let dy_str = String.sub date_str ~pos:4 ~len:2 in
    match
      Int.of_string_opt yr_str,
      Int.of_string_opt mo_str,
      Int.of_string_opt dy_str,
      Int.of_string_opt strike_str
    with
    | Some yr, Some mo, Some dy, Some strike_x1000 ->
      let option_type = match type_char with
        | 'C' -> Some Call
        | 'P' -> Some Put
        | _ -> None
      in
      (match option_type with
       | None -> None
       | Some ot ->
         let year = 2000 + yr in
         let date_s = sprintf "%04d-%02d-%02d" year mo dy in
         (match Date.of_string date_s with
          | exception _ -> None
          | expiry ->
            (* OCC strike is dollars × 1000; we store cents (dollars × 100).
               So cents = strike_x1000 / 10. E.g. $150 → 150000 → 15000 cents. *)
            let strike_cents = strike_x1000 / 10 in
            Some (Option
              { underlying = String.uppercase ticker
              ; strike_cents
              ; option_type = ot
              ; style = American
              ; expiry
              ; multiplier = 100  (* US equity options: 100 shares/contract *)
              ; exchange = Alpaca
              })))
    | _ -> None

(** Format an option_spec back into OCC symbol format.

    Example: {underlying="AAPL"; strike_cents=15000000; option_type=Call;
              expiry=2025-06-20; ...} → "AAPL250620C00150000" *)
let occ_symbol_of_option (o : option_spec) : string =
  let ticker = String.uppercase o.underlying in
  let yr = Date.year o.expiry mod 100 in
  let mo = Month.to_int (Date.month o.expiry) in
  let dy = Date.day o.expiry in
  let ot = match o.option_type with Call -> 'C' | Put -> 'P' in
  let strike_x1000 = o.strike_cents * 10 in
  if strike_x1000 < 0 || strike_x1000 > 99999999
  then failwith (sprintf "Strike %d cents overflows 8-digit OCC field (max $99999.999)" o.strike_cents);
  sprintf "%s%02d%02d%02d%c%08d" ticker yr mo dy ot strike_x1000

(** Parse an equity ticker into a Future instrument for hedging.

    "AAPL" → Future { underlying="AAPL"; expiry=Perpetual;
                       multiplier=1; tick_size_cents=1; exchange=Alpaca }

    The hedge strategy sees delta = qty * 1.0 per share, which is correct. *)
let parse_equity_ticker (ticker : string) : instrument =
  Future
    { underlying = String.uppercase ticker
    ; expiry = Perpetual
    ; multiplier = 1
    ; tick_size_cents = 1
    ; exchange = Alpaca
    }

(** Parse an instrument name for Alpaca — dispatches to OCC or equity. *)
let parse_instrument_name (name : string) : instrument option =
  if is_occ_symbol name then parse_occ_symbol name
  else Some (parse_equity_ticker name)
