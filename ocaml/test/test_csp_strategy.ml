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
  (* The regression guard must not freeze the book on a NORMAL rotation.

     Panel round 1 caught the earlier shape of this test: it wrote run 103 for
     AAPL, a ticker with no market-data fixture, and asserted 0 signals — which
     "refused the advance", "ignored the new queue" and "accepted it" all
     satisfy. Assert a POSITIVE outcome instead: run 102 has MSFT under
     conviction_min (refused), run 103 raises it above (emitted). Only an
     accepted-and-applied advance produces 1. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:102
    [ "MSFT", "HOLD", 0.40, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  Alcotest.(check int) "run 102's 0.40 is under conviction_min" 0
    (List.length (strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)));
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:103
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let second = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Alcotest.(check int) "run 103 is accepted AND its new composite is applied" 1
    (List.length second)

let test_same_run_id_twice_is_accepted () =
  (* The engine re-reads the SAME file every 60s; only a weekly Festina run
     changes run_id. So the regression guard must be strictly `<`.

     Measured 2026-09-17: mutating it to `<=` left all 20 tests in this suite
     green, because every other run_id test either advances (102 -> 103) or
     regresses (102 -> 9) between ticks — none ticks twice on an unchanged
     file. Under `<=` production would serve exactly ONE cycle per weekly run
     and then refuse every subsequent minute with "run_id regressed N -> N". *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:102
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  Alcotest.(check int) "first tick serves run 102" 1
    (List.length (strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)));
  (* Same file, untouched. The strategy holds no position (no fill was routed),
     so the only thing that can change the answer is the run_id guard. *)
  Alcotest.(check int) "second tick on the SAME run_id still serves it" 1
    (List.length (strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)))

let hours_from_now h =
  Time_float.to_string_iso8601_basic
    (Time_float.add (Time_float.now ()) (Time_float.Span.of_hr h))
    ~zone:Time_float.Zone.utc

let test_a_wildly_future_stamp_is_refused () =
  (* A negative age is never `> max_age_s`, so without a bound a future-dated
     stamp reads fresh FOREVER — the staleness guard disabled by one bad clock,
     or by one writer that wanted it disabled. 200h ahead is further than the
     168h window it is being judged against, so it is not a clock, it is
     garbage. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    ~run_at:(`Stamp (hours_from_now 200.0))
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  Alcotest.(check int)
    "a run_at further ahead than the whole window is refused, not 'fresh'" 0
    (List.length (strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)))

let test_ordinary_clock_skew_does_not_freeze_the_book () =
  (* The other edge, and the one panel round 2 raised: the writer is a separate
     Python CLI, plausibly on a separate host. An engine running a few minutes
     behind the publisher must NOT refuse every file it is ever handed. A stamp
     inside the window counts as age 0 — as fresh as anything can be — and still
     ages out normally as the clock advances past it.

     An earlier revision had a fixed 300s cliff here. This test is what stops it
     coming back: it fails for any bound tighter than the window. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(hours_from_now 1.0)
    ~run_at:(`Stamp (hours_from_now 1.0))
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let strat = make_strategy_with_config ~base_dir ~config:default_cfg in
  Alcotest.(check int)
    "a publisher whose clock is an hour ahead does not freeze the engine" 1
    (List.length (strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)))

