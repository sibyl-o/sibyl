(** Tests for TOML config loader. *)

open! Core

(* ── Parse valid TOML ──────────────────────── *)

let test_parse_valid_toml () =
  let path = "/tmp/sibyl_dx_test_config.toml" in
  Out_channel.write_all path ~data:{|
# Test config
[exchange]
paper_mode = true
testnet = false

[risk]
max_abs_delta = 50.0
initial_balance_cents = 500000

[strategy]
name = "delta_hedge"

[delta_hedge]
hedge_tolerance = 1.0
hedge_instrument = "ETH-PERPETUAL"
max_hedge_lots = 5
rebalance_interval_s = 30.0

[general]
instruments = ["BTC-PERPETUAL", "BTC-28MAR26-100000-C"]
checkpoint_path = "/tmp/test_ckpt.json"
log_level = "debug"
rate = 0.04
|};
  (* Clear env vars that would override *)
  let config = Sibyl_config.Config.load path in
  Alcotest.(check bool) "paper" true config.exchange.paper_mode;
  Alcotest.(check (float 0.01)) "delta limit" 50.0 config.risk.max_abs_delta;
  Alcotest.(check int) "balance" 500000 config.risk.initial_balance_cents;
  Alcotest.(check string) "strategy" "delta_hedge" config.strategy.name;
  Alcotest.(check string) "checkpoint" "/tmp/test_ckpt.json" config.checkpoint_path;
  Alcotest.(check string) "log level" "debug" config.log_level;
  Alcotest.(check (float 0.001)) "rate" 0.04 config.rate;
  match config.strategy.delta_hedge with
  | Some dh ->
    Alcotest.(check (float 0.01)) "tolerance" 1.0 dh.hedge_tolerance;
    Alcotest.(check string) "hedge inst" "ETH-PERPETUAL" dh.hedge_instrument;
    Alcotest.(check int) "max lots" 5 dh.max_hedge_lots;
    Alcotest.(check (float 0.01)) "interval" 30.0 dh.rebalance_interval_s
  | None -> Alcotest.fail "expected delta_hedge config"

(* ── Missing file → defaults ───────────────── *)

let test_missing_file_defaults () =
  let config = Sibyl_config.Config.load "/tmp/nonexistent_config_99999.toml" in
  let default = Sibyl_config.Schema.default in
  Alcotest.(check string) "strategy" default.strategy.name config.strategy.name;
  Alcotest.(check (float 0.01)) "delta" default.risk.max_abs_delta config.risk.max_abs_delta;
  Alcotest.(check int) "balance" default.risk.initial_balance_cents config.risk.initial_balance_cents

(* ── Instruments list ──────────────────────── *)

let test_instruments_list () =
  let path = "/tmp/sibyl_dx_test_inst.toml" in
  Out_channel.write_all path ~data:{|
[general]
instruments = ["BTC-PERPETUAL", "ETH-PERPETUAL", "BTC-28MAR26-100000-C"]
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check int) "3 instruments" 3 (List.length config.instruments);
  Alcotest.(check string) "first" "BTC-PERPETUAL" (List.nth_exn config.instruments 0);
  Alcotest.(check string) "second" "ETH-PERPETUAL" (List.nth_exn config.instruments 1)

(* ── Invalid TOML → defaults (graceful) ────── *)

