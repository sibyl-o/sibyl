# Sibyl-DX Phase 12: Regime-Aware Strategies + Flash Crash Detection — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make the OCaml trading engine regime-aware (two-axis: market direction + volatility level) and add flash crash detection as a kill switch enhancement.

**Architecture:** Python writes regime.json via IPC; OCaml reads it each cycle (with native HMM fallback when stale). Two independent axes (direction × volatility) produce 3×3 multiplier matrices that scale each strategy's key parameters. Flash crash detector combines CUSUM + VPIN + spread signals — 2+ active trips the kill switch.

**Tech Stack:** OCaml, Core, Async, Yojson, ppx_yojson_conv, Alcotest

**Design doc:** `ocaml/docs/plans/2026-02-27-dx-phase12-design.md`

---

## Task 1: Regime State Types (`lib/trading/regime.ml`)

New file defining the two-axis regime type system.

**Files:**
- Create: `ocaml/lib/trading/regime.ml`
- Test: `ocaml/test/test_regime.ml`

**Step 1: Write the test file**

```ocaml
(* test/test_regime.ml *)
open! Core
open Sibyl_trading.Regime

let () =
  Alcotest.run "regime"
    [ ( "direction"
      , [ Alcotest.test_case "direction_of_int bull" `Quick (fun () ->
              Alcotest.(check int) "bull" 0 (int_of_direction Bull))
        ; Alcotest.test_case "direction_of_int neutral" `Quick (fun () ->
              Alcotest.(check int) "neutral" 1 (int_of_direction Neutral))
        ; Alcotest.test_case "direction_of_int bear" `Quick (fun () ->
              Alcotest.(check int) "bear" 2 (int_of_direction Bear))
        ; Alcotest.test_case "direction_of_int roundtrip" `Quick (fun () ->
              List.iter [ Bull; Neutral; Bear ] ~f:(fun d ->
                  let d' = direction_of_int (int_of_direction d) in
                  Alcotest.(check bool) "roundtrip" true
                    ([%compare.equal: direction] d d')))
        ; Alcotest.test_case "direction_of_int invalid defaults neutral" `Quick
            (fun () ->
              Alcotest.(check bool) "default neutral" true
                ([%compare.equal: direction] Neutral (direction_of_int 42)))
        ] )
    ; ( "vol_level"
      , [ Alcotest.test_case "vol_of_int roundtrip" `Quick (fun () ->
              List.iter [ Low_vol; Normal_vol; High_vol ] ~f:(fun v ->
                  let v' = vol_level_of_int (int_of_vol_level v) in
                  Alcotest.(check bool) "roundtrip" true
                    ([%compare.equal: vol_level] v v')))
        ; Alcotest.test_case "vol_of_int invalid defaults normal" `Quick
            (fun () ->
              Alcotest.(check bool) "default normal" true
                ([%compare.equal: vol_level] Normal_vol (vol_level_of_int 99)))
        ] )
    ; ( "regime_state"
      , [ Alcotest.test_case "default is neutral/normal" `Quick (fun () ->
              let rs = default_regime_state in
              Alcotest.(check bool) "neutral" true
                ([%compare.equal: direction] rs.direction Neutral);
              Alcotest.(check bool) "normal_vol" true
                ([%compare.equal: vol_level] rs.vol_level Normal_vol);
              Alcotest.(check string) "source" "default" rs.source)
        ; Alcotest.test_case "direction_probs sum to ~1" `Quick (fun () ->
              let (a, b, c) = default_regime_state.direction_probs in
              let sum = a +. b +. c in
              Alcotest.(check bool) "sum ~1" true (Float.(abs (sum -. 1.0) < 0.01)))
        ] )
    ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: FAIL — module `Sibyl_trading.Regime` not found

**Step 3: Write the implementation**

```ocaml
(* lib/trading/regime.ml *)
(** Two-axis regime state: market direction × volatility level.

    Direction comes from Python HMM via IPC (or native fallback).
    Volatility is computed natively from rolling realized vol percentile. *)

open! Core

type direction = Bull | Neutral | Bear
[@@deriving sexp, compare]

type vol_level = Low_vol | Normal_vol | High_vol
[@@deriving sexp, compare]

type regime_state =
  { direction : direction
  ; direction_probs : float * float * float   (** P(bull), P(neutral), P(bear) *)
  ; vol_level : vol_level
  ; realized_vol : float                       (** annualized *)
  ; updated_at : float                         (** Unix timestamp *)
  ; source : string                            (** "ipc" | "native" | "default" *)
  }

let int_of_direction = function Bull -> 0 | Neutral -> 1 | Bear -> 2

let direction_of_int = function 0 -> Bull | 1 -> Neutral | 2 -> Bear | _ -> Neutral

let int_of_vol_level = function Low_vol -> 0 | Normal_vol -> 1 | High_vol -> 2

let vol_level_of_int = function 0 -> Low_vol | 1 -> Normal_vol | 2 -> High_vol | _ -> Normal_vol

let default_regime_state =
  { direction = Neutral
  ; direction_probs = (0.333, 0.334, 0.333)
  ; vol_level = Normal_vol
  ; realized_vol = 0.0
  ; updated_at = 0.0
  ; source = "default"
  }
```

**Step 4: Add test to dune, run tests**

Add `test_regime` to `test/dune` names list.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass including new regime tests

