# Sibyl-DX Phase 7: Execution Alpha — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add TWAP/VWAP scheduling, Kyle's Lambda impact estimator, Bouchaud propagator model, WebSocket resilience, and live feed metrics to the OCaml derivatives execution pipeline.

**Architecture:** Six new/modified modules that extend the existing Almgren-Chriss execution framework. TWAP/VWAP are alternative schedulers producing the same `trade_slice` type. Kyle's Lambda and the propagator model estimate price impact from fill data. WS resilience adds reconnection state machine and REST fallback. Feed metrics track latency and fill rates. All wire into the trader loop via config-driven dispatch.

**Tech Stack:** OCaml 5.1+, Jane Street Core/Async, Yojson, Alcotest. No new dependencies — all math (OLS, Cramer's rule, Gaussian elimination) is implemented inline.

---

## Dependency Graph

```
Batch 7a (standalone algorithms)     Batch 7b (impact model)
  ├── algo_execution.ml                ├── propagator.ml
  └── kyle_lambda.ml                   └── (depends on nothing)
         │                                    │
         └─────────────┬──────────────────────┘
                        │
               Batch 7c (infrastructure)
                 ├── deribit_ws.ml mods (resilience)
                 └── feed_metrics.ml
                        │
               Batch 7d (integration wiring)
                 ├── trader.ml mods
                 ├── config/schema.ml mods
                 ├── bin/main.ml mods
                 └── README.md
```

Batches 7a and 7b are independent (can be done in parallel).
Batch 7c is independent of 7a/7b.
Batch 7d depends on all prior batches.

---

## Batch 7a: TWAP/VWAP + Kyle's Lambda (~220 LOC, ~30 tests)

### Task 1: TWAP/VWAP Alternative Schedulers

**Files:**
- Create: `lib/trading/algo_execution.ml`
- Test: `test/test_algo_execution.ml`
- Modify: `lib/trading/dune` (no change needed — same library)
- Modify: `test/dune` (add test_algo_execution)

**What this does:** Two scheduling algorithms that produce the same `Almgren_chriss.trade_slice list` as output. TWAP splits quantity uniformly across N time steps. VWAP splits proportional to a volume profile. Both are drop-in alternatives to Almgren-Chriss — the trader's `schedule_slices` function dispatches to the right one based on config.

**Key types and signatures:**

```ocaml
(* lib/trading/algo_execution.ml *)

(** TWAP — Time-Weighted Average Price scheduling.
    Splits total_quantity uniformly across n_steps.
    Remainder distributed to first (Q mod N) slices. *)

type twap_config =
  { n_steps : int               (** Default 10 *)
  ; min_slice_quantity : int    (** Default 1 *)
  }
[@@deriving sexp]

let default_twap = { n_steps = 10; min_slice_quantity = 1 }

val twap_schedule : twap_config -> total_quantity:int -> Almgren_chriss.trade_slice list
(** Returns empty list if total_quantity <= 0 or n_steps <= 0.
    Each slice.quantity >= min_slice_quantity (excess goes to last slice).
    Sum of all slice quantities = total_quantity exactly. *)

(** VWAP — Volume-Weighted Average Price scheduling.
    Splits total_quantity proportional to volume_profile weights. *)

type vwap_config =
  { min_slice_quantity : int    (** Default 1 *)
  }
[@@deriving sexp]

let default_vwap = { min_slice_quantity = 1 }

val vwap_schedule : vwap_config -> total_quantity:int -> volume_profile:float array
  -> Almgren_chriss.trade_slice list
(** volume_profile is an array of relative weights (need not sum to 1.0).
    Returns empty list if total_quantity <= 0 or profile is empty.
    Each bucket gets floor(Q * w_i / sum(w)), remainder distributed
    to buckets with largest fractional residuals.
    Sum of all slice quantities = total_quantity exactly. *)
```

**TWAP algorithm (pseudocode):**
```
base = total_quantity / n_steps        (integer division)
remainder = total_quantity mod n_steps
slices[i].quantity = base + (1 if i < remainder else 0)
```

**VWAP algorithm (pseudocode):**
```
total_weight = sum(volume_profile)
raw[i] = total_quantity * profile[i] / total_weight
int_alloc[i] = floor(raw[i])
fractional[i] = raw[i] - floor(raw[i])
remainder = total_quantity - sum(int_alloc)
Sort indices by fractional descending, add 1 to first `remainder` buckets
```

**Step 1: Write test file with 15 tests**

```ocaml
(* test/test_algo_execution.ml *)

open! Core

let twap = Sibyl_trading.Algo_execution.default_twap
let vwap = Sibyl_trading.Algo_execution.default_vwap

(* ── TWAP tests ── *)

let test_twap_uniform () =
  let slices = Sibyl_trading.Algo_execution.twap_schedule twap ~total_quantity:100 in
  Alcotest.(check int) "10 slices" 10 (List.length slices);
  List.iter slices ~f:(fun s ->
    Alcotest.(check int) "10 each" 10 s.quantity)

let test_twap_remainder () =
  let slices = Sibyl_trading.Algo_execution.twap_schedule twap ~total_quantity:23 in
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total preserved" 23 total;
  (* First 3 slices get 3, rest get 2 *)
  let first = (List.hd_exn slices).quantity in
  Alcotest.(check int) "first gets extra" 3 first

let test_twap_custom_steps () =
  let config = { twap with n_steps = 4 } in
  let slices = Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:100 in
  Alcotest.(check int) "4 slices" 4 (List.length slices)

let test_twap_zero () =
  let slices = Sibyl_trading.Algo_execution.twap_schedule twap ~total_quantity:0 in
  Alcotest.(check int) "empty" 0 (List.length slices)

let test_twap_single () =
  let config = { twap with n_steps = 1 } in
  let slices = Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:42 in
  Alcotest.(check int) "one slice" 1 (List.length slices);
  Alcotest.(check int) "full qty" 42 (List.hd_exn slices).quantity

let test_twap_cumulative () =
  let slices = Sibyl_trading.Algo_execution.twap_schedule twap ~total_quantity:50 in
  let last = List.last_exn slices in
  Alcotest.(check int) "remaining 0" 0 last.remaining;
  Alcotest.(check int) "cumulative = total" 50 last.cumulative

let test_twap_time_fractions () =
  let slices = Sibyl_trading.Algo_execution.twap_schedule twap ~total_quantity:100 in
  let last = List.last_exn slices in
  Alcotest.(check (float 0.01)) "last fraction" 1.0 last.time_fraction

(* ── VWAP tests ── *)

let test_vwap_proportional () =
  (* Profile: 1, 2, 3 → weights 1/6, 2/6, 3/6 *)
  let profile = [| 1.0; 2.0; 3.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:60 ~volume_profile:profile in
  Alcotest.(check int) "3 slices" 3 (List.length slices);
  let qtys = List.map slices ~f:(fun s -> s.quantity) in
  (* 10, 20, 30 *)
  Alcotest.(check (list int)) "proportional" [10; 20; 30] qtys

let test_vwap_remainder () =
  let profile = [| 1.0; 1.0; 1.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:10 ~volume_profile:profile in
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total preserved" 10 total

let test_vwap_single_bucket () =
  let profile = [| 5.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:42 ~volume_profile:profile in
  Alcotest.(check int) "one slice" 1 (List.length slices);
  Alcotest.(check int) "full qty" 42 (List.hd_exn slices).quantity

let test_vwap_empty_profile () =
  let profile = [||] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:100 ~volume_profile:profile in
  Alcotest.(check int) "empty" 0 (List.length slices)

let test_vwap_zero_quantity () =
  let profile = [| 1.0; 2.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:0 ~volume_profile:profile in
  Alcotest.(check int) "empty" 0 (List.length slices)

let test_vwap_cumulative () =
  let profile = [| 1.0; 3.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:100 ~volume_profile:profile in
  let last = List.last_exn slices in
  Alcotest.(check int) "remaining 0" 0 last.remaining

let test_vwap_unequal_weights () =
  (* 9:1 ratio → 90 and 10 *)
  let profile = [| 9.0; 1.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:100 ~volume_profile:profile in
  let qtys = List.map slices ~f:(fun s -> s.quantity) in
  Alcotest.(check (list int)) "9:1 split" [90; 10] qtys

let test_vwap_small_quantity () =
  let profile = [| 1.0; 1.0; 1.0; 1.0; 1.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule vwap
    ~total_quantity:3 ~volume_profile:profile in
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total preserved" 3 total

(* ── Runner ── *)

let () =
  Alcotest.run "algo_execution"
    [ ( "twap"
      , [ Alcotest.test_case "uniform" `Quick test_twap_uniform
        ; Alcotest.test_case "remainder" `Quick test_twap_remainder
        ; Alcotest.test_case "custom_steps" `Quick test_twap_custom_steps
        ; Alcotest.test_case "zero" `Quick test_twap_zero
        ; Alcotest.test_case "single" `Quick test_twap_single
        ; Alcotest.test_case "cumulative" `Quick test_twap_cumulative
        ; Alcotest.test_case "time_fractions" `Quick test_twap_time_fractions
        ] )
    ; ( "vwap"
      , [ Alcotest.test_case "proportional" `Quick test_vwap_proportional
        ; Alcotest.test_case "remainder" `Quick test_vwap_remainder
        ; Alcotest.test_case "single_bucket" `Quick test_vwap_single_bucket
        ; Alcotest.test_case "empty_profile" `Quick test_vwap_empty_profile
        ; Alcotest.test_case "zero_quantity" `Quick test_vwap_zero_quantity
        ; Alcotest.test_case "cumulative" `Quick test_vwap_cumulative
        ; Alcotest.test_case "unequal_weights" `Quick test_vwap_unequal_weights
        ; Alcotest.test_case "small_quantity" `Quick test_vwap_small_quantity
        ] )
    ]
