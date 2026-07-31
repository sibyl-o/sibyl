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

---

## Amendment 1 (2026-07-31) — the measurement precondition

A seven-leg expert panel was asked to attack this ADR rather than validate it.
Six answered. The convergence was strong enough to change the plan, and the
central objection is correct: **this ADR optimizes the wrong layer.**

The argument, in its sharpest form: there is no hidden pile of true edges being
blocked by DSR gates. There is negative live IC in the flagship, placeholder
prices in crypto, and a weather domain that has never been scored. Widening
discovery against a broken scoreboard multiplies candidates, not knowledge.
D1 names an objective — edge versus market-implied price — that cannot be
computed today for most of the system. It is a mission statement, and the
instrument it requires should have been the first decision, not an assumption.

A second objection lands just as hard and is self-inflicted: **D2's
`would_have_halted` stream has no designated consumer.** This ADR diagnoses a
noise flood and then authors another one.

### D0 (new, and it gates everything else)

No discovery widening until at least one domain carries a paired
market-vs-model score on settled events. Until D0 holds, D3 and D5 are
suspended.

The instrument mostly exists. `ShadowForecaster` already scores a challenger on
production's own tick with perfect same-tick pairing; it has only ever been
pointed at challenger *models*. Registering the market itself as a permanent
shadow citizen (`model_id = "market"`) turns every settlement into a paired
observation and makes D1 computable. Pairing on the same event is also the
maximum-power statistical design available.

### D2 (revised) — gates stay enforcing; the counterfactual is the deliverable

The original text made paper risk gates advisory. That discards information.
The 43 capital-preservation halts are data about strategy loss profiles, and
the question "is the risk model calibrated?" is answerable and worth answering.

Revised: gates keep firing, but a halt spawns a shadow tracker that marks the
position to settlement as if the halt had not fired. After N halts this yields
a confusion matrix of halt correctness. If most halts were premature, the
original D2 is vindicated on evidence and gates can go advisory. If most were
correct, the risk model is one of the system's more valuable components and
making it advisory would have destroyed that.

This also removes the un-consumed `would_have_halted` stream: the consumer is
the confusion matrix.

### D3 (revised) — recall widening is deferred, and bounded by throughput

Suspended until D0. When it resumes, the binding constraint must be respected:
the scarce resource is not statistical permissiveness but **confirmation
throughput and operator attention**. Issue #1551 re-fired 86 times unread — the
system has already measured where the bottleneck is. Discovery volume is
therefore capped by forward-gate capacity (candidates/month ≤ what can actually
be confirmed), and candidates are weighted by cost-of-confirmation. A domain
requiring more than 12 months to reach significance at plausible edge sizes is
labelled a hobby, not a sleeve.

### D5 (revised) — measure the tail premium before buying tails

Suspended until the favorite–longshot premium is measured on the venue where
settlement is honest. Bin Kalshi contracts by implied probability, plot settle
frequency against implied, and compute net EV of cheap tails after fees. Only a
slice where the market's tails are *under*-priced justifies a long-convexity
arm there.

The fee schedule inverts the original intuition and this is decision-changing:
Kalshi's fee is approximately `0.07 × P × (1−P)`, rounded up. On a 50¢ contract
that is ~2¢, about 4% of premium. On a 5–10¢ contract it is ~1¢ — **10–20% of
premium.** The schedule taxes cheap tails hardest, which is precisely what a
long-convexity arm would buy. Convexity on Kalshi needs either a large true
edge or maker fills, and the paper fill model has no queue, so the maker case
cannot currently even be represented.

Also recorded, against sunk-cost reasoning: the existing all-short-vol roster
is the one options edge with genuine literature support (the volatility risk
premium). It failed operationally, not strategically.

### D8 (new) — subtraction machinery

This ADR only added. There were no decommission criteria anywhere, which is how
a system reaches seven domains with measured skill in none.

