# ADR-012 Addendum — Hedger position-seeding & autonomous-vs-gated bifurcation

**Status:** Accepted (2026-06-05) · Extends [ADR-012](012-deep-hedger-unfreeze.md) · Resolves #787 (WS-D deferral)
**Context plan:** the federated-lagoon plan, Phase 3 (WS-D, "go MAX on hedging").

## Why this addendum exists

ADR-012 unfroze the deep-hedger NN behind a fail-closed deploy gate, but #787
**deferred the whole hedging workstream on one unresolved design decision —
*position-seeding*.** The hedgers (`OCaml Deep_hedger`, Python
`EquityIndexBetaHedge`) are not broken; they are **no-ops because they have
nothing to hedge.** Each runs as an isolated paper service whose
`PaperMarketClient._positions` starts empty, so the hedger computes a hedge for
a zero book and does nothing. No amount of NN training changes that — the
blocker is *book state*, not weights. This addendum makes the decision so D0
can ship, and records the second axis ADR-012 never addressed: **when a hedger
acts autonomously vs. when it needs operator sign-off.**

## Decision 1 — Position-seeding: companion option-opener, one shared checkpoint

A hedger needs a position to hedge. We considered and **reject** two tempting
shapes:

- ❌ *Run the hedger as the hedge-leg of a composite strategy.* Couples hedging
  to a specific alpha strategy's lifecycle; the hedger should be able to hedge
  *any* book.
- ❌ *Inject a permanent synthetic/seeded option just for the soak.* A fictional
  position that never settles pollutes PnL and the ledger invariant.

**Decision:** the position to hedge comes from a **companion option-opener that
shares ONE paper account + checkpoint with the hedger.** The opener and the
hedge are expressed as **two order-intents that share a `leg_group_id`** — not a
separate subsystem, just two legs of one exposure unit. Concretely:

| Phase | Position source |
|-------|-----------------|
| **D0** (dry-run) | A **synthetic seed** writes a starting book (`book_seed.py`, follow-on) — the opener leg, marked with a `leg_group_id`. NN off; analytical baseline. Proves seed → hedge → intent → book-update → Greeks end-to-end. |
| **D1+** (live paper) | The companion opener places **real paper fills** (Deribit/Alpaca/Public.com); `book_broker_sync.py` reconciles IPC book ↔ broker fills. The hedger reads the same checkpoint. |

Because opener + hedge share a `leg_group_id`, downstream risk (the future
`MultiLegOptionLimitChecker`, Phase 3 §6) treats the pair as **one net-Greeks
exposure unit** — the correlated-bet trap, options edition, is structurally
prevented rather than checked after the fact.

### The canonical book is the contract

All of the above requires **one canonical book with one writer** — the D0
substrate this addendum ships alongside (`src/sibyl/ipc/book_state.py`). The
writer owns `/tmp/sibyl-dx/book/state.v1.json` (versioned, monotonic
`sequence`, atomic tmp+rename); every other actor (OCaml pricers, the hedger,
risk limits) is a **pure reader**, and **Greeks are *derived* from the book on
read, never stored as a second ledger**. The IPC fault-injection test suite
(stale-file, partial-write/rename-crash, sequence-gap, read-during-rename) is
the **D0 gate**: no option/hedge intent reaches a broker until it is green.

## Decision 2 — Hedger autonomy bifurcation (a different axis from the NN gate)

ADR-012's gate is about **NN promotion** (the learned hedge must beat the
analytical Black–Scholes baseline on CVaR before its weights ship). This
addendum adds an **orthogonal** axis the original ADR never addressed — *when
may a hedger act without an operator?*

- **Gate metric is cost-of-protection, NOT Sharpe/IC.** A hedger is not an alpha
  strategy; it is judged on **protection-delivered per unit cost-of-carry**, not
  return. A hedger that "makes money" is usually just an un-hedged directional
  bet. The continuous-strategy flywheel ([ADR-015](015-continuous-strategy-flywheel.md))
  already scores hedgers separately on CVaR-reduction-vs-baseline for exactly
  this reason; the same principle gates autonomy.
- **D0–D2 (analytical baseline): autonomous *rebalance*, gated *capital*.** The
  analytical hedger may rebalance its hedge on its own — **but only behind a
  friction guard** (a gamma / min-move threshold), or it burns 50–300 bp of
  round-trip cost chasing noise. It may **not** allocate new live capital
  without the ADR-005 `/promote_from_shadow` operator sign-off.
- **D3+ (NN): autonomous only if cost-efficient, else fall back.** Once the NN
  passes ADR-012's CVaR gate (which itself requires Phase 4's ≥5 DL experts),
  it may run autonomously **as long as its realized cost-of-protection stays
  under threshold**; on a breach it falls back to the analytical baseline
  (fail-closed), and re-promotion needs the operator.

This preserves ADR-005's promote asymmetry exactly: **paper → shadow is
autonomous; shadow → live capital is operator-gated** — for hedgers as for every
other strategy.

## Consequences

- The D0 substrate (canonical `book_state.py` + the IPC fault-injection gate)
  can ship now as pure, non-wired infrastructure — this addendum unblocks it.
- Follow-on D0 work: `book_seed.py` (synthetic opener seed), the versioned
  option-intent IPC schema, and the OCaml option-execution consumer (Intent-Ack).
- D1 wires `EquityIndexBetaHedge` (today it has **no production caller**) to read
  the canonical book — the first production hedger caller.
- No hedger unit deploys until this decision is in effect **and** the
  fault-injection gate is green; until then OCaml + Python run analytical
  baselines only (ADR-012 unchanged).

## Phasing (recorded for the runbook)

`D0` synthetic seed → hedge → intent → book-update → Greeks, NN off, fault tests green ·
`D1` live paper book sync + `EquityIndexBetaHedge` + 3 paper hedger units (analytical) ·
`D2` paper execution, friction-throttled, **routed through `RiskManager.check_signal`**, ADR-002/014-gated ·
`D3` NN shadow (compare to analytical, fail-closed) ·
`D4` NN active — gated by Phase 4 (≥5 DL experts) + Greeks-aware stress pass.
