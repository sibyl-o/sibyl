(** Tests for Greeks P&L attribution (trading/pnl_attribution.ml).

    Pins the institutional delta/gamma/theta/vega/residual decomposition on
    hand-computed portfolios. The module shipped with ZERO tests; this locks its
    math (and documents the intended convention) before it is wired into the
    trader loop + IPC export (roadmap D4). *)

open! Core

let greeks ~delta ~gamma ~theta ~vega : Sibyl_contract.Greeks.t =
  { delta; gamma; theta; vega; rho = 0.0 }

(* q (per position) = qty * sign * multiplier; sign = -1 when short;
   multiplier defaults to 100 (listed equity options). *)

let test_single_long () =
  let g = greeks ~delta:0.5 ~gamma:0.02 ~theta:(-0.1) ~vega:0.3 in
  let a =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~positions:[ (g, 2.0, 0.01, 10, false) ]
      ~total_pnl_cents:1000
      ~date:"2026-05-29"
      ()
  in
  (* q = 10 * +1 * 100 = 1000 *)
  Alcotest.(check int) "delta" 1000 a.delta_pnl_cents (* 0.5 * 2 * 1000 *);
  Alcotest.(check int) "gamma" 40 a.gamma_pnl_cents (* 0.5 * 0.02 * 2^2 * 1000 *);
  Alcotest.(check int) "theta" (-100) a.theta_pnl_cents (* -0.1 * 1000 *);
  Alcotest.(check int) "vega" 3 a.vega_pnl_cents (* 0.3 * 0.01 * 1000 *);
  (* residual = total - d - g - t - v = 1000 - 1000 - 40 - (-100) - 3 = 57 *)
  Alcotest.(check int) "residual" 57 a.residual_cents;
  Alcotest.(check int) "total" 1000 a.total_pnl_cents

let test_short_flips_sign () =
  let g = greeks ~delta:0.5 ~gamma:0.02 ~theta:(-0.1) ~vega:0.3 in
  let a =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~positions:[ (g, 2.0, 0.01, 10, true) ]
      ~total_pnl_cents:0
      ~date:"d"
      ()
  in
  (* q = 10 * -1 * 100 = -1000 ; every component flips vs the long case *)
  Alcotest.(check int) "delta" (-1000) a.delta_pnl_cents;
  Alcotest.(check int) "gamma" (-40) a.gamma_pnl_cents;
  Alcotest.(check int) "theta" 100 a.theta_pnl_cents;
  Alcotest.(check int) "vega" (-3) a.vega_pnl_cents;
  (* residual = 0 - (-1000) - (-40) - 100 - (-3) = 943 *)
  Alcotest.(check int) "residual" 943 a.residual_cents

let test_multi_position_delta_sums () =
  let g1 = greeks ~delta:0.5 ~gamma:0.0 ~theta:0.0 ~vega:0.0 in
  let g2 = greeks ~delta:(-0.25) ~gamma:0.0 ~theta:0.0 ~vega:0.0 in
  let a =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~positions:[ (g1, 1.0, 0.0, 2, false); (g2, 1.0, 0.0, 4, false) ]
      ~total_pnl_cents:0
      ~date:"d"
      ()
  in
  (* p1: 0.5 * 1 * 200 = +100 ; p2: -0.25 * 1 * 400 = -100 ; sum 0 *)
  Alcotest.(check int) "delta sum" 0 a.delta_pnl_cents

let test_rounds_to_nearest_cent () =
  (* 0.336 * 1 * 100 = 33.6 -> round-to-nearest -> 34 (truncation would give 33).
     The negative mirror -0.336 -> -33.6 -> -34. Locks the cents-not-floats
     rounding fix (roadmap D4: Float.to_int truncated and biased components low). *)
  let gp = greeks ~delta:0.336 ~gamma:0.0 ~theta:0.0 ~vega:0.0 in
  let ap =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~positions:[ (gp, 1.0, 0.0, 1, false) ]
      ~total_pnl_cents:0
      ~date:"d"
      ()
  in
  Alcotest.(check int) "rounds 33.6 up" 34 ap.delta_pnl_cents;
  let gn = greeks ~delta:(-0.336) ~gamma:0.0 ~theta:0.0 ~vega:0.0 in
  let an =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~positions:[ (gn, 1.0, 0.0, 1, false) ]
      ~total_pnl_cents:0
      ~date:"d"
      ()
  in
  Alcotest.(check int) "rounds -33.6 down" (-34) an.delta_pnl_cents

let test_multiplier_one_for_crypto () =
  (* Deribit crypto options: one contract = one coin, so multiplier = 1.0
     (not the listed-equity-options default of 100). *)
  let g = greeks ~delta:0.5 ~gamma:0.0 ~theta:0.0 ~vega:0.0 in
  let a =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~multiplier:1.0
      ~positions:[ (g, 2.0, 0.0, 10, false) ]
      ~total_pnl_cents:0
      ~date:"d"
      ()
  in
  (* q = 10 * +1 * 1 = 10 ; delta P&L = 0.5 * 2 * 10 = 10 (would be 1000 at x100) *)
  Alcotest.(check int) "delta at multiplier=1" 10 a.delta_pnl_cents