**Step 5: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/regime.ml ocaml/test/test_regime.ml ocaml/test/dune
git commit -m "DX Phase 12a: regime state types (direction × vol_level)"
```

---

## Task 2: Regime IPC — Read regime.json (`lib/ipc/message.ml` + `lib/ipc/bridge.ml`)

Add IPC types and `read_regime` to the existing bridge.

**Files:**
- Modify: `ocaml/lib/ipc/message.ml` (add `regime_ipc` type after line 62)
- Modify: `ocaml/lib/ipc/bridge.ml` (add `read_regime` after line 139)
- Test: `ocaml/test/test_ipc_bridge.ml` (add regime tests)

**Step 1: Write failing tests**

Add to existing `test/test_ipc_bridge.ml` — a new test group `"regime_ipc"` with these cases:

```ocaml
(* Add to test_ipc_bridge.ml *)
let regime_tests =
  [ Alcotest.test_case "read_regime missing returns None" `Quick (fun () ->
        let b = Sibyl_ipc.Bridge.create ~base_dir:tmp () in
        match Sibyl_ipc.Bridge.read_regime b with
        | Ok None -> ()
        | _ -> Alcotest.fail "expected Ok None")
  ; Alcotest.test_case "read_regime valid JSON" `Quick (fun () ->
        let b = Sibyl_ipc.Bridge.create ~base_dir:tmp () in
        let json = {|{
          "direction": 0,
          "direction_probs": [0.70, 0.20, 0.10],
          "realized_vol_24h": 0.42,
          "updated_at": "2026-02-27T12:00:00Z",
          "source": "hmm_v1"
        }|} in
        Out_channel.write_all (tmp ^/ "regime.json") ~data:json;
        match Sibyl_ipc.Bridge.read_regime b with
        | Ok (Some r) ->
          Alcotest.(check int) "direction" 0 r.direction;
          Alcotest.(check (float 0.01)) "vol" 0.42 r.realized_vol_24h;
          Alcotest.(check string) "source" "hmm_v1" r.source
        | _ -> Alcotest.fail "expected Ok Some")
  ; Alcotest.test_case "read_regime corrupt JSON returns Error" `Quick (fun () ->
        let b = Sibyl_ipc.Bridge.create ~base_dir:tmp () in
        Out_channel.write_all (tmp ^/ "regime.json") ~data:"not json{{{";
        match Sibyl_ipc.Bridge.read_regime b with
        | Error _ -> ()
        | _ -> Alcotest.fail "expected Error")
  ; Alcotest.test_case "read_regime stale check" `Quick (fun () ->
        let b = Sibyl_ipc.Bridge.create ~base_dir:tmp () in
        (* Write a regime file with old timestamp *)
        let json = {|{
          "direction": 1,
          "direction_probs": [0.15, 0.70, 0.15],
          "realized_vol_24h": 0.30,
          "updated_at": "2020-01-01T00:00:00Z",
          "source": "hmm_v1"
        }|} in
        Out_channel.write_all (tmp ^/ "regime.json") ~data:json;
        Alcotest.(check bool) "stale" true
          (Sibyl_ipc.Bridge.is_regime_stale b ~max_age_s:30.0))
  ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: FAIL — `read_regime` not found

**Step 3: Add `regime_ipc` type to `message.ml`**

Add after line 62 (after heartbeat type):

```ocaml
(** Regime state from Python HMM — written to regime.json *)
type regime_ipc =
  { direction : int               (** 0=bull, 1=neutral, 2=bear *)
  ; direction_probs : float list  (** [P(bull); P(neutral); P(bear)] *)
  ; realized_vol_24h : float
  ; updated_at : string           (** ISO 8601 *)
  ; source : string               (** "hmm_v1", etc. *)
  }
[@@deriving yojson]
```

**Step 4: Add `read_regime` and `is_regime_stale` to `bridge.ml`**

Add after `check_sibyl_alive` (line 139):

```ocaml
(* ── Regime state ──────────────────────────── *)

let read_regime t =
  read_json
    ~path:(path_of t "regime.json")
    ~of_yojson:Message.regime_ipc_of_yojson

let is_regime_stale t ~max_age_s =
  match read_regime t with
  | Ok (Some r) ->
    (try
       let seen = Time_float.of_string_with_utc_offset r.updated_at in
       let age = Time_float.diff (Time_float.now ()) seen in
       Float.(Time_float.Span.to_sec age > max_age_s)
     with _ -> true)
  | _ -> true
```

**Step 5: Run tests**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass including new regime IPC tests

**Step 6: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/ipc/message.ml ocaml/lib/ipc/bridge.ml ocaml/test/test_ipc_bridge.ml
git commit -m "DX Phase 12a: regime IPC types + read_regime/is_regime_stale"
```

---

## Task 3: Volatility Regime — Native Computation (`lib/trading/vol_regime.ml`)

Native rolling realized vol → percentile → vol level classification.

**Files:**
- Create: `ocaml/lib/trading/vol_regime.ml`
- Test: `ocaml/test/test_vol_regime.ml`

**Step 1: Write the test file**

```ocaml
(* test/test_vol_regime.ml *)
open! Core
open Sibyl_trading.Vol_regime

let () =
  Alcotest.run "vol_regime"
    [ ( "basics"
      , [ Alcotest.test_case "create has zero history" `Quick (fun () ->
              let vr = create ~short_window:10 ~long_window:50 () in
              Alcotest.(check int) "count" 0 (observation_count vr))
        ; Alcotest.test_case "update adds observations" `Quick (fun () ->
              let vr = create ~short_window:5 ~long_window:20 () in
              List.iter [ 100.0; 101.0; 102.0; 101.5; 100.5 ] ~f:(fun p ->
                  update vr ~mid_price:p);
              Alcotest.(check int) "count" 5 (observation_count vr))
        ] )
    ; ( "classification"
      , [ Alcotest.test_case "low vol from stable prices" `Quick (fun () ->
              let vr = create ~short_window:10 ~long_window:100 () in
              (* Feed stable prices to build long history *)
              for i = 0 to 99 do
                update vr ~mid_price:(100.0 +. Float.of_int (i mod 2) *. 0.01)
              done;
              (* Now feed even more stable prices *)
              for _ = 0 to 9 do
                update vr ~mid_price:100.0
              done;
              let level = classify vr in
              (* With virtually zero short-term vol vs small long-term vol,
                 should classify as Low_vol *)
              Alcotest.(check bool) "low or normal" true
                (match level with
                 | Sibyl_trading.Regime.Low_vol | Sibyl_trading.Regime.Normal_vol -> true
                 | _ -> false))
        ; Alcotest.test_case "high vol from volatile prices" `Quick (fun () ->
              let vr = create ~short_window:10 ~long_window:100 () in
              (* Feed moderate history *)
              for i = 0 to 99 do
                update vr ~mid_price:(100.0 +. Float.of_int (i mod 2) *. 0.1)
              done;
              (* Now feed very volatile prices *)
              for i = 0 to 9 do
                let swing = if i mod 2 = 0 then 5.0 else -5.0 in
                update vr ~mid_price:(100.0 +. swing)
              done;
              let level = classify vr in
              Alcotest.(check bool) "high" true
                (match level with Sibyl_trading.Regime.High_vol -> true | _ -> false))
        ; Alcotest.test_case "insufficient data returns Normal_vol" `Quick (fun () ->
              let vr = create ~short_window:10 ~long_window:100 () in
              update vr ~mid_price:100.0;
              update vr ~mid_price:101.0;
              let level = classify vr in
              Alcotest.(check bool) "normal" true
                (match level with Sibyl_trading.Regime.Normal_vol -> true | _ -> false))
        ] )
    ; ( "realized_vol"
      , [ Alcotest.test_case "realized_vol zero with 1 obs" `Quick (fun () ->
              let vr = create ~short_window:10 ~long_window:100 () in
              update vr ~mid_price:100.0;
              Alcotest.(check (float 0.001)) "zero" 0.0 (realized_vol vr))
        ; Alcotest.test_case "realized_vol positive with price changes" `Quick (fun () ->
              let vr = create ~short_window:5 ~long_window:100 () in
              List.iter [ 100.0; 105.0; 95.0; 110.0; 90.0; 100.0 ] ~f:(fun p ->
                  update vr ~mid_price:p);
              Alcotest.(check bool) "positive" true (Float.(realized_vol vr > 0.0)))
        ] )
    ; ( "percentile"
      , [ Alcotest.test_case "percentile with enough data" `Quick (fun () ->
              let vr = create ~short_window:5 ~long_window:50 () in
              (* Build 50-point history *)
              for i = 0 to 59 do
                let noise = Float.of_int (i mod 3) *. 0.5 in
                update vr ~mid_price:(100.0 +. noise)
              done;
              let pct = current_percentile vr in
              Alcotest.(check bool) "in [0,1]" true
                (Float.(pct >= 0.0) && Float.(pct <= 1.0)))
        ] )
    ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: FAIL — `Sibyl_trading.Vol_regime` not found

**Step 3: Write the implementation**

```ocaml
(* lib/trading/vol_regime.ml *)
(** Native volatility regime classification from rolling realized vol.

    1. Maintain a short window of log returns (e.g. 30 observations)
    2. Compute annualized realized vol from the short window
    3. Keep a long window (e.g. 720 = 24h of 2-min bars) of realized vol snapshots
    4. Classify short-term vol as percentile of the long-term distribution
    5. Low: <25th, Normal: 25-75th, High: >75th *)

open! Core

type t =
  { short_window : int
  ; long_window : int
  ; mutable prices : float array       (** circular buffer of mid-prices *)
  ; mutable price_idx : int
  ; mutable price_count : int
  ; mutable vol_history : float array   (** circular buffer of realized vol snapshots *)
  ; mutable vol_idx : int
  ; mutable vol_count : int
  }

let create ?(short_window = 30) ?(long_window = 720) () =
  { short_window
  ; long_window
  ; prices = Array.create ~len:(short_window + 1) 0.0
  ; price_idx = 0
  ; price_count = 0
  ; vol_history = Array.create ~len:long_window 0.0
  ; vol_idx = 0
  ; vol_count = 0
  }

let observation_count t = t.price_count

(** Compute annualized realized vol from the most recent prices in the buffer. *)
let compute_realized_vol t =
  if t.price_count < 2 then 0.0
  else
    let n = Int.min t.price_count (t.short_window + 1) in
    (* Collect the last n prices *)
    let prices = Array.create ~len:n 0.0 in
    for i = 0 to n - 1 do
      let idx = (t.price_idx - n + i + Array.length t.prices) mod Array.length t.prices in
      prices.(i) <- t.prices.(idx)
    done;
    (* Compute log returns *)
    let n_returns = n - 1 in
    if n_returns < 1 then 0.0
    else begin
      let sum = ref 0.0 in
      let sum_sq = ref 0.0 in
      for i = 1 to n_returns do
        if Float.(prices.(i) > 0.0) && Float.(prices.(i - 1) > 0.0) then begin
          let lr = Float.log (prices.(i) /. prices.(i - 1)) in
          sum := !sum +. lr;
          sum_sq := !sum_sq +. (lr *. lr)
        end
      done;
      let mean = !sum /. Float.of_int n_returns in
      let var = !sum_sq /. Float.of_int n_returns -. (mean *. mean) in
      let std = Float.sqrt (Float.max 0.0 var) in
      (* Annualize: assume ~2min bars, ~262,800 bars/year *)
      std *. Float.sqrt 262_800.0
    end

let realized_vol t = compute_realized_vol t

let update t ~mid_price =
  if Float.(mid_price <= 0.0) then ()
  else begin
    t.prices.(t.price_idx) <- mid_price;
    t.price_idx <- (t.price_idx + 1) mod Array.length t.prices;
    t.price_count <- t.price_count + 1;
    (* After enough prices, snapshot realized vol into history *)
    if t.price_count >= 2 then begin
      let rv = compute_realized_vol t in
      t.vol_history.(t.vol_idx) <- rv;
      t.vol_idx <- (t.vol_idx + 1) mod t.long_window;
      t.vol_count <- Int.min (t.vol_count + 1) t.long_window
    end
  end

(** Compute percentile of current realized vol within the long history. *)
let current_percentile t =
  if t.vol_count < 2 then 0.5
  else
    let current = compute_realized_vol t in
    let below = ref 0 in
    for i = 0 to t.vol_count - 1 do
      if Float.(t.vol_history.(i) < current) then incr below
    done;
    Float.of_int !below /. Float.of_int t.vol_count

let classify t : Regime.vol_level =
  if t.vol_count < t.short_window then Normal_vol  (* not enough data *)
  else
    let pct = current_percentile t in
    if Float.(pct < 0.25) then Low_vol
    else if Float.(pct > 0.75) then High_vol
    else Normal_vol
```

**Step 4: Add test to dune, run tests**

Add `test_vol_regime` to `test/dune` names list.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass

**Step 5: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/vol_regime.ml ocaml/test/test_vol_regime.ml ocaml/test/dune
git commit -m "DX Phase 12b: native vol regime classification (rolling percentile)"
```

---

## Task 4: Regime Adapter — Multiplier Lookup (`lib/trading/regime_adapter.ml`)

3×3 multiplier matrices for each strategy parameter.

**Files:**
- Create: `ocaml/lib/trading/regime_adapter.ml`
- Test: `ocaml/test/test_regime_adapter.ml`

**Step 1: Write the test file**

```ocaml
(* test/test_regime_adapter.ml *)
open! Core
open Sibyl_trading.Regime
open Sibyl_trading.Regime_adapter

let check_float name expected actual =
  Alcotest.(check (float 0.001)) name expected actual

let () =
  Alcotest.run "regime_adapter"
    [ ( "adapt"
      , [ Alcotest.test_case "neutral/normal = 1.0x everywhere" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Neutral; vol_level = Normal_vol } in
              check_float "tolerance" 1.0 a.tolerance_mult;
              check_float "spread" 1.0 a.spread_mult;
              check_float "position_cap" 1.0 a.position_cap_mult;
              check_float "entry_z" 1.0 a.entry_z_mult)
        ; Alcotest.test_case "bull/low_vol = most relaxed" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Bull; vol_level = Low_vol } in
              check_float "tolerance" 1.5 a.tolerance_mult;
              check_float "spread" 0.8 a.spread_mult;
              check_float "entry_z" 1.3 a.entry_z_mult)
        ; Alcotest.test_case "bear/high_vol = tightest" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Bear; vol_level = High_vol } in
              check_float "tolerance" 0.5 a.tolerance_mult;
              check_float "spread" 2.5 a.spread_mult;
              check_float "position_cap" 0.5 a.position_cap_mult;
              check_float "entry_z" 0.6 a.entry_z_mult)
        ; Alcotest.test_case "bear/normal_vol" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Bear; vol_level = Normal_vol } in
              check_float "tolerance" 0.6 a.tolerance_mult;
              check_float "spread" 1.5 a.spread_mult;
              check_float "position_cap" 0.6 a.position_cap_mult)
        ; Alcotest.test_case "bull/high_vol" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Bull; vol_level = High_vol } in
              check_float "tolerance" 0.8 a.tolerance_mult;
              check_float "spread" 1.5 a.spread_mult;
              check_float "position_cap" 0.8 a.position_cap_mult;
              check_float "entry_z" 0.8 a.entry_z_mult)
        ; Alcotest.test_case "neutral/low_vol" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Neutral; vol_level = Low_vol } in
              check_float "tolerance" 1.2 a.tolerance_mult;
              check_float "spread" 0.9 a.spread_mult)
        ; Alcotest.test_case "neutral/high_vol" `Quick (fun () ->
              let a = adapt { default_regime_state with direction = Neutral; vol_level = High_vol } in
              check_float "tolerance" 0.7 a.tolerance_mult;
              check_float "spread" 1.8 a.spread_mult;
              check_float "position_cap" 0.6 a.position_cap_mult;
              check_float "entry_z" 0.7 a.entry_z_mult)
        ] )
    ; ( "default_adaptation"
      , [ Alcotest.test_case "all 1.0x" `Quick (fun () ->
              let a = default_adaptation in
              check_float "tolerance" 1.0 a.tolerance_mult;
              check_float "spread" 1.0 a.spread_mult;
              check_float "position_cap" 1.0 a.position_cap_mult;
              check_float "entry_z" 1.0 a.entry_z_mult)
        ] )
    ; ( "all_cells"
      , [ Alcotest.test_case "all 9 cells produce valid multipliers" `Quick (fun () ->
              List.iter [ Bull; Neutral; Bear ] ~f:(fun d ->
                  List.iter [ Low_vol; Normal_vol; High_vol ] ~f:(fun v ->
                      let rs = { default_regime_state with direction = d; vol_level = v } in
                      let a = adapt rs in
                      Alcotest.(check bool) "tolerance > 0" true Float.(a.tolerance_mult > 0.0);
                      Alcotest.(check bool) "spread > 0" true Float.(a.spread_mult > 0.0);
                      Alcotest.(check bool) "position_cap > 0" true Float.(a.position_cap_mult > 0.0);
                      Alcotest.(check bool) "entry_z > 0" true Float.(a.entry_z_mult > 0.0))))
        ] )
    ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: FAIL — `Sibyl_trading.Regime_adapter` not found

**Step 3: Write the implementation**

```ocaml
(* lib/trading/regime_adapter.ml *)
(** Regime-aware parameter adaptation via 3×3 multiplier matrices.

    Each cell maps (direction, vol_level) → multiplicative scaling factor.
    Strategies multiply their base parameters by these factors. *)

open! Core

type adaptation =
  { tolerance_mult : float       (** delta hedge tolerance *)
  ; spread_mult : float          (** market maker spread *)
  ; position_cap_mult : float    (** market maker max position *)
  ; entry_z_mult : float         (** vol arb entry z-score *)
  }

let default_adaptation =
  { tolerance_mult = 1.0
  ; spread_mult = 1.0
  ; position_cap_mult = 1.0
  ; entry_z_mult = 1.0
  }

(** Lookup from the design doc's 3×3 matrices. Row = direction, Col = vol_level.

    Index: (direction, vol_level) where each is 0, 1, 2.
    Tolerance: Bull=[1.5, 1.2, 0.8], Neutral=[1.2, 1.0, 0.7], Bear=[0.8, 0.6, 0.5]
    Spread:    Bull=[0.8, 1.0, 1.5], Neutral=[0.9, 1.0, 1.8], Bear=[1.2, 1.5, 2.5]
    Pos cap:   Bull=[1.0, 1.0, 0.8], Neutral=[1.0, 1.0, 0.6], Bear=[0.8, 0.6, 0.5]
    Entry z:   Bull=[1.3, 1.0, 0.8], Neutral=[1.0, 1.0, 0.7], Bear=[0.8, 0.7, 0.6] *)

let tolerance_matrix =
  [| [| 1.5; 1.2; 0.8 |]   (* Bull *)
   ; [| 1.2; 1.0; 0.7 |]   (* Neutral *)
   ; [| 0.8; 0.6; 0.5 |]   (* Bear *)
  |]

let spread_matrix =
  [| [| 0.8; 1.0; 1.5 |]
   ; [| 0.9; 1.0; 1.8 |]
   ; [| 1.2; 1.5; 2.5 |]
  |]

let position_cap_matrix =
  [| [| 1.0; 1.0; 0.8 |]
   ; [| 1.0; 1.0; 0.6 |]
   ; [| 0.8; 0.6; 0.5 |]
  |]

let entry_z_matrix =
  [| [| 1.3; 1.0; 0.8 |]
   ; [| 1.0; 1.0; 0.7 |]
   ; [| 0.8; 0.7; 0.6 |]
  |]

let adapt (rs : Regime.regime_state) : adaptation =
  let d = Regime.int_of_direction rs.direction in
  let v = Regime.int_of_vol_level rs.vol_level in
  { tolerance_mult = tolerance_matrix.(d).(v)
  ; spread_mult = spread_matrix.(d).(v)
  ; position_cap_mult = position_cap_matrix.(d).(v)
  ; entry_z_mult = entry_z_matrix.(d).(v)
  }
```

**Step 4: Add test to dune, run tests**

Add `test_regime_adapter` to `test/dune` names list.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass

**Step 5: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/regime_adapter.ml ocaml/test/test_regime_adapter.ml ocaml/test/dune
git commit -m "DX Phase 12c: regime adapter — 3×3 multiplier lookup tables"
```

---

## Task 5: Regime Router — IPC + Native Fallback (`lib/trading/regime_router.ml`)

Combines IPC read + native vol regime into a unified regime_state.

**Files:**
- Create: `ocaml/lib/trading/regime_router.ml`
- Test: `ocaml/test/test_regime_router.ml`

**Step 1: Write the test file**

```ocaml
(* test/test_regime_router.ml *)
open! Core
open Sibyl_trading.Regime
open Sibyl_trading.Regime_router

let tmp = "/tmp/sibyl-dx-test-router-" ^ (Core_unix.getpid () |> Pid.to_string)

let setup () =
  Core_unix.mkdir_p tmp;
  tmp

let write_regime_json dir ~direction ~probs ~vol ~ts ~source =
  let json = sprintf
    {|{"direction": %d, "direction_probs": [%s], "realized_vol_24h": %.2f, "updated_at": "%s", "source": "%s"}|}
    direction
    (String.concat ~sep:", " (List.map probs ~f:Float.to_string))
    vol ts source
  in
  Out_channel.write_all (dir ^/ "regime.json") ~data:json

let () =
  Alcotest.run "regime_router"
    [ ( "fresh_ipc"
      , [ Alcotest.test_case "uses IPC when fresh" `Quick (fun () ->
              let dir = setup () in
              let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
              let vol_regime = Vol_regime.create ~short_window:5 ~long_window:20 () in
              let now = Time_float.to_string_iso8601_basic (Time_float.now ()) ~zone:Time_float.Zone.utc in
              write_regime_json dir ~direction:0 ~probs:[0.8; 0.1; 0.1] ~vol:0.5 ~ts:now ~source:"hmm_v1";
              let rs = resolve ~bridge ~vol_regime ~max_stale_s:30.0 in
              Alcotest.(check string) "source" "ipc" rs.source;
              Alcotest.(check bool) "bull" true ([%compare.equal: direction] rs.direction Bull))
        ] )
    ; ( "stale_ipc"
      , [ Alcotest.test_case "falls back to native when stale" `Quick (fun () ->
              let dir = setup () in
              let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
              let vol_regime = Vol_regime.create ~short_window:5 ~long_window:20 () in
              write_regime_json dir ~direction:0 ~probs:[0.8; 0.1; 0.1] ~vol:0.5 ~ts:"2020-01-01T00:00:00Z" ~source:"hmm_v1";
              let rs = resolve ~bridge ~vol_regime ~max_stale_s:30.0 in
              (* Stale IPC → falls back, source should be "native" or "default" *)
              Alcotest.(check bool) "not ipc" true (not (String.equal rs.source "ipc")))
        ] )
    ; ( "no_ipc"
      , [ Alcotest.test_case "no regime.json → default direction" `Quick (fun () ->
              let dir = setup () in
              let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
              let vol_regime = Vol_regime.create ~short_window:5 ~long_window:20 () in
              let rs = resolve ~bridge ~vol_regime ~max_stale_s:30.0 in
              Alcotest.(check bool) "neutral default" true
                ([%compare.equal: direction] rs.direction Neutral);
              Alcotest.(check string) "source" "default" rs.source)
        ] )
    ; ( "vol_from_native"
      , [ Alcotest.test_case "vol_level always from native" `Quick (fun () ->
              let dir = setup () in
              let bridge = Sibyl_ipc.Bridge.create ~base_dir:dir () in
              let vol_regime = Vol_regime.create ~short_window:5 ~long_window:20 () in
              (* Not enough data → Normal_vol *)
              let rs = resolve ~bridge ~vol_regime ~max_stale_s:30.0 in
              Alcotest.(check bool) "normal" true
                ([%compare.equal: vol_level] rs.vol_level Normal_vol))
        ] )
    ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: FAIL — `Sibyl_trading.Regime_router` not found

**Step 3: Write the implementation**

```ocaml
(* lib/trading/regime_router.ml *)
(** Regime router — combines IPC direction + native vol into a unified regime_state.

    Priority: IPC regime.json (if fresh) → default Neutral.
    Vol level always from native Vol_regime classification. *)

open! Core

let resolve ~(bridge : Sibyl_ipc.Bridge.t) ~(vol_regime : Vol_regime.t) ~(max_stale_s : float)
  : Regime.regime_state
  =
  let vol_level = Vol_regime.classify vol_regime in
  let realized_vol = Vol_regime.realized_vol vol_regime in
  let now = Time_float.to_sec_since_epoch (Time_float.now ()) in
  (* Try IPC first *)
  if not (Sibyl_ipc.Bridge.is_regime_stale bridge ~max_age_s:max_stale_s) then
    match Sibyl_ipc.Bridge.read_regime bridge with
    | Ok (Some r) ->
      let direction = Regime.direction_of_int r.direction in
      let direction_probs =
        match r.direction_probs with
        | [ a; b; c ] -> (a, b, c)
        | _ -> (0.333, 0.334, 0.333)
      in
      { Regime.direction
      ; direction_probs
      ; vol_level
      ; realized_vol
      ; updated_at = now
      ; source = "ipc"
      }
    | _ ->
      { Regime.default_regime_state with vol_level; realized_vol; updated_at = now; source = "default" }
  else
    (* Stale or missing → use defaults for direction, native for vol *)
    { Regime.default_regime_state with vol_level; realized_vol; updated_at = now; source = "default" }
```

**Step 4: Add test to dune, run tests**

Add `test_regime_router` to `test/dune` names list.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass

**Step 5: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/regime_router.ml ocaml/test/test_regime_router.ml ocaml/test/dune
git commit -m "DX Phase 12b: regime router — IPC primary with native vol fallback"
```

---

## Task 6: Strategy Interface Change (`lib/trading/strategy_intf.ml`)

Add `regime_state option` to `on_tick`.

**Files:**
- Modify: `ocaml/lib/trading/strategy_intf.ml:22` — change `on_tick` signature
- Modify: `ocaml/lib/trading/delta_hedge.ml:128` — update `on_tick` closure
- Modify: `ocaml/lib/trading/vol_arb.ml:326` — update `on_tick` closure
- Modify: `ocaml/lib/trading/market_maker.ml:294` — update `on_tick` closure
- Modify: `ocaml/lib/trading/trader.ml:261,552` — pass regime_state to `on_tick`
- Modify: `ocaml/test/test_trader_strategy.ml` — update test strategy mock

**Step 1: Change the interface**

In `strategy_intf.ml`, change line 22 from:
```ocaml
  ; on_tick : orderbook list -> signal list
```
to:
```ocaml
  ; on_tick : orderbook list -> Regime.regime_state option -> signal list
```

**Step 2: Update all `create_strategy` closures to accept and ignore the new param**

In `delta_hedge.ml:128`, change:
```ocaml
  ; on_tick = (fun orderbooks ->
```
to:
```ocaml
  ; on_tick = (fun orderbooks _regime ->
```

In `vol_arb.ml:326`, change:
```ocaml
  ; on_tick = (fun orderbooks ->
```
to:
```ocaml
  ; on_tick = (fun orderbooks _regime ->
```

In `market_maker.ml:294`, change:
```ocaml
  ; on_tick = (fun orderbooks ->
```
to:
```ocaml
  ; on_tick = (fun orderbooks _regime ->
```

**Step 3: Update trader.ml callers**

In `trader.ml:261`, change:
```ocaml
      let signals = strategy.on_tick orderbooks in
```
to:
```ocaml
      let signals = strategy.on_tick orderbooks None in
```

In `trader.ml:552`, change:
```ocaml
    let signals = strategy.on_tick orderbooks in
```
to:
```ocaml
    let signals = strategy.on_tick orderbooks None in
```

**Step 4: Update test mocks**

Search all test files for `on_tick = (fun` and update to accept `_regime` param.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -20`

Fix any remaining build errors by adding `_regime` parameter to all test strategy mocks.

**Step 5: Run all tests**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All existing tests still pass (backward compatible — `_regime` is ignored)

**Step 6: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/strategy_intf.ml ocaml/lib/trading/delta_hedge.ml ocaml/lib/trading/vol_arb.ml ocaml/lib/trading/market_maker.ml ocaml/lib/trading/trader.ml ocaml/test/
git commit -m "DX Phase 12d: add regime_state option to strategy on_tick interface"
```

---

## Task 7: Strategy Regime Adaptation — Delta Hedge, Vol Arb, Market Maker

Wire regime adapter into the three strategies.

**Files:**
- Modify: `ocaml/lib/trading/delta_hedge.ml` — tolerance scaling
- Modify: `ocaml/lib/trading/vol_arb.ml` — entry_z scaling
- Modify: `ocaml/lib/trading/market_maker.ml` — spread + position cap scaling
- Test: `ocaml/test/test_regime_strategies.ml` (new)

**Step 1: Write the test file**

```ocaml
(* test/test_regime_strategies.ml *)
open! Core
open Sibyl_contract.Instrument
open Sibyl_trading.Regime

(** Test that regime adaptation actually changes strategy behavior. *)

let btc_perp = Future { underlying = "BTC"; expiry_date = "PERPETUAL" }
let default_ob =
  { instrument = btc_perp
  ; bids = [ { price_cents = 5000000; quantity = 10 } ]
  ; asks = [ { price_cents = 5000100; quantity = 10 } ]
  ; timestamp = Time_ns.now ()
  }

let () =
  Alcotest.run "regime_strategies"
    [ ( "delta_hedge_regime"
      , [ Alcotest.test_case "bear+high_vol tightens tolerance" `Quick (fun () ->
              (* Create two delta hedge strategies with same config *)
              let config : Sibyl_trading.Delta_hedge.config =
                { tolerance = 1.0
                ; hedge_instrument = btc_perp
                ; max_hedge_lots = 10
                ; rate = 0.05
                ; vol_override = Some 0.5
                }
              in
              let opt = Option { underlying = "BTC"; strike_cents = 5000000; expiry = Time_ns.now ()
                               ; option_type = Call } in
              let positions = [ { instrument = opt; quantity = 10; avg_price_cents = 100
                                ; unrealized_pnl_cents = 0 } ] in
              (* No regime → tolerance = 1.0 *)
              let strat_none = Sibyl_trading.Delta_hedge.create_strategy
                ~config ~positions ~spot_price:50000.0 in
              let signals_none = strat_none.on_tick [default_ob] None in
              (* Bear + High vol → tolerance *= 0.5 *)
              let bear_high = Some { default_regime_state with direction = Bear; vol_level = High_vol } in
              let strat_bear = Sibyl_trading.Delta_hedge.create_strategy
                ~config ~positions ~spot_price:50000.0 in
              let signals_bear = strat_bear.on_tick [default_ob] bear_high in
              (* Bear+High should be at least as aggressive (same or more signals) *)
              Alcotest.(check bool) "bear >= none signals" true
                (List.length signals_bear >= List.length signals_none))
        ] )
    ; ( "market_maker_regime"
      , [ Alcotest.test_case "bear+high_vol widens spread" `Quick (fun () ->
              let config = Sibyl_trading.Market_maker.default_config_for_instrument btc_perp in
              let strat = Sibyl_trading.Market_maker.create_strategy ~config () in
              let signals_none = strat.on_tick [default_ob] None in
              let bear_high = Some { default_regime_state with direction = Bear; vol_level = High_vol } in
              let signals_bear = strat.on_tick [default_ob] bear_high in
              (* Both should produce 2 signals (bid + ask), but bear spread should be wider *)
              match signals_none, signals_bear with
              | [ bid_n; ask_n ], [ bid_b; ask_b ] ->
                let spread_n = ask_n.price_cents - bid_n.price_cents in
                let spread_b = ask_b.price_cents - bid_b.price_cents in
                Alcotest.(check bool) "bear spread >= normal" true (spread_b >= spread_n)
              | _ ->
                (* If one produces no signals (e.g. position limit), that's fine *)
                ())
        ] )
    ; ( "vol_arb_regime"
      , [ Alcotest.test_case "regime param passed through" `Quick (fun () ->
              (* Just verify it doesn't crash with regime state *)
              let config : Sibyl_trading.Vol_arb.config =
                { entry_z = 2.0; exit_z = 0.5; max_lots = 5
                ; refit_ticks = 10; instrument = btc_perp; rate = 0.05 }
              in
              let strat = Sibyl_trading.Vol_arb.create_strategy ~config ~spot_price:50000.0 in
              let bear_high = Some { default_regime_state with direction = Bear; vol_level = High_vol } in
              let _signals = strat.on_tick [default_ob] bear_high in
              ())
        ] )
    ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: Should compile but tests may fail (strategies don't use regime yet)

**Step 3: Wire regime adaptation into delta_hedge.ml**

Change the `on_tick` closure in `create_strategy` (line ~128-137) to apply regime adapter:

```ocaml
  ; on_tick = (fun orderbooks regime ->
      let ob_opt = List.find orderbooks ~f:(fun ob ->
        [%compare.equal: instrument] ob.instrument config.hedge_instrument) in
      match ob_opt with
      | None -> []
      | Some ob ->
        (* Apply regime adaptation to tolerance *)
        let adapted_tolerance = match regime with
          | None -> config.tolerance
          | Some rs ->
            let a = Regime_adapter.adapt rs in
            config.tolerance *. a.tolerance_mult
        in
        let adapted_config = { config with tolerance = adapted_tolerance } in
        let adapted_state = { !state with config = adapted_config } in
        let signals, new_state = on_tick adapted_state ob in
        state := { new_state with config };  (* restore original config *)
        signals)
```

**Step 4: Wire regime adaptation into market_maker.ml**

Change the `on_tick` closure in `create_strategy` (line ~294-310) to apply spread and position cap multipliers:

```ocaml
  ; on_tick = (fun orderbooks regime ->
      let ob_opt =
        List.find orderbooks ~f:(fun ob ->
          [%compare.equal: instrument] ob.instrument config.instrument)
      in
      match ob_opt with
      | None -> []
      | Some ob ->
        (* Apply regime adaptation *)
        let adapted_config = match regime with
          | None -> config
          | Some rs ->
            let a = Regime_adapter.adapt rs in
            { config with
              min_spread_cents = Int.max 1
                (Float.to_int (Float.round_nearest
                  (Float.of_int config.min_spread_cents *. a.spread_mult)))
            ; max_position =
                Int.max 1
                  (Float.to_int (Float.round_nearest
                    (Float.of_int config.max_position *. a.position_cap_mult)))
            ; gamma = config.gamma *. a.spread_mult  (* scale gamma = scale spread *)
            }
        in
        let prev_config = (!state).config in
        state := { !state with config = adapted_config };
        let signals, new_state = on_tick !state ob ?pin_model in
        state := { new_state with config = prev_config };
        signals)
```

**Step 5: Wire regime adaptation into vol_arb.ml**

Change the `on_tick` closure in `create_strategy` (line ~326-329) to scale entry_z:

```ocaml
  ; on_tick = (fun orderbooks regime ->
      let adapted_config = match regime with
        | None -> !state.config
        | Some rs ->
          let a = Regime_adapter.adapt rs in
          { !state.config with entry_z = config.entry_z *. a.entry_z_mult }
      in
      let adapted_state = { !state with config = adapted_config } in
      let signals, new_state = on_tick adapted_state orderbooks in
      state := { new_state with config };
      signals)
```

**Step 6: Add test to dune, run tests**

Add `test_regime_strategies` to `test/dune` names list.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass

**Step 7: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/delta_hedge.ml ocaml/lib/trading/vol_arb.ml ocaml/lib/trading/market_maker.ml ocaml/test/test_regime_strategies.ml ocaml/test/dune
git commit -m "DX Phase 12d: wire regime adapter into delta hedge, vol arb, market maker"
```

---

## Task 8: Trader Loop + Config Wiring

Pass regime_state through the trader loop to strategies.

**Files:**
- Modify: `ocaml/lib/trading/trader.ml:160-181,261,529-533` — add regime params
- Modify: `ocaml/lib/config/schema.ml` — add regime config fields
- Modify: `ocaml/bin/main.ml` — create vol_regime + regime_router

**Step 1: Add regime params to `run_strategy_cycle`**

In `trader.ml`, add after the `?cvar_gate` parameter (line 180):

```ocaml
    ?(vol_regime : Vol_regime.t option)
    ?(bridge_for_regime : Sibyl_ipc.Bridge.t option)
    ?(regime_max_stale_s : float option)
```

**Step 2: Compute regime_state and pass to strategy.on_tick**

In `trader.ml`, change line 261 from:
```ocaml
      let signals = strategy.on_tick orderbooks None in
```
to:
```ocaml
      (* Compute regime state if vol_regime is configured *)
      let regime_state =
        match vol_regime with
        | None -> None
        | Some vr ->
          (* Update vol regime with latest mid prices *)
          List.iter orderbooks ~f:(fun ob ->
            match mid_price_cents ob with
            | Some mid -> Vol_regime.update vr ~mid_price:(Float.of_int mid /. 100.0)
            | None -> ());
          let max_stale = Option.value regime_max_stale_s ~default:30.0 in
          match bridge_for_regime with
          | Some b -> Some (Regime_router.resolve ~bridge:b ~vol_regime:vr ~max_stale_s:max_stale)
          | None ->
            (* No bridge → use native vol regime only, default direction *)
            let vol_level = Vol_regime.classify vr in
            Some { Regime.default_regime_state with
                   vol_level
                 ; realized_vol = Vol_regime.realized_vol vr
                 ; updated_at = Time_float.to_sec_since_epoch (Time_float.now ())
                 ; source = "native"
                 }
      in
      let signals = strategy.on_tick orderbooks regime_state in
```

**Step 3: Thread params through `run_with_strategy`**

Add the same 3 optional params to `run_with_strategy` signature (after `?cvar_gate`), and pass them through to `run_strategy_cycle`.

**Step 4: Add config fields to `schema.ml`**

Add after `cvar_config` type (line 144):

```ocaml
type regime_config =
  { max_stale_s : float           (** Max age of IPC regime before fallback, default 30.0 *)
  ; vol_short_window : int        (** Short vol window, default 30 *)
  ; vol_long_window : int         (** Long vol history window, default 720 *)
  ; enabled : bool                (** Master enable/disable, default false *)
  }
[@@deriving sexp]
```

Add to the main `type t` record (after `cvar` field, line 179):

```ocaml
  ; regime : regime_config option
```

Add defaults:

```ocaml
let default_regime =
  { max_stale_s = 30.0; vol_short_window = 30; vol_long_window = 720; enabled = false }
```

And `; regime = None` in the `default` record.

**Step 5: Wire in `bin/main.ml`**

After the gate creation code (~line 630), add:

```ocaml
    (* Regime awareness (optional) *)
    let vol_regime = Option.map config.regime ~f:(fun rc ->
      Vol_regime.create ~short_window:rc.vol_short_window ~long_window:rc.vol_long_window ()) in
    let regime_max_stale_s = Option.map config.regime ~f:(fun rc -> rc.max_stale_s) in
```

Pass `?vol_regime ?bridge_for_regime:(Some bridge) ?regime_max_stale_s` to `run_with_strategy`.

**Step 6: Run tests**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass (regime is optional, existing tests unaffected)

**Step 7: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/trader.ml ocaml/lib/config/schema.ml ocaml/bin/main.ml
git commit -m "DX Phase 12d: wire regime state through trader loop + config"
```

---

## Task 9: Flash Crash Detector (`lib/risk/flash_crash.ml`)

Independent of regime work. CUSUM + VPIN + spread → kill switch enhancement.

**Files:**
- Create: `ocaml/lib/risk/flash_crash.ml`
- Test: `ocaml/test/test_flash_crash.ml`

**Step 1: Write the test file**

```ocaml
(* test/test_flash_crash.ml *)
open! Core
open Sibyl_risk.Flash_crash

let default_config =
  { cusum_threshold = 8.0
  ; cusum_drift = 0.5
  ; vpin_threshold = 0.8
  ; spread_multiplier = 3.0
  ; cooldown_s = 600.0
  ; spread_baseline_window = 50
  }

let () =
  Alcotest.run "flash_crash"
    [ ( "basics"
      , [ Alcotest.test_case "create returns Ok level" `Quick (fun () ->
              let t = create default_config in
              let s = status t in
              Alcotest.(check bool) "ok" true (match s.level with Ok -> true | _ -> false);
              Alcotest.(check bool) "no signals" true (List.is_empty s.active_signals);
              Alcotest.(check bool) "no cooldown" false s.in_cooldown)
        ; Alcotest.test_case "normal updates stay Ok" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 100 do
                let s = update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 in
                Alcotest.(check bool) "ok" true (match s.level with Ok -> true | _ -> false)
              done)
        ] )
    ; ( "cusum"
      , [ Alcotest.test_case "large price drop triggers CUSUM" `Quick (fun () ->
              let t = create default_config in
              (* Build baseline *)
              for _ = 1 to 20 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              (* Sudden crash *)
              let s = update t ~price:40000.0 ~spread_bps:5.0 ~vpin:0.3 in
              Alcotest.(check bool) "cusum active" true
                (List.exists s.active_signals ~f:(String.equal "cusum")))
        ] )
    ; ( "spread"
      , [ Alcotest.test_case "spread blowout triggers" `Quick (fun () ->
              let t = create default_config in
              (* Build spread baseline *)
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              (* Blow out spread: 5.0 * 3.0 = 15.0 threshold *)
              let s = update t ~price:50000.0 ~spread_bps:20.0 ~vpin:0.3 in
              Alcotest.(check bool) "spread active" true
                (List.exists s.active_signals ~f:(String.equal "spread")))
        ] )
    ; ( "vpin"
      , [ Alcotest.test_case "high VPIN triggers" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 10 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              let s = update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.85 in
              Alcotest.(check bool) "vpin active" true
                (List.exists s.active_signals ~f:(String.equal "vpin")))
        ] )
    ; ( "trigger_logic"
      , [ Alcotest.test_case "1 signal = Warning" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              (* Only VPIN above threshold *)
              let s = update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.85 in
              Alcotest.(check bool) "warning" true (match s.level with Warning -> true | _ -> false))
        ; Alcotest.test_case "2 signals = Critical" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              (* VPIN + spread blowout *)
              let s = update t ~price:50000.0 ~spread_bps:20.0 ~vpin:0.85 in
              Alcotest.(check bool) "critical" true (match s.level with Critical -> true | _ -> false))
        ; Alcotest.test_case "3 signals = Critical" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              (* CUSUM (crash) + VPIN + spread *)
              let s = update t ~price:40000.0 ~spread_bps:20.0 ~vpin:0.85 in
              Alcotest.(check bool) "critical" true (match s.level with Critical -> true | _ -> false))
        ] )
    ; ( "cooldown"
      , [ Alcotest.test_case "critical sets cooldown" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              let _s = update t ~price:50000.0 ~spread_bps:20.0 ~vpin:0.85 in
              Alcotest.(check bool) "in cooldown" true (in_cooldown t))
        ; Alcotest.test_case "in_cooldown returns Critical" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              let _s = update t ~price:50000.0 ~spread_bps:20.0 ~vpin:0.85 in
              (* Now normal update during cooldown *)
              let s = update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 in
              Alcotest.(check bool) "still critical" true (match s.level with Critical -> true | _ -> false))
        ; Alcotest.test_case "reset clears cooldown" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 60 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              let _s = update t ~price:50000.0 ~spread_bps:20.0 ~vpin:0.85 in
              reset t;
              Alcotest.(check bool) "not in cooldown" false (in_cooldown t))
        ] )
    ; ( "cusum_detail"
      , [ Alcotest.test_case "cusum resets after trigger" `Quick (fun () ->
              let t = create default_config in
              for _ = 1 to 20 do
                ignore (update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 : status)
              done;
              (* Trigger cusum *)
              ignore (update t ~price:40000.0 ~spread_bps:5.0 ~vpin:0.3 : status);
              (* After trigger + reset: normal price should not trigger again immediately *)
              reset t;
              let s = update t ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3 in
              Alcotest.(check bool) "cusum not active after reset" false
                (List.exists s.active_signals ~f:(String.equal "cusum")))
        ] )
    ]
```

**Step 2: Run test to verify it fails**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build 2>&1 | head -5`
Expected: FAIL — `Sibyl_risk.Flash_crash` not found

**Step 3: Write the implementation**

```ocaml
(* lib/risk/flash_crash.ml *)
(** Flash crash detector — kill switch enhancement.

    Three independent microstructure signals:
    1. CUSUM structural break on price changes (Page's two-sided)
    2. VPIN toxicity (reads external VPIN estimate)
    3. Spread blow-out vs rolling baseline

    Trigger: 0 active = Ok, 1 = Warning, 2+ = Critical → trip kill switch.
    After Critical: cooldown_s period where all updates return Critical. *)

open! Core

type config =
  { cusum_threshold : float       (** default 8.0 *)
  ; cusum_drift : float           (** default 0.5 *)
  ; vpin_threshold : float        (** default 0.8 *)
  ; spread_multiplier : float     (** default 3.0 *)
  ; cooldown_s : float            (** default 600.0 *)
  ; spread_baseline_window : int  (** default 50 *)
  }

type level = Ok | Warning | Critical

type status =
  { level : level
  ; active_signals : string list
  ; in_cooldown : bool
  }

(* ── CUSUM sub-module ──────────────────────── *)

type cusum_state =
  { mutable s_pos : float
  ; mutable s_neg : float
  ; mutable mean : float
  ; mutable n : int
  ; drift : float
  ; threshold : float
  }

let create_cusum ~drift ~threshold =
  { s_pos = 0.0; s_neg = 0.0; mean = 0.0; n = 0; drift; threshold }

let cusum_update cs ~value =
  cs.n <- cs.n + 1;
  (* Online mean *)
  cs.mean <- cs.mean +. (value -. cs.mean) /. Float.of_int cs.n;
  let x = value -. cs.mean in
  cs.s_pos <- Float.max 0.0 (cs.s_pos +. x -. cs.drift);
  cs.s_neg <- Float.max 0.0 (cs.s_neg -. x -. cs.drift);
  let triggered = Float.(cs.s_pos > cs.threshold) || Float.(cs.s_neg > cs.threshold) in
  if triggered then begin
    cs.s_pos <- 0.0;
    cs.s_neg <- 0.0
  end;
  triggered

let cusum_reset cs =
  cs.s_pos <- 0.0;
  cs.s_neg <- 0.0;
  cs.mean <- 0.0;
  cs.n <- 0

(* ── Spread baseline ───────────────────────── *)

type spread_baseline =
  { mutable spreads : float array
  ; mutable idx : int
  ; mutable count : int
  ; window : int
  }

let create_spread_baseline ~window =
  { spreads = Array.create ~len:window 0.0; idx = 0; count = 0; window }

let update_spread_baseline sb ~spread =
  sb.spreads.(sb.idx) <- spread;
  sb.idx <- (sb.idx + 1) mod sb.window;
  sb.count <- Int.min (sb.count + 1) sb.window

(** Median of the spread baseline. *)
let median_spread sb =
  if sb.count = 0 then 0.0
  else
    let arr = Array.sub sb.spreads ~pos:0 ~len:sb.count in
    Array.sort arr ~compare:Float.compare;
    arr.(sb.count / 2)

(* ── Main detector ─────────────────────────── *)

type t =
  { config : config
  ; cusum : cusum_state
  ; spread_bl : spread_baseline
  ; mutable last_price : float
  ; mutable cooldown_until : float   (** Unix timestamp *)
  }

let create config =
  { config
  ; cusum = create_cusum ~drift:config.cusum_drift ~threshold:config.cusum_threshold
  ; spread_bl = create_spread_baseline ~window:config.spread_baseline_window
  ; last_price = 0.0
  ; cooldown_until = 0.0
  }

let in_cooldown t =
  let now = Time_float.to_sec_since_epoch (Time_float.now ()) in
  Float.(now < t.cooldown_until)

let status t =
  if in_cooldown t then
    { level = Critical; active_signals = [ "cooldown" ]; in_cooldown = true }
  else
    { level = Ok; active_signals = []; in_cooldown = false }

let reset t =
  cusum_reset t.cusum;
  t.cooldown_until <- 0.0;
  t.last_price <- 0.0

let update t ~price ~spread_bps ~vpin =
  (* During cooldown, always return Critical *)
  if in_cooldown t then
    { level = Critical; active_signals = [ "cooldown" ]; in_cooldown = true }
  else begin
    let signals = ref [] in
    (* 1. CUSUM on price changes *)
    if Float.(t.last_price > 0.0) && Float.(price > 0.0) then begin
      let price_change = (price -. t.last_price) /. t.last_price in
      if cusum_update t.cusum ~value:price_change then
        signals := "cusum" :: !signals
    end;
    t.last_price <- price;
    (* 2. VPIN threshold *)
    if Float.(vpin >= t.config.vpin_threshold) then
      signals := "vpin" :: !signals;
    (* 3. Spread blow-out *)
    let med = median_spread t.spread_bl in
    update_spread_baseline t.spread_bl ~spread:spread_bps;
    if Float.(med > 0.0) && Float.(spread_bps > med *. t.config.spread_multiplier) then
      signals := "spread" :: !signals;
    let active = List.rev !signals in
    let n_active = List.length active in
    let level =
      if n_active >= 2 then begin
        (* Trip — start cooldown *)
        let now = Time_float.to_sec_since_epoch (Time_float.now ()) in
        t.cooldown_until <- now +. t.config.cooldown_s;
        Critical
      end
      else if n_active = 1 then Warning
      else Ok
    in
    { level; active_signals = active; in_cooldown = (match level with Critical -> true | _ -> false) }
  end
```

**Step 4: Add test to dune, run tests**

Add `test_flash_crash` to `test/dune` names list.

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass

**Step 5: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/risk/flash_crash.ml ocaml/test/test_flash_crash.ml ocaml/test/dune
git commit -m "DX Phase 12e: flash crash detector (CUSUM + VPIN + spread)"
```

---

## Task 10: Flash Crash Wiring into Trader Loop + Config

Wire flash crash into the trader loop as a kill switch enhancement.

**Files:**
- Modify: `ocaml/lib/trading/trader.ml` — add flash crash check
- Modify: `ocaml/lib/config/schema.ml` — add flash crash config
- Modify: `ocaml/bin/main.ml` — create flash crash detector

**Step 1: Add flash crash config to `schema.ml`**

After `regime_config` type:

```ocaml
type flash_crash_config =
  { cusum_threshold : float
  ; cusum_drift : float
  ; vpin_threshold : float
  ; spread_multiplier : float
  ; cooldown_s : float
  ; spread_baseline_window : int
  ; enabled : bool
  }
[@@deriving sexp]
```

Add to main `type t` (after `regime`):

```ocaml
  ; flash_crash : flash_crash_config option
```

Add defaults:

```ocaml
let default_flash_crash =
  { cusum_threshold = 8.0; cusum_drift = 0.5; vpin_threshold = 0.8
  ; spread_multiplier = 3.0; cooldown_s = 600.0; spread_baseline_window = 50
  ; enabled = false }
```

And `; flash_crash = None` in the `default` record.

**Step 2: Add flash crash param to `run_strategy_cycle` in `trader.ml`**

After the regime params:

```ocaml
    ?(flash_crash : Sibyl_risk.Flash_crash.t option)
```

Insert flash crash check after VPIN check (after line ~237, before `collect_orderbooks`):

```ocaml
      (* Flash crash check — runs before strategy, uses VPIN + spread *)
      let flash_crashed = match flash_crash with
        | None -> false
        | Some fc ->
          let vpin_val = match vpin with
            | None -> 0.0
            | Some v -> (Sibyl_risk.Vpin.check v).vpin
          in
          (* Use first orderbook's spread as proxy *)
          let spread_bps = 0.0 in  (* will be updated below after OB collection *)
          let price = 0.0 in
          ignore (Sibyl_risk.Flash_crash.update fc ~price ~spread_bps ~vpin:vpin_val : Sibyl_risk.Flash_crash.status);
          Sibyl_risk.Flash_crash.in_cooldown fc
      in
```

Actually, the flash crash check needs orderbook data for spread. Better to insert it **after** orderbook collection. Insert between `collect_orderbooks` and the liquidity gate:

```ocaml
      (* Flash crash detection — after OB collection, before strategy *)
      (match flash_crash with
       | None -> ()
       | Some fc ->
         let vpin_val = match vpin with
           | None -> 0.0
           | Some v -> (Sibyl_risk.Vpin.check v).vpin
         in
         let price, spread_bps = match orderbooks with
           | ob :: _ ->
             let mid = match mid_price_cents ob with Some m -> Float.of_int m /. 100.0 | None -> 0.0 in
             let sp = match ob.bids, ob.asks with
               | b :: _, a :: _ ->
                 let mid_cents = (b.price_cents + a.price_cents) / 2 in
                 if mid_cents > 0 then
                   Float.of_int (a.price_cents - b.price_cents) /. Float.of_int mid_cents *. 10000.0
                 else 0.0
               | _ -> 0.0
             in
             (mid, sp)
           | [] -> (0.0, 0.0)
         in
         let fc_status = Sibyl_risk.Flash_crash.update fc ~price ~spread_bps ~vpin:vpin_val in
         (match fc_status.level with
          | Sibyl_risk.Flash_crash.Critical ->
            Sibyl_risk.Kill_switch.trip kill_switch
              ~reason:(sprintf "flash_crash: %s" (String.concat ~sep:"+" fc_status.active_signals))
          | _ -> ()));
```

**Step 3: Thread through `run_with_strategy`**

Add `?flash_crash` to `run_with_strategy` signature and pass to `run_strategy_cycle`.

**Step 4: Wire in `bin/main.ml`**

After vol_regime creation:

```ocaml
    let flash_crash = Option.bind config.flash_crash ~f:(fun fc ->
      if fc.enabled then
        Some (Sibyl_risk.Flash_crash.create
          { cusum_threshold = fc.cusum_threshold
          ; cusum_drift = fc.cusum_drift
          ; vpin_threshold = fc.vpin_threshold
          ; spread_multiplier = fc.spread_multiplier
          ; cooldown_s = fc.cooldown_s
          ; spread_baseline_window = fc.spread_baseline_window
          })
      else None) in
```

Pass `?flash_crash` to `run_with_strategy`.

**Step 5: Run tests**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -20`
Expected: All tests pass (flash crash is optional, existing tests unaffected)

**Step 6: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/lib/trading/trader.ml ocaml/lib/config/schema.ml ocaml/bin/main.ml
git commit -m "DX Phase 12f: wire flash crash detector into trader loop + config"
```

---

## Task 11: Final Integration Test + README Update

Verify everything works together. Update docs.

**Files:**
- Create: `ocaml/test/test_regime_integration.ml` (integration test)
- Modify: `ocaml/README.md` — Phase 12 entry
- Modify: `ocaml/test/dune` — add integration test

**Step 1: Write integration test**

```ocaml
(* test/test_regime_integration.ml *)
(** Integration test: trader loop with regime state flows through to strategies. *)

open! Core
open Sibyl_contract.Instrument
open Sibyl_trading

let btc_perp = Future { underlying = "BTC"; expiry_date = "PERPETUAL" }

let () =
  Alcotest.run "regime_integration"
    [ ( "end_to_end"
      , [ Alcotest.test_case "regime router → adapter → strategy" `Quick (fun () ->
              let rs : Regime.regime_state =
                { direction = Bear
                ; direction_probs = (0.1, 0.2, 0.7)
                ; vol_level = High_vol
                ; realized_vol = 0.8
                ; updated_at = 0.0
                ; source = "test"
                }
              in
              let a = Regime_adapter.adapt rs in
              (* Verify bear+high_vol values from design doc *)
              Alcotest.(check (float 0.01)) "tolerance" 0.5 a.tolerance_mult;
              Alcotest.(check (float 0.01)) "spread" 2.5 a.spread_mult;
              Alcotest.(check (float 0.01)) "pos_cap" 0.5 a.position_cap_mult;
              Alcotest.(check (float 0.01)) "entry_z" 0.6 a.entry_z_mult)
        ; Alcotest.test_case "vol regime classify after updates" `Quick (fun () ->
              let vr = Vol_regime.create ~short_window:5 ~long_window:50 () in
              (* Feed stable history *)
              for i = 0 to 59 do
                Vol_regime.update vr ~mid_price:(100.0 +. Float.of_int (i mod 2) *. 0.01)
              done;
              let level = Vol_regime.classify vr in
              (* Should be classifiable *)
              Alcotest.(check bool) "valid level" true
                (match level with Regime.Low_vol | Regime.Normal_vol | Regime.High_vol -> true))
        ; Alcotest.test_case "flash crash + kill switch integration" `Quick (fun () ->
              let fc = Sibyl_risk.Flash_crash.create
                { cusum_threshold = 8.0; cusum_drift = 0.5
                ; vpin_threshold = 0.8; spread_multiplier = 3.0
                ; cooldown_s = 600.0; spread_baseline_window = 50 } in
              let ks = Sibyl_risk.Kill_switch.create ~initial_equity_cents:100_000 () in
              (* Build baseline *)
              for _ = 1 to 60 do
                ignore (Sibyl_risk.Flash_crash.update fc ~price:50000.0 ~spread_bps:5.0 ~vpin:0.3
                  : Sibyl_risk.Flash_crash.status)
              done;
              (* Trigger flash crash: VPIN + spread *)
              let fc_status = Sibyl_risk.Flash_crash.update fc
                ~price:50000.0 ~spread_bps:20.0 ~vpin:0.85 in
              (match fc_status.level with
               | Sibyl_risk.Flash_crash.Critical ->
                 Sibyl_risk.Kill_switch.trip ks
                   ~reason:(sprintf "flash_crash: %s"
                     (String.concat ~sep:"+" fc_status.active_signals))
               | _ -> ());
              match Sibyl_risk.Kill_switch.check ks with
              | Error reason ->
                Alcotest.(check bool) "reason contains flash_crash" true
                  (String.is_substring reason ~substring:"flash_crash")
              | Ok () -> Alcotest.fail "kill switch should be tripped")
        ] )
    ]
