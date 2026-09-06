# basis_harvest — US-legal CME cash-and-carry paper track (design)

**Date:** 2026-07-03 · **Status:** approved (user + 6/7 expert panel, GO-WITH-CHANGES applied)
**Replaces:** the retired Bybit funding-harvest track (US geo-blocked venue, rec-only actuation gap, zero measurement — see `deploy/SYSTEM_UNITS_TRIAGE.md`).

## 1. Purpose and constraints

A paper-only crypto basis-harvest strategy on US-legal venues, wired into the ADR-021
measurement rails from day one. Executable leg: CME cash-and-carry — synthetic long spot
BTC/ETH + short CME micro futures (MBT/MET) quoted from the IBKR paper gateway. Parallel
measurement-only leg: a Coinbase CFTC-regulated derivatives funding/basis series, accrued
for a possible future perp-funding strategy.

Hard constraints (inherited, non-negotiable):

- **Paper only.** No real-money path exists in this design. Promotion beyond paper is
  operator-gated (`/promote_from_shadow`-class sign-off), never autonomous.
- **Measurement-first (ADR-021).** Falsifiable per-strategy series, fail-closed honesty
  gates, pre-registered evidence bar with no-rescue kill conditions.
- **Costs never silently zero.** Every cost component is a separate integer-cent ledger
  line; a missing fee schedule fails closed (no trading).
- **Money in integer cents**, deterministic rounding (half-away-from-zero), including
  interest accrual (floor/ceiling rules fixed at implementation, applied consistently).

## 2. Architecture: standalone sleeve (panel-unanimous)

Pure planner + timer-driven orchestrator with an **isolated $100k paper sleeve** in its
own ledger namespace (`basis_harvest`) inside PG `paper_trading_state`. No coupling to
the production futures overlay or the shared paper ledger — sleeve NAV is the measurement
unit and cannot be contaminated by other strategies.

The v1 design emits **no advisory signal** outside the sleeve namespace (panel: a "dark"
flag is not an architectural barrier; contamination risk pre-gate). Portfolio-orchestrator
integration is future work that begins only after the evidence bar clears.

Instruments: BTC (MBT = 0.1 BTC) and MET (= 0.1 ETH), **integer contract counts**, spot
leg matched 1:1 in 0.1-coin increments. Budget split: equal halves of the sleeve per
asset; a leg that cannot deploy (no qualifying basis) leaves its half in modeled T-bills.

## 3. Components

### 3.1 `src/sibyl/trading/basis_harvest.py` — pure planner

Mirrors the `funding_harvest.py` pure-planner pattern (dataclasses in, orders out, zero I/O).

