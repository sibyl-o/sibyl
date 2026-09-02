# §9 Amendment #2 — Wave-3b registration (filed 2026-09-02)

**Status: FILED 2026-09-02 — effective on the implementing PR's merge date,
forward-only.** The dated §9 entry in
`docs/preregistration/2026-08-19-decision-protocol.md` points here; this
document's sha256 is pinned in
`src/sibyl/trading/sleeves/campaign.py::WAVE_3B.amendment_sha256` and
re-verified by `tests/unit/trading/sleeves/test_campaign_record.py` and by the
weekly accrual health check — an edit to this file without a re-pin (a §9
event) is a red test AND a paged detection.

Amendment #1 authorized Wave-3b's *construction*, explicitly not its verdicts:

> *"Wave 3b's own first look date, family membership and evaluability floor are
> pre-registered by a subsequent §9 amendment BEFORE its first observation —
> this entry authorizes the campaign's construction, not its verdicts."*

This document is that amendment. It carried two decisions that were the
operator's; both were RESOLVED by the operator (2026-08-18/19) and are recorded
below with their full history, including the retracted analyses — a
pre-registration choice made by whoever happens to be writing the code, after
looking at the data, is exactly what the protocol exists to prevent, so the
trail of who decided what, when, and on which evidence stays in the record.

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

## DECISION 2 — control = external benchmark (RESOLVED (b), operator 2026-08-19; panel-hardened)

> **Resolution: Wave-3b's control is the external series `benchmark_putwrite_v2`,
> not amendment #1's per-date member mean.** Chosen by the operator 2026-08-19
> after a written pros/cons walkthrough; a 7-leg panel then attacked the
> decision and every leg endorsed the DIRECTION while rejecting parts of the
> original rationale and demanding the clauses below. What the panel killed is
> recorded alongside what survived, because a frozen parameter should carry
> its own history.

### 2.1 Supersession (append-only-clean)

This amendment is the subsequent §9 entry authorized by amendment #1(c). It
AFFIRMS amendment #1's authorization of Wave 3b as a new family with its own
membership, accrual clock, first-look and evaluability floor. It SUPERSEDES,
**for Wave 3b only**, amendment #1(b)'s words "its own `control` construction
as above," insofar as they bind Wave 3b's control to the per-date
evaluable-member mean of amendment #1 clause 2. Amendment #1's text is not
altered; under §9's append-only rule this entry overrides it prospectively.
Amendment #1's isolated-measurement-base and producer-liveness requirements
remain binding. **Wave 3 is untouched**: family, members, m = 11, control
construction (including intersection semantics), gates, thresholds, look
dates and accrued series remain exactly as frozen.

This supersession is an **estimand choice for a family that will start at
N = 1** — not a correction of Wave 3, not a retroactive edit of amendment #1,
and deliberately NOT called a "spec-bug fix" (panel: that framing was
protocol-laundering; the honest sentence is that opening at N=1 with the
edge-vs-market question makes #1's internal control unusable, and waiting for
N≥3 was the rejected alternative).

Why the internal control cannot serve: at N=1 it equals the member and excess
is identically zero (the paired statistic is not merely uninformative but
non-computable); at N=2, excess_A ≡ −excess_B on every co-evaluable date; and
at EVERY N the per-date excesses sum to zero, so the construction can only
rank members — it can never measure value added over an outside alternative,
which is the question this campaign registers. A future §9 entry MAY add the
internal mean as a SECOND, comparative control once N ≥ 3 (it is persisted as
`control_1n_w3b` — a reserved, ranking-only series, never a trial); this
amendment does not preclude that.

### 2.2 Disclosure — what was observed before this choice

Before this amendment was drafted the operator had observed: two producer
sessions of the candidate member (2026-08-18 green `no_trade` at a 57c
declined quote; 2026-08-19 pending at drafting time), zero verified fills,
zero NAV return rows, the four calibration quotes named in Decision 1, and
the existence and row-count of the v1 benchmark series. **No member-vs-
benchmark return, delta, or statistic of any kind was computed before this
choice.** The N=1/N=2 degeneracy argument is algebraic and does not depend on
any of those observations, but the TIMING and the SELECTION of this
particular comparator occurred after them. This amendment does not claim
retroactive compliance with amendment #1's "before its first observation"
sentence; instead, all member rows dated before this amendment's effective
time are calibration/liveness records excluded from confirmatory inference.

