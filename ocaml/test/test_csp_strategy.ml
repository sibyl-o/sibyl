(** Alcotest suite for csp_strategy — guards the Festina conviction overlay.

    Covers:
    - conviction_min gate refuses composites below threshold
    - max_csp_per_sector cap prevents sector concentration
    - Stale festina_conviction.json (>168h) + require_festina=true → no signals
    - Missing festina_conviction.json + require_festina=true → no signals
    - Ticker absent from conviction set → not traded even with fresh IPC
    - The sector cap silently collapsing to a global cap when festina_map=None
      (the Phase F regression fence) *)

open! Core

(* ── Helpers ─────────────────────────────────── *)

let tmp_base () =
  (* See test_ipc_bridge.ml — mkdtemp eliminates /tmp collision flake. *)
  Core_unix.mkdtemp "/tmp/sibyl_dx_test_csp_"

let now_iso () =
  let now = Time_float.now () in
  Time_float.to_string_iso8601_basic now ~zone:Time_float.Zone.utc

let stale_iso () =
  (* 200h ago — well past the default festina_max_age_hours=168 *)
  let t = Time_float.sub (Time_float.now ())
    (Time_float.Span.of_hr 200.0) in
  Time_float.to_string_iso8601_basic t ~zone:Time_float.Zone.utc

let write_json ~base_dir ~filename ~json =
  let path = base_dir ^/ filename in
  Out_channel.write_all path ~data:(Yojson.Safe.to_string json)

let write_festina_conviction ~base_dir ~updated_at tickers =
  let json : Yojson.Safe.t = `Assoc
    [ "run_id", `Int 42
    ; "updated_at", `String updated_at
    ; "tickers", `List (List.map tickers ~f:(fun (ticker, verdict, composite, sector) ->
        `Assoc
          [ "ticker", `String ticker
          ; "verdict", `String verdict
          ; "composite", `Float composite
          ; "target_weight", `Float 0.05
          ; "sector", `String sector
          ]))
    ]
  in
  write_json ~base_dir ~filename:"festina_conviction.json" ~json

let write_options_market_data ~base_dir tickers =
  let json : Yojson.Safe.t = `Assoc
    [ "updated_at", `String (now_iso ())
    ; "tickers", `List (List.map tickers ~f:(fun ticker ->
        `Assoc
          [ "ticker", `String ticker
          ; "spot_price_cents", `Int 10000
          ; "iv_30d", `Float 0.30
          ; "rv_30d", `Float 0.25
          ; "iv_rank", `Float 70.0  (* above csp iv_rank_min=50 *)
          ; "iv_rv_spread", `Float 0.05
          ; "gex_sign", `Int 1  (* +1 = vol suppression, eligible *)
          ; "gex_zscore", `Float 0.5
          ; "max_pain_cents", `Int 10000
          ; "si_float_pct", `Float 0.05
          ; "squeeze_score", `Float 0.2
          ; "pc_ratio", `Float 0.8
          ; "inst_net_buying", `Float 0.0
          ; "insider_conviction", `Float 0.0
          ; "analyst_consensus", `Float 0.0
          ; "seasonal_return", `Float 0.0
          ; "dcf_upside", `Float 0.0
          ; "conviction", `Float 0.5
          ; "shares_held", `Int 0
          ; "updated_at", `String (now_iso ())
          ]))
    ]
  in
  write_json ~base_dir ~filename:"options_market_data.json" ~json