let test_the_staleness_window_is_hours_not_minutes () =
  (* Pins the SCALE of `max_age_hours *. 3600.0`. The other fixtures are ~0h
     and 200h old, so mutating the multiplier to 60.0 (a 2.8h window) left them
     all green while freezing production 2.8h after every run. 100h must be
     fresh under a 168h limit and stale under a 48h one. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  let hundred_hours_ago =
    Time_float.to_string_iso8601_basic
      (Time_float.sub (Time_float.now ()) (Time_float.Span.of_hr 100.0))
      ~zone:Time_float.Zone.utc
  in
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    ~run_at:(`Stamp hundred_hours_ago)
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let fresh = make_strategy_with_config ~base_dir ~config:default_cfg in
  Alcotest.(check int) "100h-old allocation is fresh under the 168h default" 1
    (List.length (fresh.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)));
  let tight =
    make_strategy_with_config ~base_dir
      ~config:{ default_cfg with festina_max_age_hours = 48.0 }
  in
  Alcotest.(check int) "the same allocation is stale under a 48h limit" 0
    (List.length (tight.on_tick [] (Some Sibyl_trading.Regime.default_regime_state)))

let test_the_literal_python_stamp_parses () =
  (* The Python writer emits `strftime("%Y-%m-%dT%H:%M:%S.%fZ")`; every other
     OCaml test here stamps with `Time_float.to_string_iso8601_basic`. Nothing
     round-tripped the actual interop spelling, so a Core version that rejected
     the trailing Z or six fractional digits would have read EVERY production
     file as "unparseable" -> stale -> total refusal, with all tests green.
     This feeds the reader a literal byte-for-byte Python stamp. *)
  (* Byte-for-byte what `datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")`
     emits: six fractional digits, trailing Z, no offset. *)
  let python_stamp = "2026-09-17T11:18:10.003830Z" in
  Alcotest.(check bool)
    "the reader parses the Python writer's exact spelling" true
    (Option.is_some (Sibyl_ipc.Bridge.iso8601_age_s python_stamp));
  (* And it lands on the AGE branch, not the unparseable one. A fixed past date
     (the incident's run 9) so this can never drift into "fresh". *)
  let q : Sibyl_ipc.Message.festina_conviction_queue =
    { tickers = []
    ; run_id = 9
    ; updated_at = "2026-05-05T12:00:00.000000Z"
    ; run_at = "2026-05-05T12:00:00.000000Z"
    }
  in
  match
    Sibyl_ipc.Bridge.festina_conviction_staleness_reason q ~max_age_hours:168.0
  with
  | None -> Alcotest.fail "expected a 2026-05-05 stamp to be stale at 168h"
  | Some reason ->
    Alcotest.(check bool)
      (sprintf "reason is an AGE, not a parse failure: %s" reason)
      true
      (String.is_substring reason ~substring:"old"
       && not (String.is_substring reason ~substring:"unparseable"))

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

(* ── #2249: the per-cycle decision telemetry ─────── *)

(** Run one tick with a real JSONL logger and return the events it wrote.

    Everything above tests [gate_that_rejected_everything] as a pure function
    with a synthetic counter. That left the WIRING untested: a mutation making
    [reject] a no-op inside [on_tick] kept all 26 tests green (measured
    2026-09-17), because no assertion ever looked at a counter the strategy
    itself produced. These tests drive the real logger. *)
let tick_and_read_events ~base_dir ~config =
  let log_path = base_dir ^/ "events.jsonl" in
  let logger = Sibyl_trading.Log.create ~min_level:Sibyl_trading.Log.Debug ~path:log_path () in
  let bridge = Sibyl_ipc.Bridge.create ~base_dir () in
  let strat = Sibyl_trading.Csp_strategy.create_strategy ~config ~logger ~bridge () in
  let signals = strat.on_tick [] (Some Sibyl_trading.Regime.default_regime_state) in
  Sibyl_trading.Log.close logger;
  let events =
    In_channel.read_lines log_path
    |> List.filter_map ~f:(fun line ->
      match Option.try_with (fun () -> Yojson.Safe.from_string line) with
      | Some json -> Some json
      | None -> None)
  in
  (signals, events)

let event_named events name =
  List.find events ~f:(fun j ->
    match Yojson.Safe.Util.(j |> member "event" |> to_string_option) with
    | Some e -> String.equal e name
    | None -> false)

let event_int j key = Yojson.Safe.Util.(j |> member key |> to_int)
let event_str j key = Yojson.Safe.Util.(j |> member key |> to_string)

let test_decision_summary_counts_each_gate () =
  (* Two names in the scan domain; one is in the Festina set above
     conviction_min, the other is absent from it entirely. The summary must
     report BOTH the survivor and which gate ate the other. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT"; "AAPL" ];
  write_options_chain ~base_dir [ "MSFT"; "AAPL" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let signals, events = tick_and_read_events ~base_dir ~config:default_cfg in
  Alcotest.(check int) "one signal survives" 1 (List.length signals);
  match event_named events "csp_decision" with
  | None -> Alcotest.fail "no csp_decision event was emitted"
  | Some d ->
    Alcotest.(check int) "considered = the whole scan domain" 2 (event_int d "considered");
    Alcotest.(check int) "candidates = survivors" 1 (event_int d "candidates");
    Alcotest.(check int) "AAPL counted against not_in_festina" 1
      (event_int d "rejected_not_in_festina");
    Alcotest.(check int) "no name was blamed on conviction" 0
      (event_int d "rejected_conviction");
    Alcotest.(check int) "festina_tickers is the set size" 1 (event_int d "festina_tickers");
    Alcotest.(check bool) "no 100%-rejection alarm when something survived" true
      (Option.is_none (event_named events "csp_gate_rejected_all"))

let test_the_incident_shape_raises_the_alarm () =
  (* THE observed file: a parsable, fresh, EMPTY conviction queue. Every ticker
     falls to `not_in_festina`, zero candidates, and before #2249 that produced
     no log line at all. The alarm must name the gate. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT"; "AAPL" ];
  write_options_chain ~base_dir [ "MSFT"; "AAPL" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_id:9 [];
  let signals, events = tick_and_read_events ~base_dir ~config:default_cfg in
  Alcotest.(check int) "zero signals, as observed in production" 0 (List.length signals);
  (match event_named events "csp_decision" with
   | None -> Alcotest.fail "no csp_decision event was emitted"
   | Some d ->
     Alcotest.(check int) "considered" 2 (event_int d "considered");
     Alcotest.(check int) "candidates" 0 (event_int d "candidates");
     Alcotest.(check int) "both blamed on not_in_festina" 2
       (event_int d "rejected_not_in_festina");
     Alcotest.(check int) "the empty set is visible" 0 (event_int d "festina_tickers");
     Alcotest.(check int) "the clobbered run_id is visible" 9 (event_int d "festina_run_id"));
  match event_named events "csp_gate_rejected_all" with
  | None -> Alcotest.fail "a gate rejected 100% of candidates and nothing warned"
  | Some w ->
    Alcotest.(check string) "the alarm names the IPC, not the threshold"
      "not_in_festina" (event_str w "gate");
    Alcotest.(check int) "and reports how many it ate" 2 (event_int w "rejected")

let test_a_threshold_that_eats_everything_blames_the_threshold () =
  (* The OTHER shape, once the IPC is correct: every name present, every
     composite under conviction_min. Same zero output, opposite cause. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT"; "AAPL" ];
  write_options_chain ~base_dir [ "MSFT"; "AAPL" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "MSFT", "HOLD", 0.42, "Information Technology"
    ; "AAPL", "HOLD", 0.41, "Information Technology"
    ];
  let signals, events = tick_and_read_events ~base_dir ~config:default_cfg in
  Alcotest.(check int) "zero signals" 0 (List.length signals);
  (match event_named events "csp_decision" with
   | None -> Alcotest.fail "no csp_decision event was emitted"
   | Some d ->
     Alcotest.(check int) "nothing blamed on the IPC" 0 (event_int d "rejected_not_in_festina");
     Alcotest.(check int) "both blamed on conviction" 2 (event_int d "rejected_conviction"));
  match event_named events "csp_gate_rejected_all" with
  | None -> Alcotest.fail "conviction ate the universe and nothing warned"
  | Some w -> Alcotest.(check string) "blames conviction" "conviction" (event_str w "gate")

let test_a_rejected_ipc_warns_not_just_whispers () =
  (* The skip path never reaches the candidate loop, so [considered] is 0 and
     [gate_that_rejected_everything] structurally cannot fire. Before the panel
     round this branch emitted only Info + an eprintf — the exact incident
     class, invisible at the level anyone alerts on. *)
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [ "MSFT" ];
  write_options_chain ~base_dir [ "MSFT" ];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ()) ~run_at:`Absent ~run_id:9
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let signals, events = tick_and_read_events ~base_dir ~config:default_cfg in
  Alcotest.(check int) "fail closed" 0 (List.length signals);
  match event_named events "csp_festina_ipc_rejected" with
  | None -> Alcotest.fail "the conviction IPC was refused and nothing warned"
  | Some w ->
    Alcotest.(check string) "at Warn, where alerts look" "warn" (event_str w "level");
    Alcotest.(check bool)
      (sprintf "the reason names run_at: %s" (event_str w "reason"))
      true
      (String.is_substring (event_str w "reason") ~substring:"run_at")

let test_an_empty_scan_domain_is_its_own_alarm () =
  let base_dir = tmp_base () in
  write_options_market_data ~base_dir [];
  write_options_chain ~base_dir [];
  write_festina_conviction ~base_dir ~updated_at:(now_iso ())
    [ "MSFT", "HOLD", 0.80, "Information Technology" ];
  let signals, events = tick_and_read_events ~base_dir ~config:default_cfg in
  Alcotest.(check int) "no signals" 0 (List.length signals);
  Alcotest.(check bool) "csp_no_universe fired" true
    (Option.is_some (event_named events "csp_no_universe"));
  Alcotest.(check bool) "and no gate was blamed for an empty universe" true
    (Option.is_none (event_named events "csp_gate_rejected_all"))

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

let test_a_non_finite_csp_value_is_refused () =
  (* `Float.of_string "inf"` succeeds, so "refuse malformed values" does not
     cover it — and `festina_max_age_hours = inf` makes every age comparison
     false, silently disabling the entire staleness guard this PR adds. Same
     shape for `iv_rank_min = nan`, which passes every name. *)
  Alcotest.check_raises "inf festina_max_age_hours raises"
    (Failure
       "config [csp] festina_max_age_hours = inf is not finite — nan/inf silently \
        disable the gate they configure")
    (fun () ->
       ignore
         (load_toml {|
[strategy]
name = "csp"

[csp]
festina_max_age_hours = inf
|}));
  Alcotest.check_raises "nan iv_rank_min raises"
    (Failure
       "config [csp] iv_rank_min = nan is not finite — nan/inf silently disable \
        the gate they configure")
    (fun () ->
       ignore
         (load_toml {|
[strategy]
name = "csp"

[csp]
iv_rank_min = nan
|}))

let test_unenforced_gates_are_not_configurable () =
  (* target/min/max_dte_days, profit_target_pct and max_portfolio_pct are on
     Csp_strategy.config but read NOWHERE in create_strategy — there is no DTE
     filter in the candidate fold. A TOML key for them would configure nothing,
     which is the #2249 defect. This pins that they are absent from the config
     surface: a key for one of them is ignored, and the compiled default
     stands. When the DTE window is actually enforced, this test changes in the
     same commit that exposes the keys. *)
  let schema = load_toml {|
[strategy]
name = "csp"

[csp]
min_dte_days = 1
max_dte_days = 400
max_portfolio_pct = 0.99
|} in
  let cfg = Sibyl_trading.Csp_strategy.config_of_schema schema default_cfg in
  Alcotest.(check int) "min_dte_days is NOT overridable" default_cfg.min_dte_days
    cfg.min_dte_days;
  Alcotest.(check int) "max_dte_days is NOT overridable" default_cfg.max_dte_days
    cfg.max_dte_days;
  Alcotest.(check (float 1e-9)) "max_portfolio_pct is NOT overridable"
    default_cfg.max_portfolio_pct cfg.max_portfolio_pct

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

let test_the_shipped_config_is_a_no_op_against_the_compiled_defaults () =
  (* The deploy-safety claim, checked against the FILE that actually runs rather
     than a fixture. `sibyl-dx-paper`'s ExecStart names
     configs/paper_alpaca_delta_hedge.toml (verified on gmk 2026-09-17), and the
     [csp] section this change adds to it sets only conviction_min = 0.60, which
     is the compiled default. So the gates the engine runs with after this
     deploy must be identical to the ones it runs with today — this is what lets
     the PR say "no behaviour change on deploy" without hand-waving.

     Locating it is the whole difficulty, and the first cut of this test got it
     WRONG — which is the best argument for the test existing.
     `paper_alpaca_delta_hedge.toml` is a TWIN: it exists in the repo root
     `configs/` AND in `ocaml/configs/`, and the ocaml one is a `delta_hedge`
     book, not this one. Probing for that filename found the twin and the test
     failed on `name = "delta_hedge"`. Which is live is settled by the unit, not
     by a guess — read on gmk 2026-09-17:

       WorkingDirectory=/home/sibyl/sibyl
       ExecStart=... paper-alpaca -config configs/paper_alpaca_delta_hedge.toml

     i.e. the REPO-ROOT file. So anchor on `paper_kalshi_dx.toml`, which exists
     only there (checked: `ocaml/configs/` has no such file), and then assert
     the strategy name, so a future directory shuffle that reintroduces the
     ambiguity fails loudly instead of silently asserting defaults against
     defaults — `Config.load` returns the full default config for a path that
     does not exist, so a wrong directory does not raise. *)
  let path =
    let candidates = [ "../../../../configs"; "../../../configs"; "configs"; "../configs" ] in
    let is_the_repo_root_configs dir =
      (* The anchor that the ocaml/configs twin does not satisfy. *)
      Sys_unix.file_exists_exn (Filename.concat dir "paper_kalshi_dx.toml")
      && Sys_unix.file_exists_exn (Filename.concat dir "paper_alpaca_delta_hedge.toml")
    in
    match List.find candidates ~f:is_the_repo_root_configs with
    | Some d -> Filename.concat d "paper_alpaca_delta_hedge.toml"
    | None -> failwith "the repo-root configs/ was not found from any candidate location"
  in
  let schema = Sibyl_config.Config.load path in
  (* Not decoration: this is what catches the ocaml/configs twin. *)
  Alcotest.(check string) "the file we found is the csp book" "csp" schema.strategy.name;
  Alcotest.(check bool) "and it carries a [csp] section at all" true
    (Option.is_some schema.strategy.csp);
  let eff = Sibyl_trading.Csp_strategy.config_of_schema schema default_cfg in
  Alcotest.(check (float 1e-9)) "conviction_min unchanged" default_cfg.conviction_min
    eff.conviction_min;
  Alcotest.(check (float 1e-9)) "iv_rank_min unchanged" default_cfg.iv_rank_min
    eff.iv_rank_min;
  Alcotest.(check int) "max_positions unchanged" default_cfg.max_positions eff.max_positions;
  Alcotest.(check int) "min_premium_cents unchanged" default_cfg.min_premium_cents
    eff.min_premium_cents;
  Alcotest.(check int) "max_csp_per_sector unchanged" default_cfg.max_csp_per_sector
    eff.max_csp_per_sector;
  Alcotest.(check (float 1e-9)) "festina_max_age_hours unchanged"
    default_cfg.festina_max_age_hours eff.festina_max_age_hours;
  Alcotest.(check bool) "require_festina unchanged" default_cfg.require_festina
    eff.require_festina;
  Alcotest.(check (float 1e-9)) "earnings_premium_mult unchanged"
    default_cfg.earnings_premium_mult eff.earnings_premium_mult;
  Alcotest.(check (float 1e-9)) "delta_target unchanged" default_cfg.delta_target
    eff.delta_target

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
        ; Alcotest.test_case "the SAME run_id twice is accepted" `Quick
            test_same_run_id_twice_is_accepted
        ; Alcotest.test_case "a wildly future stamp is refused" `Quick
            test_a_wildly_future_stamp_is_refused
        ; Alcotest.test_case "ordinary clock skew does not freeze the book" `Quick
            test_ordinary_clock_skew_does_not_freeze_the_book
        ; Alcotest.test_case "the staleness window is hours, not minutes" `Quick
            test_the_staleness_window_is_hours_not_minutes
        ; Alcotest.test_case "the literal Python stamp parses" `Quick
            test_the_literal_python_stamp_parses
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
    ; ( "decision_telemetry"
      , [ Alcotest.test_case "the summary counts each gate" `Quick
            test_decision_summary_counts_each_gate
        ; Alcotest.test_case "the incident's empty IPC raises the alarm" `Quick
            test_the_incident_shape_raises_the_alarm
        ; Alcotest.test_case "a threshold that eats everything blames itself" `Quick
            test_a_threshold_that_eats_everything_blames_the_threshold
        ; Alcotest.test_case "a rejected IPC warns, not just whispers" `Quick
            test_a_rejected_ipc_warns_not_just_whispers
        ; Alcotest.test_case "an empty scan domain is its own alarm" `Quick
            test_an_empty_scan_domain_is_its_own_alarm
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
        ; Alcotest.test_case "non-finite value is refused" `Quick
            test_a_non_finite_csp_value_is_refused
        ; Alcotest.test_case "unenforced gates are not configurable" `Quick
            test_unenforced_gates_are_not_configurable
        ; Alcotest.test_case "the SHIPPED config is a no-op on deploy" `Quick
            test_the_shipped_config_is_a_no_op_against_the_compiled_defaults
        ; Alcotest.test_case "an override changes the signal" `Quick
            test_an_override_actually_changes_the_signal
        ] )
    ; ( "sector_cap"
      , [ Alcotest.test_case "per-sector not global" `Quick test_sector_cap_per_sector_not_global
        ; Alcotest.test_case "escape hatch restores max_positions" `Quick test_require_festina_false_no_ipc_allows_iv_rank_only
        ] )
    ]
