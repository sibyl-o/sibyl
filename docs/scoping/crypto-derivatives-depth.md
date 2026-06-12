# Scoping: Crypto-derivatives depth: funding / mark-price / liquidation + perp-aware risk gate
**Status:** proposal (not yet an ADR)

## TL;DR
The OCaml Sibyl-DX engine already types perpetuals as `Future { expiry = Perpetual }` (`ocaml/lib/contract/instrument.ml:54,71-78`) and trades them on Deribit, but it has **no concept of funding cost, mark/index price, or liquidation distance** — the phantom-typed risk ladder in `ocaml/lib/trading/gated.ml` treats a 50x perp identically to a cash equity. This proposal adds (1) a `Linear | Inverse` instrument-margin model + per-venue funding-model record, (2) a new `perpetual_mark_data` IPC payload Python writes once per cycle, (3) an `edge_cents`/`hold_hours`-carrying perp signal lane, and (4) two new fail-closed phantom-typed gates — **FundingCostEdge** and **LiqDistance** — threaded into the ladder. **Scope is perpetuals only**; dated-futures roll/basis/calendar treatment is named and deferred (see §0). The boundary decision: **OCaml owns *real-time, per-position* perp risk; Python keeps owning *historical summary* funding/OI features** — we do not duplicate the feature pipeline. The two hard-safety inputs that decide a liquidation gate — the exchange-published `estimated_liquidation_price` and `funding_rate` — are sourced **primary from Deribit**; `perp_math.ml` is a cross-check / fallback, not the source of truth.

## 0. Scope boundary: perpetuals only (rebuttal to the "dated-futures" goal item)
The stated goal names perpetual-futures depth. Review #2 correctly flags that *dated* Deribit futures (e.g. `BTC-28MAR26`, parsed at `deribit.ml:119-130`) carry a basis / cost-of-carry term and roll risk this design does not model, and that leaving `perp = None` for dated futures gives them no carry treatment at all. **We rescope explicitly: this note covers perpetuals only.** Dated-futures cost-of-carry — fair value `F = S·e^((r−q)T)`, roll-yield sign `= sign(F−S)` decayed to settlement, calendar-spread fair value `F_far − F_near`, and legging/POV/Almgren-Chriss execution — is moved to a **named future phase (Phase D, "dated-futures basis & roll")**, out of scope here. Dated futures continue to thread the new uniform gate stages as no-ops (see §4). This is a deliberate narrowing, not an omission.

## Problem
The engine can place orders on `BTC-PERPETUAL` but is blind to the three risks that define perp trading:

1. **No funding cost.** `ocaml/lib/exchange/deribit_client.ml` parses orderbook, positions, balance, and subscribes to the ticker channel (`subscribe_ticker`, lines 375-386, `ticker.{INSTRUMENT}.100ms`), but the ticker handler extracts **only `last_price`** — it never reads `current_funding` / `funding_8h` / `mark_price` / `index_price` / `open_interest`, and the engine never calls `/public/get_funding_rate_history`. A signal with +3 bps of model edge can be accepted into a position bleeding −0.05%/8h (≈ −55% APR) of carry, and nothing in the ladder notices.
2. **No mark/index price, no liquidation distance.** Position JSON parsing (`deribit_client.ml:250-277`) extracts `size`, `average_price`, `floating_profit_loss` — but **not** `mark_price`, `index_price`, or `estimated_liquidation_price`, all of which Deribit returns. The engine therefore cannot compute "how far is this position from being force-closed," the single most important perp risk gate.
3. **The risk ladder has no perp stage.** `gated.ml` enforces `unchecked → greeks_checked → poslimit_checked → vpin_scaled → dq_checked → cvar_checked → to_order` (mli lines 39-102). None reads mark price or funding; `margin.ml` estimates margin as a flat % of notional regardless of instrument type, and `margin_gate.ml` gates only account-level utilization, not per-position liquidation proximity.
4. **No linear/inverse branch.** `BTC-PERPETUAL` is inverse (coin-margined, USD-quoted) with **convex** PnL and a different liquidation formula than a linear USDT perp. The current `future_spec` (`instrument.ml:71-78`) has no field to distinguish them, so any liquidation math would be silently wrong for the inverse half of the universe.

## Existing state & the OCaml/Python boundary

**Python already owns historical perp summary metrics — do not reimplement these in OCaml:**