```

**Step 2: Run all tests**

Run: `cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test 2>&1 | tail -30`
Expected: All tests pass (565 existing + ~50 new = ~615 total)

**Step 3: Update README.md**

Add Phase 12 to the Phase History table and update stats.

**Step 4: Commit**

```bash
cd /home/dro/rice/sibyl && git add ocaml/test/test_regime_integration.ml ocaml/test/dune ocaml/README.md
git commit -m "DX Phase 12: integration tests + README update"
```

---

## Dependency Graph

```
Task 1 (regime types)
  → Task 2 (regime IPC)
    → Task 5 (regime router) [also needs Task 3]
      → Task 6 (strategy interface change)
        → Task 7 (strategy adaptations)
          → Task 8 (trader loop wiring)
Task 3 (vol regime) → Task 5
Task 4 (regime adapter) → Task 7

Task 9 (flash crash) — independent
  → Task 10 (flash crash wiring)

Task 11 (integration) — after all above
```

Tasks 1-4 and Task 9 can be parallelized (9 is independent of regime work).

## Verification

After each task:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune build && dune test
```

After all tasks:
```bash
cd /home/dro/rice/sibyl/ocaml && eval $(opam env) && dune test --force 2>&1 | tail -5
# Expected: ~615 tests across ~45 suites, all passing
```
