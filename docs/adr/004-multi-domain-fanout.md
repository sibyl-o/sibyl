# ADR-004: Multi-Domain Fan-Out (supersedes ADR-002 §1, §3-§5)

**Date:** 2026-05-09
**Status:** Accepted
**Supersedes:** ADR-002 (Festina Operating Discipline) — partially. The
discipline patterns from ADR-002 §2-§3 remain in force; the equities-only
production restriction in ADR-002 §1 is lifted.

## Context

ADR-002 (2026-04-18) was a **focusing decision**: stop spreading thin
across seven domains, concentrate on Equities v7 + Festina, treat
everything else as research substrate. That was the right call at the
time — six prediction-market domains were all in roughly the same
unfunded half-built state, the OCaml DX engine had no realistic retail
options edge, and nothing besides Equities v7 had convincing OOS alpha.

Three weeks of work since have changed the picture:

- **The online-learning flywheel is now closed end-to-end** for paper
  prediction markets (NHL + economics + FOMC settlers shipped 2026-05-09;
  SettlementEvent → PgEventBus → AnomalyToTicketSubscriber →
  research_queue → explain-consumer → lessons table verified live).
  Settlement events are the ONLY signal source the research-queue
  tournament + lessons synthesizer consume. Restricting them to a
  single domain (Equities, weekly cadence) starves the loop.

- **IBKR Gateway is now bare-metal installed on gmk** (2026-05-09)
  with `IbkrConnectivityMonitor` + dashboard health. ADR-003
  ("futures-overlay-layer") wired the IbkrReconciler + futures
  scaffolding for the IBKR/MES paper soak. This was already a green-lit
  fan-out into a NEW asset class on top of the equities core. ADR-002
  §1's "no live routing to Kalshi/Polymarket/Deribit" doesn't fit a
  world where IBKR options/futures are also coming online.

