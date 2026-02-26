(** Sibyl-DX CLI — derivatives trading system.

    Built with Core_command for structured argument parsing.

    Usage:
      sibyl-dx price -spot 95000 -strike 100000 -vol 0.65
      sibyl-dx iv -spot 95000 -strike 100000 -price 5000
      sibyl-dx risk -show
      sibyl-dx paper -exchange deribit -testnet -instrument BTC-PERPETUAL *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_pricing

(* Note: We do NOT open Async at top level because it shadows printf
   with a buffered Async.Writer version that won't flush in Command.basic.
   Async is opened only in the paper_command async block. *)

(* ── Price subcommand ────────────────────────── *)

let price_command =
  Command.basic
    ~summary:"Price an option and compute Greeks"
    (let%map_open.Command spot =
       flag "-spot" (required float) ~doc:"FLOAT Spot price (dollars)"
     and strike =
       flag "-strike" (required float) ~doc:"FLOAT Strike price (dollars)"
     and vol = flag "-vol" (required float) ~doc:"FLOAT Implied volatility (e.g. 0.65)"
     and tte =
       flag
         "-tte"
         (optional_with_default 30.0 float)
         ~doc:"FLOAT Time to expiry in days (default: 30)"
     and rate =
       flag
         "-rate"
         (optional_with_default 0.05 float)
         ~doc:"FLOAT Risk-free rate (default: 0.05)"
     and is_put =
       flag "-put" no_arg ~doc:" Price a put (default: call)"
     in
     fun () ->
       let option_type = if is_put then Put else Call in
       let params =
         Black_scholes.
           { spot
           ; strike
           ; tte = tte /. 365.0
           ; vol
           ; rate
           ; option_type
           }
       in
       match Black_scholes.price_and_greeks params with
       | Ok result ->
         let ot_str = match option_type with Call -> "CALL" | Put -> "PUT" in
         printf "\n";
         printf "  Instrument : %s %.0f %s\n" "—" strike ot_str;
         printf "  Spot       : $%.2f\n" spot;
         printf "  Strike     : $%.2f\n" strike;
         printf "  Vol        : %.1f%%\n" (vol *. 100.0);
         printf "  TTE        : %.1f days\n" tte;
         printf "  Rate       : %.2f%%\n" (rate *. 100.0);
         printf "\n";
         printf "  Price      : $%.4f\n" result.price;
         printf "  Greeks     : %s\n" (Sibyl_contract.Greeks.to_string result.greeks);
         printf "\n"
       | Error e ->
         eprintf "Error: %s\n" (Sexp.to_string_hum (Black_scholes.sexp_of_error e)))

(* ── IV subcommand ───────────────────────────── *)

let iv_command =
  Command.basic
    ~summary:"Compute implied volatility from market price"
    (let%map_open.Command spot =
       flag "-spot" (required float) ~doc:"FLOAT Spot price"
     and strike = flag "-strike" (required float) ~doc:"FLOAT Strike price"
     and market_price =
       flag "-price" (required float) ~doc:"FLOAT Market price of the option"
     and tte =
       flag
         "-tte"
         (optional_with_default 30.0 float)
         ~doc:"FLOAT Time to expiry in days (default: 30)"
     and rate =
       flag
         "-rate"
         (optional_with_default 0.05 float)
         ~doc:"FLOAT Risk-free rate (default: 0.05)"
     and is_put = flag "-put" no_arg ~doc:" Compute IV for a put (default: call)" in
     fun () ->
       let option_type = if is_put then Put else Call in
       match
         Black_scholes.implied_vol
           ~spot
           ~strike
           ~tte:(tte /. 365.0)
           ~rate
           ~option_type
           ~market_price
           ()
       with
       | Some iv ->
         printf "\n  Implied Vol : %.4f (%.2f%%)\n\n" iv (iv *. 100.0)
       | None ->
         eprintf "Error: IV solver did not converge\n")

(* ── Risk subcommand ─────────────────────────── *)

let risk_command =
  Command.basic
    ~summary:"Show risk state (portfolio Greeks, limits)"
    (let%map_open.Command _show =
       flag "-show" no_arg ~doc:" Show current risk state"
     in
     fun () ->
       let limits = Sibyl_risk.Greeks_risk.default_limits in
       printf "\n";
       printf "  Risk Limits (Phase 1 defaults):\n";
       printf "    Max |Δ|  : %.0f\n" limits.max_abs_delta;
       printf "    Max |Γ|  : %.0f\n" limits.max_abs_gamma;
       printf "    Max |ν|  : %.0f\n" limits.max_abs_vega;
       printf "    Max conc : %.0f%%\n" (limits.max_concentration *. 100.0);
       printf "\n";
       printf "  Portfolio Greeks: (no positions)\n";
       printf "    %s\n" (Sibyl_contract.Greeks.to_string Sibyl_contract.Greeks.zero);
       printf "\n")

(* ── Paper subcommand (async — connects to Deribit for live data) ── *)

let paper_command =
  Async.Command.async_or_error
    ~summary:"Run paper trading session with live market data"
    (let%map_open.Command exchange =
       flag
         "-exchange"
         (optional_with_default "deribit" string)
         ~doc:"STRING Exchange to simulate (default: deribit)"
     and testnet =
       flag "-testnet" no_arg ~doc:" Use testnet (default: true for Deribit)"
     and instrument =
       flag "-instrument" (optional string)
         ~doc:"STRING Instrument to monitor (e.g. BTC-PERPETUAL)"
     in
     fun () ->
       let open Async in
       let _testnet = testnet in
       Core.printf "\n";
       Core.printf "  Sibyl-DX Paper Trading\n";
       Core.printf "  Exchange   : %s\n" exchange;
       Core.printf "  Testnet    : %b\n" testnet;
       Core.printf "  Instrument : %s\n"
         (Option.value instrument ~default:"(none — specify with -instrument)");
       Core.printf "\n";
       (* Connect paper client *)
       let%bind paper_result = Sibyl_exchange.Paper.connect () in
       match paper_result with
       | Error e ->
         return (Error (Error.of_string e))
       | Ok conn ->
         let%bind balance_result = Sibyl_exchange.Paper.get_balance conn in
         (match balance_result with
          | Ok bal ->
            Core.printf "  Balance    : $%d.%02d\n"
              (bal.available_cents / 100)
              (bal.available_cents mod 100);
            Core.printf "  Status     : Connected (paper mode)\n";
            Core.printf "\n"
          | Error e ->
            Core.printf "  Balance    : error (%s)\n" e);
         (* If instrument specified, show orderbook info *)
         (match instrument with
          | Some inst_str ->
            (match Sibyl_exchange.Deribit.parse_instrument_name inst_str with
             | Some inst ->
               Core.printf "  Parsed     : %s\n" (instrument_to_string inst);
               Core.printf "\n"
             | None ->
               Core.printf "  Warning    : could not parse instrument '%s'\n\n" inst_str)
          | None -> ());
         Core.printf "  Paper trading ready. Use Ctrl-C to exit.\n\n";
         return (Ok ()))

(* ── Main ────────────────────────────────────── *)

let command =
  Command.group
    ~summary:"Sibyl-DX: Derivatives trading system"
    [ "price", price_command
    ; "iv", iv_command
    ; "risk", risk_command
    ; "paper", paper_command
    ]

let () = Command_unix.run ~version:"0.2.0" command
