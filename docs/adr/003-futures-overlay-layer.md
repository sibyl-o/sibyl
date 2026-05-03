# ADR-003: Futures as Overlay Layer (ADR-002 Amendment)

**Date:** 2026-05-02
**Status:** Accepted
**Amends:** ADR-002 (Festina Operating Discipline, 2026-04-18)

## Context

ADR-002 retired production options and prediction-market trading on the
argument that retail derivatives cannot defeat structural microstructure
costs (50 to 300 bp round-trip on options, market-maker rebate advantage,
co-location, IV skew already priced by counterparties). That decision was
correct *for retail options*. Two weeks of subsequent operational work and
a re-examination of the venue landscape make clear that the prohibition was
written more broadly than the underlying argument supports.

Futures are not options. The structural objections that retired the OCaml
DX trading layer do not apply to centrally-cleared futures on lit central
order books:

- **CME e-mini ES round-trip cost is 0.5 to 1 basis point** at retail size.
  That is roughly two orders of magnitude cheaper than retail options.
  Treasury futures (ZN, ZB, ZF) round-trip at 2 to 5 bp; VIX (VX) at 5 to 10
  bp; CME crypto micros (MBT, MET) at 3 to 6 bp.
- **There is no dealer-internalization pathology.** All CME, CBOT, ICE, and
  COMEX futures route to a single lit limit order book. Retail orders meet
  the same queue as institutional orders. Payment-for-order-flow does not
  exist in the futures complex the way it dominates retail options.
- **Cleared. Marked daily.** A futures position is collateralized at the CCP
  and marked to market every session close. Counterparty risk is the
  exchange itself, not a particular MM's balance sheet.
- **Documented retail-accessible alpha sources exist.** Time-series momentum
  (Moskowitz-Ooi-Pedersen, JFE 2012, 58-future basket Sharpe ~1.2),
  carry-and-trend across asset classes (Bhansali-Davis-Rennison-Hsieh-
  Pedersen, Wharton 2015, Sharpe ~1.5), VIX term-structure carry
  (Johnson 2017 *JFQA*, Cheng-Wu), CME-vs-spot crypto basis trades
  (Federal Reserve FEDS Notes 2024 on Treasury basis is the structural
  analogue) all survive retail microstructure costs by comfortable margins.

Separately, several engineering preconditions for futures trading have
quietly accumulated since ADR-002:

- IBKR connector at `src/sibyl/exchanges/ibkr/` already routes CME micro
  futures (MBT, MET) and ForecastEx prediction markets through one Gateway.
- `src/sibyl/trading/vrp_harvest.py` already understands VIX term structure
  via `update_term_structure(vix, vix3m)` but routes its short-vol
  expression to SPY puts. The substitute target is exactly VX/VXM futures.
- `src/sibyl/trading/volatility_tracker.py` already exposes
  `vol_target_leverage()`, the foundational primitive for CTA-style
  trend-following sizing. It is not yet wired into order flow.
- The OCaml DX engine's `instrument.ml` carries a closed sum type
  (`Option | Future | Binary`) that the Python side has never matched.
  Promoting Python's instrument model to discriminated-union parity is a
  small refactor that unlocks futures, perps, and a future spot-vs-perp
  delta-neutral hedger from one structural change.

A material engineering hazard sits underneath all of this:
`Position.unrealized_pnl_cents` at `src/sibyl/markets/base.py` until very
recently had no contract-multiplier awareness. A 5-point ES move on one
long contract returned 500¢ instead of the correct 25,000¢ — a fifty-fold
underestimate that would silently corrupt P&L, blow risk limits, and feed
garbage into every learning-loop input the moment any code path populated
a non-unit multiplier. PR #2 (`hotfix/multiplier-aware-pnl`) closed that
gap as a precondition for this ADR.

## Decision

**1. ADR-002's prohibition on production derivatives applies specifically
to retail options.** The structural argument — that retail options
microstructure costs dominate any pricing edge — does not generalize to
centrally-cleared futures. Futures are explicitly permitted as a
production trading category.

