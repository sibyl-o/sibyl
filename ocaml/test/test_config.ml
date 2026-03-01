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

let () =
  Alcotest.run
    "config"
    [ ( "parsing"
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
        ; Alcotest.test_case "log_path" `Quick test_log_path
        ] )
    ; ( "exchange"
      , [ Alcotest.test_case "alpaca_config" `Quick test_alpaca_exchange_config
        ; Alcotest.test_case "default_deribit" `Quick test_default_exchange_is_deribit
        ; Alcotest.test_case "explicit_deribit" `Quick test_explicit_deribit_exchange
        ] )
    ]
