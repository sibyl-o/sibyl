(** Tests for Phase 15 config wiring — validates that config files parse
    correctly and produce the expected runtime objects for paper/live commands. *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let load_project_config name =
  (* Test runner cwd is _build/default/test; project configs are 3 levels up *)
  let candidates =
    [ sprintf "configs/%s" name                    (* from project root *)
    ; sprintf "../../../configs/%s" name           (* from _build/default/test *)
    ; sprintf "../../configs/%s" name              (* from _build/default *)
    ]
  in
  match List.find candidates ~f:Stdlib.Sys.file_exists with
  | Some path -> Sibyl_config.Config.load path
  | None ->
    (* Write a minimal fallback — tests still validate the parser *)
    failwith (sprintf "Cannot find config file: %s" name)

(* ── Test: delta_hedge config ────────────────── *)

let test_context_delta_hedge () =
  let config = load_project_config "paper_delta_hedge.toml" in
  Alcotest.(check string) "strategy" "delta_hedge" config.strategy.name;
  (match config.strategy.delta_hedge with
   | Some dh ->
     Alcotest.(check (float 0.01)) "tolerance" 0.5 dh.hedge_tolerance;
     Alcotest.(check string) "hedge inst" "BTC-PERPETUAL" dh.hedge_instrument;
     Alcotest.(check int) "max lots" 10 dh.max_hedge_lots
   | None -> Alcotest.fail "expected delta_hedge config");
  Alcotest.(check bool) "paper mode" true config.exchange.paper_mode

(* ── Test: vol_arb config ────────────────────── *)

let test_context_vol_arb () =
  let config = load_project_config "paper_vol_arb.toml" in
  Alcotest.(check string) "strategy" "vol_arb" config.strategy.name;
  match config.strategy.vol_arb with
  | Some va ->
    Alcotest.(check (float 0.01)) "entry_z" 2.0 va.entry_z;
    Alcotest.(check (float 0.01)) "exit_z" 0.5 va.exit_z;
    Alcotest.(check int) "max_lots" 5 va.max_lots
  | None -> Alcotest.fail "expected vol_arb config"

(* ── Test: market_maker config ───────────────── *)

let test_context_market_maker () =
  let config = load_project_config "paper_market_maker.toml" in
  Alcotest.(check string) "strategy" "market_maker" config.strategy.name;
  match config.strategy.market_maker with
  | Some mm ->
    Alcotest.(check (float 0.0001)) "gamma" 0.001 mm.gamma;
    Alcotest.(check int) "max_position" 10 mm.max_position;
    Alcotest.(check string) "instrument" "BTC-PERPETUAL" mm.mm_instrument
  | None -> Alcotest.fail "expected market_maker config"

(* ── Test: margin_gate parsed from TOML ──────── *)

let test_context_margin_gate () =
  let config = load_project_config "paper_delta_hedge.toml" in
  match config.margin_gate with
  | Some mg ->
    Alcotest.(check (float 0.01)) "warn" 0.60 mg.warn_threshold;
    Alcotest.(check (float 0.01)) "block" 0.80 mg.block_threshold;
    Alcotest.(check (float 0.01)) "min_scale" 0.30 mg.min_scale;
    Alcotest.(check bool) "enabled" true mg.enabled
  | None -> Alcotest.fail "expected margin_gate config"

(* ── Test: signal_consumer parsed ────────────── *)

let test_context_signal_consumer () =
  let config = load_project_config "paper_delta_hedge.toml" in
  match config.signal_consumer with
  | Some sc ->
    Alcotest.(check int) "default_qty" 1 sc.default_quantity;
    Alcotest.(check int) "max_qty" 5 sc.max_quantity;
    Alcotest.(check bool) "enabled" false sc.enabled
  | None -> Alcotest.fail "expected signal_consumer config"

(* ── Test: reconciliation parsed ─────────────── *)

let test_context_reconciliation () =
  let config = load_project_config "paper_delta_hedge.toml" in
  match config.reconciliation with
  | Some rc ->
    Alcotest.(check int) "interval" 60 rc.interval;
    Alcotest.(check bool) "flatten" false rc.flatten_mismatches
  | None -> Alcotest.fail "expected reconciliation config"

(* ── Test: testnet config has all gates ──────── *)

let test_context_all_gates () =
  let config = load_project_config "testnet_delta_hedge.toml" in
  Alcotest.(check bool) "not paper" false config.exchange.paper_mode;
  Alcotest.(check bool) "testnet" true config.exchange.testnet;
  Alcotest.(check string) "strategy" "delta_hedge" config.strategy.name;
  (* All optional gates should be present *)
  Alcotest.(check bool) "margin_gate" true (Option.is_some config.margin_gate);
  Alcotest.(check bool) "signal_consumer" true (Option.is_some config.signal_consumer);
  Alcotest.(check bool) "reconciliation" true (Option.is_some config.reconciliation);
  Alcotest.(check bool) "liquidity" true (Option.is_some config.liquidity);
  Alcotest.(check bool) "data_quality" true (Option.is_some config.data_quality);
  (* Verify conservative risk params *)
  Alcotest.(check (float 0.01)) "max_delta" 50.0 config.risk.max_abs_delta;
  Alcotest.(check (float 0.001)) "max_loss" 0.05 config.risk.max_daily_loss_pct;
  (match config.margin_gate with
   | Some mg ->
     Alcotest.(check (float 0.01)) "warn" 0.50 mg.warn_threshold;
     Alcotest.(check (float 0.01)) "block" 0.70 mg.block_threshold
   | None -> ())

(* ── Test: minimal config — optional gates None ── *)

let test_context_minimal () =
  let path = "/tmp/sibyl_dx_test_minimal.toml" in
  Out_channel.write_all path ~data:{|
[general]
instruments = ["BTC-PERPETUAL"]
checkpoint_path = "/tmp/minimal.json"
log_level = "info"
rate = 0.05

[exchange]
paper_mode = true
testnet = true

[risk]
initial_balance_cents = 100000

[strategy]
name = "delta_hedge"

[delta_hedge]
hedge_tolerance = 1.0
hedge_instrument = "BTC-PERPETUAL"
max_hedge_lots = 3
rebalance_interval_s = 10.0
|};
  let config = Sibyl_config.Config.load path in
  Alcotest.(check bool) "no margin_gate" true (Option.is_none config.margin_gate);
  Alcotest.(check bool) "no signal_consumer" true (Option.is_none config.signal_consumer);
  Alcotest.(check bool) "no reconciliation" true (Option.is_none config.reconciliation);
  Alcotest.(check bool) "no liquidity" true (Option.is_none config.liquidity);
  Alcotest.(check bool) "no data_quality" true (Option.is_none config.data_quality);
  Alcotest.(check bool) "no cvar" true (Option.is_none config.cvar);
  Alcotest.(check bool) "no flash_crash" true (Option.is_none config.flash_crash)

(* ── Runner ─────────────────────────────────── *)

let () =
  Alcotest.run
    "live_wiring"
    [ ( "strategy_dispatch"
      , [ Alcotest.test_case "delta_hedge" `Quick test_context_delta_hedge
        ; Alcotest.test_case "vol_arb" `Quick test_context_vol_arb
        ; Alcotest.test_case "market_maker" `Quick test_context_market_maker
        ] )
    ; ( "phase14_gates"
      , [ Alcotest.test_case "margin_gate" `Quick test_context_margin_gate
        ; Alcotest.test_case "signal_consumer" `Quick test_context_signal_consumer
        ; Alcotest.test_case "reconciliation" `Quick test_context_reconciliation
        ] )
    ; ( "config_coverage"
      , [ Alcotest.test_case "all_gates" `Quick test_context_all_gates
        ; Alcotest.test_case "minimal" `Quick test_context_minimal
        ] )
    ]