**2. Festina v7 production routing is untouched.** No change to
`ConvictionComposite`, `ConvictionAllocator`, the long-only QP, the
HOLD / WATCH / TRIM / EXIT verdict tiers, the shadow portfolio, the
weekly Tuesday cadence, or the DECISIONS log. The equity book is the
canonical production strategy; futures are an additional layer above it.

**3. Futures get a parallel allocator, not a Festina extension.**
A new `FuturesAllocator` produces signed weights (long ES, short NQ pairs
allowed) under per-family vol-targeted caps. A new top-level
`PortfolioOrchestrator` composes the two — Festina equity book at a
configured `equity_share` (default 0.70), futures at `futures_share`
(default 0.30). Festina never sees a negative weight; the orchestrator is
the only piece aware of both. This preserves Festina's long-only QP
guarantees and avoids ripping through the gate-verdict semantics.

**4. Phased rollout, paper-traded between every phase.** The build order
is: equity-index futures (ES, MES) on IBKR with a beta-overlay strategy
and a TSMOM signal, then CME crypto basis (MBT, MET) cash-and-carry,
then VIX term-structure carry, then Treasuries (ZN, ZB, ZF) plus
cross-asset TSMOM activation. FX (6E, 6J), commodities (CL, NG, GC),
SPAN portfolio margin, and the OCaml DX futures execution bridge are
deferred to a Phase 5 plan written after Phase 4 ships. Each phase has
a four-week paper-trading promotion gate before live capital touches it.

**5. Bybit perpetuals are conditional, not committed.** A one-day spike
quantifies whether CME MBT basis APY reproduces Bybit funding-rate alpha
within 100 bp at retail size. If yes, no `BybitMarketClient` adapter is
built. If no — or if operator domicile changes the legal calculus — the
adapter ships as Phase 2b. This preserves option value without burning
three weeks of engineering on a venue whose US-residency gating is itself
in flux.

**6. Risk hierarchy gains a margin layer.** A new `MarginManager` and
`MarginGate` slot at Layer 2.6 of the existing chain (between the VPIN
toxicity gate at 2.5 and the LiquidityGate at 3). Initial-margin
utilization, distance-to-liquidation, and a kill-switch trigger at 85%
utilization become first-class. Cross-product margin offsets ship as
correlation-based for v1; SPAN-style scenario margin is deferred until
real notional pressure justifies the implementation cost.

**7. Daily mark-to-market becomes a peer event type.** A new
`MarkToMarketEvent` joins `SettlementEvent` on `PgEventBus` rather than
overloading the existing binary-outcome channel. Existing
`SettlementSubscriber` consumers see no change; new `MtmSubscriber`
consumers (`PnLTracker`, `MarginManager`, `DrawdownMonitor`,
`VolatilityTracker`) opt in.

**8. Architectural change is a discriminated `Instrument` union.**
`src/sibyl/markets/instruments.py` introduces six variants
(`SpotInstrument`, `EquityInstrument`, `OptionInstrument`,
`FutureInstrument`, `PerpInstrument`, `BinaryInstrument`) mirroring the
OCaml `instrument.ml` sum type. `Position` gains an optional
`instrument` reference; legacy call sites with `instrument=None` retain
byte-identical behavior. `MarketClient` capability is layered via three
runtime-checkable Protocol mixins (`LeveragedMarketClient`,
`FuturesMarketClient`, `PerpetualMarketClient`) rather than ABC
inheritance, so existing seven prediction-market clients need zero
changes.

## Consequences

**Positive:**
- Restores access to a category of alpha that ADR-002's broader reading
  improperly closed off. Documented retail-accessible Sharpe (TSMOM,
  carry-and-trend, VRP term carry) survives futures microstructure costs
  with two orders of magnitude of headroom.
- Festina v7 stays at the center of the strategy. The pivot adds a layer;
  it does not replace the layer it earned.