Alternatives considered and rejected: zero/cash control (answers only "beats
doing nothing"); SPY total return (wrong risk family for a short-vol claim);
waiting for N≥3 under the internal control (months without accrual, and the
internal control remains ranking-only at every N); registering two members at
once (a two-member internal control is exactly zero-sum).

### 2.3 The control object, frozen by value

`benchmark_putwrite_v2` — produced by `scripts/write_benchmark_putwrite.py`
at the merge SHA of PR #1896, from the CAPITAL-HONEST engine (the v1 series'
engine had three forms of lookahead — future P&L credited at entry, no
collateral reservation across overlapping trades, future-dated DD events —
found by this amendment's own panel review and confirmed against source; the
587 v1 rows are retired, frozen on disk, never extended, and never pair).

Configuration, frozen by value: 10-delta cash-secured SPY put-write; Monday
entries; third-Friday-next-month expiry; VIX<30 at entry; VVIX absent ⇒
permissive; 12%/90-day rolling DD kill (events dated at the settlement bar);
$100,000 bankroll; aggregate committed collateral ≤ 70% of settled bankroll
(full-strike reservation, premium not netted — coupled with
premium-credited-at-settlement, a conservative pairing whose ~sub-contract-
granularity sizing effect is a DISCLOSED limitation, direction: benchmark
slightly weaker); 1.5% entry slippage; $0.65/contract; no DCA;
realized-at-expiry step convention with producer-stamped `realization: true`
window edges.

**Freeze mechanics**: any change to the producer code, configuration, source
data semantics, or any rewrite of a benchmark row already inside a paired
window requires a new §9 entry and a NEW series name. The look artifact
records the SHA-256 of the benchmark JSONL at every look. The producer is
fail-soft (a missing parquet withholds the day); the CONSUMER is fail-closed:
a missing benchmark row on any date inside a would-be window makes that
window non-evaluable, counted and reasoned, never bridged — a fail-closed
gate cannot sit on a fail-soft control without this clause.

### 2.4 Analysis unit and evaluability — WINDOWS, not days

The confirmatory unit is the complete benchmark-realization window
(τ_{k−1}, τ_k]: both series compounded over the same benchmark-grid dates,
the member's window return minus the benchmark's, one delta per window.
Panel, unanimous: pairing daily marks against a step series counts every
calendar day as an observation while the benchmark's information arrives
~monthly — effective n inflated up to ~21×, and every variance-bearing
statistic (t, PSR, DSR) is miscalibrated. **Daily paired series are
descriptive only and carry no decision authority.** No PSR/DSR is ever
computed on benchmark or excess returns; DSR remains on the member's own
daily net-of-cost returns.

Window rules (implemented in `sibyl/monitoring/window_pairs.py`, each pinned
by a mutation-verified test): edges from producer flags only; the partial
segments before the first and after the last realization are excluded; the
benchmark prehistory never pairs, including windows that OPENED before the
member's first observation; a member gap inside a window excludes that window
(counted + reasoned, never imputed).

**Inference**: the exact one-sided sign-flip randomization test over the K
window deltas — full enumeration, no RNG, identity assignment included (p is
never 0), re-runs to the identical digit. **Evaluability floor: K ≥ 6
complete post-cutover paired windows** (FROZEN — operator 2026-08-19; panel
range was 6–12. At monthly realizations K=6 ≈ six months to first look; the
minimum attainable p at K=6 is 1/64 ≈ 0.016, so a 0.05-level verdict is
attainable but only by a uniformly positive record). Below the floor NO p-value is produced. The M2-style "≥30 daily rows
on the control" is explicitly NOT the Wave-3b gate: 30 daily rows against a
step series is 0–2 real observations, and the 587-row v1 prehistory would
have satisfied it on day one.

### 2.5 What excess means here, and what it cannot mean

The registered question: *does the member sleeve earn a higher
realization-window return than this specific filtered 10-delta put-write
backtest?* It is NOT same-risk alpha, NOT "beats naive put-selling" in
general, and NOT a family ranking. Excess mixes, inseparably: structure
(defined-risk spread vs cash-secured), delta selection (15–20δ vs 10δ),
capital utilization (≤10% aggregate defined risk vs ~70% notional
reservation), paper-vs-backtest frictions (unsigned: paper fills are
optimistic, the backtest charges modeled costs), and the benchmark's own
VIX/DD overlay timing.

