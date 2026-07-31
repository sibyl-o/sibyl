# ADR-027: Satellite Mandate — Alpha Over Capital Preservation

**Status:** Accepted (2026-07-31)
**Amends:** ADR-023 (relocates the statistical-honesty gate; does not delete it)
**Builds on:** ADR-021 (measurement-first — vindicated, not reversed)
**Supersedes the premise of:** ADR-020 (equities live-routing path)
**Related:** ADR-002 (already superseded), ADR-005 (autonomy asymmetry), ADR-015 (continuous-strategy flywheel)

## Context

Sibyl has never been the operator's retirement plan. The real money is a
DCA'd index position; Sibyl is the top tier of a wedding-cake portfolio —
the satellite sleeve, funded with money whose loss changes nothing. Today
it is 99% paper, so the capital at risk is not merely small. It is zero.

Every design decision in this repo was nonetheless made as if capital
preservation were the objective. That mismatch is now measurable.

### Evidence

**The risk stack halts strategies for losing paper money.** Of 114
recorded kill-switch trips, 43 are capital-preservation halts
(`daily_loss` 24, `drawdown` 19) and both are still firing — most
recently 2026-07-30 and 2026-07-31. Each one stopped a strategy before it
could generate the settlements that would tell us whether it works. The
survivors of that filter are selected for low variance, not for edge.

**The scoring rule selects against the payoff shape a satellite wants.**
PSR and DSR are Sharpe-derived: they divide by total volatility and do not
care that the volatility is upside. A satellite sleeve should hold
positively-skewed positions — frequent small losses, rare large wins.
Ranking candidates by PSR systematically rejects exactly that shape. The
screening process is hunting for a lower-variance version of the index the
operator already owns.

**The statistical machinery is calibrated against the wrong error.**
Pre-registration, BH-FDR at q=0.10, DSR, minimum-observation floors: all of
it is Type-I error control, built to avoid declaring edge that is not
there. With zero capital at risk, a false positive costs a wasted paper
slot. A false negative kills a strategy that might have worked. The system
optimizes precision where it should optimize recall.

**Edge has never actually been measured.** 97.7% of crypto
`alpha_event_ledger` rows carry `market_price_cents = 50` — the paper
placeholder, not a real quote. Model-vs-market comparison, the only number
that answers "does this beat the market", is unavailable on essentially the
whole ledger.

**The designated high-upside sleeve has been dead for two weeks, and the
system said so in writing.** On 2026-07-31 all eight `sibyl-strat@` arms
were found KILLED — seven by a latched IPC halt reading
`shutdown: user shutdown`, one by consecutive errors — while `systemctl`
reported them active with `NRestarts=0`. The kill is persisted in
`kill_switch_state` inside each `data/dx_paper_alpaca_*_checkpoint.json`
and reloaded on start, so it survives restart with no re-arm path; the
engines cycle indefinitely generating zero signals and logging that fact at
`level:"info"`. The trade log holds 163 entries total, the last dated
2026-07-17, from two strategies that are not in the running set. The eight
arms running today have never placed an order.

The monitoring stack caught this correctly and completely. `sibyl monitor
dx-paper-health` — a detector built for precisely this failure — fired from
2026-07-26, reached the incident pipeline, and opened GitHub issue #1551
("dx-paper is selling nothing"), which has been open and re-reporting for
five days across 86 recorded occurrences. A second incident, #1532 ("paper
books frozen, no equity movement"), opened 2026-07-28. Four unit-liveness
incidents are open alongside them.

The detection gap is therefore not the problem. The problem is that a
"strategy has produced zero information for five days" incident is filed at
`warning`, in the same queue and the same visual weight as dozens of routine
notices — during a period when the tracker was carrying a 48-issue flood.
Severity did not encode consequence, so the signal was indistinguishable
from noise.

All of these share one root: the system is built to avoid being wrong, and
it succeeds by never being tested. Where it *was* tested and did report the
failure, the report was not ranked by how much it mattered.

## Decision

### D1 — The objective is to beat the market on calibrated bets

Not to maximize Sharpe. Not to minimize false discovery. Not to preserve
paper capital. A strategy's headline number is **edge versus the
market-implied price at decision time**, and its secondary number is
expected value. Where a market price exists, it is the benchmark; a model
that cannot beat the quote it traded against has no edge regardless of its
in-sample metrics.

This is a narrower and more demanding target than "positive PnL", and it is
deliberately achievable at small size: the claim is that calibrated bets can
beat a specific market, not that the sleeve can beat the index.

### D2 — Risk gates record; they do not enforce, in paper

In paper mode, `daily_loss`, `drawdown`, and the position-limit ladder emit
a `would_have_halted` observation and let the strategy continue. A 40%
drawdown that recovers is information; a halt at −5% is silence.

This does **not** apply to gates that protect correctness rather than
capital — kill switches for stale data, failed reads, unresolved account
bindings, and unowned positions stay fail-closed and stay enforcing. The
distinction: a gate that fires because the *strategy lost money* becomes an
observation; a gate that fires because *the system does not know what is
true* still stops everything.

### D3 — Two-stage gating: recall at discovery, precision at capital

Discovery screens wide and cheap: no pre-registration requirement, no DSR
floor, no minimum-observation gate. Anything that survives basic
correctness runs.