let write_options_chain ~base_dir tickers =
  let json : Yojson.Safe.t = `Assoc
    [ "total_contracts", `Int (List.length tickers)
    ; "updated_at", `String (now_iso ())
    ; "tickers", `List (List.map tickers ~f:(fun ticker ->
        `Assoc
          [ "underlying", `String ticker
          ; "contracts", `List
              [ `Assoc
                  [ "occ_symbol", `String (sprintf "%s260619P00095000" ticker)
                  ; "underlying", `String ticker
                  ; "strike", `Float 95.0
                  ; "expiry", `String "2026-06-19"
                  ; "type", `String "put"
                  ; "bid", `Float 1.20
                  ; "ask", `Float 1.30
                  ; "last", `Float 1.25
                  ; "volume", `Int 100
                  ; "oi", `Int 500
                  ; "iv", `Float 0.30
                  ; "delta", `Float (-0.25)
                  ; "gamma", `Float 0.02
                  ; "theta", `Float (-0.05)
                  ; "vega", `Float 0.10
                  ]
              ]
          ]))
    ]
  in
  write_json ~base_dir ~filename:"options_chain.json" ~json

let make_strategy_with_config ~base_dir ~config =
  let bridge = Sibyl_ipc.Bridge.create ~base_dir () in
  Sibyl_trading.Csp_strategy.create_strategy ~config ~bridge ()

let default_cfg = Sibyl_trading.Csp_strategy.default_config

(* ── Tests ────────────────────────────────── *)

let test_refuses_when_ipc_missing () =
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  (* No festina_conviction.json *)
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "no signals when IPC missing (require_festina=true)" 0 (List.length signals)

let test_refuses_when_ipc_stale () =
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  (* Stale IPC — 200h old, past 168h threshold *)
  write_festina_conviction ~base_dir ~updated_at:(stale_iso ())
    [ "MSFT", "HOLD", 0.75, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "no signals when IPC stale" 0 (List.length signals)

let test_refuses_when_ticker_not_in_set () =
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "AAPL", "HOLD", 0.80, "Information Technology" ];  (* different ticker *)
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "no signals for tickers absent from Festina set" 0 (List.length signals)

let test_refuses_when_composite_below_min () =
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "MSFT", "HOLD", 0.40, "Information Technology" ];  (* below 0.60 min *)
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "no signals when composite < conviction_min" 0 (List.length signals)

let test_emits_when_all_gates_pass () =
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "1 signal when Festina OK + IV rank OK + composite high" 1 (List.length signals)

let test_sector_cap_per_sector_not_global () =
  (* Three Healthcare names, max_csp_per_sector=2 → only 2 CSPs emitted.
     Tests the AXON/VRSK/ZTS scenario that motivated Phase C/F. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "AXON"; "VRSK"; "ZTS"; "MSFT" ];
  write_options_chain ~base_dir [ "AXON"; "VRSK"; "ZTS"; "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "AXON", "HOLD", 0.80, "Health Care"
    ; "VRSK", "HOLD", 0.75, "Health Care"
    ; "ZTS", "HOLD", 0.70, "Health Care"
    ; "MSFT", "HOLD", 0.85, "Information Technology"
    ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  (* Expect: 2 HC (cap) + 1 IT = 3 total.  Without the post-sort pass we'd get
     3 HC + 1 IT = 4, demonstrating the AXON/VRSK/ZTS pattern. *)
  Alcotest.(check int) "3 total signals (2 HC capped + 1 IT)" 3 (List.length signals)

let test_require_festina_false_no_ipc_allows_iv_rank_only () =
  (* Escape hatch: require_festina=false + no IPC → conviction gate off, sector
     cap off (festina_map=None). Only max_positions=5 bounds output. This is
     the Phase F fix: previously the sector cap collapsed to a global 2-cap. *)
  let base_dir = tmp_base () in
  let tickers = [ "A"; "B"; "C"; "D"; "E"; "F" ] in
  write_options_market_data ~base_dir tickers;
  write_options_chain ~base_dir tickers;
  (* No festina_conviction.json written *)
  let config = { default_cfg with require_festina = false } in
  let strat = make_strategy_with_config ~base_dir ~config in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  (* Prior bug: sector cap collapsed all to _unmapped → only 2 signals.
     Post-fix: max_positions=5 is the sole bound. *)
  Alcotest.(check int) "5 signals (max_positions) not 2 (collapsed sector cap)"
    5 (List.length signals)

(* ── Runner ─────────────────────────── *)

let () =
  Alcotest.run
    "csp_strategy"
    [ ( "festina_gate"
      , [ Alcotest.test_case "refuses when IPC missing" `Quick test_refuses_when_ipc_missing
        ; Alcotest.test_case "refuses when IPC stale" `Quick test_refuses_when_ipc_stale
        ; Alcotest.test_case "refuses tickers outside conviction set" `Quick test_refuses_when_ticker_not_in_set
        ; Alcotest.test_case "refuses composite below min" `Quick test_refuses_when_composite_below_min
        ; Alcotest.test_case "emits when all gates pass" `Quick test_emits_when_all_gates_pass
        ] )
    ; ( "sector_cap"
      , [ Alcotest.test_case "per-sector not global" `Quick test_sector_cap_per_sector_not_global
        ; Alcotest.test_case "escape hatch restores max_positions" `Quick test_require_festina_false_no_ipc_allows_iv_rank_only
        ] )
    ]
