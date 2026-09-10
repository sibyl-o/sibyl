# Sibyl Futures Expansion — Plan

## Context

Sibyl currently runs 7 prediction-market / equities domains plus an OCaml-DX options engine. ADR-002 (2026-04-18) explicitly pivoted production *away* from short-horizon retail derivatives, citing 50–300 bp round-trip microstructure costs in retail options. That pivot was correct *for retail options* but is too broad — CME-cleared futures fill at 0.5–1 bp round-trip and have no dealer-internalization pathology. The user has indicated significant progress since ADR-002 and authorized a strategic pivot to add professional-grade futures trading as an additional layer over the existing Festina v7 equity book.

**Intended outcome:** A four-quarter, phased build from current state to multi-venue, multi-asset-class futures (equity index, crypto, VIX, rates, eventually FX + commodities), with paper-trading gates between every phase and a clean separation between Festina (long-only equity book, untouched) and a new futures-overlay layer.

**Three load-bearing decisions already made (via /loop clarifying questions):**

1. **Multiplier bug is a standalone hotfix shipped before Phase 0.** `Position.unrealized_pnl_cents()` at `src/sibyl/markets/base.py:183-199` has zero multiplier awareness — a 5-point ES move returns 500¢ instead of 25,000¢ (50× underestimate). This must be fixed before any code path can populate a non-1 multiplier.
2. **Crypto: CME-first, Bybit-follow-up.** Phase 2 uses CME MBT/MET via existing IBKR connector + Kraken spot for cash-and-carry basis. Phase 2b adds a `BybitMarketClient` adapter contingent on Phase 2 results.
3. **ADR-003 drafted in Phase 0.** Formally amends ADR-002 to clarify "no retail options" ≠ "no futures."

---

## Strategic position (ADR-003 sketch)

**Title:** Futures as overlay layer; ADR-002 amendment for derivatives microstructure clarification

**Decision:**
- ADR-002's prohibition on retail derivatives applies *specifically to options* (50–300 bp retail round-trip cost).
- Futures (CME / CBOT / ICE / COMEX / NYMEX, all centrally cleared, lit-book) are *categorically different* (0.5–1 bp round-trip on ES, 2–5 bp on Treasuries) and are explicitly permitted as an overlay layer.
- Festina v7 production routing remains untouched — futures get a parallel allocator (`FuturesAllocator`) and a top-level `PortfolioOrchestrator` composes the two.
- Revisit triggers: futures sleeve realized Sharpe < 0.4 over 2 quarters, or single-contract microstructure cost > 5 bp.

---

## Architecture (10 abstractions, dependency-ordered)

The structural spec is the same regardless of phasing. Build order is a topological sort:

**Level 0 (no deps):** `Instrument` discriminated union (`SpotInstrument | EquityInstrument | OptionInstrument | FutureInstrument | PerpInstrument | BinaryInstrument`) mirroring `ocaml/lib/contract/instrument.ml`; `MarginRequirement` + `MtmEvent` dataclasses; `instrument_schema.json` shared with OCaml.

**Level 1:** `FuturesContractRegistry` (CME/CBOT/ICE specs from `configs/futures_specs.json`); `Position.instrument` field + `markets/pnl.py` dispatcher; `MarketClient` Protocol mixins (`LeveragedMarketClient`, `FuturesMarketClient`, `PerpetualMarketClient` — all `runtime_checkable` per PEP 544); Alembic 013 (instrument upgrade); IPC schema version bump.

**Level 2:** `MarginManager` (initial/maintenance/portfolio offset); `MarkToMarketEvent` peer of `SettlementEvent` on `PgEventBus`; `RollScheduler`; IBKR/Bybit clients declare Protocol conformance.

**Level 3:** `MarkToMarketSettler`; `RiskManager` wires `MarginManager` as Layer 2.6 (between existing VPIN at 2.5 and `LiquidityGate` at 3); `LiveTrader` refactored to `clients: dict[str, MarketClient]` with backwards-compat shim accepting `client=`; `BacktestMtmDriver` + `BacktestMarginEnforcer`.

