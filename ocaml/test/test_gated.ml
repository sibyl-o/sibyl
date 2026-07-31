(** Tests for {!Sibyl_trading.Gated} — the phantom-typed per-signal risk
    pipeline.

    The stage-ordering guarantee (a gate cannot be skipped or reordered, and an
    executable order cannot be built from a raw signal) is enforced at COMPILE
    time: [Gated.to_order]/[final_quantity] accept only the fully-staged type,
    and each gate's input names the previous gate's output marker. These runtime
    tests therefore cover what types can't — the numeric size-folding and the
    per-gate blocking behaviour that must match the legacy ladder. *)

open! Core
open Sibyl_contract.Instrument
module G = Sibyl_trading.Gated

let btc_perp =
  Future
    { underlying = "BTC"; expiry = Perpetual
    ; multiplier = 1; tick_size_cents = 1; exchange = Deribit }

let mk_signal ?(instrument = btc_perp) ?(side = Buy) ?(price_cents = 5000)
    ?(quantity = 100) ?(reason = "test") () : Sibyl_trading.Strategy_intf.signal =
  { instrument; side; price_cents; quantity; reason }

let limits = Sibyl_risk.Greeks_risk.default_limits
let no_greeks = Sibyl_contract.Greeks.zero

let pl_approved allowed : Sibyl_risk.Position_limits.check_result =
  { approved = true; reason = "ok"; layer = "test"
  ; original_quantity = 0; allowed_quantity = allowed }

let pl_blocked : Sibyl_risk.Position_limits.check_result =
  { approved = false; reason = "too big"; layer = "per_position"
  ; original_quantity = 0; allowed_quantity = 0 }

(* Thread a signal through the full typed ladder with no data-quality / CVaR
   gates configured (both pass through at scale 1.0). Exercises every phantom
   stage end to end. *)
let run_chain ?(base_scale = 1.0) ?(vpin_scale = 1.0) ~pl ~greeks signal =
  let g1 = G.of_signal signal ~base_scale in
  Result.bind (G.greeks g1 greeks limits) ~f:(fun g2 ->
    Result.bind (G.position_limits g2 pl) ~f:(fun g3 ->
      let g4 = G.scale_vpin g3 ~scale:vpin_scale in
      Result.bind (G.data_quality g4 None ~orderbook:None) ~f:(fun g5 ->
        Result.bind (G.funding_cost g5 G.Observe None) ~f:(fun g5a ->
          Result.bind (G.liq_distance g5a G.Observe None) ~f:(fun g5b ->
            G.cvar g5b None)))))

(* qty 100 -> poslimit replaces with 80 -> VPIN 0.5 re-rounds to 40 -> base
   scale 0.9 (liquidity x margin) -> round(40 x 0.9) = 36. Mirrors the legacy
   [final_qty = round(exec_qty x liq x dq x cvar x margin)]. *)
