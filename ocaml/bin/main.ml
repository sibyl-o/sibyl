(** Sibyl-DX CLI — derivatives trading system.

    Built with Core_command for structured argument parsing.

    Usage:
      sibyl-dx price --instrument "BTC-28MAR26-100000-C" --spot 95000 --vol 0.65
      sibyl-dx risk --show
      sibyl-dx paper --exchange deribit *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_pricing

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

(* ── Paper subcommand (stub) ─────────────────── *)

let paper_command =
  Command.basic
    ~summary:"Run paper trading session (Phase 2)"
    (let%map_open.Command exchange =
       flag
         "-exchange"
         (optional_with_default "deribit" string)
         ~doc:"STRING Exchange to simulate (default: deribit)"
     in
     fun () ->
       printf "\n";
       printf "  Paper trading mode (exchange: %s)\n" exchange;
       printf "  Status: Phase 2 — not yet implemented\n";
       printf "  Use 'sibyl-dx price' for option pricing.\n";
       printf "\n")

(* ── Main ────────────────────────────────────── *)

let command =
  Command.group
    ~summary:"Sibyl-DX: Derivatives trading system"
    [ "price", price_command
    ; "iv", iv_command
    ; "risk", risk_command
    ; "paper", paper_command
    ]

let () = Command_unix.run ~version:"0.1.0" command