**Level 4:** `FuturesAllocator` (signed weights, vol-targeted, per-family caps); `PortfolioOrchestrator` (composes Festina + futures with fixed equity_share / futures_share); Alembic 018.

**Level 5:** First futures domain plugin + strategy + `cli/factory.py` wiring.

**Critical correctness invariants:**
- `instrument=None` triggers legacy P&L path verbatim — 7 existing domains byte-identical.
- `MarketClient` Protocols use structural typing — existing 7 clients need zero changes.
- All new fields on `Order`/`Position`/`Contract` are optional with safe defaults.
- All Alembic migrations are additive (no column drops, no enum rewrites).

---

## Phase 0 — Multiplier safety + ADR-003 + futures registry seed (1.5 weeks)

**Hotfix (separate PR, ships first):** Multiplier-aware `Position.unrealized_pnl_cents()`. Add optional `multiplier: int = 1`, `tick_size_cents: int = 1`, `point_value_cents: int = 100`, `mark_price_cents: int = 0` to `Position` and `Contract`. Default values preserve all existing 7-domain behavior. Property test in `tests/unit/markets/test_pnl_multiplier.py` parameterized over (entry, mark, multiplier, expected_pnl) with golden values for ES/MES/ZN/6E/MBT.

**Phase 0 proper:**
- ADR-003 at `docs/adr/003-futures-overlay-layer.md` — argument + amendment + revisit triggers.
- `Instrument` variants at `src/sibyl/markets/instruments.py` (NEW).
- `FuturesContractRegistry` at `src/sibyl/markets/futures_registry.py` (NEW).
- `configs/futures_specs.json` seed: ES, NQ, RTY, MES, MNQ, M2K, ZB, ZN, ZF, ZT, CL, NG, GC, SI, HG, 6E, 6J, 6B, VX, VXM (~20 contracts).
- `configs/instrument_schema.json` (shared with OCaml; version 2).
- `src/sibyl/ipc/schema_versions.py` (NEW) + bump in `ocaml/lib/ipc/schema_versions.ml`.
- Alembic 013 (instruments table, additive `instrument_id` + `mark_price_cents` on positions).

**Promotion gate:** All 18,222 unit + 391 integration tests green; new parity test green; ADR-003 reviewed.

**Blast radius:** Low (additive). Risk: a `Position(...)` constructor that forgets new optional fields → mitigated by grep audit of ~12 sites and `dataclasses.replace()` use.

---

## Phase 1 — Equity-index futures (ES + MES) on IBKR, beta-overlay (4–5 weeks)

**Goal:** End-to-end paper-tradeable single-asset-class pipeline. Two strategies:
1. `EquityIndexBetaHedge` — pure overlay; computes net equity beta from Festina equity book, shorts MES to neutralize. End-of-day cadence.
2. `TSMOMEquityIndex` — Moskowitz-Ooi-Pedersen 12-month time-series momentum, monthly rebalance, vol-targeted via `volatility_tracker.vol_target_leverage()`.

**New files:**
- `src/sibyl/markets/roll_scheduler.py` — `RollScheduler` + `RollSignal`; policy "5 days before FND, after RTH close, TWAP 30 min."
- `src/sibyl/markets/continuous_series.py` — back-adjusted / ratio-adjusted / unadjusted continuous prices (Carver, *Systematic Trading*, ch. 16).
- `src/sibyl/risk/margin_manager.py` — `MarginManager` + `MarginSnapshot` + `MarginConfig` (warning 50%, soft block 70%, kill 85%).
- `src/sibyl/risk/margin_gate.py` — Layer 2.6 of risk hierarchy (slots between existing VPIN at 2.5 and LiquidityGate at 3).
- `src/sibyl/trading/futures/equity_index_beta_hedge.py`.
- `src/sibyl/trading/futures/tsmom_strategy.py` — generic, takes a list of futures roots; reused in Phases 3/4/5.
- `src/sibyl/learning/mtm_settler.py` + `MarkToMarketEvent` extension to `learning/settlement_bus.py`.
- `src/sibyl/backtesting/futures_drivers.py` — `BacktestMtmDriver`, `BacktestMarginEnforcer`, `BacktestRollDriver` (gated by `enable_futures_pipeline: bool = False`).