let test_to_string_has_components () =
  let g = greeks ~delta:0.5 ~gamma:0.0 ~theta:0.0 ~vega:0.0 in
  let a =
    Sibyl_trading.Pnl_attribution.compute_daily
      ~positions:[ (g, 2.0, 0.0, 1, false) ]
      ~total_pnl_cents:200
      ~date:"d"
      ()
  in
  let s = Sibyl_trading.Pnl_attribution.to_string a in
  Alcotest.(check bool) "has delta glyph" true (String.is_substring s ~substring:"\xce\x94");
  Alcotest.(check bool) "has residual" true (String.is_substring s ~substring:"res")

(* ── IPC export (D4) ──────────────────────────── *)

let daily ~date ~total ~delta ~gamma ~theta ~vega : Sibyl_trading.Pnl_attribution.daily_attribution =
  { date
  ; total_pnl_cents = total
  ; delta_pnl_cents = delta
  ; gamma_pnl_cents = gamma
  ; theta_pnl_cents = theta
  ; vega_pnl_cents = vega
  ; residual_cents = total - delta - gamma - theta - vega
  }

let test_accumulator_sums () =
  let acc = Sibyl_trading.Pnl_attribution.create_accumulator () in
  Sibyl_trading.Pnl_attribution.accumulate acc (daily ~date:"d1" ~total:100 ~delta:60 ~gamma:10 ~theta:20 ~vega:5);
  Sibyl_trading.Pnl_attribution.accumulate acc (daily ~date:"d2" ~total:50 ~delta:(-30) ~gamma:5 ~theta:20 ~vega:(-2));
  Alcotest.(check int) "cum_delta" 30 acc.cum_delta_cents;
  Alcotest.(check int) "cum_gamma" 15 acc.cum_gamma_cents;
  Alcotest.(check int) "cum_theta" 40 acc.cum_theta_cents;
  Alcotest.(check int) "cum_vega" 3 acc.cum_vega_cents;
  Alcotest.(check int) "n_days" 2 acc.n_days

let test_to_message_ipc_and_yojson_roundtrip () =
  let acc = Sibyl_trading.Pnl_attribution.create_accumulator () in
  let today = daily ~date:"2026-05-29" ~total:100 ~delta:60 ~gamma:10 ~theta:20 ~vega:5 in
  Sibyl_trading.Pnl_attribution.accumulate acc today;
  let msg =
    Sibyl_trading.Pnl_attribution.to_message_ipc acc today ~updated_at:"2026-05-29T00:00:00Z"
  in
  Alcotest.(check int) "today delta" 60 msg.delta_pnl_cents;
  Alcotest.(check int) "today residual" today.residual_cents msg.residual_cents;
  Alcotest.(check int) "cumulative theta" 20 msg.cumulative_theta_cents;
  Alcotest.(check int) "n_days" 1 msg.n_days;
  (* yojson round-trip: serialize → parse → equal. *)
  let json = Sibyl_ipc.Message.yojson_of_pnl_attribution_ipc msg in
  let back = Sibyl_ipc.Message.pnl_attribution_ipc_of_yojson json in
  Alcotest.(check int) "roundtrip total" msg.total_pnl_cents back.total_pnl_cents;
  Alcotest.(check int) "roundtrip cum_delta" msg.cumulative_delta_cents back.cumulative_delta_cents;
  Alcotest.(check string) "roundtrip date" msg.date back.date

let test_bridge_write_roundtrip () =
  let dir = Core_unix.mkdtemp "/tmp/pnl_ipc_test_" in
  let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
  let acc = Sibyl_trading.Pnl_attribution.create_accumulator () in
  let today = daily ~date:"2026-05-29" ~total:100 ~delta:60 ~gamma:10 ~theta:20 ~vega:5 in
  Sibyl_trading.Pnl_attribution.accumulate acc today;
  let msg = Sibyl_trading.Pnl_attribution.to_message_ipc acc today ~updated_at:"t" in
  (match Sibyl_ipc.Bridge.write_pnl_attribution bridge msg with
   | Ok () -> ()
   | Error e -> Alcotest.failf "write_pnl_attribution failed: %s" e);
  let content = In_channel.read_all (dir ^/ "pnl_attribution.json") in
  let parsed = Sibyl_ipc.Message.pnl_attribution_ipc_of_yojson (Yojson.Safe.from_string content) in
  Alcotest.(check int) "file total" 100 parsed.total_pnl_cents;
  Alcotest.(check int) "file cum_theta" 20 parsed.cumulative_theta_cents

let () =
  Alcotest.run
    "pnl_attribution"
    [ ( "compute_daily"
      , [ Alcotest.test_case "single_long" `Quick test_single_long
        ; Alcotest.test_case "short_flips_sign" `Quick test_short_flips_sign
        ; Alcotest.test_case "multi_position_delta_sums" `Quick test_multi_position_delta_sums
        ; Alcotest.test_case "rounds_to_nearest_cent" `Quick test_rounds_to_nearest_cent
        ; Alcotest.test_case "multiplier_one_for_crypto" `Quick test_multiplier_one_for_crypto
        ; Alcotest.test_case "to_string_components" `Quick test_to_string_has_components
        ] )
    ; ( "ipc_export"
      , [ Alcotest.test_case "accumulator_sums" `Quick test_accumulator_sums
        ; Alcotest.test_case "to_message_ipc_roundtrip" `Quick test_to_message_ipc_and_yojson_roundtrip
        ; Alcotest.test_case "bridge_write_roundtrip" `Quick test_bridge_write_roundtrip
        ] )
    ]