- **Funding rates** — `src/sibyl/domains/crypto/features/extractor.py:1131-1168` computes `funding_rate` (latest 8h), `funding_rate_7d_avg`, `funding_term_premium`, `funding_annualized_basis` (`funding_rate * 3 * 365`, line ~1165), and `funding_extreme`. Source via `data/derivatives_fetcher.py` (OKX primary, Bybit fallback; ~33 days of history).
- **Open interest** — `extractor.py:1170-1181` computes `oi_change_1d`, `oi_change_7d`.
- **Composite liquidation risk** — `extractor.py:1184-1227` produces `liquidation_risk_score` ∈ [0,1] and `post_liquidation_bounce`. **This is a *prediction feature*, not a per-position risk gate** — it does not know your entry price, leverage, or distance to your own liquidation.

What Python does **not** do: stream real-time `mark_price`/`index_price`, compute liquidation distance for a *specific open position*, or track remaining margin buffer.

**The boundary rule (write it down, enforce it in review):**

> **Python owns *historical, cross-sectional, model-facing* perp metrics** (funding history, OI changes, cascade-risk features) — consume from Python via IPC, **do not reimplement**. **OCaml owns *real-time, per-position, order-facing* perp risk** (mark-derived liquidation distance, net-of-funding edge, linear/inverse liquidation algebra). Python feeds the *model*; OCaml gates the *order*.