**Modified:**
- `src/sibyl/execution/live_trader.py` — refactor to `clients: dict[str, MarketClient]`; backwards-compat shim for `client=` callers; wire `MarginGate`; emit MTM events at Globex close per-contract from registry.
- `src/sibyl/risk/risk_manager.py` — extend chain with MarginGate as Layer 2.6 (read existing chain at `_check_signal_unlocked` starting line 335).
- `src/sibyl/markets/market_router.py` — route ES/MES contract IDs to IBKR futures path.
- `src/sibyl/exchanges/ibkr/client.py` — populate `multiplier` + `point_value_cents` on Position construction; declare `FuturesMarketClient` Protocol conformance via `get_settlement_price` + `get_active_contracts`.
- `src/sibyl/cli/factory.py` — register futures plugin + IBKR-futures trader factory.

**Reused as-is:** IBKR `futures_contract()` builder at `exchanges/ibkr/schemas.py:122-135`; `VolatilityTracker.vol_target_leverage()`; `HRPAllocator`; FRED data via `MacroDataProvider`; existing 6-layer risk chain (Phase 1 adds Layer 2.6); `TradingStrategy.on_market_data` ABC contract; `cost_model.PropagatorCostModel` (with per-product config).

**Promotion gate:**
- 4 weeks IBKR paper trading at MES size only (not ES — small notional).
- Daily MTM matches IBKR statement to within $2 per day per contract.
- Beta-overlay residual portfolio beta < 0.1 over rolling 20-day window.
- Zero margin-gate violations; zero multi-day position desyncs vs IBKR.
- Backtest IC of TSMOM signal vs realized 1m forward return ≥ 0.04 (2010–2025 walk-forward).

---

## Phase 2 — CME crypto basis (MBT/MET vs Kraken/Coinbase spot) (3 weeks)

**Goal:** Cash-and-carry on already-wired CME MBT/MET; quantify whether basis APY reproduces Bybit funding-rate alpha. **Pre-Phase-2 spike (1 day):** pull 2 years of CME MBT settle data + Bybit funding history; compute realized cash-and-carry APY. Go/no-go gate on whether Phase 2 ships in this form.

**Strategy:** `CashAndCarryStrategy` — long spot BTC, short MBT front-month; entry at >5% APY annualized basis, scale-out <2%, exit <0.5% or 7 days to FND.

**New files:**
- `src/sibyl/trading/futures/cash_and_carry.py` — paired-leg strategy, structural copy of `VRPHarvestStrategy` pattern but emits two signals tagged with shared `pair_id`.
- `src/sibyl/execution/paired_executor.py` — atomic paired execution; reuse Festina `idempotency_key()` at `trading/festina/executor.py:249`.
- `src/sibyl/trading/futures/basis_calculator.py` — annualized basis = (futures_mid − spot_mid) / spot_mid × (365 / dte).
- `tests/integration/test_basis_paired_execution.py`.
- `docs/decisions/004-crypto-futures-venue.md` — captures spike result.

**Modified:** `domains/crypto/plugin.py` (register basis strategy); `cli/factory.py`.

**Reused:** IBKR `futures_contract()`, Kraken spot client, Phase 1 `MarginManager` + `RollScheduler` + `FuturesContractRegistry`.

**Promotion gate:** 3 weeks paper, observed annualized basis capture within 1 vol-pt of headline; paired-leg-failure rate < 0.5%; margin utilization < 50% peak.

---

## Phase 2b — Bybit perpetual swaps as MarketClient (3 weeks, conditional)

**Conditional on:** Operator confirms non-US-domiciled entity / VPN access acceptable; OR Phase 2 spike shows CME basis APY < 4% (insufficient).

**Goal:** Promote `src/sibyl/exchanges/bybit/` standalone client to a real `MarketClient` ABC implementation declaring `PerpetualMarketClient` Protocol conformance. Adds funding-rate harvest as a true alpha source.

