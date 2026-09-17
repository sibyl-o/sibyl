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

(** [updated_at] is the WRITE's timestamp; [run_at] is the ALLOCATION's own.
    They default to the same instant, which is what a healthy Festina execute
    produces.  Driving them apart reproduces #2249's third defect — a fresh
    write carrying a months-old allocation — and [`Absent] reproduces a file
    written by a Python release that predates the stamp. *)
let write_festina_conviction ~base_dir ~updated_at ?(run_id = 42)
    ?(run_at = `Same) tickers =
  let run_at_field =
    match run_at with
    | `Same -> [ "run_at", `String updated_at ]
    | `Stamp s -> [ "run_at", `String s ]
    | `Absent -> []
  in
  let json : Yojson.Safe.t = `Assoc
    (run_at_field
     @ [ "run_id", `Int run_id
       ; "updated_at", `String updated_at
       ; "tickers", `List (List.map tickers ~f:(fun (ticker, verdict, composite, sector) ->
           `Assoc
             [ "ticker", `String ticker
             ; "verdict", `String verdict
             ; "composite", `Float composite
             ; "target_weight", `Float 0.05
             ; "sector", `String sector
             ]))
       ])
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

(* ── #2249: the staleness guard could not see a clobber ─────── *)

let test_fresh_write_of_stale_allocation_is_refused () =
  (* THE defect. A clobbering writer always stamps updated_at with `now`, so
     ageing the write alone calls every file fresh. Here the write is seconds
     old and the allocation inside it is 200h old — exactly the shape of the
     observed IPC: run_id=9 (2026-05-05) wearing a three-hour-old stamp. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    ~run_at:(`Stamp (stale_iso ()))
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int)
    "no signals: the WRITE is fresh but the ALLOCATION is 200h old" 0
    (List.length signals)

let test_absent_run_at_is_refused () =
  (* A queue from a writer that predates the stamp: the allocation's age is
     unknown, so it must fail CLOSED rather than be waved through. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_at:`Absent
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "no signals when run_at is absent" 0 (List.length signals)

let test_run_id_regression_is_refused () =
  (* The OCaml engine cannot query festina_runs for the newest run_id — it has
     no Postgres client. What it CAN do is refuse a run_id that goes backwards,
     because the sequence is monotonic. Serve run 102, then clobber with run 9
     (fully fresh stamps, as the unit test's fixture was) and the second tick
     must produce nothing. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:102
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  let first = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "run 102 is served" 1 (List.length first);
  (* Clobber: same file, older run, brand-new timestamps. *)
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:9
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let second = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "run 9 after run 102 is refused" 0 (List.length second)

let test_run_id_advance_is_accepted () =
  (* The regression guard must not freeze the book on a NORMAL rotation. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:102
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  ignore (strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state));
  (* Ticker rotates out of the conviction set on run 103 so the second tick is
     distinguishable from a cached first one, and no active position is held. *)
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:103
    [ "AAPL", "HOLD", 0.80, "Information Technology" ];
  let second = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "run 103 is accepted and applied" 0 (List.length second)

(* ── #2249: the 100%-rejection diagnostic ─────── *)

let test_gate_that_rejected_everything_names_the_first_total_gate () =
  (* 4 considered; iv_rank rejects 1, not_in_festina rejects the other 3 →
     not_in_festina saw 3 and rejected 3. *)
  let counts =
    [ "already_active", 0; "gex_sign", 0; "iv_rank", 1; "not_in_festina", 3 ]
  in
  let rejected g = List.Assoc.find counts g ~equal:String.equal |> Option.value ~default:0 in
  Alcotest.(check (option string))
    "names the gate that ate everything reaching it"
    (Some "not_in_festina")
    (Sibyl_trading.Csp_strategy.gate_that_rejected_everything ~considered:4 ~rejected)

let test_gate_diagnostic_silent_when_a_candidate_survives () =
  let counts = [ "iv_rank", 1; "not_in_festina", 2 ] in
  let rejected g = List.Assoc.find counts g ~equal:String.equal |> Option.value ~default:0 in
  Alcotest.(check (option string))
    "no gate rejected 100% — one of four survived"
    None
    (Sibyl_trading.Csp_strategy.gate_that_rejected_everything ~considered:4 ~rejected)

let test_gate_diagnostic_silent_on_an_empty_universe () =
  (* considered=0 is a DIFFERENT failure (no market data), reported separately
     as csp_no_universe. A gate that saw nothing has not rejected everything. *)
  let rejected _ = 0 in
  Alcotest.(check (option string))
    "an empty universe does not blame a gate"
    None
    (Sibyl_trading.Csp_strategy.gate_that_rejected_everything ~considered:0 ~rejected)

let test_conviction_gate_alone_can_eat_the_universe () =
  (* The production shape once the IPC is correct: every name present in the
     conviction set, every composite under conviction_min. The diagnostic must
     blame `conviction`, not `not_in_festina` — the two rejections point at
     opposite causes and the old code collapsed them into one boolean. *)
  let counts = [ "conviction", 3 ] in
  let rejected g = List.Assoc.find counts g ~equal:String.equal |> Option.value ~default:0 in
  Alcotest.(check (option string))
    "blames conviction, not the IPC"
    (Some "conviction")
    (Sibyl_trading.Csp_strategy.gate_that_rejected_everything ~considered:3 ~rejected)

(* ── #2249: the TOML must reach the gates ─────── *)

let load_toml body =
  let path = Core_unix.mkdtemp "/tmp/sibyl_dx_test_cspcfg_" ^/ "config.toml" in
  Out_channel.write_all path ~data:body;
  Sibyl_config.Config.load path

let test_no_csp_section_keeps_every_compiled_default () =
  (* The deploy-safety property: an existing config file that never heard of a
     [csp] section must produce byte-for-byte today's behaviour. *)
  let schema = load_toml {|
[strategy]
name = "csp"
|} in
  let cfg = Sibyl_trading.Csp_strategy.config_of_schema schema default_cfg in
  Alcotest.(check (float 1e-9)) "conviction_min" default_cfg.conviction_min cfg.conviction_min;
  Alcotest.(check (float 1e-9)) "iv_rank_min" default_cfg.iv_rank_min cfg.iv_rank_min;
  Alcotest.(check int) "max_positions" default_cfg.max_positions cfg.max_positions;
  Alcotest.(check bool) "require_festina" default_cfg.require_festina cfg.require_festina;
  Alcotest.(check int) "min_premium_cents" default_cfg.min_premium_cents cfg.min_premium_cents

let test_csp_section_overrides_reach_the_gates () =
  let schema = load_toml {|
[strategy]
name = "csp"

[csp]
conviction_min = 0.35
iv_rank_min = 40.0
max_positions = 7
require_festina = false
min_premium_cents = 50
|} in
  let cfg = Sibyl_trading.Csp_strategy.config_of_schema schema default_cfg in
  Alcotest.(check (float 1e-9)) "conviction_min from TOML" 0.35 cfg.conviction_min;
  Alcotest.(check (float 1e-9)) "iv_rank_min from TOML" 40.0 cfg.iv_rank_min;
  Alcotest.(check int) "max_positions from TOML" 7 cfg.max_positions;
  Alcotest.(check bool) "require_festina from TOML" false cfg.require_festina;
  Alcotest.(check int) "min_premium_cents from TOML" 50 cfg.min_premium_cents;
  (* Keys the file did not mention keep the compiled default. *)
  Alcotest.(check (float 1e-9))
    "unmentioned key keeps default" default_cfg.festina_max_age_hours
    cfg.festina_max_age_hours

let test_csp_section_is_ignored_for_another_strategy () =
  let schema = load_toml {|
[strategy]
name = "delta_hedge"

[csp]
conviction_min = 0.05
|} in
  Alcotest.(check bool) "no csp override parsed" true (Option.is_none schema.strategy.csp)

let test_a_malformed_csp_value_is_refused_not_defaulted () =
  (* Silently substituting 0.60 for a typo is how a threshold nobody chose ends
     up in production. *)
  Alcotest.check_raises "malformed conviction_min raises"
    (Failure "config [csp] conviction_min = \"not-a-number\" is not a valid float")
    (fun () ->
       ignore
         (load_toml {|
[strategy]
name = "csp"

[csp]
conviction_min = not-a-number
|}))

let test_an_override_actually_changes_the_signal () =
  (* End to end: composite 0.40 is refused at the compiled 0.60 and accepted at
     a TOML-set 0.35. This is the only assertion that proves the plumbing is
     connected all the way to a trading decision. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "MSFT", "HOLD", 0.40, "Information Technology" ];
  let at_default = make_strategy_with_config ~base_dir ~config:default_cfg in
  Alcotest.(check int) "0.40 refused at the compiled 0.60" 0
    (List.length (at_default.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)));
  let schema = load_toml {|
[strategy]
name = "csp"

[csp]
conviction_min = 0.35
|} in
  let lowered = Sibyl_trading.Csp_strategy.config_of_schema schema default_cfg in
  let at_lowered = make_strategy_with_config ~base_dir ~config:lowered in
  Alcotest.(check int) "0.40 accepted at a TOML-set 0.35" 1
    (List.length (at_lowered.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)))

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
    ; ( "clobber_guard"
      , [ Alcotest.test_case "fresh write of a stale allocation is refused" `Quick
            test_fresh_write_of_stale_allocation_is_refused
        ; Alcotest.test_case "absent run_at is refused" `Quick test_absent_run_at_is_refused
        ; Alcotest.test_case "run_id regression is refused" `Quick
            test_run_id_regression_is_refused
        ; Alcotest.test_case "run_id advance is accepted" `Quick
            test_run_id_advance_is_accepted
        ] )
    ; ( "gate_diagnostic"
      , [ Alcotest.test_case "names the gate that rejected everything" `Quick
            test_gate_that_rejected_everything_names_the_first_total_gate
        ; Alcotest.test_case "silent when a candidate survives" `Quick
            test_gate_diagnostic_silent_when_a_candidate_survives
        ; Alcotest.test_case "silent on an empty universe" `Quick
            test_gate_diagnostic_silent_on_an_empty_universe
        ; Alcotest.test_case "blames conviction when the set is fine" `Quick
            test_conviction_gate_alone_can_eat_the_universe
        ] )
    ; ( "config_driven_gates"
      , [ Alcotest.test_case "no [csp] section keeps every compiled default" `Quick
            test_no_csp_section_keeps_every_compiled_default
        ; Alcotest.test_case "overrides reach the gates" `Quick
            test_csp_section_overrides_reach_the_gates
        ; Alcotest.test_case "ignored for another strategy" `Quick
            test_csp_section_is_ignored_for_another_strategy
        ; Alcotest.test_case "malformed value is refused" `Quick
            test_a_malformed_csp_value_is_refused_not_defaulted
        ; Alcotest.test_case "an override changes the signal" `Quick
            test_an_override_actually_changes_the_signal
        ] )
    ; ( "sector_cap"
      , [ Alcotest.test_case "per-sector not global" `Quick test_sector_cap_per_sector_not_global
        ; Alcotest.test_case "escape hatch restores max_positions" `Quick test_require_festina_false_no_ipc_allows_iv_rank_only
        ] )
    ]