**Annualization belongs to ONE side (resolves review #1's `funding_apr` duplication).** `funding_annualized_basis = rate*3*365` already lives in Python. OCaml does **not** recompute it. The `perpetual_mark_data` payload carries `funding_apr` as a value Python populates; OCaml reads it for logging only and never derives it. The single annualization formula stays in `extractor.py`.

The IPC carrier today is `ocaml/lib/ipc/message.ml`: `ml_signal` and `position_entry` carry neither mark price, funding, nor liquidation price — that is the gap this proposal fills with one new payload type plus two additive fields on the perp signal lane.

## Proposal

### 1. Instrument-margin model: branch linear vs inverse, attach a funding model

Extend `future_spec` in `ocaml/lib/contract/instrument.ml` with **`perp : perp_spec option [@yojson.option] [@default None]`** (None for dated futures, Some for perpetuals). The `[@yojson.option]`/`[@default None]` attributes are load-bearing for back-compat — they mirror the existing `position_entry.asset_class` precedent (`message.ml:26`) so already-persisted `future_spec` JSON (positions.json, checkpoints) that lacks a `perp` key still parses. Reused unchanged: the `Perpetual` expiry variant at `instrument.ml:54`.

```ocaml
(* new, in instrument.ml *)
type perp_settlement = Linear | Inverse
[@@deriving compare, equal, sexp, yojson]
(* Linear: USDT/USDC-margined, PnL linear in price.
   Inverse: coin-margined, USD-quoted, PnL convex (1/P). *)

type margin_spec =
  { im_base        : float   (* initial-margin base fraction, e.g. 0.02 *)
  ; mm_base        : float   (* maintenance-margin base fraction, e.g. 0.005 *)
  ; size_increment : float   (* MM add per coin of |position| *)
  }
[@@deriving compare, equal, sexp, yojson]
(* INVARIANT (asserted at construction, §1d): there is no separate
   max_leverage field — max leverage is derived 1/im_base, so the two
   can never disagree (closes review #2's redundant-state minor). *)

type funding_model =
  | Deribit_continuous of { damp : float; interest_8h : float; cap : float }
      (* damp = 0.0005 (±0.05% dampener — the TRUE Deribit width);
         interest_8h ≈ 0 for crypto but kept as a field;
         cap = per-underlying clamp *)
  | Interest_premium_clamp of { interest_8h : float; clamp : float; cap : float }
      (* Binance/Bybit/OKX: interest_8h=0.0001, clamp=0.0005, per-venue cap *)
[@@deriving compare, equal, sexp, yojson]

type perp_spec =
  { settlement     : perp_settlement
  ; contract_usd   : int option   (* inverse only: $ notional per contract *)
  ; margin         : margin_spec
  ; funding        : funding_model
  }
[@@deriving compare, equal, sexp, yojson]
```

`ocaml/lib/exchange/deribit.ml`'s instrument parser (lines 37-131), which already maps `BTC-PERPETUAL → future_spec`, populates `perp` from a small static table keyed on underlying (BTC vs ETH caps differ), each entry tagged **`(* VERIFY-LIVE *)`** because Deribit tunes MM coefficients per instrument/tier and the spec pages 403 to scrapers.

**Effective vs structural leverage.** `im_base`/`mm_base` describe the *instrument tier*, not a position. Liquidation distance is driven by the **position's actual leverage** (notional ÷ posted isolated margin), which `perp_spec` deliberately does **not** carry — it is per-position state sourced at gate time from the parsed position (see §4b). This closes review #2's "gates use max_leverage not actual leverage" major.

**Cents-not-floats note:** funding *rates*, premium, leverage, and margin *fractions* are dimensionless ratios → they stay `float` (correct; not money). Every *price* and *PnL* value remains in integer cents. Funding is computed on **USD notional regardless of settlement**; liquidation is computed in the **margin currency**. That USD-notional-funding vs margin-currency-liq boundary is asserted in code and round-trip-tested (closes review #2's unit-drift minor).

### 2. New module `ocaml/lib/contract/perp_math.ml`

Pure, stateless, fully unit-testable — no I/O. **`perp_math` is the cross-check / fallback path; Deribit's published `estimated_liquidation_price` and `funding_rate` are the primary inputs (see §4).** Formulas below are the *derived closed forms*, corrected per both reviews:

```ocaml
(* Deribit premium-with-dampener funding (8h-quoted). TRUE Deribit form:
   Funding = max(damp, premium) + min(-damp, premium) + interest_8h,
   with damp = 0.0005 (±0.05%), NOT 0.00025. Inside |premium| <= damp this
   yields exactly 0; outside it the offset is the full premium minus the band. *)
let deribit_funding_8h ~mark_cents ~index_cents ~damp ~interest_8h ~cap =
  if index_cents = 0 then None  (* guard: stale/zero index => fail-closed, no inf/nan *)
  else
    let premium = float_of_int (mark_cents - index_cents) /. float_of_int index_cents in
    let fr = Float.max damp premium +. Float.min (-. damp) premium +. interest_8h in
    Some (Float.max (-. cap) (Float.min cap fr))

(* Funding PnL over a hold, in cents. Computed on USD notional. Positive => longs PAY. *)
let funding_pnl_cents ~funding_8h ~notional_cents ~hold_hours ~is_long =
  let frac = hold_hours /. 8.0 in
  let mag  = funding_8h *. float_of_int notional_cents *. frac in
  Float.round_nearest (if is_long then -. mag else mag) |> int_of_float

(* Maintenance-margin rate, size-tiered; fees folded into mmr_eff at the call site. *)
let mm_rate (m:margin_spec) ~pos_coin =
  m.mm_base +. m.size_increment *. Float.abs pos_coin

(* Liquidation price (cents) — LINEAR, isolated. EXACT divisor form (not the
   first-order approximation). Fees folded by mmr_eff = mmr + taker_fee.
   Rounded CONSERVATIVELY (toward mark): ceil for longs, floor for shorts. *)
let liq_price_linear_cents ~entry_cents ~lev ~mmr_eff ~is_long =
  let e = float_of_int entry_cents in
  let raw =
    if is_long then e *. (1.0 -. 1.0 /. lev) /. (1.0 -. mmr_eff)
               else e *. (1.0 +. 1.0 /. lev) /. (1.0 +. mmr_eff)
  in
  if is_long then int_of_float (Float.round_up raw)      (* toward mark *)
             else int_of_float (Float.round_down raw)

(* Liquidation price (cents) — INVERSE (coin-margined). CORRECTED closed form
   derived from IM_coin = V/(E*L), PnL_long = V(1/E - 1/P), MM = mmr*V/P:
     liq_long  = entry*(1 + mmr_eff)*L/(L + 1)
     liq_short = entry*(1 - mmr_eff)*L/(L - 1)
   (NOT the previous m*L-in-denominator form, which only matched at high L.) *)
let liq_price_inverse_cents ~entry_cents ~lev ~mmr_eff ~is_long =
  let e = float_of_int entry_cents in
  let raw =
    if is_long then e *. (1.0 +. mmr_eff) *. lev /. (lev +. 1.0)
               else e *. (1.0 -. mmr_eff) *. lev /. (lev -. 1.0)
  in
  if is_long then int_of_float (Float.round_up raw)
             else int_of_float (Float.round_down raw)

(* Bankruptcy price (cents), mmr=0, fee=0 *)
let bankruptcy_cents ~entry_cents ~lev ~is_long =
  let e = float_of_int entry_cents in
  let raw = if is_long then e *. (1.0 -. 1.0 /. lev) else e *. (1.0 +. 1.0 /. lev) in
  int_of_float (if is_long then Float.round_up raw else Float.round_down raw)

let liq_distance_pct ~mark_cents ~liq_cents =
  Float.abs (float_of_int (mark_cents - liq_cents)) /. float_of_int mark_cents
```

`mark_price = index + EMA_30s(fair − index)` is **computed exchange-side and consumed**, not recomputed — we read Deribit's published `mark_price` rather than reconstructing the 30s EMA (we lack the faithful tick stream, and a reconstruction would diverge from the value Deribit liquidates against). `perp_math.ml` takes `mark_cents` as input.

**Why the formula corrections matter (rebuttals folded in):**
- *Inverse liq* — the previous `L·entry/(L±1∓m·L)` placed the MM term as a leverage offset; it only matched Deribit at high leverage by coincidence and diverged ~4–6¢ at 10x. The corrected `entry·(1±mmr)·L/(L±1)` scales MM at the at-liquidation notional, which is the true coin-margined algebra.
- *Linear liq* — the previous `entry·(1 − 1/L + m + f)` was a first-order approximation that errs **optimistically for shorts** (reports the position as farther from liquidation than it is) — unacceptable for a hard-safety gate. The exact divisor form `entry·(1 − 1/L)/(1 − mmr_eff)` (long) / `entry·(1 + 1/L)/(1 + mmr_eff)` (short) is used instead.
- *Funding dead-band* — corrected from ±0.025% to the true Deribit **±0.05%** dampener and the exact two-clamp shape `max(damp,premium)+min(−damp,premium)`, with the interest-rate term restored as a field. The previous form returned up to 2.5 bps of phantom funding inside the real dead-band.
- *Rounding* — `int_of_float` truncates toward zero, which is sign-dependently biased in the dangerous direction. Liq prices now round **conservatively toward mark** (ceil long / floor short) so any residual error shrinks reported distance; funding PnL uses round-nearest. The exact rounding op is pinned for parity (see Safety).

### 3. IPC payload: `perpetual_mark_data` (Python → OCaml) + perp signal-lane fields

Add one message type to `ocaml/lib/ipc/message.ml` and read/write support in `ocaml/lib/ipc/bridge.ml`:

```ocaml
type perpetual_mark_data =
  { instrument            : string  (* "BTC-PERPETUAL" *)
  ; mark_price_cents      : int
  ; index_price_cents     : int
  ; estimated_liq_cents   : int option [@yojson.option]  (* exchange-provided when a position is open — PRIMARY liq input *)
  ; effective_leverage    : float option [@yojson.option] (* notional / posted isolated margin, when known *)
  ; margin_mode           : string [@default "isolated"]  (* "isolated" | "cross" | "portfolio" *)
  ; funding_rate_8h       : float       (* current, signed — PRIMARY funding input *)
  ; funding_apr           : float       (* Python-computed (rate*3*365); OCaml logs only, never derives *)
  ; open_interest         : int
  ; updated_at            : string
  }
[@@deriving yojson]
```

**Edge & hold on the signal lane (resolves review #1's FundingCostEdge input-gap blocker).** `Strategy_intf.signal` (strategy_intf.ml:10-16) carries no edge field, and OCaml Deribit strategies emit raw signals with no model-edge concept — so on the OCaml-native path `gross_edge_cents` does not exist. We add two additive fields to the perp signal path:

```ocaml
(* additive, on Strategy_intf.signal *)
; edge_cents : int option [@yojson.option]   (* signed model edge; None for venues without one *)
; hold_hours : float option [@yojson.option] (* planned hold horizon for funding-cost subtraction *)
```

For Deribit-native perp strategies these are populated by the strategy from its own signal-generation step (the strategy already knows its target/entry; surfacing the implied edge is a one-line addition there). When a Python model is the source, the values arrive on `ml_signal` and are copied onto the OCaml signal at IPC ingest. **Boundary note:** this does *partially* route an edge value through Python for Python-sourced signals, but the *gate logic* (the subtraction, the hurdle test) stays in OCaml — Python supplies the gross edge, OCaml computes the net-of-funding decision. This is consistent with the boundary rule (Python feeds the model edge; OCaml gates the order). Both fields are added to **Phase B's plumbing list**.

Python writes `perp_mark.json` once per cycle for any instrument that is (a) a perp and (b) has an open position or pending signal. **The live mark/index/liquidation/funding/leverage/margin-mode values are sourced primary by the OCaml Deribit client** — `deribit_client.ml` already holds the websocket; we **extend the existing `subscribe_ticker` handler** (it is already subscribed at `ticker.{INST}.100ms`, lines 375-386 — *not* unsubscribed) to also parse `mark_price`/`index_price`/`current_funding`(funding_8h)/`open_interest`, and extend the position parse (250-277) to capture `estimated_liquidation_price` and the margin mode. The IPC payload is the **Python-side fallback / cross-check** (Python can populate `funding_rate_8h` from `extractor.py`'s OKX/Bybit feed when Deribit's ticker is stale). The gate reads whichever source is fresher, **preferring the exchange-native value** for both `estimated_liq_cents` and `funding_rate_8h`.

This keeps `extractor.py` entirely separate from the gating inputs — Python's `funding_rate` *feature* still flows on `ml_signal`'s lane unchanged; `perpetual_mark_data` is a new, risk-only lane.

### 4. Two new uniform phantom-typed gates in `gated.ml`

**Concrete chain order (resolves review #1's "type threading does not close" blocker).** The new stages slot **after `dq_checked` and before `cvar`**, and `cvar`/`to_order` are re-typed to consume the new terminal marker. The full revised chain is:

```
unchecked
  → greeks_checked → poslimit_checked → vpin_scaled → dq_checked
  → funding_checked → liq_checked          (NEW)
  → cvar_checked → to_order
```

All affected signatures, written out in full (note the **edited `cvar` and `to_order` inputs** — these are not left implicit):

```ocaml
(* new phantom markers *)
type 'a funding_checked
type 'a liq_checked

(* Stage: funding-cost-adjusted edge. Inserts after data_quality. *)
val funding_cost
  :  'a dq_checked t
  -> mark:perpetual_mark_data option   (* None for non-perps => no-op pass-through *)
  -> ('a dq_checked funding_checked t, string) result

(* Stage: liquidation-distance buffer. *)
val liq_distance
  :  'a funding_checked t
  -> mark:perpetual_mark_data option
  -> perp:perp_spec option
  -> realized_vol_daily:float
  -> ('a funding_checked liq_checked t, string) result

(* CVaR gate — input TIGHTENED from 'a dq_checked t to the new terminal marker. *)
val cvar
  :  'a liq_checked t
  -> Sibyl_risk.Cvar_gate.t option
  -> ('a liq_checked cvar_checked t, string) result

(* to_order / final_quantity — input unchanged in shape (_ cvar_checked t) but
   the cvar_checked is now only reachable THROUGH funding_checked + liq_checked,
   so the two new stages are unskippable for every signal. *)
val final_quantity : _ cvar_checked t -> int
val to_order       : _ cvar_checked t -> order
```

**Uniform stages, not perp-only typing (resolves review #1's "to_order tightens for perps only" blocker).** `instrument` is a plain non-GADT sum (`Option | Future | Binary`, instrument.ml:89-93) — perp-ness is a runtime field value, not a type-level index, so `to_order` **cannot** branch its required marker on whether the carried signal is a perp without a GADT redesign (which would be its own ADR, far larger than this scope). We therefore drop the "tightens for perps only" framing entirely: **every instrument threads the two new stages**, and non-perps pass through as no-ops (`mark = None` / `perp = None` still stamp the marker). The honest consequence — equities, dated futures, and binaries are affected: they each thread two extra no-op stages everywhere the single ladder runs (including the call site in `trader.ml`). Phase B's plumbing therefore includes **updating `trader.ml`'s single ladder call** to insert the two stages, with non-perp instruments getting `None` arguments. This is the only thing actually expressible in the current type system, and it keeps the ladder one code path.

**Gate logic:**

- **FundingCostEdge:** `net_edge_cents = gross_edge_cents − expected_funding_cents − 2×taker_fee_cents − slippage_cents`, where `gross_edge_cents`/`hold_hours` come from the new signal-lane fields (§3) and `expected_funding_cents = funding_pnl_cents` over `hold_hours` using the **exchange-published `funding_rate_8h`** (longs pay when funding > 0). `REJECT if net_edge_cents ≤ hurdle_cents`. If `edge_cents = None` on a perp signal → REJECT (fail-closed). `funding_apr` (from the payload, Python-computed) is logged for operator visibility.
- **LiqDistance:** liquidation price is taken **primary from `mark.estimated_liq_cents`** (Deribit's exchange-provided value, which already reflects the account's margin mode and the position's actual leverage); `perp_math.liq_price_{linear,inverse}_cents` is used **only as a cross-check / fallback** when the exchange value is absent, and then with `lev = effective_leverage` (notional ÷ posted margin) — never the instrument's structural max leverage. `d = liq_distance_pct ~mark_cents ~liq_cents`. Buffer is volatility-scaled: `X = max(X_floor, k × realized_vol_daily)`, `X_floor ≈ 0.15`, `k ≈ 3.5`. `REJECT if d < X`. Fires well before Deribit's 12.5%-step partial liquidation.

**Cross / portfolio margin (resolves review #2's isolated-vs-cross major).** The per-position formula assumes isolated margin. We do **not** ship it as a hard gate under an unverified margin assumption: the account's `margin_mode` is parsed from the position/account response and carried on `perpetual_mark_data`. **If `margin_mode ∈ {cross, portfolio}`**, the formula path is the wrong model (a single-position liq price is not well-defined) — in that case **`estimated_liq_cents` from Deribit is mandatory** (it reflects the account's actual margin mode), and if it is absent the gate **fails closed (REJECT)** rather than computing an isolated-margin number. Determining the live margin mode is a **Phase B precondition**, not a deferred open question; the formula fallback is only used when mode is confirmed isolated.

**Deferred to a later phase (not in this scope):** CrowdedFunding and BasisRisk gates need OI-trend and basis-zscore inputs that lean more on Python's cross-sectional view; ship the two hard-safety gates first.

### 5. serve-kernel JSON-RPC (ADR-007)

Expose one **pure, stateless** method on the `sibyl-dx serve` kernel (`src/sibyl/ocaml/kernel.py::DxKernel` is the Python caller):

- `perp.liq_assess` — params `{instrument, settlement, mark_cents, index_cents, entry_cents, effective_leverage, mm_base, size_increment, taker_fee_rate, is_long, funding_8h, hold_hours, realized_vol_daily}` → result `{liq_cents, bankruptcy_cents, liq_distance_pct, mm_rate, expected_funding_cents, funding_apr, would_pass_liq_gate, would_pass_funding_gate}`.

Note `effective_leverage` (per-position), not max leverage. No persistence — every input arrives in the request; the handler is a thin wrapper over `perp_math.ml`. This satisfies ADR-007's pure-handler requirement.

## Safety & correctness

- **Primary = exchange, fallback = formula.** Both gates prefer Deribit's published `estimated_liquidation_price` and `funding_rate` over the `perp_math` closed forms. `perp_math` exists for cross-check, golden tests, and the isolated-margin fallback only.
- **Fail-closed.** Both gates follow ADR-005 §5 / the existing `gated.ml` convention. The gate returns `REJECT` (never pass-through) when: `perp.settlement = Inverse` and `contract_usd = None`; `perpetual_mark_data` is missing/stale for an instrument that *is* a perp; `index_cents = 0` (the funding-math guard returns `None`); a perp signal has `edge_cents = None`; or `margin_mode ∈ {cross,portfolio}` and `estimated_liq_cents` is absent. Pass-through is permitted **only** when the instrument is provably not a perp (`perp = None` from the parser). Staleness uses the existing freshness pattern from `data_quality_gate.ml`.
- **Mark, never last.** Every gate keys off `mark_price_cents`; `last_price` (the only price `deribit_client.ml:375-386` currently caches, and the only thing `deribit_price.ml`'s mutable BTC/ETH spot cache holds) is forbidden in gate inputs by construction — `perpetual_mark_data` has no `last_price` field, `perp_math` takes `mark_cents`/`index_cents` **only as explicit arguments** and never falls back to `Deribit_price.spot_cents`, and a unit test asserts the gate inputs are never sourced from the last-price cache. This encodes the anti-manipulation requirement (a wick on Deribit's own book cannot trip a liquidation gate).
- **Linear/inverse branch is total.** `perp_settlement` is a closed variant; `perp_math` matches both arms exhaustively (compile-time check). A linear formula applied to inverse `BTC-PERPETUAL` is unrepresentable.
- **Determinism & parity tests.**
  - `ocaml/test/test_perp_math.ml` — golden-value tests: funding (Deribit dead-band at exactly **±0.0005**, BTC cap vs ETH cap, interest-term inclusion), linear *and* inverse liq price via the corrected divisor / `(1±mmr)L/(L±1)` forms, bankruptcy price, distance. **Independent golden vectors** come from Deribit's published `estimated_liquidation_price` for a real open position (parsed in Phase B) — *not* from a Python mirror of the same formula, so a shared algebra error cannot produce false confidence.
  - **Cross-language parity:** a Python NumPy twin of `perp_math` (mirroring `policy_inference.py` ↔ OCaml `Nn_inference` in `src/sibyl/trading/hedging/`) asserts liq prices in cents on a shared fixture grid. The exact rounding op is **pinned on both sides** (OCaml conservative ceil-long/floor-short via `Float.round_up`/`Float.round_down`; the NumPy twin uses `np.ceil`/`np.floor` to match, not `int()`), and the parity grid includes **adversarial fixture points exactly on .5-cent boundaries** to catch the truncation/rounding class of off-by-one.
  - **Gate-skip test:** extend `ocaml/test/test_gated.ml` with a compile-fail negative test proving **no instrument** can reach `to_order` without `funding_checked` + `liq_checked` in the stack (mirroring the existing greeks-block compile-fail test).
- **Soak before live.** New gates ship in **observe** mode first (log the would-reject decision, do not block) on `sibyl-paper-crypto.service` — consistent with the `TradeApprovalGate` `observe` posture — then flip to enforcing after a soak shows no false rejects on healthy positions. **FundingCostEdge stays in observe until open-question #6 (double-counting) is resolved** — treated as a blocker on *enforcement*, not on shipping.
- **ADL is acknowledged but not gated.** Post-Oct-2025 ADL is a live tail; ADL-rank polling needs a Deribit API surface the client does not yet call. We log a `(* TODO ADL *)` and treat it as a Phase-C dependency; the LiqDistance buffer is the first-order mitigation.

### Key formulas (canonical, as implemented — corrected)

```
premium_rate    = (mark - index) / index                    (8h rate; index=0 => fail-closed)
funding_8h      = max(0.0005, premium) + min(-0.0005, premium) + interest_8h
                = 0                       if |premium| ≤ 0.0005   (TRUE ±0.05% dead-band)
                = clamp(·, ∓cap)          per-underlying cap
funding_payment = funding_8h × USD_notional × (Δt_sec / 28800)   (longs pay if >0)
funding_APR     = funding_8h × 3 × 365      (Python-owned; OCaml logs only)

mark_price      = index + EMA_30s(fair − index)              (consumed, not recomputed)

mmr_eff         = mm_base + size_increment × |pos_coin| + taker_fee
liq_long  (lin) = entry × (1 − 1/L) / (1 − mmr_eff)         (EXACT divisor form)
liq_short (lin) = entry × (1 + 1/L) / (1 + mmr_eff)
liq_long  (inv) = entry × (1 + mmr_eff) × L / (L + 1)       (CORRECTED coin-margined)
liq_short (inv) = entry × (1 − mmr_eff) × L / (L − 1)
   where L = EFFECTIVE leverage (notional / posted margin), not max leverage;
   PRIMARY source = Deribit estimated_liquidation_price, formula = fallback
bankruptcy_long = entry × (1 − 1/L)        (mmr=0, fee=0)
liq_distance    = |mark − liq| / mark
gate X          = max(0.15, 3.5 × realized_vol_daily)        (reject if distance < X)
net_edge        = gross_edge − funding_cost − 2·taker_fee − slippage   (reject if ≤ hurdle)
```

## Phasing

- **Phase A — types + pure math + parity (≈ 4-6 days; NOT a trivial offline change).** Add `perp_settlement`/`margin_spec`/`funding_model`/`perp_spec` to `instrument.ml` and `perp : perp_spec option [@yojson.option] [@default None]` to `future_spec`; populate from `deribit.ml` parser with the VERIFY-LIVE coefficient table; `perp_math.ml` + `test_perp_math.ml` + the Python NumPy parity twin in CI. **Blast radius is mechanical but large:** OCaml records have no default field values, so every `future_spec` literal must add `perp = None` — verified ~40+ construction sites across `ocaml/lib` (alpaca.ml, deribit.ml, cme.ml, vol_arb.ml, butterfly_strategy.ml, data_loader.ml, main.ml) and ~35 test files. The `[@yojson.option] [@default None]` attributes keep already-persisted `future_spec` JSON (positions.json / checkpoints) parsing without the new key (back-compat verified against the `position_entry.asset_class` precedent). No live-trading behavior change, but it is a whole-tree edit + a wire-shape change, not "free."
- **Phase B — data plumbing + observe-mode gates (≈ 4-6 days).** **Extend** the existing `subscribe_ticker` handler in `deribit_client.ml` to parse `mark_price`/`index_price`/`current_funding`/`open_interest` (it is already subscribed — no new subscription); extend the position parse (250-277) for `estimated_liquidation_price`, `effective_leverage`, and `margin_mode`; **confirm the account's live margin mode (precondition)**; add `perpetual_mark_data` to `message.ml`/`bridge.ml` + the `edge_cents`/`hold_hours` signal-lane fields + the Python writer fallback; add `funding_checked`/`liq_checked` stages to `gated.ml` in **observe** mode and update `trader.ml`'s single ladder call to thread them (non-perps with `None`); re-type `cvar`/`to_order` inputs per §4; extend `test_gated.ml` with the compile-fail negative test; add the `perp.liq_assess` kernel method. Soak on paper-crypto.
- **Phase C — enforce + extend (≈ 2-4 days + soak).** Flip gates to enforcing after observe-mode soak is clean **and open-question #6 is resolved**; wire ADL-rank polling into a CrowdedFunding/ADL gate; add BasisRisk for delta-neutral carry books. Natural ADR boundary if perps move toward live capital.
- **Phase D — dated-futures basis & roll (out of scope here; named for completeness).** Cost-of-carry fair value, roll yield, calendar-spread fair value, legging/POV execution for `Future {expiry = Fixed _}`. Separate scoping round.

## Risks / open questions

1. **Live MM coefficients.** `mm_base`/`size_increment` are the documented *structure* with placeholder values; Deribit's spec pages 403 to scrapers and tune per instrument/tier. **Open:** read from a periodically-refreshed config, or scrape via an authenticated session? Until resolved, over-estimate MM (wider liq buffer). *Mitigant:* the gate prefers Deribit's `estimated_liquidation_price`, so coefficient error only affects the fallback path.
2. **Where does liq/mark/leverage truly come from?** Primary is OCaml-native via the existing Deribit ticker + position parse; IPC payload is fallback. **Open:** confirm Deribit's position response returns `estimated_liquidation_price`, `effective_leverage`, and `margin_mode` for our account type (cross vs isolated changes everything — see #5, now a Phase-B precondition).
3. **`hold_hours` for the funding gate.** Resolved in §3: a `hold_hours` field is added to the perp signal lane (per-strategy default when the strategy does not set one). Listed in Phase B plumbing. **Residual open:** what default is least-wrong for crypto strategies that genuinely don't plan a horizon — a wrong horizon mis-sizes the funding subtraction (observe mode will surface this).
4. **Inverse-perp convexity vs linear hedges.** A linear basis hedge against an inverse perp is itself imperfect (PnL convex in 1/P). Out of scope; flagged for a future BasisRisk gate.
5. **Cross-mode margin — now a Phase-B precondition, not a deferral.** Liq formulas assume isolated margin; cross/portfolio margin makes a single-position liq price ill-defined. Per §4, if the account runs cross/portfolio the formula fallback is disabled and Deribit's `estimated_liquidation_price` is mandatory (gate fails closed without it). Determining the live mode gates Phase B. *Rebuttal to "wrong-model risk dressed as an open question":* this is the correct resolution — we refuse to compute an isolated-margin number under cross margin rather than ship a wrong model.
6. **Avoiding double-counting funding — blocker on FundingCostEdge *enforcement*.** Python's `funding_annualized_basis` may already nudge the *model* edge; OCaml's FundingCostEdge subtracts realized funding from the *order* edge. If `gross_edge_cents` is already funding-inclusive, the gate would double-penalize carry trades — exactly the funding-harvest strategy where this matters. **Resolution gate:** before flipping FundingCostEdge to enforcing, confirm against the live signal definition whether `gross_edge_cents` nets funding; if it does, the gate subtracts only the *delta* between modeled and realized funding, not the full cost. Held in observe mode until resolved (§Safety). *Rebuttal to "ships enforcing":* it explicitly does not — observe-first plus this resolution gate.
7. **`funding_apr` duplication — resolved, not silently kept.** Per the boundary rule, OCaml does **not** recompute `rate*3*365`; `funding_apr` is Python-populated on the payload and OCaml logs it only. The single annualization formula stays in `extractor.py`. (Rebuttal-as-resolution to review #1's duplication finding.)

## Dependencies

- **OCaml libraries:** none new. `perp_math.ml` is pure arithmetic (stdlib `Float`/`int_of_float`); IPC uses the existing JSON layer; the Deribit data comes from **extending the already-subscribed** `subscribe_ticker` handler + the existing position parse — no new subscription, no new auth. Build path unchanged (`cd ocaml && eval $(opam env) && dune build && dune test`).
- **Python:** no new deps. The `perpetual_mark_data` writer reuses `derivatives_fetcher.py`'s existing OKX/Bybit funding feed for the fallback lane; the NumPy parity twin uses stdlib + numpy (already a core dep).
- **Exchange:** Deribit `estimated_liquidation_price` + margin-mode + effective-leverage from the position response (returned, currently unparsed) and `mark_price`/`index_price`/`current_funding`/`open_interest` from the **already-subscribed** `ticker.{INST}.100ms` channel (returned for perps, currently only `last_price` is read). No new auth — the existing `deribit_client.ml` connection covers it.