**New files:**
- `src/sibyl/exchanges/bybit/market_client.py` — `BybitMarketClient(MarketClient)` wrapping existing standalone client.
- `src/sibyl/exchanges/bybit/funding_fetcher.py` — historical + realtime funding rate caching.
- `src/sibyl/trading/futures/funding_harvest.py` — funding-rate carry strategy.

**Modified:** existing standalone `bybit/client.py` (add `MarketClient` adapter); `cli/factory.py`.

**Promotion gate:** 3 weeks paper; realized funding capture within 10% of advertised rate net fees; multi-venue (IBKR + Bybit) reconciliation clean for 2 weeks.

---

## Phase 3 — VIX futures + vol carry term-structure (3 weeks)

**Goal:** Term-structure VRP harvest. Existing `VRPHarvestStrategy` at `src/sibyl/trading/vrp_harvest.py` already understands `update_term_structure(vix, vix3m)` (line 204) but routes to SPY puts. Phase 3 routes to VX/VXM futures directly.

**Strategy:** Short front-month VX when VIX/VIX3M < 0.95 (steep contango), flat or long when > 1.0. References: Johnson 2017 *JFQA*, Cheng-Wu, Quantpedia "Exploiting Term Structure of VIX Futures." Edge: structural sellers of vol insurance create persistent term-structure premium. Killer: Volmageddon-style tail (Feb 2018) — mitigated by VIX panic gate.

**New files:**
- `src/sibyl/trading/futures/vix_term_carry.py`.
- `src/sibyl/domains/equities/vix_data_fetcher.py` — VX continuous + term structure (CBOE delayed via FRED, or IBKR market data).
- `src/sibyl/risk/vix_panic_gate.py` — extends KillSwitch; auto-flatten short-vol when VIX > 35 OR backwardation > 5%.

**Modified:** `vrp_harvest.py` adds `delegate_to_term_carry: bool` flag so existing VRP logic hands off to Phase 3 instead of trading SPY puts.

**Reused:** entire VRP machinery (vol percentile, IVTS gate, GARCH gate, regime gating at lines 269-281), MacroDataProvider VIX series, VolatilityTracker, KillSwitch, MarginGate, RollScheduler.

**Promotion gate:** 3 weeks paper; realized strategy Sharpe ≥ 1.0 in steep-contango sample; Feb-2018 scenario replay drawdown ≤ 25%; VIX panic gate fires correctly in scenario test.

---

## Phase 4 — Treasuries (ZN/ZB/ZF) + cross-asset TSMOM activation (4 weeks)

**Goal:** Activate cross-asset TSMOM diversification benefit. Same `TSMOMEquityIndex` strategy class from Phase 1 now operates over {ES, ZN, ZB, MBT}. Treasuries provide macro overlay (long ZN as risk-off hedge during equity drawdowns).

**Alpha thesis:** Bhansali-Davis-Rennison-Hsieh-Pedersen (Wharton 2015) — combining time-series momentum + carry across asset classes achieves Sharpe ~1.5 with low correlation to 60/40. Single-contract numbers modest; cross-asset diversification is the lift. Killer: 2022-style synchronized stocks-bonds drawdown — mitigated by carry signal flipping bonds-negative in rising-rate regimes.

**New files:**
- `src/sibyl/trading/futures/carry_signal.py` — generic carry-signal builder (Bhansali/Asness "Carry and Trend in Lots of Places" 2015 framework).
- `src/sibyl/trading/futures/cross_asset_tsmom_allocator.py` — `FuturesAllocator` extension; equal risk contribution across TSMOM contracts after vol-targeting.
- `src/sibyl/trading/portfolio_orchestrator.py` — composes Festina equity book + `FuturesAllocator` (default equity_share=0.70, futures_share=0.30).
- `src/sibyl/domains/treasuries/plugin.py` (8th domain).
- `src/sibyl/domains/treasuries/feature_extractor.py` — yield-curve features from FRED.

**Modified:** Phase 1 `tsmom_strategy.py` (multi-asset enable); `cli/factory.py`.

**Reused:** TSMOM strategy class, VolatilityTracker, MarginGate, MacroDataProvider FRED series (DGS10, DGS2, T10YIE, T5YIFR), HRPAllocator base, IBKR `futures_contract()`, RollScheduler, FuturesContractRegistry.