let test_happy_numeric () =
  match run_chain ~base_scale:0.9 ~vpin_scale:0.5 ~pl:(Some (pl_approved 80))
          ~greeks:no_greeks (mk_signal ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g -> Alcotest.(check int) "final qty" 36 (G.final_quantity g)

let test_poslimit_none_passthrough () =
  match run_chain ~pl:None ~greeks:no_greeks (mk_signal ~quantity:42 ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g -> Alcotest.(check int) "qty unchanged when no limit configured" 42 (G.final_quantity g)

let test_poslimit_replaces_qty () =
  match run_chain ~pl:(Some (pl_approved 30)) ~greeks:no_greeks (mk_signal ~quantity:100 ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g -> Alcotest.(check int) "qty = allowed_quantity" 30 (G.final_quantity g)

let test_vpin_scales_down () =
  (* allowed 40, VPIN 0.5 -> 20; base scale 1.0 *)
  match run_chain ~vpin_scale:0.5 ~pl:(Some (pl_approved 40)) ~greeks:no_greeks (mk_signal ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g -> Alcotest.(check int) "vpin-scaled qty" 20 (G.final_quantity g)

let test_vpin_no_scale_when_ge_one () =
  match run_chain ~vpin_scale:1.0 ~pl:(Some (pl_approved 50)) ~greeks:no_greeks (mk_signal ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g -> Alcotest.(check int) "qty untouched at vpin 1.0" 50 (G.final_quantity g)

let test_greeks_block () =
  let big_delta = { Sibyl_contract.Greeks.zero with delta = 1_000.0 } in
  match run_chain ~pl:None ~greeks:big_delta (mk_signal ()) with
  | Ok _ -> Alcotest.fail "expected greeks block (delta 1000 > limit 100)"
  | Error e ->
    Alcotest.(check bool) "error mentions risk violation"
      true (String.is_substring e ~substring:"risk violation")

let test_poslimit_block () =
  match run_chain ~pl:(Some pl_blocked) ~greeks:no_greeks (mk_signal ()) with
  | Ok _ -> Alcotest.fail "expected position-limit block"
  | Error e ->
    Alcotest.(check bool) "error mentions position limit"
      true (String.is_substring e ~substring:"position limit")

let test_to_order_carries_signal () =
  match run_chain ~pl:(Some (pl_approved 7)) ~greeks:no_greeks
          (mk_signal ~side:Sell ~price_cents:4200 ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g ->
    let o = G.to_order ~owner:"vrp_harvest" g in
    Alcotest.(check int) "order qty = final_quantity" 7 o.quantity;
    Alcotest.(check int) "order price preserved" 4200 o.price_cents;
    Alcotest.(check bool) "order side preserved"
      true (match o.side with Sell -> true | Buy -> false);
    Alcotest.(check bool) "order starts Pending"
      true (match o.status with Pending -> true | _ -> false);
    (* The ownership tag is what lets a shared-account position be attributed
       back to the strategy that opened it — assert it is actually on the
       order, not merely that the function accepts the label. *)
    Alcotest.(check bool) "order id carries the owner tag"
      true (String.is_prefix o.id ~prefix:"vrp_harvest:");
    let o2 = G.to_order ~owner:"vrp_harvest" g in
    Alcotest.(check bool) "ids are unique across mints"
      true (not (String.equal o.id o2.id));
    (* Alpaca's client_order_id cap is 48 in the stricter of its two documented
       API versions; an over-length id is rejected before any trading logic
       runs. *)
    Alcotest.(check bool) "id fits the strictest venue cap"
      true (String.length o.id <= 48);
    (* A pathological owner must bound the OWNER, never the tail: cutting the
       salt/counter off the end would turn a length problem into a permanent
       duplicate-id rejection. *)
    (* An over-long owner must RAISE, not truncate. Truncating would let two
       owners sharing a 20-char prefix produce the same tag, and attribution
       reads the field before the first ':' — so their positions would be
       silently merged, which is the failure this mechanism exists to prevent. *)
    let raises f =
      try
        ignore (f () : string);
        false
      with Invalid_argument _ -> true
    in
    Alcotest.(check bool) "over-long owner is rejected, not truncated"
      true (raises (fun () -> G.mint_order_id ~owner:(String.make 200 'x')));
    Alcotest.(check bool) "owner at exactly the budget is accepted"
      false (raises (fun () -> G.mint_order_id ~owner:(String.make 20 'x')));
    Alcotest.(check bool) "owner one over the budget is rejected"
      true (raises (fun () -> G.mint_order_id ~owner:(String.make 21 'x')));
    Alcotest.(check bool) "owner containing ':' is rejected"
      true (raises (fun () -> G.mint_order_id ~owner:"a:b"));
    Alcotest.(check bool) "empty owner is rejected"
      true (raises (fun () -> G.mint_order_id ~owner:""));
    (* The salt is the cross-restart discriminator; pin its shape so a sprintf
       regression cannot silently shorten it. *)
    let parts = String.split (G.mint_order_id ~owner:"vrp_harvest") ~on:':' in
    Alcotest.(check int) "id has exactly 3 colon-separated fields" 3 (List.length parts);
    Alcotest.(check int) "salt is 12 hex chars" 12 (String.length (List.nth_exn parts 1))

let test_final_quantity_floored_at_one () =
  (* tiny scale must never zero out an approved order *)
  match run_chain ~base_scale:0.001 ~pl:(Some (pl_approved 1)) ~greeks:no_greeks (mk_signal ()) with
  | Error e -> Alcotest.failf "expected Ok, got Error %s" e
  | Ok g -> Alcotest.(check int) "floored at 1" 1 (G.final_quantity g)

(* Run the chain up to the data-quality stage, to exercise the perp gates (which
   sit between data_quality and cvar) in isolation. *)
let to_dq signal =
  let g1 = G.of_signal signal ~base_scale:1.0 in
  Result.bind (G.greeks g1 no_greeks limits) ~f:(fun g2 ->
    Result.bind (G.position_limits g2 None) ~f:(fun g3 ->
      let g4 = G.scale_vpin g3 ~scale:1.0 in
      G.data_quality g4 None ~orderbook:None))

let test_funding_enforce_blocks () =
  match to_dq (mk_signal ()) with
  | Error e -> Alcotest.failf "setup: %s" e
  | Ok g5 ->
    (match G.funding_cost g5 G.Enforce (Some { G.net_edge_cents = 1; edge_hurdle_cents = 5 }) with
     | Ok _ -> Alcotest.fail "expected funding block (net 1 <= hurdle 5)"
     | Error e ->
       Alcotest.(check bool) "mentions funding" true (String.is_substring e ~substring:"funding_cost"))

let test_funding_observe_passes () =
  match to_dq (mk_signal ()) with
  | Error e -> Alcotest.failf "setup: %s" e
  | Ok g5 ->
    (match G.funding_cost g5 G.Observe (Some { G.net_edge_cents = 1; edge_hurdle_cents = 5 }) with
     | Ok _ -> ()
     | Error _ -> Alcotest.fail "observe must never block")

let test_funding_passes_when_edge_ok () =
  match to_dq (mk_signal ()) with
  | Error e -> Alcotest.failf "setup: %s" e
  | Ok g5 ->
    (match G.funding_cost g5 G.Enforce (Some { G.net_edge_cents = 10; edge_hurdle_cents = 5 }) with
     | Ok _ -> ()
     | Error e -> Alcotest.failf "edge above hurdle should pass: %s" e)

let test_liq_enforce_blocks () =
  match to_dq (mk_signal ()) with
  | Error e -> Alcotest.failf "setup: %s" e
  | Ok g5 ->
    (match G.funding_cost g5 G.Observe None with
     | Error e -> Alcotest.failf "setup funding: %s" e
     | Ok g5a ->
       (match
          G.liq_distance g5a G.Enforce (Some { G.liq_distance_pct = 0.05; min_buffer_pct = 0.15 })
        with
        | Ok _ -> Alcotest.fail "expected liq block (0.05 < 0.15)"
        | Error e ->
          Alcotest.(check bool) "mentions liq" true (String.is_substring e ~substring:"liq_distance")))

let test_liq_passes_with_buffer () =
  match to_dq (mk_signal ()) with
  | Error e -> Alcotest.failf "setup: %s" e
  | Ok g5 ->
    (match G.funding_cost g5 G.Observe None with
     | Error e -> Alcotest.failf "setup funding: %s" e
     | Ok g5a ->
       (match
          G.liq_distance g5a G.Enforce (Some { G.liq_distance_pct = 0.30; min_buffer_pct = 0.15 })
        with
        | Ok _ -> ()
        | Error e -> Alcotest.failf "distance above buffer should pass: %s" e))

let test_perp_gates_none_passthrough () =
  match to_dq (mk_signal ()) with
  | Error e -> Alcotest.failf "setup: %s" e
  | Ok g5 ->
    (match G.funding_cost g5 G.Enforce None with
     | Error _ -> Alcotest.fail "None must pass through even in Enforce"
     | Ok g5a ->
       (match G.liq_distance g5a G.Enforce None with
        | Ok _ -> ()
        | Error _ -> Alcotest.fail "None must pass through even in Enforce"))

let () =
  Alcotest.run "gated"
    [ ( "pipeline"
      , [ Alcotest.test_case "happy numeric folding" `Quick test_happy_numeric
        ; Alcotest.test_case "poslimit none = passthrough" `Quick test_poslimit_none_passthrough
        ; Alcotest.test_case "poslimit replaces qty" `Quick test_poslimit_replaces_qty
        ; Alcotest.test_case "vpin scales down" `Quick test_vpin_scales_down
        ; Alcotest.test_case "vpin no scale at >=1" `Quick test_vpin_no_scale_when_ge_one
        ; Alcotest.test_case "greeks blocks" `Quick test_greeks_block
        ; Alcotest.test_case "poslimit blocks" `Quick test_poslimit_block
        ; Alcotest.test_case "to_order carries signal" `Quick test_to_order_carries_signal
        ; Alcotest.test_case "final qty floored at 1" `Quick test_final_quantity_floored_at_one
        ] )
    ; ( "perp_gates"
      , [ Alcotest.test_case "funding enforce blocks" `Quick test_funding_enforce_blocks
        ; Alcotest.test_case "funding observe passes" `Quick test_funding_observe_passes
        ; Alcotest.test_case "funding passes when edge ok" `Quick test_funding_passes_when_edge_ok
        ; Alcotest.test_case "liq enforce blocks" `Quick test_liq_enforce_blocks
        ; Alcotest.test_case "liq passes with buffer" `Quick test_liq_passes_with_buffer
        ; Alcotest.test_case "perp gates none passthrough" `Quick test_perp_gates_none_passthrough
        ] )
    ]