```

**Step 2: Write implementation**

```ocaml
(* lib/trading/algo_execution.ml *)

(** TWAP and VWAP execution schedulers.

    Alternative scheduling algorithms to Almgren-Chriss.
    Both produce [Almgren_chriss.trade_slice list] for drop-in use
    in the trader's [schedule_slices] function.

    TWAP: uniform time-weighted split.
    VWAP: volume-weighted split against a profile. *)

open! Core

type twap_config =
  { n_steps : int
  ; min_slice_quantity : int
  }
[@@deriving sexp]

let default_twap = { n_steps = 10; min_slice_quantity = 1 }

type vwap_config =
  { min_slice_quantity : int
  }
[@@deriving sexp]

let default_vwap = { min_slice_quantity = 1 }

(** Build a trade_slice from step index, quantity, and running cumulative. *)
let make_slice ~n_steps ~cumulative_ref ~total_quantity ~step ~quantity =
  cumulative_ref := !cumulative_ref + quantity;
  Almgren_chriss.{ step
  ; time_fraction = Float.of_int (step + 1) /. Float.of_int n_steps
  ; quantity
  ; cumulative = !cumulative_ref
  ; remaining = total_quantity - !cumulative_ref
  }

let twap_schedule config ~total_quantity =
  if total_quantity <= 0 || config.n_steps <= 0 then []
  else
    let n = config.n_steps in
    let base = total_quantity / n in
    let remainder = total_quantity mod n in
    let cumulative_ref = ref 0 in
    List.init n ~f:(fun i ->
      let qty = base + (if i < remainder then 1 else 0) in
      make_slice ~n_steps:n ~cumulative_ref ~total_quantity ~step:i ~quantity:qty)

let vwap_schedule config ~total_quantity ~volume_profile =
  let n = Array.length volume_profile in
  if total_quantity <= 0 || n = 0 then []
  else
    let total_weight = Array.fold volume_profile ~init:0.0 ~f:( +. ) in
    if Float.(total_weight <= 0.0) then []
    else
      (* Compute raw allocations *)
      let raw = Array.map volume_profile ~f:(fun w ->
        Float.of_int total_quantity *. w /. total_weight) in
      let int_alloc = Array.map raw ~f:(fun v ->
        Float.to_int (Float.round_down v)) in
      let fractionals = Array.mapi raw ~f:(fun i v ->
        (i, v -. Float.of_int int_alloc.(i))) in
      (* Distribute remainder to largest fractionals *)
      let sum = Array.fold int_alloc ~init:0 ~f:( + ) in
      let rem = total_quantity - sum in
      if rem > 0 then (
        Array.sort fractionals ~compare:(fun (_, a) (_, b) ->
          Float.compare b a);  (* descending *)
        for k = 0 to Int.min rem (Array.length fractionals) - 1 do
          let (idx, _) = fractionals.(k) in
          int_alloc.(idx) <- int_alloc.(idx) + 1
        done);
      let cumulative_ref = ref 0 in
      Array.to_list (Array.mapi int_alloc ~f:(fun i qty ->
        make_slice ~n_steps:n ~cumulative_ref ~total_quantity ~step:i ~quantity:qty))
```

**Step 3: Add test to dune**

In `test/dune`, add `test_algo_execution` to the `names` list.

**Step 4: Verify**

```bash
cd ocaml && dune build && dune test
```

Expected: 250 existing + 15 new = 265 tests passing.

**Step 5: Commit**

```bash
git add lib/trading/algo_execution.ml test/test_algo_execution.ml test/dune
git commit -m "Add TWAP/VWAP execution schedulers (Phase 7a)"
```

---

### Task 2: Kyle's Lambda Impact Estimator

**Files:**
- Create: `lib/trading/kyle_lambda.ml`
- Test: `test/test_kyle_lambda.ml`
- Modify: `test/dune` (add test_kyle_lambda)

**What this does:** Streaming estimator of Kyle's Lambda (1985) — the coefficient relating signed order flow volume to price change. Updated on each fill, outputs a rolling lambda estimate that measures market impact per unit volume. Uses a ring buffer of (price_change, signed_volume) observations and 2x2 ridge OLS via Cramer's rule.

**Core math:**
```
Model: ΔP = α + λ·V + ε