- **Per-domain paper traders feed the flywheel daily** — eight
  `sibyl-paper-*.service` units run continuously, the daily kill-switch
  reset cron prevents them from starving the loop, and the auto-archive
  of plan-mode plans into Serena (this session's work) makes
  cross-domain experimentation auditable. Calling these "research only"
  doesn't match the operational reality where they're a load-bearing
  signal source.

- **The Festina discipline patterns themselves are domain-agnostic.**
  ConvictionComposite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate,
  run-stored artifacts — these all generalize beyond equities. Per-
  domain Festina overlays for crypto, FOMC events, NHL futures, etc.
  are all viable; the codebase already supports the abstraction.

The structural argument in ADR-002 against retail options trading
remains valid — Sibyl will not become a primary options market-taker.
But that's a constraint on ONE asset class, not a thesis that all
non-equity domains must be research-only.

## Decision

**1. Lift the production-routing restriction on prediction markets.**
Per-domain `LiveTrader(mode='production')` is permitted to route to
Kalshi when the domain's paper performance + audit trail justifies it.
Each promotion to live routing is a separate, written operator
decision (recorded as an ADR or in `models/registry.json` with
status=production). The blanket §1 ban from ADR-002 is removed.

**2. UW API is no longer "confirmation only".** Per ADR-002 §4, UW
endpoints could only tighten conviction on names Equities v7 had
already surfaced. That restriction is lifted. UW signals can originate
positions in Festina-style overlays for any domain (insider, dark
pool, options flow, institutional activity, ETF holdings, congressional
trades). Specific endpoints to add are tracked in the post-ADR-004
ingest expansion.

**3. The Festina DISCIPLINE patterns remain in force for every domain
that goes live.** Any domain promoted to live routing must implement
(or share):
   - Weekly (or chosen-cadence) decision gate — never continuous fill
     without an explicit go
   - Conviction composite over multiple signal sources with magnitude,
     decay, and acceleration
   - Shadow portfolio measuring what was decided vs. what executed
   - Run-stored artifacts to durable storage
   - Kill switch + drawdown monitor wired to PgEventBus settlement
     stream
   - Daily reconciliation against exchange ground truth

This is the actually-load-bearing part of ADR-002 and stays.

**4. Equities v7 + Festina remain the PRIMARY production strategy.**
Engineering attention budgets favor v7 features, v8/v9 challengers,
and the Festina executor. Other domains expand opportunistically as
their settlement-stream learning identifies real edges, not because
it would be cool to add them.

**5. The OCaml DX engine remains a Greeks library AND an edge harvester
on equity-option overlays.** ADR-002 §1's "no live options trading"
becomes "no STANDALONE retail options market-taking" — overlays on
Festina conviction names (covered calls on holds, cash-secured puts
on watches) are permitted when an explicit Festina decision precedes
them. The DX engine's edge-scanner / arb-executor / market-maker
strategies remain available for paper soak; live promotion follows
the same per-domain ADR/registry process as §1.

**6. Crypto promotion path.** Crypto is the most-built-out non-equities
domain. Promotion to live routing waits on:
   - The 64% NaN feature ratio in v16b being resolved (either retrain
     v17 with the missing 13 expert artifacts, or ship a feature-source
     filter that excludes never-trained-expert outputs from the
     PredictionQualityGate's NaN check)
   - 4 weeks of paper soak with healthy settlement event flow
   - Operator-approved per-pair decision (start with BTC/ETH only)

**7. Promotion gate is operator + 4-metric.** Any domain going live
needs:
   - 4 weeks of paper-mode settlement events flowing to the flywheel
     without the kill-switch tripping on real signals
   - Settlement event count > 100 in that window (statistical floor)
   - Manual reconciliation pass — every paper fill matches exchange
     intent
   - Written ADR or `models/registry.json` `status=production` change
     by the operator

## Consequences

**Positive:**
- The infrastructure investments since ADR-002 (NHL/economics/FOMC
  settlers, daily kill-switch reset, daily MLB+ETF ingest, IBKR
  Gateway, OpenClaw drift fix, 215 deploy units) all align with a
  thesis instead of being orphaned scaffolding.
- The flywheel has more signal sources, which makes the lessons store
  more useful for cross-domain learning.
- Per-domain promotion is gradient, not binary — paper soak data
  feeds the gate, the gate feeds the decision.

**Negative:**
- More live trading surfaces = more failure modes. Mitigation: the §3
  discipline patterns plus the 6-layer risk hierarchy plus daily
  reconciliation cap the blast radius.
- ADR-002's clean "one strategy" mental model is gone; operators have
  to track per-domain status. Mitigation: `models/registry.json` and
  the dashboard's halt/active widgets are the source of truth.
- The OCaml DX engine continues to consume engineering attention even
  in its edge-overlay role, which the ADR-002 cleanup tried to bound.

**Neutral:**
- ADR-002's §2 (Equities v7 as canonical production) remains in
  force — primary remains primary.
- ADR-003 (futures-overlay-layer) becomes obviously consistent with
  this ADR rather than an exception to ADR-002.

## Verification

```bash
# (a) ADR-002 marked superseded:
grep -q "Superseded by ADR-004" docs/adr/002-festina-operating-discipline.md

# (b) LiveTrader's production-venue forbid list is no longer blanket —
#     see _enforce_production_venue_policy() for the new per-domain
#     opt-in pattern (work item P-LIVE-1):
uv run python -c "from sibyl.execution.live_trader import LiveTrader; \
                  print(getattr(LiveTrader, '_PRODUCTION_FORBIDDEN_VENUES', set()))"

# (c) Per-domain promotion records (any domain other than equities at
#     status=production indicates fan-out is live):
uv run python -c "import json; r = json.load(open('models/registry.json')); \
                  prod = [k for k,v in r.items() if v.get('status')=='production']; \
                  print(f'production models: {len(prod)} — {sorted(prod)}')"

# (d) Festina discipline patterns still required (no domain ships
#     production live routing without a decision gate):
test -d src/sibyl/trading/festina && echo "Festina substrate present"

# (e) Settlement event flow is multi-domain (sanity check that
#     fan-out is feeding the flywheel):
docker exec sibyl-db-1 psql -U sibyl -d sibyl -c \
    "SELECT domain, count(*) FROM sibyl_events \
     WHERE channel='settlement' AND created_at > now() - interval '7 days' \
     GROUP BY 1 ORDER BY 2 DESC;"
```

**Revisit triggers** (in addition to ADR-002's two):
- A domain going live drawdowns past its kill-switch limit twice in
  one quarter — that domain's promotion was premature
- Any cross-domain correlation event causes a multi-domain halt — the
  6-layer risk hierarchy needs an additional cross-domain throttle
- A new asset class (e.g. fixed income, FX) requires its own
  domain plugin — capture the choice in a fresh ADR rather than
  expanding this one

---

**Audit trail.** ADR-002 was correct as a focusing decision in April.
The infrastructure built since (settlers, flywheel, IBKR, daily reset
cron) made its restrictions inconsistent with how the codebase is
actually used. ADR-004 makes the operating reality explicit. The
discipline patterns from ADR-002 — the actually-load-bearing part —
are preserved verbatim in §3.