Per domain, compute events/quarter, minimum detectable edge at feasible n, and
cost of the forward gate. Below threshold, demote to data-collection-only.
Sleeves that cannot beat their naive baseline under paired scoring are archived.
Baselines are cheap and have never been established: climatology for weather,
market-price-as-prediction, uniform-over-bracket.

Subtraction is sequenced after measurement, deliberately. Five of seven domains
have never been scored, so cutting now would be cutting on vibes — and might
remove the one domain that works.

**Gate-calibration regression test:** replay v7's discovery-stage metrics
through the current promotion gate. Its train Rank IC was 0.139 and its live IC
is negative on 12k+ observations. If the current gate would not have flagged
that, the gate cannot detect its own most expensive failure mode, and no
downstream decision in this ADR is trustworthy.

### D9 (new) — fill realism is a gate, not a footnote

Paper books at NBBO mid with no queue position, which systematically overstates
exactly the aggressive and illiquid strategies discovery will now favor. Every
discovery metric is reported under three fill scenarios (optimistic / base /
pessimistic). Re-run historical discovery candidates under pessimistic fills; if
little EV survives, the simulator was the alpha.

### What survives unchanged

D6 and D7 were endorsed by every leg that addressed them, and D7 remains the
hard precondition. D4's argument that Sharpe-derived metrics penalize the payoff
shape a satellite wants stands — but it ranks nothing until D0 makes edge
computable.

### Sequence

1. D0 — market as permanent shadow forecaster (~1 day)
2. The ~23,000 crypto ledger rows that already carry real prices — analyzable
   today, no backfill, and they indicate whether backfilling the other 97.7% is
   worth doing at all
3. Naive baseline zoo (~1 day)
4. Weather CRPS scoreboard — one migration plus a retroactive scoring pass
5. Fee-aware EV using the real Kalshi fee curve
6. Then D8 subtraction, on evidence
7. Then, and only then, D3/D5

### Postscript: the resource-allocation inversion

While gathering evidence for this amendment, the two largest memory consumers on
the production box were found to be the weather paper traders (~21.8 GB) and the
crypto tournament runners (~21.7 GB) — the two domains that have produced no
measurements at all. Consumption was inversely correlated with information
produced. The proximate cause was a shared `TTLCache` that never reclaimed
write-only keys, fixed separately, but the allocation pattern is the same one
this amendment is about.

---

## Amendment 2 (2026-07-31) — the measurement existed; it does not say what I first claimed

This amendment was drafted asserting that the crypto model has "decisively
negative skill versus the market" and is therefore "a subtraction candidate on
evidence." A six-leg panel rejected that unanimously, and re-checking against the
database confirmed they were right. What follows is the corrected version.

### What is actually true

ADR-027's premise — that edge has *never* been measured — is wrong.
`model_performance_series` has held a market-relative result since 2026-07-11:

```
crypto_v16b v0     116 windows, 22,809 events, computed 2026-07-03 .. 07-11
  model RPS   0.3134
  market RPS  0.1191
  rps_skill  -0.1990    (event-paired mean; sd 0.0579 across windows)
```

The instrument is well built, and I verified the parts I doubted:
`_market_rps_for_event` normalizes the market ladder by Σp *exactly as* the model
vector is normalized, so vig divides out and the comparison is fair;
`_dedupe_earliest_per_contract` collapses the paper daemon's ~377 re-emissions per
contract to one settled row; placeholder rows make an event market-ineligible so
they cannot contaminate the baseline; `rps_skill` is a paired per-event mean.

(The reported −0.1990 and the difference of means −0.1943 both appear in the
table and both are correct: the former is event-paired, the latter is
window-weighted. Cite the paired figure.)

### Why this does NOT justify subtracting crypto

**RPS is the wrong estimand.** Full-ladder ranked probability score measures
distributional forecast skill. The sleeve does not buy the ladder; it places
selected bets where model and market diverge past a threshold. A model can be
worse across the whole ladder and still have exploitable edge on the subset it
would actually trade — and, symmetrically, can beat the ladder and still lose
after fees. The honest bar under D1 is **post-fee expectancy on the bets the
policy would place**, which has never been computed.