**The overlay confound has a KNOWN SIGN and is stated here**: the benchmark
abstains (returns 0) precisely in high-VIX and post-drawdown regimes — the
richest expected-premium windows for short-vol — while the member trades
through them. An always-on member therefore carries a structural
positive-excess tilt vs the filtered benchmark. Every look reports the
in-market / flat-from-filter / flat-from-kill date counts, and a
benchmark-active-only split of the deltas is a pre-registered DESCRIPTIVE
secondary (never in the BH family). Percent returns do not risk-match a
$100k cash-secured book to a $10k defined-risk sleeve: contract granularity,
fixed per-contract costs, and kill-geometry differences survive
normalization and are reported as limitations; a risk-normalized sensitivity
(excess per unit max-loss) accompanies each look, descriptive only.

### 2.6a The session reconciler (supersession of session rows)

Before each session's gates, the reconciler
(`sibyl/trading/sleeves/reconciler.py`, P3 of the panel-sequenced arc)
resolves prior `unknown` rows — and recent dates with NO row — by querying the
broker with the deterministic client id. It APPENDS superseding rows; history
is never edited, and the risk counter and streak read rows last-wins per
session date. Semantics, each pinned by test: all-legs filled → superseding
`filled` (+ trade-log backfill; this is how a fill discovered after the poll
budget becomes the verified fill the registration gate requires); terminal
unfilled → superseding `failed` (NEVER `no_trade` — the arm did not decline,
it placed an order that died, and a green coded decline a day later would
fabricate evidence); terminal partial → `failed` carrying the residue legs
(blocks new risk); still-working / unreachable → the unknown stands; a broker
404 NEVER auto-converts — positive broker evidence (filled) is durable, but
negative evidence is contextual (paper accounts rotate old orders out; an
env/auth drift 404s every lookup), and under last-wins a mistaken `failed`
would permanently disable correction, so the unknown stands with a loud
needs-adjudication warning and the held risk budget is the honest cost; no row
AND no order → nothing (a session that never happened is not fabricated);
today is never touched. When a recovered fill's prior row carries no worst
case, the reconciler recomputes it mechanically from the broker payload for a
credit vertical (strikes from the OCC symbols, credit from the package price);
an uncomputable shape keeps 0 and the row's reason says "unverified max loss"
— a silent 0 is indistinguishable from no fill in the verified-fill check.
Every superseding row's reason begins `reconciler:` — provenance travels with
the row.

### 2.6 Multiplicity, membership, falsification

Wave 3b opens with exactly one member (`spy_put_credit_spread`), so the
family BH at q = 0.10 has m = 1 and equals the raw one-sided p. Later members
join only by a further §9 entry filed before that member's first
post-registration observation, are measured against the SAME frozen
benchmark from their own cutover forward, and never recompute any earlier
member's series or any persisted look. A look's BH m = the count of members
meeting the evaluability floor at that look; non-evaluable members enter at
p = 1.

**Falsification, in one sentence**: a first look that meets the K floor and
fails the sign-flip test at the BH-adjusted level is a registered MISS
against this benchmark — it is not a reason to swap the benchmark, re-pair
daily, or re-derive K.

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
   implementing code change ships WITH this amendment's filing — this filing's
   PR replaces `MIN_CREDIT_CENTS = 60` with `MIN_CREDIT_RATIO = 0.10`
   (`rules/put_credit_spread.py`; the derived floor at the frozen $5 width is
   `min_credit_cents() == 50`). Until that PR merges, 60c governs.
