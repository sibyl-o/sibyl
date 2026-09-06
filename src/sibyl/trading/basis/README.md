# basis_harvest — US-legal CME cash-and-carry paper track

Paper-only CME cash-and-carry basis harvest: long spot BTC/ETH on Kraken, short paired CME
micro futures (MBT/MET) quoted from the IBKR paper gateway — wired into the ADR-021
measurement rails from day one, with a pre-registered evidence bar and no operator rescue path.

## Component Table

| File | Purpose |
|------|---------|
| `config.py` | `BasisHarvestConfig` + `ContractSpec` frozen dataclasses; `load_basis_config()` loads and validates the TOML, refusing to return a config with zero/negative fees (fail-closed). All pre-registered thresholds live here — changing a value is a spec amendment. |
| `math.py` | Pure basis/carry arithmetic: `annualized_basis_bps()` (calendar-365, matching the funding-harvest APY convention) and `net_carry_bps()` (amortized round-trip costs + financing drag). No I/O; no floats for money. |
| `brr.py` | CF Benchmarks Bitcoin Reference Rate (BRR / ETHUSD_RTI) fetcher and validator. `fetch_brr()` scrapes the `__NEXT_DATA__` JSON block from cfbenchmarks.com (no API key). `validate_brr()` is the fail-closed guard: a stale or insane BRR blocks entries and never falls back to spot price. |
| `margin.py` | Collateral-blindness margin model: `im_fraction()` (vol-scaled IM = max(floor, k·σ_daily·√5)), `apply_vm_sweep()` (daily cash debit/credit), `stressed_headroom_cents()` (usable cash minus 2× stressed IM, respecting transfer-lag locks). All integer cents, RHAFZ rounding. |
| `planner.py` | Pure cash-and-carry planner: given a market snapshot, emits one `BasisOrder` per root (OPEN/HOLD/CLOSE/ROLL/SKIP). Two-pass: held roots first (dd_flatten → margin_utilization_breach → no_quote_data → brr_gate_closed → no_sigma_data → roll window → basis_inverted → carry_below_tbill → HOLD), then unheld roots (dd_stop_entries → BRR → sigma → BRR-tracking (per-root contemporaneous print-time; unmeasurable ⇒ root closed `brr_tracking_unmeasurable`) → OI → degenerate_quote → carry threshold → sizing). Zero I/O; `as_of` injected. |
| `fills.py` | Paper fill engine: `fill_pair()` converts a `BasisOrder` into a `PairedFill` with per-component integer-cent `LedgerLine` records (futures_fill, spot_fill, futures_fee, spot_fee, slippage_futures, slippage_spot). Adverse-side fills throughout; futures marked-not-paid (VM carries P&L); shadow leg-risk series. |
| `ibkr_data.py` | IBKR delayed-quote adapter: `fetch_quotes()` connects to the IBKR paper gateway, forces `reqMarketDataType(3)` (Phase-0 finding: real-time mode returns NaN + Error 354), enumerates MBT/MET expiries, and returns `RawFuturesQuote` records. NaN bid/ask dropped; NaN close kept (orchestrator fails closed on MTM). OI `None` when feed lacks tick-86 data. |
| `ledger.py` | Isolated paper sleeve: `BasisLedger` owns cash, `MarginState`, open positions, NAV history, and settled round-trip log — all in a dedicated `paper_trading_state` row keyed `state_id="basis_harvest"`. `apply_fill()`, `mark_to_market()` (fail-closed on any missing settlement mark), and VM sweep + interest accrual. `RoundTrip` carries the capture-ratio record. |
| `orchestrator.py` | Fail-closed cycle runner: `run_once()` wires all components into one hourly cycle (halt gate → gather → plan → execute → DD flatten/halt → measure → starvation tripwire → skip-streak dead-man). Pushes `persist_strategy_series_point` as `basis_harvest_paper_book:sim` daily. Per-index BRR staleness (`_brr_max_age_s`: RR 36 h; `*_RTI` two-tier — WARN past `rti_max_age_s`, skip `rti_stale` past `rti_max_age_hard_s`); consecutive ERROR-class-skip counter persisted in the ledger (closure-class skips hold, healthy cycles reset — `_EXPECTED_SKIP_REASONS`) → CLI exit 2 at `deadman_error_skip_threshold` (journal marker `BASIS_HARVEST_DEADMAN`). |
| `coinbase_series.py` | Measurement-only Coinbase CFTC perp-style funding series. Polls the public keyless endpoint, filters to CFTC-regulated CDE products (BIP-/EIP- suffixed), appends append-only `FundingRow` records to `data/coinbase_funding/YYYY-MM-DD.jsonl`. No execution path exists. |