**It is the wrong model.** `crypto_20260704_1900` has 355 RPS rows and **zero**
market-scored ones — it has never been benchmarked against the market at all,
and it is the model producing 342,780 of the ledger's rows. Killing "crypto" on
`crypto_v16b`'s score while a different, unscored model carries the traffic is a
category error.

**It is a nine-day window.** The scored series runs 2026-07-03 to 07-11 — before
the ladder-completion rollout, at ~1,500 rows/day, against a deployment now running
~20× that volume with a different model mix. The finding is
"crypto_v16b, early July, on fully-quoted events", and it must carry all three
qualifiers.

**The scored set is liquidity-selected.** Scoring requires every bracket to carry
a real price, which selects the heavily-quoted partitions where the market is
sharpest. There is a partial defence — placeholder-priced events are not
tradeable either, so the scored population may *be* the tradeable population —
but that has not been checked, and it is one join away (compare scored vs
unscored settled events on spread, volume, bracket count).

**The normalization worry is bounded, not fatal.** Vig-induced RPS distortion is
order v², i.e. 0.001–0.02 units against a 0.199 gap — at most 5–10%, and I
verified both ladders are normalized identically anyway. The sign survives.

### What DOES justify acting on crypto — and it is not the RPS number

The real case is operational, and it does not depend on the scoreboard being
right at all:

1. **Zero executed trades.** 1,003,057 ledger rows since 2026-07-16 with zero
   realized PnL and zero `cost_cents`. The domain produces predictions that never
   become orders.
2. **No bracket carries a real decision-time quote** since 07-16 — see the
   root cause below. The domain cannot currently express or evaluate an honest
   trade decision, whatever the reason.
3. **It is the largest compute consumer on the box**, for output nobody can score.
4. The one functioning paired instrument, on the last era where it had inputs,
   reports negative by a 2.6× RPS margin — too large for any artifact identified
   above to flip the sign.

That stack survives the discovery of a bug in any single element. An argument
resting on −0.199 collapses the moment someone finds a flaw in the scorer.

### D0 contradiction — surfaced by the panel, resolved here

Amendment 1's D0 permits no discovery widening until **one domain carries a
paired market-vs-model score**. Crypto is the only domain that has ever carried
one: weather's 14 CRPS rows are *absolute*, not market-relative; MLB's brier and
equities' rank-IC rows likewise have no market baseline.

So subtracting crypto would leave **no** domain satisfying D0 and would freeze
discovery system-wide. That is not the intent. D0 is therefore amended: the
requirement is that **some domain carries a live paired score**, and restoring
crypto's market-eligible scoring is the cheapest path to satisfying it — which
makes the repair below a D0 prerequisite rather than a nice-to-have.

### D10 (revised) — an instrument without a consumer is functionally absent

The draft's lesson was "read the instrument before declaring it missing." Every
panel leg called that insufficient, and they are right: it is an attention-based
control, and attention-based controls fail on drift. Three false claims in this
ADR were each one `SELECT` from being avoided, and the next author will not run
that SELECT either.

Two clauses instead:

- **Measurement claims in an ADR must cite the query and timestamp that checked
  them.** All three refuted claims asserted absence without evidence of looking.
- **A measurement with no consumer does not count as measured.**
  `model_performance_series` has no alert, no digest, no gate. Wire the scoreboard
  into the 9am digest and page when a paired CI excludes zero, or the same
  failure recurs the moment attention moves. This is the same defect as GitHub
  #1551 — a correct detector reporting into a void — where the void was a
  database column rather than an issue tracker.

And a corollary the panel named that I had not: **the first read of a
long-unread instrument is a hypothesis, not ground truth, until the code that
writes it has been read.** I cited this number before reading
`compute_scalar_bracket_scoreboard`; the reading happened to vindicate it, which
is luck, not method.

### Correction to this ADR's own Context