The full ADR-023 apparatus — pre-registration, PSR/DSR, BH-FDR, the
observation floors, operator sign-off — moves intact to the **capital
gate**, and nothing reaches real money without passing it. The machinery is
not wrong. It is in the wrong place, doing Type-I control at the stage
where Type-II errors are the expensive ones.

### D4 — Score on edge and EV; report skew separately

`model_performance_series` gains edge-vs-market and EV as the ranking
metrics for discovery. PSR/DSR remain computed and remain the capital-gate
criteria, but they no longer rank candidates. Skew is reported as its own
column rather than being silently penalized inside a Sharpe denominator.

### D5 — Derivatives are the designated alpha sleeve, and the current roster cannot deliver it

The instrument class is right: options carry genuine convexity and leverage
that a long-only cash equity book cannot reach, and that is the honest
basis for expecting the dx sleeve to compound faster than Festina.

The deployed strategies are not. `collar`, `protective_put`, `iron_condor`,
`vrp_harvest`, `calendar_spread`, and the CSP wheel are all either
short-volatility or explicitly capped-upside. Every one of them is a
premium-collection or insurance structure: many small wins, occasional
large loss, negative skew. That is the most conservative possible use of
options, and it is the opposite of the mandate in D1.

Repairing the engine therefore yields a working nickel machine unless the
roster changes too. The sleeve needs long-convexity arms — long gamma,
defined-risk debit structures, far-OTM converts — scored under D4, where
positive skew is an asset rather than a penalty.

**Caveat, stated so it is not rediscovered later:** buying convexity is not
automatically +EV. The favorite–longshot bias means cheap tails are
typically *over*priced, so a naive long-tail book bleeds. Convexity is
justified here as a payoff *shape* that the scoring rule should stop
punishing — not as a free source of edge. Long-convexity arms must clear
the same edge-vs-market bar as everything else.

### D6 — A killed engine must exit, and silence must outrank noise

Detection already works (see Context). Two separate defects remain — one
mechanical, one in how alerts are ranked.

Mechanical:

1. A latched kill terminates the process with a non-zero status. Today a
   killed engine keeps cycling, so `systemctl is-active` reports `running`
   and `NRestarts` stays 0 — systemd actively asserts health about a dead
   component. Exiting makes the unit state true.
2. `kill_switch_state` is not restored from checkpoint. Kills are decided
   from live inputs at startup, so a stale halt cannot outlive the
   condition that caused it. Restart becomes a real recovery path.
3. A killed or zero-signal engine logs at `error`, never inside an
   `errors` array on an `info` line.

Ranking — the defect that actually cost two weeks:

4. **Production of zero information is the top severity class.** A strategy
   that has placed no orders for N days, or a book with no equity movement,
   is not a `warning`. Under D1 the sleeve exists to generate observations;
   an arm generating none has failed totally, and it must outrank every
   routine notice in the tracker. Severity must encode consequence, not
   surprise.

The corollary is that incident-noise suppression is a correctness feature,
not hygiene. Issue #1551 was correct, timely, and invisible because it sat
in a 48-issue flood.

### D7 — Position ownership is a precondition, not an enhancement

Each engine currently syncs `local_positions` from the full account
position list, so with N engines on one account every engine claims every
position. All eight arms' checkpoints hold the same two short AAPL puts.
This is what produces the pre-flight `N unaccounted startup positions`
kills, and it makes per-strategy attribution fiction.

Orders must carry a strategy-scoped `client_order_id`, positions must be
attributed from it, and an engine must refuse to act on positions it does
not own. Until this holds, no dx measurement means anything and D1 cannot
be evaluated. It is the first work item, not a follow-up.

## Consequences

**Accepted:** far more strategies will lose money, visibly, and the paper
equity curve will get uglier. Roughly 95% of what runs will be garbage —
that is a search process working, not failing. Drawdowns will be deeper
because they will no longer be truncated by a halt.

**Preserved:** every fail-closed correctness gate, the ADR-005 operator
sign-off for live capital, and the complete ADR-023 statistical apparatus
at the capital gate. Nothing about the path to real money is loosened. The
change is confined to the paper stage, which is the only stage that
currently exists.

**Honest about paper's limits:** paper fills book at mid with no queue
position, so aggressive and illiquid strategies look better on paper than
they would live, and the gap widens with aggression. Kalshi binaries are
the partial exception — they settle 0 or 1, so the settlement signal is
honest even when the entry fill is not. That is a reason to weight the
Kalshi domains for edge measurement specifically.

**Sequencing:** D7 (ownership) and D6 (liveness) gate everything else —
without them the dx sleeve produces no trustworthy observations at all.
The placeholder-price fix gates D1 and D4, since edge-vs-market cannot be
computed against a 50¢ constant. D2, D3, and D5 follow.

## Revisit triggers

- The dx sleeve, once repaired, fails to clear a positive edge-vs-market
  over 100+ settled events → the instrument thesis in D5 is wrong, not the
  execution.
- Any domain reaches the capital gate → re-read D3 and confirm the full
  ADR-023 apparatus is actually being applied there, not skipped.
- Paper-to-live fill divergence exceeds the modeled cost on any promoted
  strategy → revisit the paper-fill caveat before promoting another.