let test_invalid_toml () =
  let path = "/tmp/sibyl_dx_test_bad.toml" in
  Out_channel.write_all path ~data:{|
this is not valid toml at all !!!
[[[nested]]]
garbage = {{{
|};
  (* Should not crash — gracefully returns defaults *)
  let config = Sibyl_config.Config.load path in
  Alcotest.(check string) "fallback strategy" "delta_hedge" config.strategy.name

(* ── Seed-config single-line instruments shape ──
   parse_toml is line-oriented: any line without an "=" is dropped, so a
   multi-line `instruments = [\n "A",\n "B",\n]` array would parse as a
   single bogus "[" instrument (the unterminated "[" value fails
   parse_string_list's prefix/suffix check and falls through to [s]).
   This mirrors the real configs/paper_alpaca_*.toml seed shape (Phase-4
   seed wave) — single-line array, comment on the preceding line — and
   pins that it parses to the full ticker list, not "[". *)

let test_seed_config_single_line_instruments () =
  let path = "/tmp/sibyl_dx_test_seed_shape.toml" in
  Out_channel.write_all path ~data:{|
[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_seed_shape_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
# Index leg + the most-liquid constituents for the single-name legs.
instruments = ["SPY", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]

[strategy]
name = "dispersion"

[risk]
initial_balance_cents = 1000000
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check int) "6 instruments, not 1 bogus '['" 6
    (List.length config.instruments);
  Alcotest.(check bool) "no instrument is a bare '['" false
    (List.mem config.instruments "[" ~equal:String.equal);
  Alcotest.(check string) "first" "SPY" (List.hd_exn config.instruments);
  Alcotest.(check int) "balance" 1_000_000 config.risk.initial_balance_cents

(* ── Log path ──────────────────────────────── *)

let test_log_path () =
  let path = "/tmp/sibyl_dx_test_logpath.toml" in
  Out_channel.write_all path ~data:{|
[general]
log_path = "/tmp/test.jsonl"
|};
  let config = Sibyl_config.Config.load path in
  match config.log_path with
  | Some p -> Alcotest.(check string) "log path" "/tmp/test.jsonl" p
  | None -> Alcotest.fail "expected log_path"

(* ── Default delta_hedge always present ────── *)

let test_default_has_delta_hedge () =
  let config = Sibyl_config.Config.load "/tmp/nonexistent.toml" in
  match config.strategy.delta_hedge with
  | Some dh ->
    Alcotest.(check (float 0.01)) "default tolerance"
      Sibyl_config.Schema.default_delta_hedge.hedge_tolerance
      dh.hedge_tolerance
  | None -> Alcotest.fail "default should have delta_hedge"

(* ── Cycle timeout default ───────────────────── *)

let test_cycle_timeout_default () =
  let config = Sibyl_config.Schema.default in
  Alcotest.(check (float 0.01)) "cycle_timeout_s" 30.0 config.cycle_timeout_s

(* ── IPC heartbeat timeout default ──────────── *)

let test_ipc_heartbeat_timeout_default () =
  let config = Sibyl_config.Schema.default in
  Alcotest.(check (float 0.01)) "ipc_heartbeat_timeout_s" 60.0 config.ipc_heartbeat_timeout_s

(* ── Exchange dispatch ────────────────────────── *)

let test_alpaca_exchange_config () =
  let path = "/tmp/sibyl_dx_test_alpaca_config.toml" in
  Out_channel.write_all path ~data:{|
[exchange]
exchange = "alpaca"
paper_mode = true

[general]
instruments = ["AAPL250620C00150000"]
rate = 0.045

[risk]
initial_balance_cents = 2500000

[strategy]
name = "delta_hedge"

[delta_hedge]
hedge_instrument = "AAPL"
hedge_tolerance = 5.0
max_hedge_lots = 200
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check bool) "exchange is Alpaca" true
    (Sibyl_contract.Instrument.equal_exchange config.exchange.exchange
       Sibyl_contract.Instrument.Alpaca);
  Alcotest.(check bool) "paper" true config.exchange.paper_mode;
  Alcotest.(check int) "balance" 2500000 config.risk.initial_balance_cents;
  Alcotest.(check (float 0.001)) "rate" 0.045 config.rate;
  Alcotest.(check string) "instrument" "AAPL250620C00150000"
    (List.hd_exn config.instruments);
  match config.strategy.delta_hedge with
  | Some dh ->
    Alcotest.(check string) "hedge inst" "AAPL" dh.hedge_instrument;
    Alcotest.(check (float 0.01)) "tolerance" 5.0 dh.hedge_tolerance;
    Alcotest.(check int) "max lots" 200 dh.max_hedge_lots
  | None -> Alcotest.fail "expected delta_hedge config"

let test_default_exchange_is_deribit () =
  let config = Sibyl_config.Config.load "/tmp/nonexistent_exchange_99999.toml" in
  Alcotest.(check bool) "default is Deribit" true
    (Sibyl_contract.Instrument.equal_exchange config.exchange.exchange
       Sibyl_contract.Instrument.Deribit)

let test_explicit_deribit_exchange () =
  let path = "/tmp/sibyl_dx_test_deribit_explicit.toml" in
  Out_channel.write_all path ~data:{|
[exchange]
exchange = "deribit"
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check bool) "explicit Deribit" true
    (Sibyl_contract.Instrument.equal_exchange config.exchange.exchange
       Sibyl_contract.Instrument.Deribit)

(* ── Runner ─────────────────────────────────── *)


(* ── Daily-loss day basis ──────────────────────

   Four dx books run against four venues -- Alpaca equity options, Kalshi
   binaries, IBKR futures, crypto -- and every one of them derived its
   daily-loss day in UTC. For the Kalshi book that put the reset at 20:00
   Eastern, in the middle of the evening slate it trades. The venue's calendar
   is a property of the book, so it is declared in the book's own config. *)

let test_day_basis_is_read_from_the_risk_section () =
  let path = "/tmp/sibyl_dx_test_day_basis.toml" in
  Out_channel.write_all path ~data:{|
[risk]
day_basis = "KALSHI_ET"
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check string) "declared basis is carried through" "KALSHI_ET"
    config.risk.day_basis;
  (* The string is only a declaration until something resolves it; the resolver
     is what a mis-typed basis has to fail on. *)
  Alcotest.(check bool) "and it resolves" true
    (Sibyl_risk.Civil.equal Sibyl_risk.Civil.Kalshi_et
       (Sibyl_risk.Civil.of_name_exn config.risk.day_basis))

let test_day_basis_defaults_to_internal_utc () =
  (* A config that does not declare one still starts, on UTC, keeping the
     behaviour it has today -- but the config layer reports EMPTY rather than
     "INTERNAL_UTC", so the engine can tell "declared UTC" from "said nothing" and
     warn about the second. UTC stays available as an explicit CHOICE with a name
     on it; what is removed is UTC arriving silently. *)
  let path = "/tmp/sibyl_dx_test_no_day_basis.toml" in
  Out_channel.write_all path ~data:{|
[risk]
max_abs_delta = 50.0
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check string) "an undeclared basis is reported as empty, not as UTC"
    "" config.risk.day_basis

let test_the_shipped_dx_configs_all_declare_a_basis () =
  (* The point of the change. A default that silently applies to the production
     books would leave the defect in place under a better name, so each shipped
     book states its venue's calendar and this asserts they did. *)
  let expected =
    [ "paper_kalshi_dx", "KALSHI_ET"
    ; "paper_alpaca_dx_full", "NYSE_SESSION"
    ; "paper_ibkr_dx", "CME_TRADE_DATE"
    ; "paper_crypto_dx", "VENUE_UTC"
      (* Added #2182. The four above were the whole list, and they are not the
         books this engine runs: `sibyl-dx-paper`'s ExecStart names
         paper_alpaca_delta_hedge.toml, which appeared in no list and ran on UTC
         for a day after the other four were declared. A per-file list cannot
         notice the NEXT unnamed file, so the enumerating gate is
         scripts/check_day_basis_declared.py, which derives the set from each
         unit's ExecStart. Both are kept: this one pins the exact calendar a book
         is seated on, through the engine's own resolver. *)
    ; "paper_alpaca_delta_hedge", "NYSE_SESSION"
    ; "paper_alpaca_covered_call", "NYSE_SESSION"
    ]
  in
  (* Probe for one of the FILES, not for a directory named configs/.

     There are two such directories -- the repo's configs/ and ocaml/configs/ --
     and which one a relative path reaches depends on the cwd, which differs
     between `dune test` and `dune exec`. Worse, Config.load returns the full
     default config for a file that does not exist (see test_missing_file_
     defaults), so pointing at the wrong directory does not raise: it silently
     asserts against defaults and reports whatever the default happens to be. *)
  let root =
    let candidates = [ "../../../../configs"; "../../../configs"; "configs"; "../configs" ] in
    let has_the_books dir =
      Sys_unix.file_exists_exn (Filename.concat dir "paper_kalshi_dx.toml")
    in
    match List.find candidates ~f:has_the_books with
    | Some p -> p
    | None -> failwith "the dx paper configs were not found from any candidate location"
  in
  List.iter expected ~f:(fun (name, basis) ->
    let path = Filename.concat root (name ^ ".toml") in
    let config = Sibyl_config.Config.load path in
    Alcotest.(check string)
      (Printf.sprintf "%s declares its venue calendar" name)
      basis
      config.risk.day_basis;
    (* Resolve the shipped value through the SAME function the engine hands it
       to ([Civil.of_declared], bin/main.ml), and pin the variant it returns --
       not merely that it resolves. A declared name that does not resolve would
       crash the book at startup; one that resolved to the wrong calendar would
       run the wrong daily-loss day and look healthy. *)
    Alcotest.(check bool)
      (Printf.sprintf "%s is seated on %s by the engine's own resolver" name basis)
      true
      (Sibyl_risk.Civil.equal
         (Sibyl_risk.Civil.of_name_exn basis)
         (Sibyl_risk.Civil.of_declared config.risk.day_basis)))

let test_signal_admission_config () =
  let base = Core_unix.mkdtemp
      (Stdlib.Filename.get_temp_dir_name () ^/ "sibyl_signal_config_") in
  let path = base ^/ "config.toml" in
  let load text = Out_channel.write_all path ~data:("[signal_consumer]\nenabled = false\n" ^ text);
    Sibyl_config.Config.load path in
  let config = load "max_age_s = 90.0\ndefault_quantity = 2\nmax_quantity = 4\n" in
  let sc = Option.value_exn config.signal_consumer in
  Alcotest.(check (float 0.)) "explicit TTL retained even while disabled" 90. sc.max_age_s;
  Alcotest.(check bool) "still disabled" false sc.enabled;
  Alcotest.(check (float 0.)) "default TTL" 300.
    (Option.value_exn (load "").signal_consumer).max_age_s;
  List.iter ["max_age_s = 0"; "max_age_s = -1"; "max_age_s = nan";
             "max_age_s = inf"; "max_age_s = bad"; "default_quantity = 0";
             "default_quantity = bad"; "max_quantity = -1";
             "default_quantity = 11\nmax_quantity = 10"] ~f:(fun text ->
    Alcotest.(check bool) ("refused " ^ text) true
      (Result.is_error (Result.try_with (fun () -> load text))))

let () =
  Alcotest.run
    "config"
    [ ( "signal_admission", [Alcotest.test_case "config" `Quick test_signal_admission_config] )
    ; ( "parsing"
      , [ Alcotest.test_case "valid_toml" `Quick test_parse_valid_toml
        ; Alcotest.test_case "invalid_toml" `Quick test_invalid_toml
        ] )
    ; ( "defaults"
      , [ Alcotest.test_case "missing_file" `Quick test_missing_file_defaults
        ; Alcotest.test_case "default_delta_hedge" `Quick test_default_has_delta_hedge
        ; Alcotest.test_case "cycle_timeout_default" `Quick test_cycle_timeout_default
        ; Alcotest.test_case "ipc_heartbeat_default" `Quick test_ipc_heartbeat_timeout_default
        ] )
    ; ( "features"
      , [ Alcotest.test_case "instruments" `Quick test_instruments_list
        ; Alcotest.test_case "seed_config_single_line_instruments" `Quick
            test_seed_config_single_line_instruments
        ; Alcotest.test_case "log_path" `Quick test_log_path
        ] )
    ; ( "day_basis"
      , [ Alcotest.test_case "read_from_risk_section" `Quick
            test_day_basis_is_read_from_the_risk_section
        ; Alcotest.test_case "defaults_to_internal_utc" `Quick
            test_day_basis_defaults_to_internal_utc
        ; Alcotest.test_case "shipped_dx_configs_declare_one" `Quick
            test_the_shipped_dx_configs_all_declare_a_basis
        ] )
    ; ( "exchange"
      , [ Alcotest.test_case "alpaca_config" `Quick test_alpaca_exchange_config
        ; Alcotest.test_case "default_deribit" `Quick test_default_exchange_is_deribit
        ; Alcotest.test_case "explicit_deribit" `Quick test_explicit_deribit_exchange
        ] )
    ]