**Promotion gate:** 4 weeks paper across 4 contracts; realized portfolio-level Sharpe ≥ 0.6; realized vol within 30% of vol target; roll P&L drag within ±0.5% of expected; allocator stable (no allocations >40% to single contract over 20-day window).

---

## Phase 5 — Multi-venue, FX, commodities, SPAN, OCaml DX bridge (6+ weeks, scope-deferred)

**Detailed plan deferred to Phase-5-specific planning round after Phase 4 completes.** Scope sketch:

- Multi-venue coordination (IBKR + Coinbase Derivatives or Kraken Futures): refactor of `MultiVenueRouter` + cross-venue position aggregation in `LiveTrader`.
- FX futures (6E/6J/6B/6A): 4 weeks. Defer until trend/carry stack proven on bonds.
- Commodities (CL/NG/GC/HG): 4 weeks. Event-driven; low diversification benefit until macro overlay stable.
- SPAN portfolio margin: ingest CME SPAN files; defer until margin utilization regularly tops 60%.
- OCaml DX bridge for futures execution: extend IPC to route futures Almgren-Chriss / Avellaneda-Stoikov from OCaml side; currently options-only.

**Promotion gate per sub-phase mirrors Phase 1–4 pattern.**

---

## Critical files (Phase 0–4)

**Will be modified:**
- `src/sibyl/markets/base.py` — `Position` + `Contract` get optional multiplier/tick/point_value/mark/margin fields; `unrealized_pnl_cents()` becomes dispatcher.
- `src/sibyl/exchanges/ibkr/client.py` — populate multiplier on Position; declare Protocol conformance.
- `src/sibyl/exchanges/ibkr/schemas.py` — thread `IBKRContractSpec.multiplier` into `Contract`/`Position`.
- `src/sibyl/execution/live_trader.py` — refactor to `clients: dict[str, MarketClient]`; emit MTM events; register RollScheduler.
- `src/sibyl/risk/risk_manager.py` — extend chain with Layer 2.6 MarginGate.
- `src/sibyl/learning/settlement_bus.py` — peer `MarkToMarketEvent` channel.
- `src/sibyl/trading/vrp_harvest.py` — `delegate_to_term_carry` flag.
- `src/sibyl/cli/factory.py` — futures factories.
- `pyproject.toml` — possibly add `quantlib` or `pandas-market-calendars` for CME calendar utilities.

**Will be created (Phases 0–4):**
- `src/sibyl/markets/instruments.py` (NEW, Phase 0)
- `src/sibyl/markets/futures_registry.py` (NEW, Phase 0)
- `src/sibyl/markets/pnl.py` (NEW, Phase 0 hotfix)
- `src/sibyl/markets/roll_scheduler.py` (NEW, Phase 1)
- `src/sibyl/markets/continuous_series.py` (NEW, Phase 1)
- `src/sibyl/risk/margin_manager.py` (NEW, Phase 1)
- `src/sibyl/risk/margin_gate.py` (NEW, Phase 1)
- `src/sibyl/risk/vix_panic_gate.py` (NEW, Phase 3)
- `src/sibyl/learning/mtm_settler.py` (NEW, Phase 1)
- `src/sibyl/execution/paired_executor.py` (NEW, Phase 2)
- `src/sibyl/trading/futures/equity_index_beta_hedge.py` (NEW, Phase 1)
- `src/sibyl/trading/futures/tsmom_strategy.py` (NEW, Phase 1, multi-asset Phase 4)
- `src/sibyl/trading/futures/cash_and_carry.py` (NEW, Phase 2)
- `src/sibyl/trading/futures/basis_calculator.py` (NEW, Phase 2)
- `src/sibyl/trading/futures/funding_harvest.py` (NEW, Phase 2b)
- `src/sibyl/trading/futures/vix_term_carry.py` (NEW, Phase 3)
- `src/sibyl/trading/futures/carry_signal.py` (NEW, Phase 4)
- `src/sibyl/trading/futures/cross_asset_tsmom_allocator.py` (NEW, Phase 4)
- `src/sibyl/trading/futures/allocator.py` (NEW, Phase 4 — `FuturesAllocator`)
- `src/sibyl/trading/portfolio_orchestrator.py` (NEW, Phase 4)
- `src/sibyl/exchanges/bybit/market_client.py` (NEW, Phase 2b)
- `src/sibyl/exchanges/bybit/funding_fetcher.py` (NEW, Phase 2b)
- `src/sibyl/domains/equities/vix_data_fetcher.py` (NEW, Phase 3)
- `src/sibyl/domains/treasuries/plugin.py` (NEW, Phase 4 — 8th domain)
- `src/sibyl/domains/treasuries/feature_extractor.py` (NEW, Phase 4)
- `src/sibyl/backtesting/futures_drivers.py` (NEW, Phase 1)
- `src/sibyl/ipc/schema_versions.py` (NEW, Phase 0)
- `configs/futures_specs.json` (NEW, Phase 0; ~20 seed contracts)
- `configs/futures_specs.schema.json` (NEW, Phase 0)
- `configs/instrument_schema.json` (NEW, Phase 0; shared with OCaml)
- `docs/adr/003-futures-overlay-layer.md` (NEW, Phase 0)
- `docs/decisions/004-crypto-futures-venue.md` (NEW, Phase 2)