- The OCaml DX engine — currently parked as a Greeks library — gets an
  obvious second life as the futures execution backend in Phase 5
  (Almgren-Chriss, Avellaneda-Stoikov for futures market-making). The
  engineering investment that ADR-002 wrote down recovers at least
  partial value.
- The discriminated-union refactor brings Python's instrument model up to
  the OCaml side's standard. Future asset classes (perps, exotic
  contracts, structured products) plug in without re-architecting.

**Negative:**
- The futures layer is real engineering. The plan estimates roughly
  fifteen to eighteen weeks of single-developer effort across Phases 0–4.
  This is engineering time *added*, not redirected from Equities v7.
- ADR-002 is two weeks old. Amending it that quickly is a fair signal
  that the original framing was overbroad. Future readers will need both
  documents to understand the strategic position; ambiguity that did not
  previously exist now does.
- Multi-venue coordination, even constrained to "IBKR for futures, Kraken
  for crypto spot," introduces a new failure mode: split-brain margin.
  The mitigation is the `LiveTrader.clients: dict[str, MarketClient]`
  refactor with a single shared `MarginManager`, not parallel processes.
- Margin trading invites position sizes that were previously impossible.
  The `MarginGate` at Layer 2.6 and the kill-switch trip at 85%
  utilization are necessary but not sufficient; sizing discipline lives
  ultimately in operator behavior, not gates.

**Neutral:**
- ADR-002's other commitments stand. Retail options trading remains
  retired. Kalshi and Polymarket production routing stays off. The
  weekly Festina cadence, the conviction composite, the shadow portfolio,
  the verdict gate, and the DECISIONS log are unchanged.
- Bybit-as-MarketClient remains an open option; the Phase 2 spike is the
  go/no-go gate, not this ADR.

## Verification

Concrete checks that this ADR is in force:

```bash
# (a) Multiplier-aware P&L is shipped
uv run python -c "from sibyl.markets.base import Position, Side; \
                  p = Position('ES', Side.BUY, 1, 527500, multiplier=50); \
                  assert p.unrealized_pnl_cents(528000) == 25000"

# (b) The Instrument discriminated union exists once Phase 0 proper lands
uv run python -c "from sibyl.markets.instruments import (
                      SpotInstrument, EquityInstrument, OptionInstrument,
                      FutureInstrument, PerpInstrument, BinaryInstrument)"

# (c) FuturesContractRegistry is loadable and seeded
uv run python -c "from sibyl.markets.futures_registry import FuturesContractRegistry; \
                  reg = FuturesContractRegistry(); \
                  assert reg.family('ES').multiplier_cents == 5000; \
                  assert reg.family('ZN').multiplier_cents == 100000"

# (d) MarginGate slots into the risk hierarchy at Layer 2.6 once Phase 1 lands
uv run python -c "from sibyl.risk.risk_manager import RiskManager; \
                  import inspect; \
                  src = inspect.getsource(RiskManager); \
                  assert 'Layer 2.6' in src or 'margin_gate' in src"

# (e) Festina production routing untouched
uv run sibyl festina --help

# (f) Plan file present
test -f $HOME/.claude/plans/given-the-sibyl-system-bubbly-newell.md
```

**Revisit trigger.** Reopen this decision if either:
- Futures sleeve realized Sharpe drops below 0.4 for two consecutive
  quarters across the activated asset classes (the alpha we expanded
  toward has decayed faster than the costs), or
- Retail futures microstructure changes materially — e.g. a major venue
  introduces internalization or PFOF in the futures complex, pushing
  round-trip costs past 5 bp at retail size.

**ADR-002 also retains its own revisit trigger** (Equities v7 rolling
Rank IC < 0.08 for two quarters, or new retail venue with inside-quote
options fills). That trigger continues to apply independently of this
amendment; degradation of Equities v7 alpha is grounds to reopen the
broader strategic frame, not just the futures layer.
