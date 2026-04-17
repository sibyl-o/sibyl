(** Roll manager — automatic position rolling for options strategies.

    Monitors all open options positions for DTE thresholds:
    - DTE <= exit_dte (default 21): close immediately
    - DTE <= roll_dte (default 10): close and reopen at next monthly expiry
    - Profit >= target (default 50%): close for profit

    Works across all strategies. The roll manager runs as a pre-tick
    check and emits close signals before strategy-specific signals.

    Reference: tastytrade research on optimal management timing. *)

open! Core
open Sibyl_contract.Instrument

type config =
  { exit_dte : int           (** Force close at this DTE, default 21 *)
  ; roll_dte : int           (** Roll to next month at this DTE, default 10 *)
  ; profit_target_pct : float  (** Close at this % of max profit, default 0.50 *)
  ; loss_limit_pct : float   (** Close at this % loss of premium, default 2.0 *)
  }

let default_config =
  { exit_dte = 21
  ; roll_dte = 10
  ; profit_target_pct = 0.50
  ; loss_limit_pct = 2.0
  }

type roll_action =
  | Close_profit of string   (** Close for profit — reason *)
  | Close_expiry of string   (** Close approaching expiry — reason *)
  | Roll_forward of string   (** Close + reopen next month — reason *)
  | No_action

(** Check a single position for roll/close signals. *)
let check_position ~(config : config) ~(entry_price_cents : int)
    ~(current_price_cents : int) ~(days_to_expiry : int)
    ~(is_short : bool) : roll_action =
  let dte = days_to_expiry in

  (* Profit check (for short positions: profit = entry - current) *)
  if is_short then begin
    let profit_pct = if entry_price_cents > 0
      then Float.of_int (entry_price_cents - current_price_cents)
           /. Float.of_int entry_price_cents
      else 0.0 in
    if Float.(profit_pct >= config.profit_target_pct) then
      Close_profit (sprintf "profit %.0f%% >= %.0f%% target"
        (profit_pct *. 100.0) (config.profit_target_pct *. 100.0))
    else if Float.(Float.neg profit_pct >= config.loss_limit_pct) then
      Close_expiry (sprintf "loss %.0f%% >= %.0f%% limit"
        (Float.neg profit_pct *. 100.0) (config.loss_limit_pct *. 100.0))
    else if dte <= config.roll_dte then
      Roll_forward (sprintf "DTE=%d <= %d, roll to next month" dte config.roll_dte)
    else if dte <= config.exit_dte then
      Close_expiry (sprintf "DTE=%d <= %d, close approaching expiry" dte config.exit_dte)
    else
      No_action
  end
  (* For long positions: just DTE-based management *)
  else begin
    if dte <= config.roll_dte then
      Roll_forward (sprintf "DTE=%d <= %d, roll long position" dte config.roll_dte)
    else if dte <= config.exit_dte then
      Close_expiry (sprintf "DTE=%d <= %d, close long approaching expiry" dte config.exit_dte)
    else
      No_action
  end

(** Generate close signals for positions that need rolling/closing.
    Called before strategy-specific on_tick signals. *)
let generate_roll_signals
    ~(config : config)
    ~(positions : (string * int * int * int * bool) list)
    (* (occ_symbol, entry_cents, current_cents, dte, is_short) *)
  : Strategy_intf.signal list =
  List.filter_map positions ~f:(fun (occ_sym, entry, current, dte, is_short) ->
    match check_position ~config ~entry_price_cents:entry
            ~current_price_cents:current ~days_to_expiry:dte ~is_short with
    | No_action -> None
    | Close_profit reason | Close_expiry reason | Roll_forward reason ->
      (* Emit close signal — parse OCC symbol for strike/expiry/type.
         OCC format: UNDERLYING + YYMMDD + C/P + STRIKE*1000 (21 chars total)
         e.g. "SPY   260417C00550000" = SPY 2026-04-17 Call $550 *)
      let sym_len = String.length occ_sym in
      let underlying = String.rstrip (String.prefix occ_sym (Int.max 0 (sym_len - 15))) in
      let side = if is_short then Buy else Sell in  (* close = opposite side *)
      (* Parse strike from last 8 chars: SSSSSSSS / 1000.0 *)
      let strike_cents =
        if sym_len >= 15 then
          try Float.to_int (Float.of_string (String.suffix occ_sym 8) /. 10.0)
          with _ -> current  (* fallback to current if parse fails *)
        else current in
      (* Parse option type from position 6-from-end after date *)
      let option_type =
        if sym_len >= 15 then
          let cp_char = String.get occ_sym (sym_len - 9) in
          if Char.equal cp_char 'P' then Put else Call
        else Call in
      (* Parse expiry date from 6 chars after underlying *)
      let expiry =
        if sym_len >= 15 then
          let date_str = String.sub occ_sym ~pos:(sym_len - 15) ~len:6 in
          try
            let y = 2000 + Int.of_string (String.prefix date_str 2) in
            let m = Int.of_string (String.sub date_str ~pos:2 ~len:2) in
            let d = Int.of_string (String.suffix date_str 2) in
            Date.create_exn ~y ~m:(Month.of_int_exn m) ~d
          with _ -> Date.today ~zone:Time_float.Zone.utc
        else Date.today ~zone:Time_float.Zone.utc in
      Some Strategy_intf.{
        instrument = Option {
          underlying;
          strike_cents;
          expiry;
          option_type;
          style = American;
          multiplier = 100;
          exchange = Alpaca;
        };
        side;
        price_cents = current;
        quantity = 1;
        reason = sprintf "ROLL: %s — %s" occ_sym reason;
      }
  )