Ridge OLS (2x2):
  X = [[1, V₁], [1, V₂], ..., [1, Vₙ]]
  y = [ΔP₁, ΔP₂, ..., ΔPₙ]

  X'X = [[n,    Σv  ],     X'y = [[Σp    ],
         [Σv,   Σv²]]            [Σpv   ]]

  (X'X + reg*I)^(-1) via Cramer's rule on 2x2 system:
  a = n + reg,  b = Σv,  c = Σv,  d = Σv² + reg
  det = a*d - b*c
  α = (d·Σp - b·Σpv) / det
  λ = (a·Σpv - c·Σp) / det

  R² = 1 - Σ(yᵢ - ŷᵢ)² / Σ(yᵢ - ȳ)²
```

**Key types and signatures:**

```ocaml
(* lib/trading/kyle_lambda.ml *)

type config =
  { window : int              (** Rolling window size, default 100 *)
  ; min_observations : int    (** Min data to fit, default 20 *)
  ; regularization : float    (** Ridge penalty, default 1e-8 *)
  }
[@@deriving sexp]

let default_config = { window = 100; min_observations = 20; regularization = 1e-8 }

type t =
  { config : config
  ; buffer : (float * float) Queue.t    (** (price_change, signed_volume) ring buffer *)
  ; mutable lambda : float option
  ; mutable alpha : float option
  ; mutable r_squared : float option
  }

val create : ?config:config -> unit -> t

val update : t -> price_change:float -> signed_volume:float -> unit
(** Add observation to buffer (evicts oldest if full), refit OLS. *)

val lambda : t -> float option
(** Current lambda estimate, or None if < min_observations. *)

val r_squared : t -> float option

val n_observations : t -> int

val snapshot : t -> Yojson.Safe.t
(** JSON snapshot for checkpoint persistence. *)

val restore : t -> Yojson.Safe.t -> unit
(** Restore from checkpoint JSON. *)
```

**Step 1: Write test file with 15 tests**

```ocaml
(* test/test_kyle_lambda.ml *)

open! Core

let default = Sibyl_trading.Kyle_lambda.default_config

(* ── Basic tests ── *)

let test_create () =
  let kl = Sibyl_trading.Kyle_lambda.create () in
  Alcotest.(check (option (float 0.01))) "no lambda" None
    (Sibyl_trading.Kyle_lambda.lambda kl);
  Alcotest.(check int) "0 obs" 0
    (Sibyl_trading.Kyle_lambda.n_observations kl)

let test_below_min_observations () =
  let config = { default with min_observations = 5 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  for _ = 1 to 4 do
    Sibyl_trading.Kyle_lambda.update kl ~price_change:1.0 ~signed_volume:1.0
  done;
  Alcotest.(check (option (float 0.01))) "still None" None
    (Sibyl_trading.Kyle_lambda.lambda kl)

let test_fits_after_min () =
  let config = { default with min_observations = 5 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  for i = 1 to 5 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update kl ~price_change:(v *. 2.0) ~signed_volume:v
  done;
  Alcotest.(check bool) "lambda Some" true
    (Option.is_some (Sibyl_trading.Kyle_lambda.lambda kl))

let test_lambda_positive_correlation () =
  let config = { default with min_observations = 3 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  (* Price goes up with buy volume → positive lambda *)
  List.iter [ (1.0, 10.0); (2.0, 20.0); (3.0, 30.0); (0.5, 5.0) ]
    ~f:(fun (dp, v) ->
      Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  let lam = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda kl) in
  Alcotest.(check bool) "positive lambda" true Float.(lam > 0.0)

let test_window_eviction () =
  let config = { default with window = 5; min_observations = 3 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  for i = 1 to 10 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update kl ~price_change:v ~signed_volume:v
  done;
  Alcotest.(check int) "capped at window" 5
    (Sibyl_trading.Kyle_lambda.n_observations kl)

let test_r_squared_range () =
  let config = { default with min_observations = 3 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  List.iter [ (1.0, 10.0); (2.0, 20.0); (3.0, 30.0) ]
    ~f:(fun (dp, v) ->
      Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  let r2 = Option.value_exn (Sibyl_trading.Kyle_lambda.r_squared kl) in
  Alcotest.(check bool) "r2 >= 0" true Float.(r2 >= 0.0);
  Alcotest.(check bool) "r2 <= 1" true Float.(r2 <= 1.0 +. 1e-9)

let test_perfect_fit () =
  let config = { default with min_observations = 3; regularization = 0.0 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  (* ΔP = 0.5 * V exactly *)
  List.iter [ (5.0, 10.0); (10.0, 20.0); (15.0, 30.0) ]
    ~f:(fun (dp, v) ->
      Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  let r2 = Option.value_exn (Sibyl_trading.Kyle_lambda.r_squared kl) in
  Alcotest.(check (float 0.01)) "perfect r2" 1.0 r2;
  let lam = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda kl) in
  Alcotest.(check (float 0.01)) "lambda ~0.5" 0.5 lam

let test_n_observations () =
  let kl = Sibyl_trading.Kyle_lambda.create () in
  for _ = 1 to 7 do
    Sibyl_trading.Kyle_lambda.update kl ~price_change:1.0 ~signed_volume:1.0
  done;
  Alcotest.(check int) "7 obs" 7 (Sibyl_trading.Kyle_lambda.n_observations kl)

let test_zero_volume () =
  let config = { default with min_observations = 3 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  List.iter [ (1.0, 0.0); (2.0, 0.0); (3.0, 0.0) ]
    ~f:(fun (dp, v) ->
      Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  (* With all zero volume, fit should still complete but lambda undefined *)
  Alcotest.(check bool) "lambda exists" true
    (Option.is_some (Sibyl_trading.Kyle_lambda.lambda kl))

let test_negative_volume () =
  let config = { default with min_observations = 3 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  (* Sells → negative volume, negative price change *)
  List.iter [ (-1.0, -10.0); (-2.0, -20.0); (-3.0, -30.0) ]
    ~f:(fun (dp, v) ->
      Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  let lam = Option.value_exn (Sibyl_trading.Kyle_lambda.lambda kl) in
  Alcotest.(check bool) "positive lambda" true Float.(lam > 0.0)

let test_snapshot_restore () =
  let config = { default with min_observations = 3 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  List.iter [ (1.0, 10.0); (2.0, 20.0); (3.0, 30.0) ]
    ~f:(fun (dp, v) ->
      Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  let json = Sibyl_trading.Kyle_lambda.snapshot kl in
  let kl2 = Sibyl_trading.Kyle_lambda.create ~config () in
  Sibyl_trading.Kyle_lambda.restore kl2 json;
  Alcotest.(check (option (float 0.001))) "lambda preserved"
    (Sibyl_trading.Kyle_lambda.lambda kl)
    (Sibyl_trading.Kyle_lambda.lambda kl2)

let test_restore_empty () =
  let kl = Sibyl_trading.Kyle_lambda.create () in
  Sibyl_trading.Kyle_lambda.restore kl (`Assoc []);
  Alcotest.(check int) "still 0" 0
    (Sibyl_trading.Kyle_lambda.n_observations kl)

let test_default_config () =
  Alcotest.(check int) "window" 100 default.window;
  Alcotest.(check int) "min_obs" 20 default.min_observations;
  Alcotest.(check (float 1e-12)) "reg" 1e-8 default.regularization

let test_custom_config () =
  let config = { window = 50; min_observations = 10; regularization = 1e-4 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  for i = 1 to 10 do
    let v = Float.of_int i in
    Sibyl_trading.Kyle_lambda.update kl ~price_change:(v *. 0.1) ~signed_volume:v
  done;
  Alcotest.(check bool) "lambda Some" true
    (Option.is_some (Sibyl_trading.Kyle_lambda.lambda kl))

let test_single_observation () =
  let config = { default with min_observations = 1 } in
  let kl = Sibyl_trading.Kyle_lambda.create ~config () in
  Sibyl_trading.Kyle_lambda.update kl ~price_change:5.0 ~signed_volume:10.0;
  (* Single observation can't do OLS (need >= 2 for regression) *)
  Alcotest.(check int) "1 obs" 1
    (Sibyl_trading.Kyle_lambda.n_observations kl)

(* ── Runner ── *)

let () =
  Alcotest.run "kyle_lambda"
    [ ( "basic"
      , [ Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "below_min" `Quick test_below_min_observations
        ; Alcotest.test_case "fits_after_min" `Quick test_fits_after_min
        ; Alcotest.test_case "n_observations" `Quick test_n_observations
        ; Alcotest.test_case "default_config" `Quick test_default_config
        ; Alcotest.test_case "custom_config" `Quick test_custom_config
        ; Alcotest.test_case "single_obs" `Quick test_single_observation
        ] )
    ; ( "estimation"
      , [ Alcotest.test_case "positive_correlation" `Quick test_lambda_positive_correlation
        ; Alcotest.test_case "r_squared_range" `Quick test_r_squared_range
        ; Alcotest.test_case "perfect_fit" `Quick test_perfect_fit
        ; Alcotest.test_case "zero_volume" `Quick test_zero_volume
        ; Alcotest.test_case "negative_volume" `Quick test_negative_volume
        ; Alcotest.test_case "window_eviction" `Quick test_window_eviction
        ] )
    ; ( "persistence"
      , [ Alcotest.test_case "snapshot_restore" `Quick test_snapshot_restore
        ; Alcotest.test_case "restore_empty" `Quick test_restore_empty
        ] )
    ]
```

**Step 2: Write implementation**

```ocaml
(* lib/trading/kyle_lambda.ml *)

(** Kyle's Lambda — streaming market impact estimator.

    Estimates lambda in the linear model ΔP = α + λ·V + ε
    using a rolling window of (price_change, signed_volume) observations.

    Lambda measures price impact per unit of signed volume.
    Higher lambda = less liquid market.

    Reference: Kyle (1985), "Continuous Auctions and Insider Trading",
    Econometrica. *)

open! Core

type config =
  { window : int
  ; min_observations : int
  ; regularization : float
  }
[@@deriving sexp]

let default_config =
  { window = 100
  ; min_observations = 20
  ; regularization = 1e-8
  }

type t =
  { config : config
  ; buffer : (float * float) Queue.t
  ; mutable lambda : float option
  ; mutable alpha : float option
  ; mutable r_squared : float option
  }

let create ?(config = default_config) () =
  { config
  ; buffer = Queue.create ()
  ; lambda = None
  ; alpha = None
  ; r_squared = None
  }

(** Fit ridge OLS on buffer via Cramer's rule on 2x2 normal equations.
    X'X + reg*I = [[n+reg, Σv], [Σv, Σv²+reg]]
    X'y = [Σp, Σpv] *)
let fit t =
  let n = Queue.length t.buffer in
  if n < t.config.min_observations || n < 2 then (
    t.lambda <- None;
    t.alpha <- None;
    t.r_squared <- None)
  else
    let sum_v = ref 0.0 in
    let sum_v2 = ref 0.0 in
    let sum_p = ref 0.0 in
    let sum_pv = ref 0.0 in
    Queue.iter t.buffer ~f:(fun (p, v) ->
      sum_v := !sum_v +. v;
      sum_v2 := !sum_v2 +. (v *. v);
      sum_p := !sum_p +. p;
      sum_pv := !sum_pv +. (p *. v));
    let nf = Float.of_int n in
    let reg = t.config.regularization in
    let a = nf +. reg in
    let b = !sum_v in
    let d = !sum_v2 +. reg in
    let det = a *. d -. b *. b in
    if Float.(Float.abs det < 1e-15) then (
      t.lambda <- None;
      t.alpha <- None;
      t.r_squared <- None)
    else
      let alpha_ = (d *. !sum_p -. b *. !sum_pv) /. det in
      let lambda_ = (a *. !sum_pv -. b *. !sum_p) /. det in
      t.alpha <- Some alpha_;
      t.lambda <- Some lambda_;
      (* Compute R² *)
      let mean_p = !sum_p /. nf in
      let ss_tot = ref 0.0 in
      let ss_res = ref 0.0 in
      Queue.iter t.buffer ~f:(fun (p, v) ->
        let predicted = alpha_ +. lambda_ *. v in
        ss_res := !ss_res +. ((p -. predicted) *. (p -. predicted));
        ss_tot := !ss_tot +. ((p -. mean_p) *. (p -. mean_p)));
      if Float.(!ss_tot < 1e-15) then
        t.r_squared <- Some 1.0
      else
        t.r_squared <- Some (1.0 -. !ss_res /. !ss_tot)

let update t ~price_change ~signed_volume =
  (* Evict oldest if at capacity *)
  if Queue.length t.buffer >= t.config.window then
    ignore (Queue.dequeue_exn t.buffer : float * float);
  Queue.enqueue t.buffer (price_change, signed_volume);
  fit t

let lambda t = t.lambda
let r_squared t = t.r_squared
let n_observations t = Queue.length t.buffer

let snapshot t =
  let buffer_list =
    Queue.to_list t.buffer
    |> List.map ~f:(fun (p, v) ->
      `List [ `Float p; `Float v ])
  in
  `Assoc
    [ "buffer", `List buffer_list
    ; "lambda", (match t.lambda with Some v -> `Float v | None -> `Null)
    ; "alpha", (match t.alpha with Some v -> `Float v | None -> `Null)
    ; "r_squared", (match t.r_squared with Some v -> `Float v | None -> `Null)
    ]

let restore t json =
  let open Yojson.Safe.Util in
  (try
     let buf = json |> member "buffer" |> to_list in
     Queue.clear t.buffer;
     List.iter buf ~f:(fun entry ->
       match entry with
       | `List [ `Float p; `Float v ] ->
         Queue.enqueue t.buffer (p, v)
       | _ -> ());
     fit t
   with _ -> ())
```

**Step 3: Add test to dune, verify, commit**

```bash
# Add test_kyle_lambda to test/dune names list
cd ocaml && dune build && dune test
git add lib/trading/kyle_lambda.ml test/test_kyle_lambda.ml test/dune
git commit -m "Add Kyle's Lambda streaming impact estimator (Phase 7a)"
```

Expected: 265 + 15 = 280 tests passing.

---

## Batch 7b: Propagator Impact Model (~180 LOC, ~20 tests)

### Task 3: Bouchaud Propagator Model

**Files:**
- Create: `lib/trading/propagator.ml`
- Test: `test/test_propagator.ml`
- Modify: `test/dune` (add test_propagator)

**What this does:** Bouchaud power-law transient impact model. Predicts market impact in BPS from order size and time horizon. Self-calibrates from fill history using log-log ridge OLS (3x3 Gaussian elimination). Wraps into a cost model that `execute_signal` can use for pre-trade slippage estimation.

**Core math:**
```
Impact Model: G(v, t) = η · v^δ · t^(-γ)

Where:
  v = order_size_fraction (of ADV)
  t = time_horizon_seconds
  η = impact coefficient
  δ = size exponent (concavity, typically 0.3-0.7)
  γ = decay exponent (how fast impact fades, typically 0.3-0.7)

Calibration via log-log OLS:
  log(|impact|) = log(η) + δ·log(v) + (-γ)·log(t)

  In matrix form: y = Xβ where
  X = [[1, log(v₁), log(t₁)],    y = [log(|imp₁|),
       [1, log(v₂), log(t₂)],         log(|imp₂|),
       ...]                             ...]

  β = (X'X + reg·I)^(-1) · X'y   (3x3 ridge regression)
  η = exp(β₀), δ = β₁, γ = -β₂

3x3 Gaussian elimination (no external dependencies):
  Forward eliminate → back-substitute
```

**Key types and signatures:**

```ocaml
(* lib/trading/propagator.ml *)

type config =
  { eta : float           (** Impact coefficient, default 1.0 *)
  ; delta : float         (** Size exponent, default 0.5 *)
  ; gamma : float         (** Decay exponent, default 0.5 *)
  ; min_calibration_fills : int  (** Min fills before calibrating, default 20 *)
  ; recalibrate_interval : int   (** Recalibrate every N fills, default 100 *)
  ; regularization : float       (** Ridge penalty, default 1e-6 *)
  }
[@@deriving sexp]

let default_config =
  { eta = 1.0; delta = 0.5; gamma = 0.5
  ; min_calibration_fills = 20; recalibrate_interval = 100
  ; regularization = 1e-6
  }

type observation =
  { impact_bps : float
  ; order_size_frac : float
  ; time_horizon_s : float
  }

type t =
  { mutable config : config
  ; mutable observations : observation list  (** reverse chronological *)
  ; mutable fills_since_calibration : int
  ; mutable calibrated : bool
  }

val create : ?config:config -> unit -> t

val predict_impact_bps : t -> order_size_frac:float -> time_horizon_s:float -> float
(** Predict impact in BPS. Returns 0.0 for invalid inputs (v<=0, t<=0).
    Clamped to [0, 1000] BPS. *)

val add_observation : t -> observation -> unit
(** Record an observation. Triggers recalibration after recalibrate_interval fills. *)

val calibrate : t -> unit
(** Force recalibration from observation history. Requires >= min_calibration_fills. *)

val snapshot : t -> Yojson.Safe.t
val restore : t -> Yojson.Safe.t -> unit
```

**Step 1: Write test file with 20 tests**

```ocaml
(* test/test_propagator.ml *)

open! Core

let default = Sibyl_trading.Propagator.default_config

(* ── Config tests ── *)

let test_defaults () =
  Alcotest.(check (float 0.01)) "eta" 1.0 default.eta;
  Alcotest.(check (float 0.01)) "delta" 0.5 default.delta;
  Alcotest.(check (float 0.01)) "gamma" 0.5 default.gamma;
  Alcotest.(check int) "min_fills" 20 default.min_calibration_fills

let test_create () =
  let p = Sibyl_trading.Propagator.create () in
  Alcotest.(check bool) "not calibrated" false p.calibrated

(* ── Prediction tests ── *)

let test_predict_basic () =
  let p = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:60.0 in
  Alcotest.(check bool) "positive" true Float.(impact > 0.0);
  Alcotest.(check bool) "< 1000" true Float.(impact <= 1000.0)

let test_predict_larger_order_more_impact () =
  let p = Sibyl_trading.Propagator.create () in
  let small = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.001 ~time_horizon_s:60.0 in
  let large = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.1 ~time_horizon_s:60.0 in
  Alcotest.(check bool) "large > small" true Float.(large > small)

let test_predict_longer_horizon_less_impact () =
  let p = Sibyl_trading.Propagator.create () in
  let short = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:10.0 in
  let long = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:1000.0 in
  Alcotest.(check bool) "short > long" true Float.(short > long)

let test_predict_zero_size () =
  let p = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.0 ~time_horizon_s:60.0 in
  Alcotest.(check (float 0.01)) "zero" 0.0 impact

let test_predict_zero_time () =
  let p = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:0.0 in
  (* t=0 is invalid → clamped to 1000 or 0 depending on convention *)
  Alcotest.(check bool) "clamped" true Float.(impact >= 0.0 && impact <= 1000.0)

let test_predict_clamped () =
  (* Extreme params to force very high impact *)
  let config = { default with eta = 10000.0; delta = 2.0; gamma = 0.0 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:1.0 ~time_horizon_s:1.0 in
  Alcotest.(check (float 0.01)) "clamped at 1000" 1000.0 impact

let test_predict_custom_config () =
  let config = { default with eta = 2.0; delta = 0.3; gamma = 0.7 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.05 ~time_horizon_s:30.0 in
  Alcotest.(check bool) "positive" true Float.(impact > 0.0)

(* ── Calibration tests ── *)

let test_add_observation () =
  let p = Sibyl_trading.Propagator.create () in
  Sibyl_trading.Propagator.add_observation p
    { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 60.0 };
  Alcotest.(check int) "1 obs" 1 (List.length p.observations)

let test_no_calibrate_below_min () =
  let config = { default with min_calibration_fills = 5 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  for _ = 1 to 4 do
    Sibyl_trading.Propagator.add_observation p
      { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 60.0 }
  done;
  Sibyl_trading.Propagator.calibrate p;
  Alcotest.(check bool) "not calibrated" false p.calibrated

let test_calibrate_after_min () =
  let config = { default with min_calibration_fills = 5; regularization = 1e-4 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  (* Generate synthetic data: impact = 2.0 * v^0.5 * t^(-0.5) *)
  let sizes = [| 0.001; 0.005; 0.01; 0.02; 0.05 |] in
  let times = [| 10.0; 30.0; 60.0; 120.0; 300.0 |] in
  Array.iter sizes ~f:(fun v ->
    Array.iter times ~f:(fun t ->
      let impact = 2.0 *. Float.sqrt v /. Float.sqrt t *. 100.0 in
      Sibyl_trading.Propagator.add_observation p
        { impact_bps = impact; order_size_frac = v; time_horizon_s = t }));
  Sibyl_trading.Propagator.calibrate p;
  Alcotest.(check bool) "calibrated" true p.calibrated;
  (* After calibration, eta should be close to 200 (2.0 * 100) *)
  Alcotest.(check bool) "eta reasonable" true
    Float.(p.config.eta > 0.0 && p.config.eta < 10000.0)

let test_auto_recalibrate () =
  let config = { default with min_calibration_fills = 3; recalibrate_interval = 5 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  for i = 1 to 5 do
    let v = Float.of_int i *. 0.01 in
    Sibyl_trading.Propagator.add_observation p
      { impact_bps = v *. 100.0; order_size_frac = v; time_horizon_s = 60.0 }
  done;
  Alcotest.(check bool) "auto-calibrated" true p.calibrated

let test_observations_preserved () =
  let p = Sibyl_trading.Propagator.create () in
  for _ = 1 to 10 do
    Sibyl_trading.Propagator.add_observation p
      { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 60.0 }
  done;
  Alcotest.(check int) "10 obs" 10 (List.length p.observations)

(* ── Persistence tests ── *)

let test_snapshot_restore () =
  let config = { default with min_calibration_fills = 3; recalibrate_interval = 3 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  for i = 1 to 5 do
    let v = Float.of_int i *. 0.01 in
    Sibyl_trading.Propagator.add_observation p
      { impact_bps = v *. 50.0; order_size_frac = v; time_horizon_s = 60.0 }
  done;
  let json = Sibyl_trading.Propagator.snapshot p in
  let p2 = Sibyl_trading.Propagator.create ~config () in
  Sibyl_trading.Propagator.restore p2 json;
  Alcotest.(check (float 0.01)) "eta preserved" p.config.eta p2.config.eta;
  Alcotest.(check (float 0.01)) "delta preserved" p.config.delta p2.config.delta;
  Alcotest.(check (float 0.01)) "gamma preserved" p.config.gamma p2.config.gamma;
  Alcotest.(check bool) "calibrated preserved" p.calibrated p2.calibrated

let test_restore_empty () =
  let p = Sibyl_trading.Propagator.create () in
  Sibyl_trading.Propagator.restore p (`Assoc []);
  Alcotest.(check bool) "still not calibrated" false p.calibrated

(* ── Edge case tests ── *)

let test_negative_impact_observation () =
  let config = { default with min_calibration_fills = 3; recalibrate_interval = 3 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  (* Negative impacts get abs'd in calibration *)
  for i = 1 to 3 do
    let v = Float.of_int i *. 0.01 in
    Sibyl_trading.Propagator.add_observation p
      { impact_bps = Float.neg (v *. 50.0); order_size_frac = v; time_horizon_s = 60.0 }
  done;
  (* Should still calibrate without crashing *)
  Alcotest.(check bool) "calibrated" true p.calibrated

let test_identical_observations () =
  let config = { default with min_calibration_fills = 3; regularization = 1e-4 } in
  let p = Sibyl_trading.Propagator.create ~config () in
  for _ = 1 to 5 do
    Sibyl_trading.Propagator.add_observation p
      { impact_bps = 5.0; order_size_frac = 0.01; time_horizon_s = 60.0 }
  done;
  Sibyl_trading.Propagator.calibrate p;
  (* Regularization prevents singular matrix *)
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:60.0 in
  Alcotest.(check bool) "finite" true (Float.is_finite impact)

let test_predict_negative_size () =
  let p = Sibyl_trading.Propagator.create () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:(-0.01) ~time_horizon_s:60.0 in
  Alcotest.(check (float 0.01)) "zero for negative" 0.0 impact

(* ── Runner ── *)

let () =
  Alcotest.run "propagator"
    [ ( "config"
      , [ Alcotest.test_case "defaults" `Quick test_defaults
        ; Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "custom_config" `Quick test_predict_custom_config
        ] )
    ; ( "prediction"
      , [ Alcotest.test_case "basic" `Quick test_predict_basic
        ; Alcotest.test_case "larger_more_impact" `Quick test_predict_larger_order_more_impact
        ; Alcotest.test_case "longer_less_impact" `Quick test_predict_longer_horizon_less_impact
        ; Alcotest.test_case "zero_size" `Quick test_predict_zero_size
        ; Alcotest.test_case "zero_time" `Quick test_predict_zero_time
        ; Alcotest.test_case "clamped" `Quick test_predict_clamped
        ; Alcotest.test_case "negative_size" `Quick test_predict_negative_size
        ] )
    ; ( "calibration"
      , [ Alcotest.test_case "add_obs" `Quick test_add_observation
        ; Alcotest.test_case "no_calibrate_below_min" `Quick test_no_calibrate_below_min
        ; Alcotest.test_case "calibrate_after_min" `Quick test_calibrate_after_min
        ; Alcotest.test_case "auto_recalibrate" `Quick test_auto_recalibrate
        ; Alcotest.test_case "observations_preserved" `Quick test_observations_preserved
        ; Alcotest.test_case "negative_impact" `Quick test_negative_impact_observation
        ; Alcotest.test_case "identical_obs" `Quick test_identical_observations
        ] )
    ; ( "persistence"
      , [ Alcotest.test_case "snapshot_restore" `Quick test_snapshot_restore
        ; Alcotest.test_case "restore_empty" `Quick test_restore_empty
        ] )
    ]
```

**Step 2: Write implementation**

```ocaml
(* lib/trading/propagator.ml *)

(** Bouchaud transient impact model.

    Predicts price impact using the power-law decay formula:
      G(v, t) = η · v^δ · t^(-γ)

    Self-calibrates from fill history using log-log ridge OLS.

    Reference: Bouchaud, Farmer & Lillo (2009), "How Markets Slowly Digest
    Changes in Supply and Demand". *)

open! Core

type config =
  { eta : float
  ; delta : float
  ; gamma : float
  ; min_calibration_fills : int
  ; recalibrate_interval : int
  ; regularization : float
  }
[@@deriving sexp]

let default_config =
  { eta = 1.0
  ; delta = 0.5
  ; gamma = 0.5
  ; min_calibration_fills = 20
  ; recalibrate_interval = 100
  ; regularization = 1e-6
  }

type observation =
  { impact_bps : float
  ; order_size_frac : float
  ; time_horizon_s : float
  }

type t =
  { mutable config : config
  ; mutable observations : observation list
  ; mutable fills_since_calibration : int
  ; mutable calibrated : bool
  }

let create ?(config = default_config) () =
  { config
  ; observations = []
  ; fills_since_calibration = 0
  ; calibrated = false
  }

let predict_impact_bps t ~order_size_frac ~time_horizon_s =
  if Float.(order_size_frac <= 0.0) then 0.0
  else if Float.(time_horizon_s <= 0.0) then
    Float.min 1000.0 (t.config.eta *. Float.int_pow order_size_frac 1)
  else
    let raw = t.config.eta
      *. Float.(order_size_frac ** t.config.delta)
      *. Float.(time_horizon_s ** (Float.neg t.config.gamma))
    in
    Float.max 0.0 (Float.min 1000.0 raw)

(** Solve 3x3 linear system Ax = b via Gaussian elimination with partial pivoting. *)
let solve_3x3 a b =
  let m = Array.init 3 ~f:(fun i -> Array.copy a.(i)) in
  let r = Array.copy b in
  (* Forward elimination *)
  for col = 0 to 1 do
    (* Partial pivot: find max in column *)
    let max_row = ref col in
    for row = col + 1 to 2 do
      if Float.(Float.abs m.(row).(col) > Float.abs m.(!max_row).(col)) then
        max_row := row
    done;
    if !max_row <> col then (
      let tmp_row = m.(col) in
      m.(col) <- m.(!max_row); m.(!max_row) <- tmp_row;
      let tmp_b = r.(col) in
      r.(col) <- r.(!max_row); r.(!max_row) <- tmp_b);
    let pivot = m.(col).(col) in
    if Float.(Float.abs pivot < 1e-15) then raise_s [%message "Singular matrix"];
    for row = col + 1 to 2 do
      let factor = m.(row).(col) /. pivot in
      for c = col to 2 do
        m.(row).(c) <- m.(row).(c) -. factor *. m.(col).(c)
      done;
      r.(row) <- r.(row) -. factor *. r.(col)
    done
  done;
  (* Back substitution *)
  let x = Array.create ~len:3 0.0 in
  for row = 2 downto 0 do
    let sum = ref r.(row) in
    for col = row + 1 to 2 do
      sum := !sum -. m.(row).(col) *. x.(col)
    done;
    x.(row) <- !sum /. m.(row).(row)
  done;
  x

let calibrate t =
  let valid_obs =
    List.filter t.observations ~f:(fun o ->
      Float.(o.order_size_frac > 0.0 && o.time_horizon_s > 0.0
             && Float.abs o.impact_bps > 0.0))
  in
  let n = List.length valid_obs in
  if n < t.config.min_calibration_fills then ()
  else
    (* Build X'X + reg*I and X'y in log space *)
    let xtx = Array.init 3 ~f:(fun _ -> Array.create ~len:3 0.0) in
    let xty = Array.create ~len:3 0.0 in
    List.iter valid_obs ~f:(fun o ->
      let log_imp = Float.log (Float.abs o.impact_bps) in
      let log_v = Float.log o.order_size_frac in
      let log_t = Float.log o.time_horizon_s in
      let x = [| 1.0; log_v; log_t |] in
      for i = 0 to 2 do
        for j = 0 to 2 do
          xtx.(i).(j) <- xtx.(i).(j) +. x.(i) *. x.(j)
        done;
        xty.(i) <- xty.(i) +. x.(i) *. log_imp
      done);
    (* Add ridge regularization *)
    let reg = t.config.regularization in
    for i = 0 to 2 do
      xtx.(i).(i) <- xtx.(i).(i) +. reg
    done;
    (try
       let beta = solve_3x3 xtx xty in
       let new_eta = Float.exp beta.(0) in
       let new_delta = beta.(1) in
       let new_gamma = Float.neg beta.(2) in
       (* Sanity bounds *)
       if Float.(new_eta > 0.0 && new_eta < 1e6
                 && Float.is_finite new_delta && Float.is_finite new_gamma)
       then (
         t.config <- { t.config with
           eta = new_eta; delta = new_delta; gamma = new_gamma };
         t.calibrated <- true;
         t.fills_since_calibration <- 0)
     with _ -> ())

let add_observation t obs =
  t.observations <- obs :: t.observations;
  t.fills_since_calibration <- t.fills_since_calibration + 1;
  if t.fills_since_calibration >= t.config.recalibrate_interval
     && List.length t.observations >= t.config.min_calibration_fills
  then calibrate t

let snapshot t =
  `Assoc
    [ "eta", `Float t.config.eta
    ; "delta", `Float t.config.delta
    ; "gamma", `Float t.config.gamma
    ; "calibrated", `Bool t.calibrated
    ; "fills_since", `Int t.fills_since_calibration
    ; "n_observations", `Int (List.length t.observations)
    ]

let restore t json =
  let open Yojson.Safe.Util in
  (try
     let eta = json |> member "eta" |> to_float in
     let delta = json |> member "delta" |> to_float in
     let gamma = json |> member "gamma" |> to_float in
     let calibrated = json |> member "calibrated" |> to_bool in
     let fills_since = json |> member "fills_since" |> to_int in
     t.config <- { t.config with eta; delta; gamma };
     t.calibrated <- calibrated;
     t.fills_since_calibration <- fills_since
   with _ -> ())
```

**Step 3: Add test to dune, verify, commit**

```bash
# Add test_propagator to test/dune names list
cd ocaml && dune build && dune test
git add lib/trading/propagator.ml test/test_propagator.ml test/dune
git commit -m "Add Bouchaud propagator impact model (Phase 7b)"
```

Expected: 280 + 20 = 300 tests passing.

---

## Batch 7c: WS Resilience + Feed Metrics (~180 LOC, ~20 tests)

### Task 4: WebSocket Connection State Machine

**Files:**
- Modify: `lib/exchange/deribit_ws.ml`
- Test: `test/test_ws_resilience.ml` (new)
- Modify: `test/dune` (add test_ws_resilience)

**What this does:** Adds a connection state machine to the WebSocket transport with automatic reconnection, heartbeat monitoring, and REST fallback tracking. Currently `deribit_ws.ml` already has `reconnect` with exponential backoff (lines 216-230). This task adds:
1. Connection state enum (`Connected | Reconnecting | Failed | RestFallback`)
2. Heartbeat monitor (detect stale connections)
3. Reconnect attempt counter with max retries
4. Callback for state transitions (so trader can log/react)

**Changes to `lib/exchange/deribit_ws.ml`:**

Add these types and fields to the existing `t`:

```ocaml
type connection_state =
  | Connected
  | Reconnecting of int    (** attempt number *)
  | Failed
  | RestFallback
[@@deriving sexp]

(* Add to type t: *)
  ; mutable state : connection_state
  ; mutable last_message_at : Time_ns.t
  ; mutable max_reconnect_attempts : int    (** default 5 *)
  ; mutable heartbeat_timeout_s : float     (** default 30.0 *)
  ; mutable on_state_change : (connection_state -> unit) option
```

Add new functions:

```ocaml
val connection_state : t -> connection_state
val set_on_state_change : t -> f:(connection_state -> unit) -> unit
val is_stale : t -> bool
(** True if no message received within heartbeat_timeout_s *)

val reconnect_with_fallback : t -> unit Deferred.t
(** Attempt reconnect up to max_reconnect_attempts, then transition to RestFallback *)
```

Modify `start_receive_loop` to update `last_message_at` on each frame.
Modify `reconnect` to track attempt count and call `on_state_change`.

**Step 1: Write test file**

```ocaml
(* test/test_ws_resilience.ml *)
open! Core
open! Async

(* Test connection state types and transitions.
   We cannot test actual WS connections in unit tests,
   but we can test the state machine logic. *)

let test_initial_state () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check bool) "not connected" false (Sibyl_exchange.Deribit_ws.is_connected t);
    let state = Sibyl_exchange.Deribit_ws.connection_state t in
    (match state with
     | Sibyl_exchange.Deribit_ws.Failed -> ()
     | _ -> Alcotest.fail "expected Failed state");
    return ())

let test_state_after_create () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check bool) "starts disconnected" false (Sibyl_exchange.Deribit_ws.is_connected t);
    return ())

let test_is_stale_no_messages () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    (* last_message_at is epoch → always stale *)
    Alcotest.(check bool) "stale" true (Sibyl_exchange.Deribit_ws.is_stale t);
    return ())

let test_max_reconnect_default () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check int) "max 5" 5 t.max_reconnect_attempts;
    return ())

let test_heartbeat_timeout_default () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    Alcotest.(check (float 0.1)) "30s" 30.0 t.heartbeat_timeout_s;
    return ())

let test_state_change_callback () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    let states = ref [] in
    Sibyl_exchange.Deribit_ws.set_on_state_change t ~f:(fun s ->
      states := s :: !states);
    Alcotest.(check bool) "callback set" true (Option.is_some t.on_state_change);
    return ())

let test_connection_state_sexp () =
  let state = Sibyl_exchange.Deribit_ws.Reconnecting 3 in
  let s = Sexp.to_string_hum (Sibyl_exchange.Deribit_ws.sexp_of_connection_state state) in
  Alcotest.(check bool) "contains 3" true (String.is_substring s ~substring:"3")

let test_close_sets_state () =
  Thread_safe.block_on_async_exn (fun () ->
    let%bind t = Sibyl_exchange.Deribit_ws.create ~url:"wss://test.deribit.com/ws/api/v2" in
    let%bind () = Sibyl_exchange.Deribit_ws.close t in
    (match Sibyl_exchange.Deribit_ws.connection_state t with
     | Sibyl_exchange.Deribit_ws.Failed -> ()
     | _ -> Alcotest.fail "expected Failed after close");
    return ())

let () =
  Alcotest.run "ws_resilience"
    [ ( "state"
      , [ Alcotest.test_case "initial" `Quick test_initial_state
        ; Alcotest.test_case "after_create" `Quick test_state_after_create
        ; Alcotest.test_case "stale" `Quick test_is_stale_no_messages
        ; Alcotest.test_case "max_reconnect" `Quick test_max_reconnect_default
        ; Alcotest.test_case "heartbeat_timeout" `Quick test_heartbeat_timeout_default
        ; Alcotest.test_case "callback" `Quick test_state_change_callback
        ; Alcotest.test_case "state_sexp" `Quick test_connection_state_sexp
        ; Alcotest.test_case "close_state" `Quick test_close_sets_state
        ] )
    ]
```

**Step 2: Modify `deribit_ws.ml`** — add state machine fields and functions as specified above. Keep all existing functions working. The key changes:
- Add `connection_state` variant type with `[@@deriving sexp]`
- Add `state`, `last_message_at`, `max_reconnect_attempts`, `heartbeat_timeout_s`, `on_state_change` to `t`
- Update `create` to initialize new fields
- Update `start_receive_loop` to set `last_message_at <- Time_ns.now ()` on each message
- Add `connection_state`, `is_stale`, `set_on_state_change` functions
- Modify `reconnect` to track attempts, transition to `Failed` after max, call `on_state_change`
- Update `close` to set `state <- Failed`

**Step 3: Add test to dune, verify, commit**

```bash
cd ocaml && dune build && dune test
git add lib/exchange/deribit_ws.ml test/test_ws_resilience.ml test/dune
git commit -m "Add WebSocket connection state machine + heartbeat monitor (Phase 7c)"
```

Expected: 300 + 8 = 308 tests passing.

---

### Task 5: Live Feed Metrics

**Files:**
- Create: `lib/trading/feed_metrics.ml`
- Test: `test/test_feed_metrics.ml` (new)
- Modify: `test/dune` (add test_feed_metrics)

**What this does:** Tracks latency and fill rate metrics for the execution pipeline. Records per-exchange rolling statistics: order-to-fill latency (p50, p95, p99), fill rate (fills/orders), and message throughput (messages/second). Uses a fixed-size ring buffer for O(1) updates.

**Key types and signatures:**

```ocaml
(* lib/trading/feed_metrics.ml *)

type config =
  { window : int            (** Rolling window size, default 100 *)
  ; report_interval : int   (** Report every N cycles, default 50 *)
  }
[@@deriving sexp]

let default_config = { window = 100; report_interval = 50 }

type t

val create : ?config:config -> unit -> t

val record_order : t -> instrument:string -> unit
(** Record an order placement. *)

val record_fill : t -> instrument:string -> latency_ms:float -> unit
(** Record a fill with order-to-fill latency in milliseconds. *)

val record_message : t -> unit
(** Record an incoming WS/REST message. *)

val fill_rate : t -> float
(** fills / orders in current window. *)

val latency_p50 : t -> float option
val latency_p95 : t -> float option
val latency_p99 : t -> float option

val messages_per_second : t -> float
(** Average message rate over last 10 seconds. *)

val snapshot : t -> Yojson.Safe.t
(** JSON snapshot for logging/display. *)
```

**Step 1: Write test file with 12 tests**

```ocaml
(* test/test_feed_metrics.ml *)

open! Core

let test_create () =
  let m = Sibyl_trading.Feed_metrics.create () in
  Alcotest.(check (float 0.01)) "fill_rate 0" 0.0
    (Sibyl_trading.Feed_metrics.fill_rate m)

let test_fill_rate () =
  let m = Sibyl_trading.Feed_metrics.create () in
  for _ = 1 to 10 do
    Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC-PERPETUAL"
  done;
  for _ = 1 to 8 do
    Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC-PERPETUAL" ~latency_ms:5.0
  done;
  Alcotest.(check (float 0.01)) "80% fill rate" 0.8
    (Sibyl_trading.Feed_metrics.fill_rate m)

let test_fill_rate_no_orders () =
  let m = Sibyl_trading.Feed_metrics.create () in
  Alcotest.(check (float 0.01)) "0 rate" 0.0
    (Sibyl_trading.Feed_metrics.fill_rate m)

let test_latency_p50 () =
  let m = Sibyl_trading.Feed_metrics.create () in
  (* Add 10 fills with latencies 1..10 *)
  for i = 1 to 10 do
    Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC";
    Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC"
      ~latency_ms:(Float.of_int i)
  done;
  let p50 = Sibyl_trading.Feed_metrics.latency_p50 m in
  Alcotest.(check bool) "p50 exists" true (Option.is_some p50);
  let v = Option.value_exn p50 in
  (* p50 of 1..10 should be around 5-6 *)
  Alcotest.(check bool) "p50 reasonable" true Float.(v >= 4.0 && v <= 7.0)

let test_latency_p95 () =
  let m = Sibyl_trading.Feed_metrics.create () in
  for i = 1 to 100 do
    Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC";
    Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC"
      ~latency_ms:(Float.of_int i)
  done;
  let p95 = Sibyl_trading.Feed_metrics.latency_p95 m in
  Alcotest.(check bool) "p95 exists" true (Option.is_some p95);
  let v = Option.value_exn p95 in
  Alcotest.(check bool) "p95 high" true Float.(v >= 90.0)

let test_latency_empty () =
  let m = Sibyl_trading.Feed_metrics.create () in
  Alcotest.(check (option (float 0.01))) "no p50" None
    (Sibyl_trading.Feed_metrics.latency_p50 m)

let test_messages_per_second () =
  let m = Sibyl_trading.Feed_metrics.create () in
  for _ = 1 to 100 do
    Sibyl_trading.Feed_metrics.record_message m
  done;
  (* Rate depends on wall clock but should be positive *)
  let rate = Sibyl_trading.Feed_metrics.messages_per_second m in
  Alcotest.(check bool) "positive" true Float.(rate >= 0.0)

let test_window_eviction () =
  let config = { Sibyl_trading.Feed_metrics.window = 5; report_interval = 50 } in
  let m = Sibyl_trading.Feed_metrics.create ~config () in
  for _ = 1 to 10 do
    Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC";
    Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC" ~latency_ms:5.0
  done;
  (* Window is 5, so only last 5 orders/fills count *)
  Alcotest.(check (float 0.01)) "100% in window" 1.0
    (Sibyl_trading.Feed_metrics.fill_rate m)

let test_snapshot_keys () =
  let m = Sibyl_trading.Feed_metrics.create () in
  Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC";
  Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC" ~latency_ms:5.0;
  let json = Sibyl_trading.Feed_metrics.snapshot m in
  match json with
  | `Assoc fields ->
    let keys = List.map fields ~f:fst in
    Alcotest.(check bool) "has fill_rate" true
      (List.mem keys "fill_rate" ~equal:String.equal);
    Alcotest.(check bool) "has latency_p50" true
      (List.mem keys "latency_p50" ~equal:String.equal)
  | _ -> Alcotest.fail "expected Assoc"

let test_default_config () =
  let c = Sibyl_trading.Feed_metrics.default_config in
  Alcotest.(check int) "window" 100 c.window;
  Alcotest.(check int) "report_interval" 50 c.report_interval

let test_multiple_instruments () =
  let m = Sibyl_trading.Feed_metrics.create () in
  Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC-PERPETUAL";
  Sibyl_trading.Feed_metrics.record_order m ~instrument:"ETH-PERPETUAL";
  Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC-PERPETUAL" ~latency_ms:5.0;
  Alcotest.(check (float 0.01)) "50% overall" 0.5
    (Sibyl_trading.Feed_metrics.fill_rate m)

let test_latency_p99 () =
  let m = Sibyl_trading.Feed_metrics.create () in
  for i = 1 to 100 do
    Sibyl_trading.Feed_metrics.record_order m ~instrument:"BTC";
    Sibyl_trading.Feed_metrics.record_fill m ~instrument:"BTC"
      ~latency_ms:(Float.of_int i)
  done;
  let p99 = Sibyl_trading.Feed_metrics.latency_p99 m in
  Alcotest.(check bool) "p99 exists" true (Option.is_some p99);
  let v = Option.value_exn p99 in
  Alcotest.(check bool) "p99 >= 95" true Float.(v >= 95.0)

(* ── Runner ── *)

let () =
  Alcotest.run "feed_metrics"
    [ ( "fill_rate"
      , [ Alcotest.test_case "create" `Quick test_create
        ; Alcotest.test_case "basic" `Quick test_fill_rate
        ; Alcotest.test_case "no_orders" `Quick test_fill_rate_no_orders
        ; Alcotest.test_case "window" `Quick test_window_eviction
        ; Alcotest.test_case "multi_inst" `Quick test_multiple_instruments
        ] )
    ; ( "latency"
      , [ Alcotest.test_case "p50" `Quick test_latency_p50
        ; Alcotest.test_case "p95" `Quick test_latency_p95
        ; Alcotest.test_case "p99" `Quick test_latency_p99
        ; Alcotest.test_case "empty" `Quick test_latency_empty
        ] )
    ; ( "throughput"
      , [ Alcotest.test_case "messages" `Quick test_messages_per_second
        ] )
    ; ( "misc"
      , [ Alcotest.test_case "snapshot" `Quick test_snapshot_keys
        ; Alcotest.test_case "defaults" `Quick test_default_config
        ] )
    ]
```

**Step 2: Write implementation**

```ocaml
(* lib/trading/feed_metrics.ml *)

(** Live feed metrics — latency, fill rate, and throughput tracking.

    Maintains rolling windows of execution statistics for monitoring
    and diagnostics. All operations are O(1) amortized. *)

open! Core

type config =
  { window : int
  ; report_interval : int
  }
[@@deriving sexp]

let default_config = { window = 100; report_interval = 50 }

type t =
  { config : config
  ; latencies : float Queue.t       (** Order-to-fill latency in ms *)
  ; mutable orders : int
  ; mutable fills : int
  ; mutable messages : int
  ; mutable first_message_at : Time_ns.t option
  ; mutable last_message_at : Time_ns.t option
  }

let create ?(config = default_config) () =
  { config
  ; latencies = Queue.create ()
  ; orders = 0
  ; fills = 0
  ; messages = 0
  ; first_message_at = None
  ; last_message_at = None
  }

let record_order t ~instrument:_ =
  t.orders <- t.orders + 1

let record_fill t ~instrument:_ ~latency_ms =
  t.fills <- t.fills + 1;
  if Queue.length t.latencies >= t.config.window then
    ignore (Queue.dequeue_exn t.latencies : float);
  Queue.enqueue t.latencies latency_ms

let record_message t =
  let now = Time_ns.now () in
  t.messages <- t.messages + 1;
  (match t.first_message_at with
   | None -> t.first_message_at <- Some now
   | Some _ -> ());
  t.last_message_at <- Some now

let fill_rate t =
  if t.orders = 0 then 0.0
  else Float.of_int t.fills /. Float.of_int t.orders

(** Sort latencies and pick percentile. *)
let latency_percentile t pct =
  let n = Queue.length t.latencies in
  if n = 0 then None
  else
    let sorted = Queue.to_array t.latencies in
    Array.sort sorted ~compare:Float.compare;
    let idx = Int.min (n - 1) (Float.to_int (Float.round_nearest
      (Float.of_int (n - 1) *. pct))) in
    Some sorted.(idx)

let latency_p50 t = latency_percentile t 0.50
let latency_p95 t = latency_percentile t 0.95
let latency_p99 t = latency_percentile t 0.99

let messages_per_second t =
  match t.first_message_at, t.last_message_at with
  | Some first, Some last ->
    let elapsed = Time_ns.diff last first |> Time_ns.Span.to_sec in
    if Float.(elapsed <= 0.0) then 0.0
    else Float.of_int t.messages /. elapsed
  | _ -> 0.0

let snapshot t =
  `Assoc
    [ "orders", `Int t.orders
    ; "fills", `Int t.fills
    ; "fill_rate", `Float (fill_rate t)
    ; "latency_p50", (match latency_p50 t with Some v -> `Float v | None -> `Null)
    ; "latency_p95", (match latency_p95 t with Some v -> `Float v | None -> `Null)
    ; "latency_p99", (match latency_p99 t with Some v -> `Float v | None -> `Null)
    ; "messages", `Int t.messages
    ; "msg_per_sec", `Float (messages_per_second t)
    ]
```

**Step 3: Add test to dune, verify, commit**

```bash
cd ocaml && dune build && dune test
git add lib/trading/feed_metrics.ml test/test_feed_metrics.ml test/dune
git commit -m "Add live feed metrics: latency, fill rate, throughput (Phase 7c)"
```

Expected: 308 + 12 = 320 tests passing.

---

## Batch 7d: Integration Wiring (~150 LOC, ~10 tests)

### Task 6: Config Schema + Trader Integration

**Files:**
- Modify: `lib/config/schema.ml` (add execution_algorithm, kyle_lambda, propagator config sections)
- Modify: `lib/config/config.ml` (parse new TOML sections)
- Modify: `lib/trading/trader.ml` (dispatch to TWAP/VWAP, update Kyle on fill, propagator cost)
- Modify: `bin/main.ml` (create new objects from config, pass to trader)
- Modify: `configs/paper_vol_arb.toml` (add new config sections as examples)
- Test: `test/test_trader_strategy.ml` (add integration tests for new execution modes)

**Schema additions to `lib/config/schema.ml`:**

```ocaml
(* Add after existing execution_config *)

type kyle_lambda_config =
  { window : int
  ; min_observations : int
  ; regularization : float
  }
[@@deriving sexp]

type propagator_config =
  { eta : float
  ; delta : float
  ; gamma : float
  ; min_calibration_fills : int
  ; recalibrate_interval : int
  }
[@@deriving sexp]

(* Extend execution_config with algorithm field *)
type execution_config =
  { slice_threshold : int
  ; risk_aversion : float
  ; temporary_impact : float
  ; permanent_impact : float
  ; volatility : float
  ; n_steps : int
  ; algorithm : string             (* "almgren_chriss" | "twap" | "vwap", default "almgren_chriss" *)
  }
[@@deriving sexp]

(* Extend t with new optional sections *)
  ; kyle_lambda : kyle_lambda_config option
  ; propagator : propagator_config option
```

**Trader modifications (`lib/trading/trader.ml`):**

Add execution mode dispatch to `schedule_slices`:

```ocaml
(* Add execution_algorithm parameter *)
type exec_algorithm =
  | AC                  (* Almgren-Chriss *)
  | TWAP of int         (* n_steps *)
  | VWAP_uniform of int (* n_steps, uniform volume profile *)
```

Modify `schedule_slices` (line ~90) to check algorithm:
- If `AC` → call `Almgren_chriss.schedule` (existing behavior)
- If `TWAP n` → call `Algo_execution.twap_schedule { n_steps = n; min_slice_quantity = 1 }`
- If `VWAP_uniform n` → call `Algo_execution.vwap_schedule` with uniform profile

Add optional parameters to `run_strategy_cycle`:
- `?kyle_lambda:(Kyle_lambda.t option)` — updated on each fill
- `?propagator:(Propagator.t option)` — checked before execution
- `?feed_metrics:(Feed_metrics.t option)` — recorded on order/fill
- `?exec_algorithm:(exec_algorithm option)` — dispatch scheduling

In the fill callback area (after `strategy.on_fill fill`, line ~323):
```ocaml
(* Update Kyle Lambda with fill data *)
(match kyle_lambda with
 | Some kl ->
   let price_change = ... in  (* last price delta *)
   let signed_vol = Float.of_int fill.quantity
     *. (if [%compare.equal: side] fill.side Buy then 1.0 else -1.0) in
   Kyle_lambda.update kl ~price_change ~signed_volume:signed_vol
 | None -> ());
(* Record fill in metrics *)
(match feed_metrics with
 | Some fm ->
   Feed_metrics.record_fill fm ~instrument:(instrument_to_string fill.instrument)
     ~latency_ms:0.0  (* actual latency computed from order time *)
 | None -> ());
```

Before execution (line ~300 area):
```ocaml
(* Record order in metrics *)
(match feed_metrics with
 | Some fm ->
   Feed_metrics.record_order fm ~instrument:(instrument_to_string sig_.instrument)
 | None -> ());
```

**Main.ml additions:**
- Parse `[kyle_lambda]` section from config
- Parse `[propagator]` section from config
- Create objects, pass to `run_with_strategy`
- Add Kyle Lambda + Propagator state to checkpoint `on_checkpoint`

**Step 1: Write additional tests in `test/test_trader_strategy.ml`**

Add ~10 tests covering the new execution modes:

```ocaml
(* Add to existing test/test_trader_strategy.ml *)

let test_twap_dispatch () =
  (* Verify TWAP scheduling produces correct trade_slice list *)
  let config = { Sibyl_trading.Algo_execution.n_steps = 5; min_slice_quantity = 1 } in
  let slices = Sibyl_trading.Algo_execution.twap_schedule config ~total_quantity:50 in
  Alcotest.(check int) "5 slices" 5 (List.length slices);
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total 50" 50 total

let test_vwap_dispatch () =
  let config = Sibyl_trading.Algo_execution.default_vwap in
  let profile = [| 1.0; 2.0; 3.0; 2.0; 1.0 |] in
  let slices = Sibyl_trading.Algo_execution.vwap_schedule config
    ~total_quantity:90 ~volume_profile:profile in
  Alcotest.(check int) "5 slices" 5 (List.length slices);
  let total = List.fold slices ~init:0 ~f:(fun acc s -> acc + s.quantity) in
  Alcotest.(check int) "total 90" 90 total

let test_kyle_lambda_integration () =
  let kl = Sibyl_trading.Kyle_lambda.create
    ~config:{ window = 10; min_observations = 3; regularization = 1e-8 } () in
  (* Simulate 5 fills *)
  List.iter [ (1.0, 10.0); (2.0, 20.0); (3.0, 30.0); (1.5, 15.0); (2.5, 25.0) ]
    ~f:(fun (dp, v) -> Sibyl_trading.Kyle_lambda.update kl ~price_change:dp ~signed_volume:v);
  Alcotest.(check bool) "lambda estimated" true
    (Option.is_some (Sibyl_trading.Kyle_lambda.lambda kl))

let test_propagator_integration () =
  let p = Sibyl_trading.Propagator.create
    ~config:{ Sibyl_trading.Propagator.default_config with
              min_calibration_fills = 3; recalibrate_interval = 5 } () in
  let impact = Sibyl_trading.Propagator.predict_impact_bps p
    ~order_size_frac:0.01 ~time_horizon_s:60.0 in
  Alcotest.(check bool) "predicts before calibration" true Float.(impact > 0.0)

let test_feed_metrics_integration () =
  let fm = Sibyl_trading.Feed_metrics.create () in
  for _ = 1 to 5 do
    Sibyl_trading.Feed_metrics.record_order fm ~instrument:"BTC-PERPETUAL";
    Sibyl_trading.Feed_metrics.record_fill fm ~instrument:"BTC-PERPETUAL" ~latency_ms:3.0
  done;
  Alcotest.(check (float 0.01)) "100% fill rate" 1.0
    (Sibyl_trading.Feed_metrics.fill_rate fm)
```

**Step 2: Make all modifications, verify, commit**

```bash
cd ocaml && dune build && dune test
git add lib/config/schema.ml lib/config/config.ml lib/trading/trader.ml bin/main.ml \
        test/test_trader_strategy.ml configs/paper_vol_arb.toml
git commit -m "Wire execution alpha into trader loop + config (Phase 7d)"
```

Expected: 320 + ~10 = ~330 tests passing.

---

### Task 7: README Update

**Files:**
- Modify: `README.md`

**Changes:**
1. Update module map LOC:
   - `trading` library: 1,549 → ~1,960 LOC (algo_execution 100 + kyle_lambda 120 + propagator 180 + feed_metrics 80)
   - Total lib: 5,182 → ~5,650 LOC
2. Update test count: 250 → ~330
3. Add Phase 7 entry to history table
4. Add new modules to file layout
5. Update dependencies section if needed (none added)
6. Update Migration Candidates: mark Propagator and Kyle's Lambda as done

**Step 1: Make changes, commit**

```bash
cd ocaml
git add README.md
git commit -m "Update README for Phase 7: execution alpha (330 tests)"
```

---

## Files Modified/Created Summary

| File | Action | Batch |
|------|--------|-------|
| `lib/trading/algo_execution.ml` | **New** ~100 LOC | 7a |
| `lib/trading/kyle_lambda.ml` | **New** ~120 LOC | 7a |
| `lib/trading/propagator.ml` | **New** ~180 LOC | 7b |
| `lib/trading/feed_metrics.ml` | **New** ~80 LOC | 7c |
| `lib/exchange/deribit_ws.ml` | **Modify** ~100 LOC additions | 7c |
| `lib/config/schema.ml` | **Modify** add kyle_lambda + propagator configs | 7d |
| `lib/config/config.ml` | **Modify** parse new TOML sections | 7d |
| `lib/trading/trader.ml` | **Modify** exec dispatch + fill hooks | 7d |
| `bin/main.ml` | **Modify** create new objects, wire to trader | 7d |
| `configs/paper_vol_arb.toml` | **Modify** add example sections | 7d |
| `README.md` | **Modify** stats + phase history | 7d |
| `test/test_algo_execution.ml` | **New** 15 tests | 7a |
| `test/test_kyle_lambda.ml` | **New** 15 tests | 7a |
| `test/test_propagator.ml` | **New** 20 tests | 7b |
| `test/test_ws_resilience.ml` | **New** 8 tests | 7c |
| `test/test_feed_metrics.ml` | **New** 12 tests | 7c |
| `test/test_trader_strategy.ml` | **Modify** +~10 tests | 7d |
| `test/dune` | **Modify** add 4 new test executables | 7a-7c |

## Totals

| Metric | Before | After |
|--------|--------|-------|
| Lib LOC | 5,182 | ~5,650 |
| Test count | 250 | ~330 |
| Trading lib LOC | 1,549 | ~1,960 |
| New files | — | 4 lib + 4 test |
| Modified files | — | 7 |