2. ~~Decision 1b — aggregate cap~~ **RESOLVED**: 10% of sleeve base
   (mechanism already live via PR #1891; the value is hereby frozen).
3. ~~Decision 2 — family composition / control construction~~ **RESOLVED
   (b)**: control = `benchmark_putwrite_v2`, window-paired, **K = 6 frozen**
   (operator 2026-08-19). Requires PR #1896 merged (the frozen engine SHA) and the
   v2 series regenerated on gmk before filing.
4. **Gate continuity, stated explicitly** (panel demand): the five-green-
   session streak accrued under `MIN_CREDIT_CENTS = 60` CARRIES OVER when
   `MIN_CREDIT_RATIO = 0.10` takes effect at filing — the sessions measure
   producer liveness, not the floor, and with zero fills to date no recorded
   evidence changes meaning. The verified-fill requirement is unaffected.
5. ~~The arm must reach **5 green sessions AND ≥1 verified fill**~~
   **RESOLVED 2026-09-01, measured on gmk**: `evaluate_registration` returns
   `may_register=True` — **11 consecutive green sessions and 2 verified
   fill(s) as of 2026-09-01**. The verified fills: 2026-08-19 (order
   `251cf714-…`, recovered by the §2.6a reconciler after the session's poll
   budget expired — the recovery path working as registered) and 2026-08-20.
   Session 1 of 5 was 2026-08-18 (green, no_trade/no_signal, 57c declined
   under the then-governing 60c floor); recent sessions decline on
   `position_limit` — the §1b aggregate cap binding as designed (open 868.00
   + new 427.00 > 1,000.00 on 2026-09-01).
6. ~~First look date, derived from the accrual clock once (5) is met.~~
   **RESOLVED — event-derived, pre-registered as a RULE, not a date**: the
   first look occurs at the first date on which **K ≥ 6 complete post-cutover
   paired windows exist** (§2.4): `evaluate_window_gate(pair_windows(member
   rows dated ≥ the effective date, benchmark_putwrite_v2), k_floor=6)`. The
   weekly accrual health check (`scripts/check_accrual_health.py`,
   `sibyl-accrual-health.timer`, Mon 13:30 UTC) computes and REPORTS K every
   week; executing the look is an operator action, never the check's. Expected
   calendar, stated without being binding: benchmark realizations are
   ~monthly, but the VIX<30 entry filter can skip months (2026-07 had no
   realization; 2026-06-22 → 2026-08-21), so K = 6 is expected ≈ 2027-Q2. A
   calendar-pinned date would be arbitrary precision; the RULE is the
   registration. **The look's SAMPLE is frozen at the announcement** (panel
   F16, five legs): the first weekly run that observes K ≥ 6 writes an
   exclusive, never-rewritten latch (`data/research/wave3b_first_look_latch.
   json`) recording the announcement date, the chronologically first K = 6
   complete windows, and the member/benchmark file hashes — the operator's
   look evaluates exactly that set, windows accruing while the look is
   scheduled are not part of it, and there is ONE first look, its result
   final per the §2.6 falsification sentence. Waiting cannot grow or select
   the sample.
7. ~~The evaluability floor~~ **RESOLVED by §2.4** (K ≥ 6 complete paired
   windows) — deliberately NOT a restatement of M2's
   "≥30 rows" — that bar is satisfiable by an arm that never traded, as the
   M2 note in ADR-026 already records.

---

## Filing record (2026-09-02)

* **Registration evidence** (open item 5), measured on gmk 2026-09-01:
  `RegistrationVerdict(arm='spy_put_credit_spread', as_of='2026-09-01',
  green_streak=11, verified_fills=2, required_streak=5, may_register=True)`.
* **Implementing PR** (this filing): `MIN_CREDIT_RATIO = 0.10` replaces
  `MIN_CREDIT_CENTS = 60` (Decision 1); the frozen campaign record
  `src/sibyl/trading/sleeves/campaign.py::WAVE_3B` (family, membership,
  control series, K floor, this document's sha256) — the successor-control
  computation in `scripts/write_options_sleeve_returns.py` now keys on that
  RECORD, never on which series files exist (presence-selection was proved
  forgeable by the #1871 producer findings); the weekly accrual health check
  (`sibyl.monitoring.accrual_health` + `scripts/check_accrual_health.py` +
  `sibyl-accrual-health.{service,timer}`) reporting the K clock, producer
  liveness, benchmark freshness, this document's sha, and the M4
  settlement-starvation eyeball.
* **Panel review** (clause (d)): 7-leg `panel_review` of the implementing PR,
  recorded on the PR per standing practice; the decision-level panels of
  2026-08-18/19 are recorded in Decisions 1, 1b and 2 above.
* **Freeze mechanics**: any edit to this document, to a `WAVE_3B` field, or to
  a frozen module constant named here (`MIN_CREDIT_RATIO`,
  `SPREAD_WIDTH_DOLLARS`, `AGGREGATE_OPEN_RISK_CAP_PCT`) is a §9 event — a new
  dated entry first, then the change and the sha re-pin in one PR.
* **Effective-date slippage**: the declared effective date is 2026-09-02
  (`WAVE_3B.effective_date`). If the implementing PR merges later, the merge
  date governs and the record must be re-pinned by a dated §9 follow-up BEFORE
  the first confirmatory window closes — realizations are ~monthly, so the
  correction window is wide by construction.