## Architecture / Data-Flow

The cycle runs hourly as a systemd oneshot (`sibyl-basis-harvest.timer` → `sibyl-basis-harvest.service`).

```
IBKR paper gateway (port 4002)
  │  reqMarketDataType(3)          ← Phase-0: real-time returns NaN + Error 354
  │  MBT + MET futures quotes       ← up to 4 expiries per root, delayed ≈15 min
  ▼
ibkr_data.fetch_quotes()
  │  RawFuturesQuote list           ← NaN bid/ask dropped; NaN close kept
  │
  ▼  [quote_ts − 15 min]
Kraken LOB capture parquet         ← read_latest_book() — zero new network
  │  book accepted within kraken_match_tolerance_s + 900s of (quote_ts − 15 min)
  │
  ▼
brr.fetch_brr() + validate_brr()   ← stale (BRR >36 h; ETHUSD_RTI two-tier: WARN >1 h,
  │                                   skip "rti_stale" >3 h) or insane (>2 % vs spot) → skip cycle
  │
  ▼
MacroFetcher → FRED DTB3           ← max age 7 d; missing → skip cycle
  │
  ▼
planner.plan_basis_orders()        ← pure; zero I/O; as_of injected
  │  Gate order (entry):
  │    dd_stop_entries (7 %) → BRR gate (20 bps) → sigma present
  │    → OI floor → carry ≥ DTB3+150bps → sizing (stress-safe IM)
  │
  ▼
fills.fill_pair()                  ← adverse-side; per-line fee booking
  │  futures: marked-not-paid (VM carries P&L)
  │  spot: cash out at ask + half-spread slip
  │
  ▼
ledger.apply_fill()                ← isolated sleeve; RHAFZ cents; atomic write
  │
  ▼
ledger.mark_to_market()            ← fail-closed: any NaN settlement mark → skip MTM
  │  VM sweep + modeled interest accrual
  │  MtmReport → max_dd_pct (evidence bar) + current_dd_pct (planner gates)
  │
  ▼  [once per UTC day]
persist_strategy_series_point()    ← basis_harvest_paper_book:sim; PSR vs DTB3
  │  honesty gates: n<30 → no row; NULL headline → no row
  │
  ▼
model_performance_series (PG SoT)

DD breach (observed-DAILY; amended 2026-07-04):
  7 % → stop new entries + webhook alert
  10 % → flatten all positions + halt (kill-switch latch) + critical webhook

Margin-utilization breach:
  stressed IM (2×) + VM > usable cash → planner flattens the held root
  (full flatten — conservative superset of the spec's "partial unwind")

Starvation tripwire:
  no successful cycle for 24 h → warning webhook; open positions HOLD (never auto-flatten)
  (an orphaned expired position also withholds "success" so starvation escalates)

Skip-streak dead-man (2026-08-06→10 silent-outage guard):
  ERROR-class skip (parse/API/schema failures, stale 24/7 sources) → durable counter +1
  EXPECTED skip (frozen allowlist: no_futures_quotes / stale_futures_quotes — the CME
    Fri-5pm→Sun-6pm-ET weekend + daily-pause shapes) → counter HELD (no false weekend page)
  healthy cycle (skipped_reason None, economic HOLD/SKIP included) → counter resets
  ≥ deadman_error_skip_threshold (3) → journal "BASIS_HARVEST_DEADMAN streak=N reason=…"
  + CLI exit 2 (house convention: 2 = detected, 1 = broken; the failed oneshot IS the
  alert — the unit-liveness incident pipeline picks it up; no SuccessExitStatus=)

Coinbase measurement leg (separate timer):
  sibyl-coinbase-funding.timer → coinbase_series.poll_and_append()
  → data/coinbase_funding/YYYY-MM-DD.jsonl (append-only; gaps stay gaps)
```

