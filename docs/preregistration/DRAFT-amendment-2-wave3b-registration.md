# DRAFT — §9 Amendment #2: Wave-3b registration

**Status: DRAFT. Not appended to the frozen protocol. Not in effect.**

Amendment #1 authorized Wave-3b's *construction*, explicitly not its verdicts:

> *"Wave 3b's own first look date, family membership and evaluability floor are
> pre-registered by a subsequent §9 amendment BEFORE its first observation —
> this entry authorizes the campaign's construction, not its verdicts."*

This draft is that amendment. It carries **two decisions that are the
operator's**, marked ⚠️ below. Both are pre-registration choices, and a
pre-registration choice made by whoever happens to be writing the code — after
looking at the data — is exactly what the protocol exists to prevent. They are
laid out with the evidence and left open.

---

## Background: what the producer proved on 2026-08-17

The producer tier was rebuilt after the finding that 9 of 11 Wave-3 arms had
never placed an order while the measurement timers scored them anyway. As of
2026-08-17 the rebuilt producer:

* placed the first defined-risk multi-leg position in the system's history
  (SPY 750/745 put vertical, filled, closed, account flat);
* ran unattended on gmk end-to-end and recorded a correct session row
  (`GREEN (no_trade/no_signal)`, exit 0);
* is armed on `sibyl-sleeve-producer.timer`, first counted session
  **2026-08-18 11:00 EDT**.

Registration additionally requires ≥1 **verified fill** (an exchange order id
and a max loss inside the sleeve cap), which has not yet occurred on the
campaign arm.

---

## ⚠️ DECISION 1 — `MIN_CREDIT_CENTS`, and what it actually encodes

`MIN_CREDIT_CENTS = 60` was chosen to exclude the 34c/share verification trade,
whose ~14:1 risk/reward was indefensible as a strategy. That reasoning was
sound but incomplete, because **the floor is not a preference about credit — it
is a breakeven-win-rate assumption:**

| floor | reward | risk | breakeven win rate |
|---|---|---|---|
| 40c | $40 | $460 | **92.0%** |
| 50c | $50 | $450 | **90.0%** |
| **60c (current)** | **$60** | **$440** | **88.0%** |
| 70c | $70 | $430 | 86.0% |
| 80c | $80 | $420 | 84.0% |

*(binary approximation: win the credit, or lose the full width. Conservative —
between the strikes the loss is partial.)*

**Observed on 2026-08-17**, three live evaluations of the actual structure:

| time (ET) | credit offered | result |
|---|---|---|
| 13:20 | 43c | declined |
| 15:03 | 48c | declined |
| 16:15 | **59c** | declined by one cent |

### The trap to avoid

The obvious response — lower the floor so the arm can fill — is **backwards**.
Every cent off the floor RAISES the win rate the arm must achieve to break even.
Lowering it buys fills by making each trade worse, and it would be a parameter
chosen by looking at the data, which is the definition of the thing
pre-registration prevents.

### What the numbers say about the structure

Against a lognormal, P(SPY expires above the 750 short strike) at 25 DTE from
773.28:

| IV | win rate | vs the 88% the 60c floor demands |
|---|---|---|
| 10% | 87.6% | below |
| 12% | 83.1% | below |
| 14% | 79.3% | below |
| 18% | 73.4% | below |

At no plausible IV does the structure clear its own breakeven under a lognormal.

**This does not refute the arm** — the lognormal assumes *no VRP by
construction*, and VRP is precisely the hypothesis. What it does is name what
the arm actually is:

> **a bet that index put premium is systematically rich, where
> `MIN_CREDIT_CENTS` sets how much richness is demanded.**

### The decision

The floor should be pre-registered as a statement about **required VRP**, not
about credit. Options, none recommended here:

* **(a) Keep 60c.** Demands ~88% breakeven — i.e. a substantial VRP premium over
  the lognormal-fair credit. Risks the arm never filling, in which case the
  five-session gate completes on green declines and registration still cannot
  proceed (it requires a verified fill). The gate would be working correctly and
  the campaign would remain stuck.
* **(b) Raise it.** Demands more VRP, fills more rarely, but each fill is a
  stronger test of the hypothesis.
* **(c) Lower it.** Fills sooner, requires a higher win rate per trade, and is
  the option most contaminated by having looked at today's three observations.
* **(d) Re-specify the structure** (width, OTM fraction, DTE) so that a
  defensible floor is reachable, and re-derive the floor from the new geometry.

⚠️ **Operator decision.** Whichever is chosen, the amendment should record the
breakeven win rate it implies, so the number is defensible later rather than
merely frozen.

---

## ⚠️ DECISION 2 — a one-member family produces a vacuous verdict

Amendment #1 fixes the successor's control as the equal-weight mean of the
members evaluable on each date. **With one member that control is identical to
the member**, so member-minus-control excess is identically zero, variance is
zero, and §4 evaluability fails — while M2's letter ("≥30 rows on the control
and ≥1 member") *passes*.

That is the precise shape of failure this whole campaign was rebuilt to
eliminate: a gate reporting a pass on evidence that cannot support one.

Options, none recommended here:

* **(a) Wait for a second producing arm** (plan step 4 adds arms in-process).
  Registration waits; the clock does not start.
* **(b) Register against a non-member yardstick** — e.g. `benchmark_putwrite`
  rather than the members' own 1/N mean — so one member is coherent. This
  changes what "excess" means and must be stated explicitly.
* **(c) Register two members at once**, requiring both to clear the
  five-session + verified-fill gate first.

⚠️ **Operator decision**, because it determines what the campaign measures.

---

## Not in question (proposed as written)

* **(a) Effective** on the implementing PR's merge date, **forward-only**. The
  clock starts at the first recorded observation date after this amendment.
  Deliberately: the arm necessarily accrues session rows and possibly NAV rows
  BEFORE registration, since the five-session proof requires it to trade. Those
  pre-registration rows are **not importable**, which extends amendment #1's
  "no back-dating, no pre-accrual" to the case it does not name.
* **(b) Membership freeze.** The family is fixed by this amendment. Adding an
  arm later requires a further §9 entry, and each arm must clear the
  five-green-sessions + ≥1-verified-fill gate before it may be added.
* **(c) First trade is a prerequisite.** Never again commit a 30-day window to
  an arm that has not traded — the rule that `evaluate_registration` enforces.
* **(d) Panel review** of the implementing PR, 7-leg, per standing practice.
* **(e) No historical rewrite.** No Wave-3 row, look table, manifest row or
  booking convention is altered.

---

## Open items that must close before this can be filed

1. ⚠️ Decision 1 — the floor, as a stated VRP requirement.
2. ⚠️ Decision 2 — family composition / control construction.
3. The arm must reach **5 green sessions AND ≥1 verified fill**
   (`evaluate_registration` returns `may_register=True`). Not yet true: the
   first counted session is 2026-08-18.
4. First look date, derived from the accrual clock once (3) is met.
5. The evaluability floor for Wave-3b, which should NOT simply restate M2's
   "≥30 rows" — that bar is satisfiable by an arm that never traded, as the
   M2 note in ADR-026 already records.