**Alembic migrations:** 013 (instrument upgrade), 014 (margin snapshots), 015 (roll history), 016 (registry versions), 017 (mtm events), 018 (portfolio allocations).

---

## Verification

**Per-phase test strategy:**

| Phase | Unit tests | Integration tests | Paper trading | Live gating |
|-------|-----------|------------------|---------------|-------------|
| 0 hotfix | `test_pnl_multiplier.py` parameterized over 6 contracts; full existing 18,222-test regression | n/a | n/a | All tests green |
| 0 proper | Variant frozen-ness + JSON round-trip + schema validation | OCaml↔Python schema-version skew test | n/a | ADR-003 reviewed |
| 1 | MarginManager golden values per CME spec; RollScheduler calendar fixtures | 5-position synthetic book asserting cross-product offset; multi-venue paper trader integration | 4 wks IBKR paper, MES only | Sharpe ≥ 0.4, residual β < 0.1 |
| 2 | Basis calculator unit + paired-execution leg-failure rollback | Paper paired execution end-to-end | 3 wks paper, basis > 3% APY observed | Leg-failure rate < 0.5% |
| 2b | Funding rate fetcher unit + Bybit Protocol conformance | Multi-venue (IBKR+Bybit) reconciliation | 3 wks paper | Realized funding within 10% advertised |
| 3 | VIX panic gate trigger; term-structure carry signal logic | Feb-2018 scenario replay | 3 wks paper, contango regime | Panic gate fires in scenario |
| 4 | Cross-asset HRP allocator backtest; treasuries feature extractor | Portfolio orchestrator parity (Festina-only path identical) | 4 wks paper, 4 contracts | Portfolio Sharpe ≥ 0.6 |

**End-to-end smoke (after Phase 1, repeated each phase):**
```bash
uv run pytest tests/ -o "addopts=" -q                            # full suite
uv run sibyl backtest --domain futures --start 2020-01-01 --end 2025-12-31
uv run sibyl run --paper --strategy futures.equity_index_beta_hedge --venue ibkr-paper
sibyl dashboard  # observe MarginSnapshot widget, MTM event feed, RollSchedule next-roll
```

**MCP verification (Phase 1+):**
- `mcp__public__health_check` — confirm IBKR Gateway connectivity.
- `mcp__public__get_portfolio` — cross-check Sibyl-internal positions against broker truth.
- `mcp__public__get_quote` — sanity-check live ES/MES tick reception.

**Operator-facing checkpoints:**
- After Phase 0: ADR-003 commit + sign-off.
- After Phase 1 paper: review Sharpe + residual β + margin utilization in dashboard.
- After Phase 2 spike: explicit go/no-go on CME-vs-Bybit path.
- Before any live capital: Festina verdict gate at WATCH tier with hard 1-contract cap.