## Pre-registered Parameters

All thresholds below are **locked at spec approval (2026-07-03)**. Changing a value is a spec amendment, not a config tweak. Source: `global-constraints.md` + `BasisHarvestConfig`.

| Parameter | Value | Meaning |
|-----------|-------|---------|
| Entry buffer | 150 bps over DTB3 | Minimum net annualized carry to open a position |
| BRR tracking gate | 20 bps (measurement amended 2026-08-14, #1805/#1806) | RR-type indices (MBT/BRR): deviation = \|Kraken mid **at the print's own timestamp** − print\| / BRR — book matched via `lob_store.read_book_at` within ±`brr_print_match_tolerance_s`; the original live-mid-vs-stale-print form measured drift-since-print, not dislocation (failed 65/77 healthy cycles; measured deviations 22.0–145.1 bps, median 56.6 — zero observations ≤ 20 bps). MET/ETHUSD_RTI keeps the live-mid comparison (real-time reference — already contemporaneous). No book coverage at the print ⇒ `brr_tracking_unmeasurable`: that root fails closed, the cycle proceeds |
| BRR print match tolerance | ± 120 s (`brr_print_match_tolerance_s`) | Dedicated knob (NOT `kraken_match_tolerance_s`) so a live-quote-matching retune can never silently redefine the gate's measurement window; ±120 s is a REGISTERED accepted risk (capture polls ~15 s; realized \|book−print\| offset + deviation recorded per cycle) |
| Kraken taker fee | 26 bps | Spot round-trip = 2 × 26 = 52 bps (taker assumed) |
| Futures slippage | ≥ 1 tick/side (MBT 50 ¢/ct, MET 3 ¢/ct) | Pre-registered floor; verified against live CME spec |
| Initial margin | max(25 %, 4 · σ_daily · √5) | Vol-scaled; k=4.0, floor=0.25 per `BasisHarvestConfig` |
| Margin stress | × 2 | Entry sizing checks IM at stress multiplier from day 0 |
| Debit spread | 150 bps over DTB3 | Margin-loan rate when sleeve cash goes negative |
| Transfer lag | 24 h | Modeled settlement delay: CLOSE spot-sale proceeds locked (excluded from usable margin) before VM availability |
| DD stop-entries | 7 % observed-daily | No new OPEN actions above this drawdown tier |
| DD flatten + halt | 10 % observed-daily | Flatten all positions + latch kill-switch halt |
| Roll window | 2 calendar days before last-trade date | The near contract must be rolled or closed inside this window |
| Futures quote max age | 25 min (1 500 s) | Delayed CME feed; orchestrator drops quotes older than this vs `now` (all-stale → `stale_futures_quotes` skip) |
| Kraken match tolerance | ± 120 s | Book accepted within `kraken_match_tolerance_s + 900s` of (quote_ts − 15 min) |
| BRR max age | 36 h (RR-type) | Once-daily 4 pm-London print (BRR); older publications block entry via `validate_brr()` |
| RTI max age (two-tier) | soft 1 h WARN / hard 3 h SKIP (guard amendment 2026-08) | `*_RTI` indices (ETHUSD_RTI) tick in real time — 36 h staleness is meaningless there. The soft budget is PROVISIONAL (`__NEXT_DATA__` cache lag unmeasured; WARN lines carry the observed ages); only `rti_max_age_hard_s` fail-closes the cycle (reason `rti_stale`) so a mis-guessed soft budget can't couple the BTC leg to the ETH page |
| DTB3 max age | 7 d | Older T-bill values fail the cycle (skip, no fills) |
| Dead-man threshold | 3 consecutive ERROR-class skip cycles (guard amendment 2026-08) | error-class `skipped_reason` increments a durable counter; closure-class skips (`no_futures_quotes`/`stale_futures_quotes` — CME weekend) HOLD it; healthy cycles reset it; at the threshold the CLI exits 2 → the failed oneshot alerts via the unit-liveness pipeline |

## Evidence Bar

The track must satisfy **all** of the following over **≥ 180 days AND ≥ 4 settled round-trips**
(BTC and ETH round-trips count separately):

1. Realized carry capture ≥ **65 %** (BRR-anchored, cost- and roll-inclusive per §3.5 of the spec).
2. **PSR ≥ 0.90** vs the DTB3 benchmark on **n ≥ 60** daily `model_performance_series` observations; DSR ≥ 0.
3. Max sleeve-aggregate observed-DAILY drawdown < **10 %** (amended 2026-07-04; with the 7 % tier never escalating to flatten more than once).
4. Zero silent-zero-fee days (any day with fees = 0 is a data-quality failure of the whole window).

**Kill (immediately, mid-window):** net yield below T-bill for two consecutive expiry cycles, or the
10 % flatten tier trips twice. A missed bar at window end deprecates the track.

**No operator rescue.** The evidence bar is fail-closed: missing it does not trigger a redesign
review — it retires the track. Promotion beyond paper requires explicit `/promote_from_shadow`-class sign-off (ADR-005).

## Operational Gotchas

**Delayed CME data on the IBKR paper account.** The paper gateway has no real-time CME subscription.
`reqMarketDataType(1)` (real-time) returns NaN for bid/ask with Error 354. The adapter forces
`reqMarketDataType(3)` (delayed, ≈ 15 min behind live) immediately on connect. All quotes carry
`quote_ts` = the wall-clock read time, so the Kraken spot leg is matched to `quote_ts − 15 min`,
not to `now`.

**Tick-86 (futuresOpenInterest) may be absent.** The delayed feed often does not populate
`futuresOpenInterest`. The adapter returns `open_interest = None` in that case. The planner's OI
floor gate treats `None` as "gate inert" (`min_open_interest = 0` in the default config), so
a missing OI field never blocks entry — it just disables the OI floor.

**Futures are marked, not paid.** At fill time, `futures_fill.amount_cents = 0`. The P&L on
the futures leg reaches sleeve cash exclusively through daily variation-margin sweeps
(`ledger.mark_to_market → apply_vm_sweep`). Applying a fill AND a VM sweep for the same
futures move would double-count; the fills module prevents this by design.

**Spot leg is synthetic.** There is no Kraken broker integration. The spot leg is modeled from
the Kraken top-of-book LOB capture parquet (populated by `sibyl-lob-capture.service`). The LOB
capture runs on the same host; if that service is down, the orchestrator fails closed on the
missing Kraken book (no fills, cycle skipped).

**Bybit predecessor — US geo-blocked.** The prior funding-harvest strategy used Bybit perp
funding. Bybit is US geo-blocked; its gmk-side LOB capture unit
(`sibyl-lob-capture-bybit.service`) and the `sibyl-funding-arb.service` runner were retired
(unit file git-removed) as part of this replacement track. The live LOB successor is
`sibyl-lob-capture-kraken.service`. See `deploy/SYSTEM_UNITS_TRIAGE.md`.

**Delayed-feed staleness.** Every futures quote carries a wall-clock `quote_ts`; the
orchestrator drops any quote older than `futures_quote_max_age_s` (1 500 s) vs `now`. A held
root that loses all its quotes this way simply HOLDs `no_quote_data`; if every quote is stale
the whole cycle skips with `stale_futures_quotes`.

**Orphaned expired position.** A held position whose expiry is past the cycle `as_of` that the
planner could not roll/close (e.g. IBKR delisted the contract → no settlement quote) is
flagged in the run report's `orphaned_roots`, pages a **critical** webhook, and the cycle is
**not** counted successful — so the 24 h starvation tripwire escalates on a stuck leg rather
than the frozen NAV going unnoticed. (Force-settle-at-BRR on expiry is deferred; see the
spec Amendments.)

## Amendments & deferrals

- **DD sampling observed-hourly → observed-DAILY** (pre-registration amendment, final review
  2026-07-04): hourly NAV marks would corrupt the daily interest day-count and the delayed
  CME feed makes intra-day marks noisy; the hourly timer is for input freshness + starvation
  detection, not sampling.
- **Margin-breach exit = full flatten** (conservative superset of the spec's §3.4 partial
  unwind).
- **BRR tracking gate measurement amended 2026-08-14 (#1805, PRs #1806/#1809; threshold +
  intent unchanged; zero trades to date so no realized measurement affected):** RR-type
  comparison moved to contemporaneous print-time measurement (see Pre-registered Parameters).
  Gate check moved per-quote → per-root (behavior-equivalent; skip reasons unchanged — a
  gate-blocked roll still closes `roll_window_no_qualifying_expiry`). Missing historical book
  coverage at the print is the §3.2 carve-out: per-root `brr_tracking_unmeasurable`, NOT a
  live-cycle input failure — the cycle proceeds. `validate_brr`'s 2 % sanity band used the LIVE
  mid until the 2026-09-01 amendment (#1939): RR-type now compares against the same
  contemporaneous print-time mid as the tracking gate; RTI-type keeps the live mid (see the
  spec's Amendments). Per-root diagnostics (realized \|book−print\| offset + deviation)
  ride the cycle report — `report["brr_tracking"]`, key always present — because INFO log
  lines never reach journald (#1809).
- **Deferred (honest gaps):** depth penalty beyond top-of-book; shadow leg-risk series wiring
  (`shadow_spot_next_cents` is never passed → the field stays 0); `brr_tracking_cost` expiry
  settlement (positions force-exit at the roll window instead of cash-settling to BRR at
  expiry); §3.7 non-first-class Coinbase fields (recoverable from `raw_exchange_json`);
  Section-1256 tax analytics.

**BRR stale-data edge case.** The cfbenchmarks.com `__NEXT_DATA__` block can serve a
pre-rendered stale value that is wildly off spot (observed ≈ 108 k vs ≈ 62 k live during
Phase-0 probe, a 75 % deviation). `validate_brr()` rejects values exceeding a ±2 % sanity
band vs the contemporaneous print-time Kraken mid for RR-type (live mid for RTI-type; #1939
— before that, vs current spot, which false-tripped on normal drift). A stale BRR never
falls back to spot price (fail-closed).

**Separate clientId.** `ibkr_data` uses `clientId = 83` to avoid colliding with the main
`IBKRClient` (which uses `clientId = 1`). If another process takes 83, the connect will fail
cleanly (the adapter raises rather than proceeding).

**No shared contract registry.** The `FuturesContractRegistry` / `RollScheduler` used by the
TSMOM overlay deliberately excludes MBT/MET (fractional point values break `multiplier_cents`
int semantics). This package carries its own minimal contract handling. Do **not** add MBT/MET
to `configs/futures_specs.json`.

## See also

- Spec: `docs/superpowers/specs/2026-07-03-basis-harvest-design.md`
- SDD plan: `.superpowers/sdd/` (tasks 1–13)
- ADR-021 (measurement-first flywheel): `docs/adr/021-measurement-first-flywheel.md`
- Funding-harvest predecessor: `src/sibyl/trading/funding_harvest.py` (pure-planner pattern this package mirrors)
- LOB capture (Kraken spot data): `src/sibyl/domains/crypto/data/lob_store.py`
- Strategy-PnL series: `src/sibyl/monitoring/scoreboard.py` → `persist_strategy_series_point`