The claim that weather's CRPS scoreboard "does not exist in the database" was
checked against a table named `weather_crps_scoreboard`. Weather CRPS lives in
`model_performance_series` under `metric_kind='crps'`: 14 rows, `weather_v2`,
372 events, mean CRPS 2.923. Weather has been scored. That false claim was
load-bearing for the "five of seven domains unmeasured" argument.

### Sequence

1. Fix the synthesized-bracket price (root cause below). This is a D0
   prerequisite, not a follow-up.
2. Score the *live* model (`crypto_20260704_1900`) against the market. Until then
   no subtraction decision names the right subject.
3. Backtest the trade filter on the healthy-era window: post-fee expectancy on
   the contracts it would actually have selected, at ask not mid, with Kalshi's
   `0.07·P·(1−P)` rounded up — which is 10% of premium at 10¢ and 50% at 2¢, and
   kills any "the edge is in the cheap tail" rescue before it reaches the data.
4. Run D3's abstention curve: skill *conditional on trading* is the satellite
   object.
5. Only then decide. And frame it as a **gate, not a verdict** — the surface is
   paper, so subtraction is cheap to reverse. Re-entry criteria: price capture
   restored, live model market-scored, filter backtest positive after fees.

### What this episode cost, recorded deliberately

Three amendments in one day, each reacting to a fresh query. The ADR is being
used as a changelog for SELECTs. The missing artifact is a **measurement
inventory** — every metric table, its coverage, its consumer — which should
precede any further strategy drafting. 857 series rows against 1,011,110 settled
ledger rows is under 0.1% instrumentation coverage, and that ratio, not any
single domain's skill, is the binding constraint on the whole ADR-027 program.

### Root cause of the "0% price capture" — corrected 2026-07-31, after drafting

This amendment was drafted describing the placeholder prices as a **dated
regression** — 97.9% real on 06-29 falling to 0.0% from 07-16, with a ~20×
volume jump. That reads exactly like a broken feed, and I wrote it up as one
twice. It is not.

`live_trader.py:5707` — the ADR-023 P1b crypto end-of-cycle pass synthesizes a
`Signal` for **every** bracket of a partition, so the partition is complete and
therefore scoreable:

```python
price_cents=_CRYPTO_LADDER_UNKNOWN_PRICE_CENTS,   # line 265: == 50
strategy="crypto_full_ladder", quantity=0,
metadata={"record_only": True}
```

The constant is *named* UNKNOWN — the code is being honest that it has no quote
for brackets the trader never evaluated; it iterates `latest_partition()`, which
yields model probabilities with no market data in scope. That 50 flows through
`_record_alpha_prediction` (`market_price_cents=signal.price_cents`) into the
ledger, and `_market_rps_for_event` disqualifies an event if **any** bracket sits
at exactly `_PLACEHOLDER_MARKET_CENTS` (50).

**So the feature that completes the ladder so a partition can be scored is the
feature that disqualifies it from market-relative scoring.** One synthesized
bracket poisons the event. Those dates are deploy dates, not breakage dates.

A second, independent defect: **50 is an unusable sentinel because it is also a
legitimate price.** A bracket the market genuinely quotes at 50¢ is
indistinguishable from "no quote" and silently disqualifies its own event. The
symptom of that false positive is silence, so nobody would ever see it.

Remedies, in preference order:

- **(a)** Plumb the real quote into the synthesizer. The scanner already sees
  these markets. Only this option *restores* market scoring rather than merely
  un-breaking eligibility.
- **(b)** Write NULL rather than 50 for unknown. Two lines, fixes the
  false-positive permanently, worth doing regardless — but on its own the event
  stays market-ineligible, so it does not restore scoring.
- **(c)** Score the priced subset instead of disqualifying the event. This
  changes the estimand (RPS over a partial partition is a different object) and
  needs its own justification.

(a) + (b) is the fix.

**Method note, recorded because it cost two amendments.** "When did it change?"
is fast and powerful — the daily breakdown localized this in about ninety
seconds — but it answers *when* while quietly implying *something failed*. I
never asked what shipped on those dates. A date-localized change is a prompt to
read the deploy log, not a diagnosis.