- **Basis computation (executable, not proxy):** entry basis = IBKR futures **bid** vs
  Kraken spot **ask** (the tradeable spread), annualized to expiry over the CME calendar.
  Per listed expiry, compute **net annualized carry** = gross basis − amortized round-trip
  costs (both legs' fees + spread + slippage + roll if applicable) − margin financing drag.
  The planner selects the expiry maximizing net annualized carry (longer holds amortize
  the ~0.52% spot round-trip; monthly cadence burns the edge — panel arithmetic).
- **Entry rule (pre-registered):** net annualized carry ≥ T-bill (FRED `DTB3`) + **150 bps**.
- **BRR tracking-error gate:** no entry while the Kraken-vs-reference deviation exceeds
  **20 bps** of BRR (Kraken runs rich vs BRR; entering on a phantom Kraken-specific
  dislocation is the corruption mode the panel flagged). BRR EOD is public (no license for
  daily values). *Measurement amended 2026-08-14 (see Amendments): the deviation is
  |Kraken mid **at the print's own timestamp** − print| for RR-type indices — the original
  live-mid-vs-stale-print form measured drift-since-print, not dislocation.*
- **Exit rules:** basis inversion (gross < 0), net carry-to-exit below T-bill (accounting
  for the cost of crossing spreads to unwind), margin-utilization breach (§3.4), or
  drawdown tier (§3.6). All exits priced adverse-side with full costs.
- **Sizing:** dynamic function of price, current modeled IM, and buffers (§3.4) — never a
  static contract count. Whole contracts only; spot leg matched exactly.

### 3.2 `src/sibyl/trading/basis_orchestrator.py` — cycle runner

Hourly systemd timer (`sibyl-basis-harvest.timer` → oneshot service). Each cycle:

1. Fetch: IBKR paper-gateway MBT/MET quotes (all listed expiries), Kraken spot top-of-book
   (from the live LOB capture parquet — zero new network), FRED DTB3, last EOD BRR/ETHUSD_RTI,
   CME calendar.
2. **Fail-closed on any missing input** — no quote, no BRR, no T-bill, no fee schedule,
   no margin schedule ⇒ no fills, no MTM point, cycle recorded as `skipped(reason)`.
   Staleness: both IBKR quotes and Kraken book rejected beyond **60 s**.
   *Carve-out (amended 2026-08-14, see Amendments): missing HISTORICAL book coverage at
   a BRR print's timestamp is not a live-cycle input failure — it fails only that root
   closed (`brr_tracking_unmeasurable`, no orders for the root); the cycle proceeds.*
3. Plan (3.1) → paper fills (3.3) → ledger write → MTM + measurement point (3.5/3.6).

A cycle is **successful** iff inputs were fresh and the ledger/MTM write committed.
Starvation tripwire: no successful cycle for 24 h ⇒ webhook alert; open positions HOLD
(flatten decisions escalate to the operator — never auto-flatten on data loss).

### 3.3 Fill and cost model (honest-paper)

- **Adverse-side fills:** short futures at bid, buy spot at ask; unwinds cross the spread
  the other way. Plus **≥1 tick slippage per side** (≈$0.50/contract MBT, ≈$0.025/contract
  MET — verified against the live CME spec at implementation and pinned in config), plus a
  depth penalty if size exceeds visible top-of-book.
- **Fees as separate integer-cent lines:** IBKR commission + CME exchange + NFA per
  contract-side (config: `fees.mbt_per_side_cents`, fail-closed if unset); Kraken taker
  0.26% on spot notional (taker assumed; maker is a future refinement, not v1).
- **Leg risk:** the paired executor is atomic in paper (both fill or neither). Because
  that atomicity is a paper fiction, each paired fill also records a **shadow non-atomic
  estimate** (spot re-priced at +1 poll-interval quote) into a `leg_risk` series — evidence
  for any future promotion discussion, costless now.
- **Settlement honesty:** at expiry the futures leg cash-settles to BRR; the spot leg
  unwinds on Kraken. The realized Kraken-vs-BRR delta at that moment is booked as an
  explicit ledger cost line (`brr_tracking_cost`), not absorbed into the basis.

### 3.4 Margin model (the panel's "collateral blindness" fix)

IBKR does not see spot as collateral; the sleeve must survive the cross-venue trap:

- **Initial margin:** vol-scaled, not static — IM = max(broker floor, k·σ_daily·√horizon
  · notional) calibrated to CME's public margin history; config floor starts at 25% of
  notional (panel: 12–15% over-levers 2–4×).
- **Daily variation-margin sweep:** futures MTM loss debits sleeve cash daily. Cash < 0
  accrues at a **margin-loan debit rate** (config, default T-bill + 150 bps), not merely
  foregone interest.
- **Margin-hike stress:** each cycle also evaluates IM at 2× current model; if stressed
  IM + VM exceeds available cash, the planner emits a **partial unwind** to restore
  headroom (forced-deleveraging is modeled, not assumed away).
- **Transfer lag:** cash freed by selling spot becomes usable for VM after a 24 h modeled
  lag (cross-venue settlement realism).
- Idle cash earns modeled T-bill interest (honest in both directions), integer-cent rounding.

### 3.5 Accounting

- **Daily MTM:** futures at the CME daily settlement price (4 p.m. ET; from IBKR), spot at
  Kraken mark; margin balances and accrued interest as of the cycle. The drawdown series is
  pre-registered as **max observed-DAILY drawdown** (amended 2026-07-04 — see Amendments;
  the hourly timer exists for input freshness + starvation detection, not NAV sampling).
- **Per-round-trip realized carry capture** (dimensionally consistent):
  `capture = realized net annualized yield ÷ entry gross annualized basis (BRR-anchored)`,
  **inclusive of roll costs**. Roll costs additionally tracked as their own series.

### 3.6 Measurement and risk wiring

- Daily `persist_strategy_series_point` → `model_performance_series` as
  `basis_harvest…:sim` (PSR path, n-floor and honesty gates as shipped in #1179/#1185).
- Kill-switch registration `basis_harvest`, tiered on sleeve-aggregate observed-DAILY DD
  (amended 2026-07-04 — see Amendments):
  **7 % ⇒ stop new entries + alert; 10 % ⇒ flatten + halt** (basis widening is transient;
  5 % single-tier was a false-kill risk — panel).
- Tax realism (Section 1256 60/40 vs ordinary) reported in post-trade analytics only.

### 3.7 Coinbase measurement-only leg

- **Phase-0 probe from gmk first** (no build before connectivity + product verification):
  identify the actual CFTC-regulated US product (perp-style vs dated futures), its public
  data surface, and rate limits. The probe result is recorded in the spec's follow-up notes.
- Poller (timer, measurement-only, read-only) appending an immutable series per interval:
  mark/index price, funding raw + annualized, interval, next-funding-time, predicted vs
  realized funding, OI, volume, contract-spec fields (tick, margin, leverage, notional),
  `raw_exchange_json` blob, schema version, survivorship flag. Gaps recorded, never
  interpolated. **No execution path exists.**

## 4. Pre-registered evidence bar (fail-closed; no operator rescue)

Keep/expand only if **all** hold at window end — **≥180 days AND ≥4 settled round-trips**
(BTC and ETH round-trips count separately):

1. Realized carry capture ≥ **65 %** (BRR-anchored, cost- and roll-inclusive, per §3.5).
2. **PSR ≥ 0.90** vs the DTB3 benchmark on **n ≥ 60** daily observations; DSR ≥ 0.
3. Max sleeve-aggregate observed-DAILY drawdown < **10 %** (amended 2026-07-04 — see
   Amendments; with the 7 % tier never escalating to flatten more than once).
4. Zero silent-zero-fee days (any ⇒ data-quality failure of the whole window).

Kill (immediately, mid-window): net yield below T-bill for two consecutive expiry cycles,
or the 10 % flatten tier trips twice. A missed bar at window end deprecates the track.

## 5. Phase-0 gates (before any strategy code runs on gmk)

1. IBKR paper gateway serves MBT + MET quotes for ≥2 listed expiries (probe from gmk).
2. EOD BRR/ETHUSD_RTI values fetchable from CME's public page (probe + parser fixture).
3. Coinbase derivatives public data reachable from gmk (§3.7).
4. FRED DTB3 fetch path (existing MacroDataProvider) returns a fresh value.

Any gate failing ⇒ stop, report, redesign the affected leg. (Lesson: the Bybit LOB unit
shipped before anyone curled the endpoint from production.)

## 6. Testing

- Planner: pure unit tests — contango entry, backwardation refusal, inversion exit,
  expiry selection under fee amortization, BRR-gate refusal, sizing under margin stress,
  partial-unwind emission, integer-cent invariants.
- Fill/cost model: adverse-side determinism, per-line fee booking, fail-closed on unset
  fees, staleness rejection.
- Margin model: VM sweep sequences (rally scenario), debit-rate accrual, 2× IM stress
  forcing partial unwind, transfer-lag accounting.
- Orchestrator: skipped-cycle bookkeeping, starvation tripwire, successful-cycle definition.
- Series writer: schema + honesty-gate tests (mirror existing #1179 test patterns).
- Live-verify on gmk against the real IBKR paper gateway before enabling the timer.

## 7. Cleanup (rides the same PR series)

Retire `sibyl-funding-arb` (5-min failure loop) + Bybit funding units on gmk and in
`deploy/`; mark the track retired in `SYSTEM_UNITS_TRIAGE.md`; fix the CLAUDE.md
derivatives-fetcher row (OKX primary, not "Binance Futures"); delete the dead
`_fetch_alt_rates` duck-typing (the old runner is superseded).

## 8. Out of scope (v1)

Real-money anything; maker-fee spot execution; portfolio-orchestrator integration;
Coinbase execution; options overlays on the basis position; cross-exchange spot venue
selection.

## Amendments

**2026-09-01 (panel F13 adjudicated 2026-09-01; code #1939 operator-merged 2026-09-01
22:30 EDT; this spec entry recorded and signed by the operator's merge of #2085 — the
"separate amendment" the #1805 scope-note (2) reserved; carry gate still never-passed,
zero trades to date, so no realized measurement is affected):** `validate_brr`'s 2 %
sanity band's REFERENCE is amended, and the check gains one conditional path — it is
skipped when no contemporaneous book exists (below); the band value (0.02) and the
check's intent (catch bad prints — unit/parse errors — before a cycle consumes them) are
unchanged. As registered after #1805, the sanity check deliberately compared the
once-daily 4pm-London BRR print against the LIVE Kraken mid; in practice that measured
|market drift since the print| in kind as the pre-#1805 tracking gate did (the same |drift
since print| measurement error, at a looser threshold), and it false-tripped on normal
moves (4 skips in 114 cycles since 2026-08-18, `brr_sanity`, all drift-shaped, none a bad
print) — the OPS #2954 trip line read `streak=10 reason=brr_sanity`, where `streak` is the
dead-man's consecutive error-class-skip count (it accrues every error-class reason, not
only `brr_sanity`) and `reason` names the skip that tripped it, feeding the skip-streak
dead-man with measurement artifacts. Amended reference: for RR-type indices (MBT/BRR) the
sanity comparand is the SAME contemporaneous print-time mid the tracking gate uses — one
`read_book_at` call per RR root per cycle serves both, so the two gates can never disagree
about what spot was. RTI-type (MET) keeps the live mid, which is already contemporaneous.
For RR-type only: no book within ±`brr_print_match_tolerance_s` of the print ⇒
`validate_brr` SKIPS the sanity check (not a `brr_sanity` trip; staleness still enforced).
On its own that skip would be fail-open; it is fail-closed at the root level because the
SAME missing-book condition marks that root `brr_tracking_unmeasurable` (no order for that
root; the cycle proceeds). The coupling is pinned by
`tests/unit/trading/basis/test_orchestrator.py::TestContemporaneousTrackingGate::test_no_print_book_couples_sanity_skip_with_tracking_unmeasurable`;
the unit-level skip by
`tests/unit/trading/basis/test_brr.py::TestValidate::test_none_spot_skips_sanity_but_still_checks_staleness`.
RTI-type never takes this path (live quote-matched mid, no `read_book_at`). A positive
control is likewise pinned: with a contemporaneous book present, a 75 %-deviant print
still trips `brr_sanity` — the gate keeps its teeth against the defect class it was
registered for
(`tests/unit/trading/basis/test_orchestrator.py::TestContemporaneousTrackingGate::test_brr_sanity_still_trips_against_contemporaneous_print_book`).
For RR roots the 20 bps tracking band now dominates the 2 % sanity band on the same
quantity; the sanity check is retained for independent skip-reason attribution
(`brr_sanity` vs tracking) and as defence in depth should the tracking threshold ever be
re-amended. ERRATUM annotation: the 4 historical `brr_sanity` skips (2026-08-18 →
2026-08-29) are reclassified as measurement-artifact false trips of the pre-amendment
reference; they are annotated, not scrubbed, and remain in the cycle record. Completeness
of that set is asserted for 2026-08-18 → 2026-08-29 as counted at adjudication; the
pre-amendment comparand kept running until #1939 deployed on 2026-09-01 22:30 EDT — the
surviving gmk journal (from 2026-08-31 17:10 EDT) shows no further `brr_sanity` trip in
that tail, and the 2026-08-30 → 2026-08-31 17:10 slice predates journal retention and is
not independently verifiable. Adjudicated by a unanimous 7-leg external panel (F13,
2026-09-01; raw record:
`.claude/handoff/_archive/2026-08-31/fleet_panel_F8_prmerge_raw.md` §Panel F13, plus the
2026-09-06 re-review posted on #2085): the defect was the comparand, not the band; the
rejected alternative — widening the band to 20 % against the live mid (PR #1910) — was
declined because it leaves the wrong reference in place and reduces the integrity check to
catching only catastrophes.

**2026-08-14 (operator-approved, #1805 — evidence window not yet accruing; zero trades to
date so no realized measurement is affected):** the MBT BRR tracking gate's MEASUREMENT is
amended; its threshold (20 bps) and intent ("no entry on a phantom Kraken-specific
dislocation vs the settlement reference") are unchanged. As pre-registered, the gate
compared the LIVE Kraken mid to the last published EOD BRR — a once-daily 4pm-London print
up to ~27 h stale — so it measured |market drift since the print|, not venue dislocation:
over the sleeve's entire healthy life it failed 65/77 cycles (deviations 22.0–145.1 bps,
median 56.6, zero observations ≤ 20 bps), and the measure is anti-correlated with the
harvest regime (rich-basis regimes are high-vol regimes where |drift| ≤ 0.2 % over up to
27 h is nearly impossible), so it would deadlock MBT exactly when the carry gate finally
passed. Amended measurement: the deviation is computed CONTEMPORANEOUSLY — the BRR print
vs the captured Kraken book NEAREST the print's own timestamp within
±`brr_print_match_tolerance_s` (**120 s**, a dedicated knob so a retune of live quote
matching can never silently redefine this window; `lob_store.read_book_at` — the plain
`read_latest_book` bounds only the lower side and would silently return the live book).
The ±120 s window is a REGISTERED accepted risk: BTC can move ≥ 20 bps inside it, but the
capture polls ~15 s so the realized offset is normally one poll interval; the per-cycle
journal line records the realized |book−print| offset and deviation, and any tightening
is a future amendment made on that measured distribution. MET is unaffected in substance:
its ETHUSD_RTI reference is real-time (freshness enforced upstream by the two-tier
`rti_stale` budget), so its existing live-mid comparison is already contemporaneous and
is retained. No book coverage at the print's timestamp ⇒ `brr_tracking_unmeasurable`,
fail-closed for that root only — this is the §3.2 carve-out: a historical-coverage gap is
not a live-input failure, the cycle proceeds, and no order is emitted for the root.
Scope notes recorded for hygiene: (1) the gate check moves from per-quote to per-root —
behavior-equivalent by construction, because every quote of a root carries the SAME
orchestrator-matched spot book, so the per-quote filter was always root-uniform; skip
reasons are unchanged (a gate-blocked roll still closes as
`roll_window_no_qualifying_expiry`, exactly as pre-amendment, and the new unmeasurable
state maps onto the same pre-registered roll-window disposition — the near contract must
be dealt with regardless). (2) `validate_brr`'s 2 % sanity band deliberately still uses
the LIVE mid — it is a coarse live-integrity check against unit errors, not the tracking
gate, and changing it would be a separate amendment. The rejected alternative —
re-anchoring MBT to the real-time BRTI — was declined because it silently changes the
gate's reference away from the settlement index. The carry gate is deliberately NOT
amended: its never-trade record to date is the pre-registered null answering honestly
(the trade under-earns T-bills at executable costs in the current regime).

**2026-07-04 (pre-deployment, window not yet accruing):** DD sampling amended
observed-hourly → observed-daily — hourly NAV marks would corrupt the daily interest
day-count and the delayed CME feed makes intra-day marks noisy; the hourly timer exists
for input freshness + starvation detection. Margin-breach exit implemented as full flatten
(conservative superset of the partial unwind).

**Deferrals recorded at final review (2026-07-04)** — intentionally NOT built in v1, each
honest about the gap:

- **Depth penalty beyond top-of-book** — the fill model charges ≥1 tick slippage but does
  not walk the book past the visible top-of-book level; large sizes are under-penalized.
- **Shadow leg-risk series wiring** — `fills.fill_pair` computes a non-atomic shadow
  estimate only when `shadow_spot_next_cents` is supplied; the orchestrator never passes it,
  so the `leg_risk` shadow field stays 0 (the machinery exists, the +1-poll quote is not
  wired through yet).
- **`brr_tracking_cost` expiry settlement** — the spec's §3.3 Kraken-vs-BRR settlement cost
  line is not booked: positions force-exit at the roll window rather than cash-settling to
  BRR at expiry, so the terminal BRR-tracking delta is never realized.
- **§3.7 non-first-class Coinbase fields** — several contract-spec fields are recoverable
  from the stored `raw_exchange_json` blob but are not promoted to first-class columns.
- **Section-1256 tax analytics** — the 60/40 tax treatment is documented as post-trade
  reporting only; no analytics module computes it.
