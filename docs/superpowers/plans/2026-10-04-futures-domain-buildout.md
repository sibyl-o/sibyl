# Futures domain build-out plan (2026-10-04)

**Status:** PLAN, not started. The operator decided (2026-10-04) that futures counts as sibyl's 8th domain. This plan is the build-out order. Nothing here is on the weather RSI critical path: start after the G2 rest-cell fix and #2473 land, and after weather look-1 for anything that touches shared execution code.

**Evidence base:** a read-only survey on 2026-10-04 at 04:51–04:56Z (origin/main `f7269d0d5`; gmk HEAD `c55021fbe`; gmk's futures paths are identical to origin/main). File:line references are at `f7269d0d5`.

## Where futures stands

- **The plugin is a router, not a model.**
  - `domains/futures/model.py:20-35` is a constant 0.5 placeholder (confidence 0).
  - `parser.py:93-96` routes `{ROOT}{month}{YY}` for 35 roots.
  - Signals come straight from rule-based overlays: `trading/futures/tsmom_strategy.py` and the MOP signal. Their `model_prob = 0.5 + min(.49, |ret|)` (`tsmom_strategy.py:427-436`) is synthetic: a return magnitude, not a probability.
- **ADR-003 (Accepted 2026-05-02)** sets 4 paper phases, each behind a 4-week paper gate:
  1. ES/MES beta hedge + TSMOM;
  2. CME crypto basis (MBT/MET; `trading/basis/`);
  3. VIX carry;
  4. Treasuries.
  - Phase 5 (FX, commodities, SPAN margin, OCaml execution) is deferred, and perps are a conditional "Phase 2b".
  - Its `FuturesAllocator` does not exist.
  - Verification (c) expects ES `multiplier_cents == 5000`, but `futures_specs.json` has `multiplier` 50 with `point_value_cents` 5000, so that check fails as written.
- **What runs on gmk:**
  - `sibyl-paper-futures` and `sibyl-paper-futures-commodity` (user scope, `--exchange ibkr`, paper). Prices are yfinance `=F` continuous parquets (`sibyl-futures-continuous`: 35 roots built daily).
  - `sibyl-basis-harvest` runs hourly (8 quotes a run, every action `skip`: `carry_below_buffer`; 0 fills).
- **Measurement:**
  - The per-prediction ledger excludes futures BY CONSTRUCTION (`live_trader.py:190`, `_LEDGER_DOMAINS`), so `alpha_event_ledger` has 0 futures rows.
  - Strategy PSR series exist in `model_performance_series`: `futures_paper_book:sim` (PSR 0.99999999, n=77), `futures_tsmom_mop:sim` (0.170, n=63) and `basis_harvest_paper_book:sim` (0.0217, n=54).
  - Not in `LIVE_GATE_DOMAINS` or the retrain loop. It IS in the doctor, the scoreboard `STRATEGY_DOMAINS`, `FuturesTournament` (PSR) and measurement health.
- **The registry has no futures models.** There is no trained artifact and no training code: TSMOM and MOP are rules.

## Defects found by the survey (the running paper books are wrong today)

| # | Defect | Evidence | Effect |
|---|---|---|---|
| D1 | **BUY orders never fill.** `CostModel.adjusted_price` caps a BUY at `max_price_cents`, default 99 (`execution/trade_executor.py:100`); no `CostModel` defines it. | Journal: `paper_place: buy 1@99¢ on MESZ26 (mid=777650…)` → resting. 30 days: index book 30 of 32 placements rested; commodity book 140 of 140 rested, 0 fills. | Only SELLs trade, so every book is a short-only artifact. |
| D2 | **Expired contracts are priced and held.** Config `contract_ids` are all Jun/Jul-2026. `FuturesPriceFeed` re-prices expired M26 ids at TODAY's front-month price, and no live roll exists (`RollScheduler` is used only in `walk_forward_live.py:938`). | Held: VXN26, VXQ26 and VXU26 (index); NGN26 short 10 and 6EZ26 short 3 (commodity). "record_settlement called on DIRECTIONAL position" 116 times in 30 days. | Marks on expired contracts are fiction; nothing settles at the exchange's final settlement price. |
| D3 | **Wrong payoff model.** `_make_futures_settler` (`cli/factory.py:6862`) settles at expiry as a BINARY favorable/unfavorable result. VX ledger rows carry `multiplier=1` (the spec says 1000), and the paper client values real-dollar positions without the multiplier (`paper_client.py:925-928`). Fills at the 50¢ placeholder. | All 17 futures `paper_ledger_events` are VX with multiplier 1; 6 of 12 fills are at 50¢; settlements are at 100/0. | P&L is not futures P&L. The ADR-031 class: we score a different event than the venue settles. |
| D4 | **The near-1.0 PSR is an artifact** of D2/D3 (daily returns ≈1e-5; 30 frozen and 9 null marks of 108). | `futures_daily_equity.jsonl` | Any reading of `futures_paper_book:sim` is VOID until D2/D3 are fixed. |
| D5 | **Daily MTM never books.** `sibyl-mtm-settle` raised `AttributeError: 'PaperMarketClient' object has no attribute 'connect'` in 4 of 4 runs (09-29→10-02), logged "no-op", and the unit reported `Result=success`. | 0 `mtm` ledger events. | Silent fail-open: no mark-to-market, and the unit looks healthy. |
| D6 | **Margin fails open.** `enable_margin_gate` defaults to False (`config/schema.py:97`) and no config sets it. `MarginManager.requirement` returns ZERO margin for an unknown root, or for every root if the file is missing (`margin_manager.py:143-149,192-200`). `futures_margins.json` covers 20 of 35 roots; ZC/ZS (traded) and YM/MYM/HO/RB/BZ/PA/PL/ZW/ZL/ZM/6A/6C/6S are missing. The paper client books futures on a cash basis (`paper_client.py:530-537`). | | Leverage is invisible to the risk ladder. |
| D7 | **Kill switches:** #2374 (the daily reset misses futures-commodity) and #2385 (trip paths never cancel resting orders). | open issues | |

## Phases

### Phase 0: make the paper books true (correctness; small PRs, one dev)
1. **D1:** the price cap applies ONLY to binary 1–99¢ instruments; futures (real-dollar) are exempt.
   - Pin that binary behaviour is byte-identical, because weather and crypto paper books use the same `CostModel`.
   - Red-first: a futures BUY at the touch FILLS.
2. **D5:** `mtm-settle` uses the paper client's real interface. Any exception exits non-zero, so the unit fails visibly. Test it by driving `main()`.
3. **D2 (live roll and expiry):**
   - wire `RollScheduler` into the live books;
   - refuse to price a contract past its last trade date;
   - settle an expired position at the exchange's final settlement price (a reality-contact source: CME settlement, or the parquet settle with its provenance stamped);
   - migrate the stranded VX/NG/6E positions with a reversible quarantine plus restatement, as weather's #2358 did.
4. **D3 (linear payoff):**
   - futures P&L = (exit − entry) × `point_value_cents` × qty;
   - no binary settler for futures;
   - fix the VX multiplier rows and the 50¢ placeholder fills (restate, never edit history in place);
   - reconcile ADR-003 verification (c) with `futures_specs.json` (`multiplier` vs `point_value_cents`).
5. **D6 (margin fails closed):**
   - `MarginManager` REFUSES an unknown leveraged root (no zero-margin default);
   - complete `futures_margins.json` for every traded root, with an `as_of` and a staleness check;
   - enable the gate in both futures configs;
   - book futures on margin, not cash.
6. **D4:** mark `futures_paper_book:sim` and `futures_tsmom_mop:sim` VOID through the D2/D3 cutover; the series restart at the fix.
7. **D7:** add futures-commodity to the daily kill-switch reset (#2374). #2385 is fleet-wide and tracked there.

**Exit test:** for 2 weeks, each book's P&L reconciles to an independent recomputation from settlement prices × multipliers (the R3 analogue for futures). Marks have no frozen or null days, and no expired contract is held.

### Phase 1: measure it honestly (ADR-021 / ADR-031)
- Futures are scored as STRATEGY P&L series (PSR/DSR with honest marks), not as per-prediction ledger rows: the TSMOM `model_prob` is not a probability. Record that as a decision (an ADR-021 note), and either keep futures out of `_LEDGER_DOMAINS` or fix `model_prob` before letting it in.
- **Reality contact (ADR-031):** a daily assertion that our marks and settlements equal the exchange's published settlement for each held contract. Until it exists, the scorecard and doctor say futures is NOT INSTRUMENTED.
- **Controls:**
  - ES/MES beta and TSMOM against buy-and-hold and 1/N;
  - basis against the pre-registered `carry ≥ DTB3+150bps`;
  - pre-registered gates in the ADR-023 sleeve style;
  - the global DSR `n_trials` counter (trial 12 `futures_tsmom_mop` is already registered).
- `FuturesTournament` (PSR) runs on the honest series only after the Phase 0 cutover.

### Phase 2: the ADR-003 roadmap, now on true books
- Phase 2, the basis harvest, keeps running (measurement only; `carry_below_buffer` is the honest answer today).
- Phase 3 is VIX carry; Phase 4 is Treasuries. Each needs its 4-week paper gate on Phase-1 measurement.
- `FuturesAllocator`: build it or strike it from ADR-003 (`PortfolioOrchestrator` may already cover it).

### Phase 3 (conditional): Kalshi perps as the perp leg (ADR-003 "Phase 2b")
- The account IS enabled for Kalshi perps (verified 2026-10-02).
- Funding carry was marginal on 4 months of history: BTC ≈ +7.7%/yr and 163 of 364 prints positive; ETH negative.
- It needs a separate adapter: `PerpetualMarketClient` (`markets/base.py:556-566`) has no implementer, and Kalshi perps use $0.0001 ticks, bid/ask, signed fractional positions, their own hosts, the `/trade-api/ws/v2/margin` WS and Ed25519 signing.
- **Gate:** re-run the funding falsifier on ≥60 more days. Proceed only if net carry ≥ DTB3+150bps, and only after Phase 0's margin fail-closed (D6).

## Sequencing and constraints
- Do Phase 0 after the weather G2 fix (due before 2026-10-12 06:45Z) and #2473.
- D1 and D3 touch `execution/trade_executor.py` and the paper client, which the weather books share. Pin weather/crypto behaviour byte-identical, and deploy outside the quiet windows (12:30–17:00Z daily; Sun 20:00 – Mon 04:30 EDT). Prefer after weather look-1 (~10-31) for anything not provably weather-neutral.
- One dev for Phase 0 (about 6 small PRs, each red-first, panelled, mutation-swept). Phase 1 follows; Phases 2-3 are operator-gated.
- Umbrella issue: **#2479**. It lists D1–D7 until each gets its own PR.