---

## Asset class alpha summary

| Asset class | Phase | Edge thesis | Killer | Sharpe expectation (single asset) |
|-------------|-------|-------------|--------|-----------------------------------|
| ES/MES (equity index) | 1 | Beta hedge: pure variance reduction. TSMOM: Moskowitz-Ooi-Pedersen 2012 (JFE) | Low-vol regimes (2017-style) churn | ~0.4 alone, lift via diversification |
| CME MBT/MET basis | 2 | Cash-and-carry on US-listed CME crypto futures; structural retail-vs-CME basis | Bear regimes flip basis to backwardation | 5–15% APY (2021–2023), 2–6% (2024–2025) |
| Bybit perp funding | 2b | Funding-rate harvest; offshore-vs-onshore retail leverage demand imbalance | US legal exposure; venue insolvency | 8–25% APY 2024 averages |
| VIX/VXM term carry | 3 | Variance risk premium; structural vol-insurance buyers lift front | Volmageddon-style tail (Feb 2018) | ~1.0 with panic gate, drawdown 25% in scenario |
| ZN/ZB/ZF (Treasuries) | 4 | Carry+trend Bhansali et al. 2015 | Synchronized stocks-bonds drawdown (2022) | Modest alone, lift via cross-asset diversification |
| FX (6E/6J/6B) | 5 | Carry+trend; weak retail edge | Risk-off carry-unwind | Defer; cross-asset add-on |
| Commodities (CL/NG/GC/HG) | 5 | Term-structure roll yield + macro/inflation hedge | Idiosyncratic supply shocks | Cross-asset add-on |

**Phase ordering rationale (deviates slightly from user intuition):**
- VIX *before* Treasuries: VIX directly extends already-validated VRP signal, ~80% code reuse, faster discrete alpha. Treasuries need new domain plugin and only pay off once cross-asset TSMOM has ≥2 contracts to diversify.
- Crypto-perps via CME MBT first, Bybit follow-up: defers legal-domicile decision; preserves option value.

---

## Engineering risks (resolution paths)

1. **`LiveTrader` single-MarketClient refactor** — Phase 1 fits IBKR multi-secType (futures + equities + ForecastEx via one connection). Phase 2b is the first true multi-venue moment. Mitigation: backwards-compat shim + parametric tests with both old `client=` and new `clients=` factory paths.
2. **CME MBT basis vs Bybit funding parity** — unverified. Resolution: 1-day spike pre-Phase-2 with 2 yrs MBT settle + Bybit funding, compute realized cash-and-carry APY, go/no-go gate.
3. **OCaml DX engine futures bridge** — IPC tuned for options. Resolution: hold integration to Phase 5; futures execution Phases 1–4 use IBKR native order types (LMT, MKT, IBKR algos) — sufficient at retail size.
4. **Daily MTM cutover heterogeneity** — energy ≠ equity index ≠ Treasuries cutover times. Resolution: `FuturesContractRegistry` carries `daily_settle_time` per family; per-contract MTM events, not single global tick.
5. **IBKR margin model ≠ SPAN** — IBKR retail commodity margins are Reg-T-style, not SPAN. Mitigation: sizing constraint, not blocker, for Phase 1–4. SPAN deferred to Phase 5 + only relevant when notional >> equity.

---

## Decisions captured (do not relitigate)

- **Multiplier hotfix:** standalone PR, ships before Phase 0 proper.
- **Crypto path:** CME-first (Phase 2), Bybit follow-up (Phase 2b conditional).
- **ADR-003:** drafted in Phase 0, formally amends ADR-002 with options-vs-futures distinction.
- **Festina:** untouched; futures gets `FuturesAllocator` + `PortfolioOrchestrator` composition (Plan B Option C).
- **MarketClient extension:** Protocol mixins, not ABC inheritance (Plan B Option recommended).
- **Multi-venue coordination:** `LiveTrader.clients: dict[str, MarketClient]` (Plan B Option B), not N processes.
- **Backtester:** extend `WalkForwardLiveBacktester`, don't fork (gated by `enable_futures_pipeline: bool = False`).
