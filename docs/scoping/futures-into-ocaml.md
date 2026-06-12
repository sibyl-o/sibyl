# Scoping: Futures into OCaml: term-structure / roll / calendar-spread + execution scheduling
**Status:** proposal (not yet an ADR)

## TL;DR
Move the *term-structure math* of the ADR-003 futures overlay into the Sibyl-DX OCaml engine — calendar-spread fair value, roll-yield/carry, and a multi-expiry curve type — while leaving the Python TSMOM/beta alpha models, continuous-series ingest, **and execution scheduling** exactly where they are. This is the **revised, de-duplicated scope**: term-structure math is the one genuine gap Python does not fill; execution scheduling (Almgren-Chriss, Kyle-lambda, TWAP/VWAP) **already exists in Python in the same package as `TradeExecutor`** and should be wired in-process there, not migrated to OCaml. The payoff is a reusable curve/carry library the Python side can call without reimplementing in NumPy, plus first-class execution slicing on the futures path using the schedulers Sibyl already owns. **The one key decision: the OCaml/Python boundary is the `Signal` — Python owns direction/size/contract-month selection and emits `Signal(contract_id="MESM26", …)`; OCaml owns term-structure pricing and treats the contract_id as opaque.** Execution scheduling stays Python-native.

## Problem
ADR-003 Phase 1 ships only the alpha layer: `FuturesPredictionModel` is a stub returning `probability=0.5` (`src/sibyl/domains/futures/model.py:20-35`), and the real signals come straight out of `TSMOMStrategy._build_signal` (`src/sibyl/trading/futures/tsmom_strategy.py:375-406`) and `EquityIndexBetaHedge` (`src/sibyl/trading/futures/equity_index_beta_hedge.py:1-30`). Once a `Signal(contract_id="MESM26", side=BUY, qty=5)` is emitted, the executor sends a **single large order** — no slicing applied on the futures path. The gaps, accurately scoped against what already exists:

1. **Execution scheduling exists in Python but is not wired into the futures order path.** Almgren-Chriss (`src/sibyl/execution/almgren_chriss.py`, `AlmgrenChrissScheduler` with the closed form `x_k = Q·sinh(κ(N−k)τ)/sinh(κNτ)`), TWAP/VWAP (`src/sibyl/execution/algo_execution.py`, `TWAPExecutor`/`VWAPExecutor` with `schedule(total_quantity, n_steps)`), and Kyle-lambda (`src/sibyl/execution/kyle_lambda.py`, `KyleLambda` with the `(price_change, signed_volume)` ring-buffer + `update`) all live **in the same package as `TradeExecutor`**. `TradeExecutor` simply never calls them for `domain == "futures"`. **The fix is in-process Python wiring — there is no OCaml work and no IPC hop here.** (Equivalent A-C/Kyle/TWAP/VWAP also exist in OCaml under `ocaml/lib/trading/`, but routing the futures hot path through the kernel for a deterministic closed form Python already computes natively would be gratuitous duplication + a needless IPC dependency — see Risks #7.)
2. **Futures roll legging exists in Python; spread-vs-legs routing + per-leg slicing do not.** `PairedExecutor` + `roll_to_signals` (`src/sibyl/trading/futures/paired_executor.py`) already implements close-near-leg-first / open-far-leg-only-if-close-accepted / leave-flat-on-far-failure — i.e. the safe-state "Via_legs" semantics. `RollScheduler`/`RollSignal` (`src/sibyl/markets/roll_scheduler.py`) already owns the OI/volume-crossover roll *trigger*. What is genuinely missing is (a) the **choice** to route a roll as a single calendar-spread instrument vs two legs, and (b) **A-C slicing of each leg/spread**. Both are small deltas on top of the existing Python executor, not a new roll engine.
3. **No calendar-spread fair value / term-structure math anywhere.** Calendar-spread fair value, carry/roll-yield, and a curve fair-value model do not exist in Python or OCaml (deferred to ADR-003 Phase 4). The options `calendar_spread_strategy.ml` is not generalizable to futures rolls. **This is the genuine OCaml gap.**
4. **No multi-contract curve type in OCaml.** `instrument.ml:71-77`'s `Future of future_spec` is a standalone contract — no `root`, no `contract_month`, no "family holding multiple expiries." OCaml has no way to reason about ESM26 vs ESU26 as the same root when pricing the term structure.

## Existing state & the OCaml/Python boundary

**Python already owns (DO NOT duplicate in OCaml):**

- **Alpha signal generation.** `TSMOMStrategy._build_signal` (`tsmom_strategy.py:375-406`) computes 12-month momentum, vol-targeted sizing, and emits the `Signal` with `contract_id`, `side`, `quantity`, `edge_cents`, `model_prob`, `confidence`, and a `metadata` dict carrying `tsmom_return` + `front_month`. `EquityIndexBetaHedge` (`equity_index_beta_hedge.py:143-180`) sums `Σ(position_value × beta)` and emits a short MES/ES hedge signal.
- **Execution scheduling.** `AlmgrenChrissScheduler`, `TWAPExecutor`/`VWAPExecutor`, `KyleLambda` (`src/sibyl/execution/`). These are the in-process schedulers `TradeExecutor` will call directly — **the migration target is wiring, not reimplementation in OCaml.**
- **Futures roll legging + roll trigger.** `PairedExecutor`/`roll_to_signals` (`paired_executor.py`) for the close-first/open-second legging with safe-state-on-failure, and `RollScheduler`/`RollSignal` (`roll_scheduler.py`) for the OI/volume-crossover trigger and 2-session hysteresis. **Python owns whether/when to roll and how to leg it.**
- **Continuous-series construction + roll detection.** `build_continuous_series()` (`src/sibyl/markets/continuous_series.py:80-179`) is a pure function (front-month tracking, roll-on-front-month-change, additive `back_adjusted` + multiplicative `ratio_adjusted`, `annualized_return` at :296-315). The parquet pipeline (`scripts/build_futures_continuous_parquet.py:173-327`) feeds it. **Consume from Python — OCaml would have to re-fetch the same data.**
- **Contract registry, month selection, and per-contract specs.** `FuturesContractRegistry` (`src/sibyl/markets/futures_registry.py`) resolves `root → front_month(as_of)` and loads the authoritative spec table from `configs/futures_specs.json` (multiplier_cents, tick_size_cents, contract_months, settlement_type, last_trading_day_rule, plus per-family caveats like `notional_supported=false`). `FuturesContractParser` (`src/sibyl/domains/futures/parser.py:91-118`) maps `{ROOT}{month}{year}` → metadata. **Python owns front-month selection AND the spec table** (see Risks #2 — OCaml must not carry a second hardcoded copy).
- **The 6-layer pre-signal risk gate.** `RiskManager.check_signal()` (KillSwitch → PositionLimits → VPIN → Liquidity → FeatureHealth → CVaR → DriftGate) runs in Python before anything reaches the executor — **and is also where futures child slices are re-gated** (see Safety & correctness; this replaces the original draft's incorrect claim that OCaml's `gated.ml` would re-gate them).

**OCaml already owns / is the right home for the genuine gap:**

- The term-structure math Python lacks: carry/roll-yield, calendar-spread fair value, and a multi-expiry curve type. These ship as **pure, stateless kernel handlers** (ADR-007), consistent with the existing `handlers.ml` shape (all stateless JSON→JSON).
- The instrument type `instrument.ml` and the DX kernel (`sibyl-dx serve`, ADR-007) reached from Python via `DxKernel` JSON-RPC (`src/sibyl/ocaml/kernel.py`) and/or the file IPC bridge (`/tmp/sibyl-dx/*.json`).
- (OCaml *also* carries A-C/Kyle/TWAP/VWAP under `ocaml/lib/trading/`, but those are **not** the migration target — execution scheduling stays in Python per #1 above.)

**The boundary, as a rule:**
> Python decides **frequency, direction, size, the live contract month, whether/when/how to roll, and how to schedule/slice execution** (using its own in-process schedulers), and emits a `Signal` whose `contract_id` is a concrete CME symbol (e.g. `MESM26`). OCaml provides **term-structure pricing** (carry, calendar-spread fair value) and a curve type. OCaml treats `contract_id` as **opaque** except for parsing `root`/`month`/`year` when it must reason about the curve; it never re-derives the front month, never recomputes the continuous series, never holds a spec table, and is **not** on the order-slicing hot path. Money stays in **cents/integer ticks** across the IPC boundary; per-contract multiplier/tick are **passed from Python**, never hardcoded in OCaml.

## Proposal

Two new OCaml modules under `ocaml/lib/` (curve+carry, calendar-spread fair value) plus the curve type, and — entirely in Python — wiring the existing Python schedulers into the futures order path. All OCaml math in price-points internally; **everything that crosses IPC is integer cents/ticks**, with the multiplier/tick **supplied by Python** (sourced from `configs/futures_specs.json` via `FuturesContractRegistry`) so there is no second source of truth.

### Contract specs — single source of truth in Python (no OCaml table)

The authoritative spec table is `configs/futures_specs.json`, loaded by `FuturesContractRegistry`, covering CME/CBOT/ICE/COMEX families with `multiplier_cents`, `tick_size_cents`, `contract_months`, `settlement_type`, `last_trading_day_rule`, and per-family caveats (e.g. `notional_supported=false` for 6J/ZM). **OCaml does not hardcode a parallel table.** Where a kernel handler needs a multiplier or tick to convert points↔cents, Python passes it in the call payload. OCaml's only contract-symbol knowledge is parsing `root`/`month`/`year` for curve reasoning.

For orientation only (these values live in `configs/futures_specs.json`, not in OCaml), the equity-index minis/micros relevant to ADR-003 are:

| Sym | Mult ($/pt) | Tick (pts) | $/tick | Cycle | Settle |
|-----|------|------|------|------|------|
| ES  | 50   | 0.25 | 12.50 | H,M,U,Z | cash |
| MES | 5    | 0.25 | 1.25  | H,M,U,Z | cash |
| NQ  | 20   | 0.25 | 5.00  | H,M,U,Z | cash |
| MNQ | 2    | 0.25 | 0.50  | H,M,U,Z | cash |
| RTY | 50   | 0.10 | 5.00  | H,M,U,Z | cash |
| M2K | 5    | 0.10 | 0.50  | H,M,U,Z | cash |

Equity-index minis/micros are **cash-settled on the 3rd-Friday quarterly cycle → no first-notice/delivery date** → roll is liquidity-driven only. Micro = 1/10 mini notional, **same tick in points** (so 1/10 the $/tick, and the tick is a larger fraction of contract value → proportionally wider effective cost).

### Module 1 — `Futures_curve.ml` (new): curve typing + carry/roll-yield

OCaml has no multi-expiry "family" type today (`instrument.ml:71-77` is a standalone `Future`). Add a lightweight curve type — **not** a re-implementation of the continuous series; just the live snapshot OCaml needs to reason about the term structure. Note: the spec multiplier/tick is **not** part of this type — it is passed per-call by Python.

```ocaml
(* root family: month-code is part of the contract, NOT the standalone Future spec *)
type month_code = H | M | U | Z          (* Mar Jun Sep Dec *)

type contract_point =
  { root            : string             (* "MES"           *)
  ; month_code      : month_code
  ; year            : int                (* 2026            *)
  ; expiry_date     : Date.t             (* passed from Python — single source of truth *)
  ; settle_cents    : int                (* integer cents — never float money *)
  ; open_interest   : int option
  ; volume          : int option
  }

(* the live curve = the ladder of listed maturities for one root, near→far *)
type curve = { root : string; points : contract_point list }
```

Carry / roll-yield — the practitioner two-adjacent-maturity definition (research §1.2). Returns a unitless annualized float (a signal feature, not money), so float is fine here:

```
roll_yield_ann = ln(F_near / F_far) · (365 / (T_far − T_near))      (calendar days)
```

`F_near > F_far` ⇒ backwardation ⇒ positive roll yield for a long. For equity index, carry ≈ `−(r − q)` (cost-of-carry, §2.1), small and slowly varying; this is an overlay tilt, not a primary signal. **Day-count reconciliation:** roll yield is annualized on a 365 calendar-day basis, whereas TSMOM's `annualized_return` (`continuous_series.py`) uses a 252-observation basis. The two are *not* directly comparable; when Python folds carry into sizing (`size = signal · σ_target/σ · f(carry)`, Phase B), `f(carry)` must be calibrated against the roll yield's actual 365-day scale rather than assumed commensurate with the 252-observation momentum annualization. Calendar-day count for roll yield is the correct convention; the bases are reconciled deliberately in `f(carry)`, not silently. **Kernel handler `futures.carry`** takes `{near:{settle_cents,expiry_days}, far:{settle_cents,expiry_days}}` → `{roll_yield_ann, regime: "contango"|"backwardation"}`. **Pure, stateless** (ADR-007) — no persistence.

### Module 2 — `Calendar_spread.ml` (new): fair value + slope feature + spread-as-instrument type

Cost-of-carry fair value (research §2.1), continuous compounding:

```
F(T)        = S · e^{(r − q)·T}
Spread_fair = F(T₁) − F(T₂) = S · [ e^{(r−q)T₁} − e^{(r−q)T₂} ]      (T₁ < T₂)
slope       = ln(F_near / F_far)                                     (term-structure feature)
```

The residual `market_spread − Spread_fair` is the dividend-expectation / funding mispricing — the tradeable signal. **Known limitation (gate before any strategy trades it):** a *flat continuous* `q` systematically misprices an equity-index calendar spread, because index dividends are discrete and lumpy (ex-div dates cluster), so the realized dividend strip between T₁ and T₂ is the dominant term, not a smooth yield. The computed residual will be contaminated by the crude `q` until the fair value is priced off an expected discrete-dividend strip (or at least a forward-looking per-expiry `q`). Since this module ships as a **pure library only with no consumer in this scope**, this is flagged as a known limitation: the residual signal must be gated on a dividend-strip input before any harvester strategy trades it (Risks #1, Phase C).

Model a `CalendarSpread` as a **first-class type with its own (implied) fair value** — research §2.3 motivates trading the implied-book spread (netted margin, zero legging risk, deepest book during the roll window) when a strategy eventually exists:

```ocaml
type calendar_spread =
  { root         : string
  ; near         : contract_point
  ; far          : contract_point
  ; net_qty      : int            (* +1 = long near / short far *)
  ; fair_cents   : int            (* Spread_fair, integer cents *)
  ; market_cents : int option     (* observed implied-book mid, if any *)
  }
```

**Kernel handler `futures.spread_fairvalue`** takes `{spot_cents, r_bps, q_bps, T1_days, T2_days}` → `{fair_cents, slope}`. `r`/`q` in **basis points** (integers) across IPC. Pure, stateless.

This module is **Phase C only, pure pricing library + kernel handler** (no Python or OCaml calendar-spread strategy exists yet to consume it — ADR-003 Phase 4). It ships the fair-value math and the `calendar_spread` type; the *tradeable* first-class spread order type is deferred until the harvester strategy is actually scoped (its own ADR — Risks #1).

### Roll routing + per-leg slicing — extend the Python `PairedExecutor`, not a new OCaml engine

The original draft proposed a new OCaml `Futures_roll_optimizer.ml`. That is **re-scoped down**: the legging engine (`PairedExecutor`/`roll_to_signals`) and the roll trigger (`RollScheduler`/`RollSignal`) already exist in Python. The only genuinely new pieces are (a) the **routing choice** (single calendar-spread instrument vs two legs) and (b) **A-C slicing of each leg/spread**, both of which are small extensions on the existing Python `PairedExecutor`:

- **Routing decision lives in Python** (like the roll trigger already does), because it depends on live spread-book state (mid, depth-at-size, quote age) that a stateless one-shot kernel call cannot assess. `PairedExecutor` gains a routing step: prefer the single calendar-spread instrument when the implied spread book is tradeable *at the intended size* — Python evaluates this from the IBKR book snapshot it already has — and fall back to sequenced legs (the existing `roll_to_signals` close-first/open-second path with safe-state-on-failure) otherwise.
- **Per-leg slicing** reuses the Python `AlmgrenChrissScheduler` from #1 — no new impact math, no kernel call.
- **Fair value for the spread** (if the routing wants to evaluate richness vs the implied-book mid) is the one OCaml call: `futures.spread_fairvalue`.

OCaml does **not** own roll routing. (Original draft's `futures.roll_plan` "pure" handler is dropped: its routing quality depends on live book depth, which a stateless handler cannot assess — Risks #6.)

### Wiring the existing Python schedulers into the futures order path (Python-only, no OCaml, no IPC)

This is genuine value and needs **no new math and no kernel round-trip** — it imports the schedulers that already live next to `TradeExecutor`. In `TradeExecutor.execute_signal` (`src/sibyl/execution/`), after the Python `RiskManager` gate passes, for `domain == "futures"`:

1. Decide whether to slice: if `qty × $/tick-notional` is large relative to top-of-book depth, **or** a roll is imminent → slice; else submit a single order (deep ES/NQ small clips degenerate to spread-crossing — A-C only earns its keep on large size or in the roll window, research §4.1; see Risks #5).
2. Call the **in-process** `AlmgrenChrissScheduler` (or TWAP/VWAP) to produce the slice schedule. Wrap with a **POV cap** (`target_rate = ρ · ADV_rate`, ρ≈5–20%) so the engine is never a destabilizing fraction of the (thin) tape (research §4.2). ADV_rate source: real-time volume if available, else a static per-symbol ADV from the registry + a conservative ρ (Risks #4).
3. Emit child orders spaced per the schedule; **each child order re-enters the Python `RiskManager.check_signal()` 6-layer ladder** before submission, so slicing a parent does not bypass the per-order risk gate. (This is the correction to the original draft — see Safety & correctness; the OCaml `gated.ml` ladder is Greeks-mandatory and has no futures entry point, so re-gating happens in Python where futures risk already runs.)

A-C optimal schedule (research §4.1) — closed form, deterministic, already implemented in `almgren_chriss.py`:

```
x(t) = Q · sinh(κ(T−t)) / sinh(κT)        (inventory)
v(t) = Q·κ · cosh(κ(T−t)) / sinh(κT)      (trade rate)
κ    = sqrt( λ σ² / η )                    (urgency; ↑λ or ↑σ ⇒ front-load)
```

`λ→0` ⇒ linear/TWAP fallback. **Per-symbol-calibrated `η` (temporary impact) and `λ` (risk aversion)** drive the trajectory; **`γ` (permanent impact) does *not* affect the slice shape** — in the standard A-C model it contributes only a schedule-independent `γ·Q²/2` to expected cost and drops out of the optimal trajectory (which depends only on `κ = f(λ,σ,η)`). So calibration effort focuses on `η` and `λ`; `γ` is carried only for cost reporting, not scheduling (Risks #3).

**Calibrating `η` from Kyle-lambda is *not* a direct read-off.** Kyle's `λ` is *permanent/informational* impact per unit signed **volume** (no time dimension); A-C's `η` is *temporary/transient* impact on the trade **rate** (qty per interval `τ`). They are dimensionally different: Kyle `λ` corresponds more closely to A-C's *permanent* `γ` than to `η`. Recovering `η` requires (a) a `τ` (bucket-length) scaling and (b) a permanent-vs-temporary decomposition — `η` is the *transient* (mean-reverting) residual after the permanent component, not `λ` itself. The Kyle estimator therefore *informs* the impact model (and may pin `γ`), but `η` must be calibrated as the transient component and **validated against realized slippage**, not equated to `λ` from an OLS fit. The `KyleLambda` ring-buffer estimator is the one stateful piece — it lives in Python alongside the other schedulers, fed from the IBKR market-data feed (Risks #2 — the feed is not wired today).

### Kernel JSON-RPC surface (new methods, all pure/stateless per ADR-007)

| Method | Input (cents/bps/ints) | Output | Purity |
|--------|------|--------|--------|
| `futures.carry` | near/far settle_cents + expiry_days + (multiplier_cents if cents output needed) | `{roll_yield_ann, regime}` | pure |
| `futures.spread_fairvalue` | spot_cents, r_bps, q_bps, T1/T2 days | `{fair_cents, slope}` | pure |

Only the **term-structure** handlers are kernel RPCs. **Execution scheduling and Kyle-lambda `η` estimation are NOT kernel RPCs** — they run in-process in Python (`almgren_chriss.py` / `algo_execution.py` / `kyle_lambda.py`). Roll routing is also Python (`PairedExecutor`). There is no `futures.schedule` and no `futures.roll_plan` handler — both were dropped from the original draft (duplication / state-dependence respectively).

### IPC payload changes

- Two new pure `futures.*` kernel methods above. No change to the existing `/tmp/sibyl-dx/*.json` Festina writers.
- Python passes `contract_id` strings opaquely + the per-contract `multiplier_cents`/`tick_size_cents` and day-counts; OCaml parses `root`/`month`/`year` internally only inside `Futures_curve.ml`. No new shared schema beyond the two method payloads.

## Safety & correctness

- **Child-slice re-gating runs in Python, not OCaml.** Each child order produced from a slice schedule re-enters `RiskManager.check_signal()` (the 6-layer KillSwitch→PositionLimits→VPIN→Liquidity→FeatureHealth→CVaR→DriftGate ladder) before submission — slicing a parent order does **not** bypass the per-order risk gate. *Correction vs the original draft:* the OCaml `gated.ml` phantom-typed ladder is **Greeks-first and Greeks-mandatory** (`of_signal → unchecked`; the only exit is `greeks : 'a t → Greeks.t → Greeks_risk.limits → (_ greeks_checked t, string) result`, and `to_order`/`execute_checked` accept only `_ cvar_checked t`). Futures have no Greeks, so there is **no typed path to an executable futures order through `gated.ml` today** — the original draft's "every child slice re-enters the phantom-typed `gated.ml` ladder, compiler-enforced" claim does not type-check for futures. Re-gating therefore happens in Python's `RiskManager`, which is where futures risk already runs. (If a futures path through `gated.ml` is ever wanted, it requires an explicit `.mli` change — a `no_greeks` start that mints `_ greeks_checked` for non-derivative instruments — with its own review; out of scope here.)
- **Fail-closed.** If a term-structure kernel call is unreachable or errors, Python proceeds without the carry tilt / spread richness (signal-only inputs, never order-blocking) — it never skips an order or routes off a missing value. The slicing path fails closed to **submitting a single un-sliced order** (current behavior). Roll routing fails closed to the existing `PairedExecutor` sequenced-legs path (which itself leaves a safe flat state on far-leg failure) rather than legging blindly.
- **Leg-2 safe state on the legging fallback.** The existing `PairedExecutor`/`roll_to_signals` already closes the near leg first and opens the far leg only if the close was accepted, leaving flat on far-leg failure — no naked directional exposure. The slicing extension preserves this: per-leg slices are still gated by that close-first/open-second contract.
- **POV cap as a hard ceiling**, independent of A-C urgency, so the scheduler can never exceed `ρ·ADV` even when `κ` front-loads (critical in thin micro books, research §4.2/§4.4).
- **Never route off an adjusted level.** Python's `TradeExecutor` and any OCaml term-structure call use the live `contract_id` + live per-contract `settle_cents`; never the back-/ratio-adjusted continuous series (those levels are fictional for ratio-adjust and re-shifted on every roll — research §1.3). Adjusted series are signal-only and stay in Python.
- **Determinism + parity tests.**
  - `futures.carry` / `futures.spread_fairvalue`: golden-vector parity vs a NumPy reference of the same closed forms (`ln(F_near/F_far)·365/Δ`, `S·[e^{(r−q)T₁}−e^{(r−q)T₂}]`), exact to integer cents after rounding.
  - A-C slicing (Python `AlmgrenChrissScheduler`): closed form is deterministic given `(Q,T,σ,η,λ)`; assert `Σ slice.quantity == total_qty` (no contracts lost to rounding), monotone `remaining`, and `λ→0` ⇒ TWAP within tolerance. (Tested in Python where the scheduler lives.)
  - **Soak before live:** run the futures execution path in **paper** (`sibyl-paper-futures`) end-to-end (signal → schedule → child orders → fills) for the ADR-003/ADR-004 §7 paper soak window before any per-domain promotion to live routing. Promotion stays operator-gated (`/promote_from_shadow`).
- **Money discipline.** All settle/spread/notional values cross IPC as **integer cents**; rates as **integer bps**; multiplier/tick **passed from Python**. Floats are confined to unitless signal features (roll_yield, slope, κ) and the A-C trajectory before it's rounded back to integer contract quantities.

## Phasing

- **Phase A — wire the existing Python schedulers into the futures path (Python-only, no OCaml, no IPC).** Add the `TradeExecutor` futures branch that slices large/roll-window orders via the in-process `AlmgrenChrissScheduler`/TWAP/VWAP, re-gates each child through `RiskManager.check_signal()`, with a single-order fast path. **Two net-new infra dependencies are split out, not bundled:** the live IBKR tick feed into the `KyleLambda` estimator (Risks #2) and the real-time `ADV_rate` source for the POV cap (Risks #4) — both have **unresolved data-feed sources and must be resolved/scoped before they ship**; until then, Phase A uses a conservative cold-start `η` default (biased toward slower execution) and a static per-symbol ADV. Highest value, lowest risk — turns dead code live with no OCaml and no new external feed strictly required for the slicing itself. **~1 week** for the slicing wiring + fast path; Kyle live-tick calibration and live ADV are **follow-on items with their own estimate once the feed source is decided.**
- **Phase B — curve + carry (OCaml).** Ship `Futures_curve.ml` (`month_code`/`contract_point`/`curve` types) + the pure `futures.carry` kernel handler. Expose `roll_yield_ann` as a feature Python can fetch to apply the multiplicative carry tilt on TSMOM size — Python keeps the sizing decision and reconciles the 365-vs-252 day-count bases in `f(carry)`; OCaml just supplies the carry number. **~0.5–1 week.**
- **Phase C — calendar-spread fair value + roll routing (ADR-003 Phase 4 territory).** Ship `Calendar_spread.ml` + the pure `futures.spread_fairvalue` handler **as a pricing library only** (with the discrete-dividend limitation flagged), and extend the Python `PairedExecutor` with spread-vs-legs routing + per-leg A-C slicing. **No tradeable spread order type and no harvester strategy in this scope** — gate the first-class spread instrument + strategy behind the Phase-4 trigger and promote them to their own ADR. **~1–1.5 weeks** for the OCaml fair-value lib + the Python routing extension (smaller than the original draft's estimate, since the legging engine already exists).

## Risks / open questions

1. **Is `Calendar_spread.ml` worth it before a strategy exists?** Phase C builds the fair-value library + the discrete-dividend-aware residual with no consumer. Mitigation: Phase C ships `Calendar_spread.ml` as a **pure pricing library + kernel handler only**, defers the first-class *tradeable* spread order type and the harvester strategy to their own ADR, and **flags the flat-`q` discrete-dividend mispricing as a known limitation** — the residual signal must be gated on an expected-dividend-strip input before any strategy trades it (reviewer note: a flat continuous `q` contaminates the index-calendar residual; desks price off the discrete-dividend strip).
2. **`η` calibration source + the Kyle→`η` mapping.** Kyle-lambda needs real ES/MES tick + signed-volume flow, and **futures ticks are not wired into the buffer today** (IBKR historical + market data exist; the live feed attach point does not). Two open items: (a) *where* the live tick feed attaches (the IBKR connectivity path) and the cold-start `η` before the buffer fills — proposed conservative per-symbol default biasing toward slower execution; (b) *the mapping itself* — Kyle `λ` (permanent impact / signed volume) is **not** A-C `η` (transient impact / trade rate); recovering `η` needs a `τ` bucket scaling + a perm/temp decomposition, with `λ` more plausibly informing `γ`. `η` must be the transient residual, validated against realized slippage, not an OLS read-off of `λ`.
3. **`γ` does not affect the A-C trajectory.** A reviewer correctly notes permanent impact `γ` drops out of the optimal A-C schedule (it adds only a schedule-independent `γ·Q²/2` to expected cost; `holdings()` depends only on `κ = f(λ,σ,η)`). Resolution: `γ` is **not** a scheduling input — it is accepted only for cost reporting. Calibration effort goes to `η` and `λ`.
4. **POV `ADV_rate` source.** A real-time volume rate is needed for the POV cap; if unavailable, fall back to a static per-symbol ADV from the registry/spec source and a conservative ρ. Like #2, this is a **net-new data dependency split out of Phase A's core slicing** rather than bundled into the 1-week estimate.
5. **Does Phase A slicing help at our clip size at all?** For sub-10-contract ES clips in a deep book, A-C degenerates to spread-crossing (research §4.1); the existing single-large-order behavior is already fine there, and the existing `PairedExecutor` already handles the roll window atomically (just without slicing). So the justified win is narrowly the **roll window** and any future larger size / thinner micro book. **Action: quantify expected clip sizes against ES/MES top-of-book depth before building** — if clips stay sub-10-contract, scope Phase A to roll-window slicing only (atop `PairedExecutor`) and keep the single-order fast path as the default. Near-zero benefit outside the roll window is an *expected* finding, not a failure.
6. **Roll routing is a Python decision, not a pure kernel handler (dropped `futures.roll_plan`).** The original draft's `futures.roll_plan` "pure" handler is removed: routing quality (is the implied spread book actually tradeable *at size*?) depends on live book depth/age that a stateless one-shot call cannot assess. Routing therefore lives in Python's `PairedExecutor` (like the roll trigger already does), evaluating mid / depth-at-size / quote-age from the IBKR book snapshot; OCaml supplies only `futures.spread_fairvalue` for richness, not the route.
7. **Why not migrate execution scheduling to OCaml at all?** *Rebuttal to the premise of the original draft.* A-C/Kyle/TWAP/VWAP exist in **both** Python (`src/sibyl/execution/`, in-process with `TradeExecutor`, byte-equivalent closed forms) and OCaml (`ocaml/lib/trading/`). Routing the futures hot path through the kernel for a deterministic closed form Python already computes natively would add an IPC hop on every sliced order for no stated benefit and would itself be the duplication the design's own boundary rule forbids. Decision: **execution scheduling stays Python-native; only the genuine term-structure gap goes to OCaml.** If consolidation onto one impl is ever desired, that is a separate, explicitly-argued decision that must price in the hot-path IPC cost — not assumed here.
8. **Crypto futures (out of scope here, flagged — perp formula removed).** CME BTC/ETH dated futures roll like the index (OI-crossover applies). **Perpetuals are explicitly deferred and must NOT be routed through `futures.carry`:** their funding/mark/index/liquidation/ADL mechanics are not modeled here, and naively mapping perp funding as "the roll-yield analog" is **sign-wrong** — on every major venue `funding>0` means *longs pay shorts* (a *cost* to a long), whereas positive dated-futures roll-yield (backwardation) is a *benefit* to a long; the two have **opposite sign** relative to a long position. Were perps ever modeled, carry-for-a-long would have to be `−funding_ann`, and the spec layer would additionally need mark-vs-index pricing (funding accrues on mark), the maintenance-margin liquidation formula (`liq_price_long ≈ entry·(1 − 1/L + mm)`, sign-flipped for shorts, leverage `L` explicit), and ADL — none of which exist here. The original draft's `perp_carry_ann ≈ funding_8h·3·365` line is **deleted** as sign-wrong and incomplete; perps stay out of scope until modeled deliberately in their own work.

## Dependencies

- **OCaml:** No new opam libraries. Both new modules (`Futures_curve.ml`, `Calendar_spread.ml`) use the existing stdlib + `instrument.ml` + the kernel `handlers.ml` shape. Date arithmetic for day-counts is avoided in OCaml — **day-counts and expiry dates are passed as integers/`Date.t` from Python** (single source of truth via `FuturesContractRegistry`; avoids a holiday-calendar dep and avoids drift).
- **Python:** No new deps. Reuses `FuturesContractRegistry` (incl. `configs/futures_specs.json` specs), `continuous_series.py`, `TradeExecutor`, the existing `AlmgrenChrissScheduler`/`TWAPExecutor`/`VWAPExecutor`/`KyleLambda` schedulers, `PairedExecutor`/`roll_to_signals`, `RollScheduler`/`RollSignal`, and `DxKernel` (`src/sibyl/ocaml/kernel.py`) for the two term-structure JSON-RPC calls.
- **Data feed (split out of Phase A core, sources unresolved):** the IBKR market-data path must be extended to push ES/MES ticks + signed volume into the Python `KyleLambda` estimator (Risks #2), and a real-time `ADV_rate` source is needed for the POV cap (Risks #4). No new external data vendor; both are follow-on items with their own estimates once the attach point is decided.
