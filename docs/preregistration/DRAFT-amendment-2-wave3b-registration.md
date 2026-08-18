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

## DECISION 1 — the floor, re-based as a ratio (RESOLVED, operator 2026-08-18)

> **Resolution: retire `MIN_CREDIT_CENTS = 60`; freeze `MIN_CREDIT_RATIO =
> 0.10` on EXECUTABLE credit (`short_bid − long_ask`, the number the rule
> already computes); `SPREAD_WIDTH_DOLLARS` stays 5.** Operator approved the
> re-parameterization direction 2026-08-18; a 7-leg panel reviewed the analysis
> the same day (Kimi transport-failed; 6 legs responded, all 6: keep $5, do not
> narrow; 4 of 6 named 0.10 as the value).

### How this number was arrived at, including two retracted analyses

The trail is recorded because both retractions changed the recommendation and a
frozen parameter should carry its own history:

1. **Retracted:** "narrow the spread to $2–3 to lower the breakeven." Computed
   by holding the credit FIXED while shrinking the width — a market no one
   quotes. Live quotes (2026-08-18, SPY 768.27, Sep-18 chain): credit scales
   with width (15.5c/$1 … 71.5c/$5 at mid), so the credit-to-width ratio is
   nearly flat across widths and narrowing buys nothing — while the crossed
   spread (~5c/round trip regardless of width) consumes ~30% of a $1-wide
   credit vs ~7% of a $5-wide. Both effects favor width. **Width stays $5.**
2. **Retracted:** "breakeven win rate is width-invariant, exactly
   `1 − credit/width`." Panel-corrected: that expression is the required win
   rate under a BINARY approximation (every loss a max loss), not the
   probability of profit. The true breakeven is a PRICE, `K_short − credit`,
   which falls as width grows; measured against the chain's own density the $5
   structure has ~0.5pp HIGHER P(profit) than the $1. Same conclusion, honest
   basis.

### What the ratio floor encodes

`MIN_CREDIT_RATIO` is `1 −` (binary-worst-case breakeven), so **0.10 pins the
worst-case required win rate at 90%** — at ANY width, which is the point: the
old absolute floor was a width filter in disguise (60c is reachable at $5 and
unreachable at $2, so a width change would have silently disabled the arm).

The floor is a **feasibility and payoff-shape guardrail, not an edge
estimator** (panel, unanimous where addressed). At mid the risk-neutral value
of the vertical IS the credit, so demanding a ratio much above the market's own
(~0.12–0.14 executable on 2026-08-18) is demanding to be paid through a fair
market at entry — but the arm's thesis earns by HOLDING (realized under
implied), not at entry. 0.10 was chosen over the also-proposed 0.12 for exactly
that reason, and over 0.08 because nothing observed justifies going lower.

### Calibration contamination, declared

The value 0.10 was chosen after observing live quotes. Those observations are
therefore **calibration data, excluded from all subsequent performance
inference**: 43c, 48c (2026-08-17, manual), 59c (2026-08-17, manual), 57c
(2026-08-18, the first counted session — its green `no_trade` row stands as
recorded), and the 69–73c dry-run quotes of 2026-08-18. Against the frozen
floor: 43c and 48c would still decline (ratio < 0.10); 57c, 59c and 73c would
trade.

### What the arm IS, stated for the record

> A bet that index put premium is systematically rich (VRP / downside-risk
> premium — the panel notes the harvest mixes variance, skew/jump and equity
> premia, so "downside-option-risk-premium" is the honest label).
> `MIN_CREDIT_RATIO` does not create that edge and cannot certify it; the
> hypothesis is tested only by post-amendment realized P&L against the declared
> control.

---

## DECISION 1b — aggregate open-risk cap (RESOLVED, operator 2026-08-18)

> **Resolution: `AGGREGATE_OPEN_RISK_CAP_PCT = 0.10` of the sleeve base
> ($1,000 on the $10,000 sleeve), frozen.** Mechanism shipped by PR #1891
> ahead of this amendment — it is a refusal that cannot bind until fills
> exist, so shipping first changed no recorded evidence.

The per-order cap bounds ONE order at 10% of the sleeve; nothing bounded the
SUM, and one position per day at 25–50 DTE accumulates to ~30 concurrent
spreads ≈ 128% of the sleeve in defined risk, every order individually legal
(panel finding, two legs independently; the 2026-07 sizing incident was the
same shape one level down). The cap refuses a new order when
`open + new > cap`, recording the coded green decline `position_limit`.

Properties that matter to the evidence:

* open risk is read from the arm's **own session rows**, never the shared
  broker account, so no arm is charged for another's book;
* `unknown` rows **consume budget** until their legs' expiry — a maybe-live
  position priced as flat would be the phantom-flat lie with a budget attached;
* at ~$427 per spread the cap admits ~2 concurrent positions, so after two
  fills the arm legitimately declines (`position_limit`, green) until the book
  rolls off — the five-session streak can complete on those declines, which is
  intended: the fill requirement is already satisfied by then.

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

1. ~~Decision 1 — the floor~~ **RESOLVED**: `MIN_CREDIT_RATIO = 0.10`
   executable, width stays $5 (operator 2026-08-18; panel 6/6). The
   implementing code change ships WITH this amendment's filing, not before —
   the floor is a frozen parameter and `MIN_CREDIT_CENTS = 60` governs until
   then.
2. ~~Decision 1b — aggregate cap~~ **RESOLVED**: 10% of sleeve base
   (mechanism already live via PR #1891; the value is hereby frozen).
3. ⚠️ Decision 2 — family composition / control construction. Still open,
   still the operator's.
4. The arm must reach **5 green sessions AND ≥1 verified fill**
   (`evaluate_registration` returns `may_register=True`). Not yet true: session
   1 of 5 recorded 2026-08-18 (green, no_trade/no_signal, 57c declined under
   the still-governing 60c floor).
5. First look date, derived from the accrual clock once (4) is met.
6. The evaluability floor for Wave-3b, which should NOT simply restate M2's
   "≥30 rows" — that bar is satisfiable by an arm that never traded, as the
   M2 note in ADR-026 already records.
