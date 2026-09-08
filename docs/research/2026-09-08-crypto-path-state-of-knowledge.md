# Crypto path — state of knowledge

**2026-09-08. Replaces three research files and two open PRs. Read-only
measurement plus code and git archaeology; zero model calls.**

This is a state of knowledge, not a stratigraphy. It says what is established,
what is refuted and why, what is open, and what to measure next. Every number
carries its corpus, its fee regime, its era, and whether it was measured or
imputed.

It exists because its three predecessors could not be read safely. Each was
written as a lab notebook — a conclusion, then a banner retracting it, then a
section re-asserting the retracted claim as live text. A seven-leg external
panel reviewed them on 2026-09-08 and voted **7/7 to restructure, 0/7 to merge
as-is**. The verdict was not about prose. Both files carried operational
directives resting on premises the same files had withdrawn.

## The two refutations that produced this document

Both landed on **2026-09-08**, both against source, and both killed claims that
six of seven panel legs had carried forward as survivors. A record that hides
its own correction is the failure this document exists to end, so they come
first.

### R1 — "Crypto's real production stopped 2026-07-15 and died invisibly" is FALSE

The reconciliation in `2026-08-28-crypto-fee-floor.md` observed that
`record_only=FALSE` crypto ledger rows cease on 2026-07-15 and concluded the
producer had died, with the shadow forecaster masking it. It then drew three
consequences from that.

It is a **recording-mode change misread as a death.**
`src/sibyl/execution/live_trader.py:6616` states the rule:

> Every crypto ledger row is `record_only=True`: crypto paper is observe-only
> ($0 live), so every row is a forecast, not a trade — no traded/non-traded
> distinction is worth tracking here, and the position/PnL path (not this
> ledger) owns any execution accounting.

That rule landed in commit `d296a1358` (2026-07-14 20:15 −0400, PR #1353,
"P1b full-ladder partition recording"). The last `record_only=FALSE` row on
2026-07-15 dates the **cutover**, not a death — a daemon imports the package
once at startup, so rows kept arriving under the old mode until the process
restarted.

The contradiction was already inside the same PR. Its second file,
`2026-08-29-entry-filter-arithmetic.md` §5, says it explicitly ("the era before
commit d296a135 relabelled every crypto row `record_only`") and its §1 reports
**166,772 contracts of crypto fills in `paper_ledger_events` dated
2026-08-05..08-29** — three weeks after the claimed death. Two files, one PR,
one of them right.

**Therefore these are not findings and must not be cited:** "the real book
stopped", "crypto died invisibly, masked by its own shadow", "wiring the order
path targets a dead producer", "waiting accrues shadow rows only", "restarting
the producer is the prior question."

What survives is re-argued in §4-C below: a freshness probe that cannot
distinguish a forecast from a trade is still a real gap. It just did not conceal
a death here.

### R2 — the fee "over-charge" is retracted, including the version I told the panel

The panel was told that `kalshi_fee_cents`'s whole-cent `ceil` over-charges by
7.29× at (2¢, n=1), because Kalshi rounds the trade fee to `$0.000001`. Five
legs confirmed the arithmetic. The arithmetic was right and **the consequence
was wrong**, because it stops one step short of the venue's accounting.

Per <https://docs.kalshi.com/getting_started/fee_rounding> (retrieved
2026-08-27, re-retrieved 2026-09-08), the trade fee does round up to
`$0.000001`, but a separate **rounding fee** then aligns the balance, and the
page defines:

    net fee = trade fee + rounding fee − rebate      (always ≥ $0.00)

with balance precision targets of `$0.0001` for **direct** members and `$0.01`
for **non-direct** members, and a per-order accumulator that carries rounding
overpayment across fills. Its worked example: `trade fee = ceil_6dp($0.00363825)
= $0.003639`; `aligned change = floor_cent(−$0.055 − $0.003639) = −$0.060000`;
`rounding fee = $0.001361`.

**Verified exhaustively on 2026-09-08**, in exact decimal arithmetic over all
99 integer-cent prices × 1..2000 contracts (198,000 combinations, 0 mismatches):
for a **non-direct** member, `ceil_cent(raw fee)` equals the venue's net account
fee **exactly**. The reason is structural — the stake `C·p` is already
cent-aligned at integer-cent prices and integer quantities, so aligning
`stake + fee` to the cent is identical to aligning the fee alone.

So `kalshi_fee_cents` is not obviously wrong. It is **exact for a non-direct
member and an over-charge only for a direct member**. The "structural floor"
table may well be correct as net account cost, the "cheap-tail inversion" is not
established as an artifact, and ADR-027's cheap-tail rationale does not
obviously inherit a bug.

**The honest finding is that the account's membership tier is unknown, and it
determines the answer.** That is not a new discovery either: it is already
recorded at `docs/superpowers/specs/2026-08-27-research-verdicts-design.md`
§10.1, which gates the canonical fee-function correction on it and calls it "an
operator question, not a code one." The fee-floor document, written the
following day, contradicted that spec without citing it.

What *does* die, at either tier, is the **size** claim — see §4-B.

---

## 1. Population register

Several "contradictions" in the predecessor documents are unit errors. The
grains are **row**, **contract**, **trade**, **day** and **fit**, and they are
not interchangeable. A crypto ledger row is one `(event, bracket, identity)`
forecast — many rows per event, and after the P1b cutover, never a trade.

| # | Population | Count | Grain | Window | Source |
|---|---|---|---|---|---|
| P1 | Settled crypto ledger rows | 1,848,745 / 1,849,121 / 1,850,697 / 1,858,959 | row | lifetime | `alpha_event_ledger`; **four counts across the three files, no as-of on any of them** |
| P2 | …carrying both a gross P&L and a valid market price | 38,219 | row | lifetime | same; the corpus the `record_only` filter bug polluted |
| P3 | …of P2, non-`record_only` (the measurable corpus) | 23,601 rows / 17 days | row, day | pre-2026-07-15 | same |
| P4 | …of P2, `record_only` (phantom) | 14,732 rows / 27 days | row, day | post-cutover | same. **P3 + P4 = 38,333 ≠ 38,219 (Δ114)** |
| P5 | YES-side rows in the calibration table | 16,151 | row | pre-cutover | `2026-08-28-crypto-has-no-model.md` |
| P6 | …of P5, the 0–10¢ bucket — where 38.5 / 4.1 / 2.6 actually live | 7,073 | row | pre-cutover | same. The banner attributes these to all of P5 |
| P7 | Rows shown in the published entry-filter bucket table | 15,703 of P3 | row | pre-cutover | `2026-08-29-entry-filter-arithmetic.md` §2; **7,898 rows omitted without note** |
| P8 | Paper book, lifetime | 14,841 trades, 2,867 winners | trade | lifetime, **two fee regimes** | `data/paper_crypto_state.json` |
| P9 | `paper_ledger_events` crypto fills | 166,772 contracts, 203,521¢ fees | contract | 2026-08-05..08-29, post-cutover | one fee regime (`kalshi_fee_cents`) |
| P10 | Ladder inversions | 930 full-ladder + 973 ATM single-leg | fit | 2026-06-29..08-28 | `2026-08-28-crypto-has-no-model.md` banner |
| P11 | Parity pairs | 5,000 (doctor probe) / 79,996 (file 2's claim) | pair | — | two different numbers for the same finding, neither reconciled |

**Grain hazards, stated once:**

* **Contracts per trade is not determinable from these figures.** The three
  published values disagree — ~35 (banner), 11.2 (P9 ÷ P8), 57.7 (70.45¢ ÷
  1.22¢) — because P9 and P8 are different windows and different grains.
  Dividing across them measures nothing.
* **Gross per contract is likewise undetermined.** The published 0.63¢ is
  `1.22 × (36.54 / 70.45)` — a lifetime paper-book ratio stamped onto an
  August fill window. Same-era arithmetic is not available: 542,227¢ is
  lifetime gross, 166,772 is an August contract count.
* **Fee per ROW (P3, one contract imputed) and fee per CONTRACT (P9, booked)
  are numerically similar** (1.34–1.96¢ vs 1.22¢) **for unrelated reasons.**
  Prime material for mis-citation.

---

## 2. Established — accounting and provenance

**A1. `cost_cents` is NULL throughout the crypto ledger.** Every crypto
"realized P&L" this system has reported is **gross**. The column exists and is
never populated.

**A2. `market_price_cents` is the executable traded-side touch, not the mid**
(`execution/crypto_bracket_fields.py::traded_side_quote` — a YES entry pays the
ask, a NO entry costs `100 − bid`). The entry spread is already embedded in
gross; subtracting it again double-counts. Six of seven panel legs advised
subtracting it. What genuinely remains unmodelled is different: **quote age,
latency, depth, partial fills, adverse selection.**

**A3. The `record_only` filter bug.** Those rows carry `gross_pnl_cents = 0`,
not NULL, so they passed a `gross_pnl_cents IS NOT NULL` filter. Fees were
charged to 14,732 forecasts that were never trades, fabricating a −19,304¢ drag
across 27 phantom days. **The published 44-day series is void.**

**A4. The corrected measurable series (P3), imputed fees.**

    days                      17
    rows                  23,601
    gross               144,239c
    imputed fee          39,698c        27.5% of gross
    net                +104,541c
    mean / day           +6,149c
    MEDIAN / day         +5,149c        <- SIGN FLIP vs the void series' -598c
    profitable days        13 / 17      (76%)
    best day share           35.7%
    t by day                  1.88      NOT significant

**A5. The sign test nobody recomputed.** Verified here 2026-09-08:
13 of 17 positive gives `P(X ≥ 13 | n = 17, p = ½) = 3214 / 131072 = 0.0245`
one-sided (0.0490 two-sided). The published claim, on the void series, was that
the median was *significantly negative*. On the corrected series it is
**borderline significantly positive** — the opposite sign. Treat this as a
sanity check on the sign flip, not as a result: it is one of several tests on
one in-sample corpus of 17 days, and `t = 1.88` on the same data is not
significant.

**A6. The reconciliation does not foot.** `23,601 + 14,732 = 38,333` vs 38,219
stated (Δ114 rows); `39,698 + 19,304 = 59,002` vs 58,832 (Δ170¢);
`104,541 − 19,304 = 85,237` vs 85,407 (Δ170¢). An unexplained filter drift
between query runs, in a document that says "Identity check passes exactly" two
sections earlier. Probably benign; unreconciled.

**A7. The paper book (P8), lifetime.**

    initial            1,000,000c
    realized P&L        -503,253c   (-50.3% of capital)
    cumulative fees    1,045,480c
    GROSS before fees   +542,227c
    14,841 trades, 2,867 winners (19.3%)
    identity: initial + realized = cash (496,747c)  — checks

The `1.93×` fees/gross ratio is arithmetically correct **on the recorded fees**,
and §4-B explains why those recorded fees are not one number.

---

## 3. Established — the forecast has no learned component

This is the finding that most constrains what can be promoted, and it survives
the excision of the frozen-volatility story that was originally attached to it.
The frozen-vol mechanism was **a wrong mechanism for a right finding**; the
finding is established independently, four ways.

**B1. The bracket probability is closed-form.**
`domains/crypto/event_ladder.py::lognormal_p_above(spot, vol, tte, rate)` is
Black-Scholes `N(d2)`. Its inputs are four scalars. **No model is a parameter
of it.**

**B2. Volatility is LIVE, not frozen.** `model.py:1901`/`:2021` read
`_realized_vol_from_context`; `DEFAULT_BTC_VOL = 0.65` is only a fallback.
Verified empirically rather than by reading: inverting production's *own emitted
probabilities* gives σ median **0.3704** over 930 full-ladder fits and 973 ATM
single-leg inversions (fits are essentially exact lognormals, rmse 1.5e-5),
tracking realized vol at corr 0.82 and stepping 0.348 → 0.437 at the Aug 19/21
break. Only 16 of 930 fits sit above 0.60. Production is within ~2% of the
correct volatility.

**B3. The only learned density is off.** `density_v18.py` (`V18Density`) is
flag-gated on `SIBYL_CRYPTO_V18_DENSITY`, default OFF, fail-closed to exactly
`lognormal_p_above`.

**B4. No features are recorded.** `feature_snapshot` is NULL on every settled
crypto ledger row. A model-driven prediction would have them.

**B5. Two registered identities emit the same numbers.** The doctor parity probe
reports `crypto_20260704_1900 v0` vs `crypto_v16b v0`, `max_abs_delta_prob =
3.108e-06`, `p50_abs_delta_prob = 0.0`. Note: "bit-identical" over-states this.
**Identical to float noise** is the accurate claim.

**Consequences.** Shadow-vs-production comparison on this path is vacuous — any
paired comparator measures floating-point noise. **There is nothing to promote:**
an order-path consumer for the `shadow_production` label would select between
identical formulas. And the crypto scoreboard series measure a formula's RPS,
not a model's. This is the `#35` vacuity caveat already in `CLAUDE.md`, now
confirmed end-to-end with its mechanism.

---

## 4. Established — cost, ranking, and the calibration gap

### 4-A. The claimed edge does not rank realized outcomes in the measurable sample

Over P3: `corr(|model − market|, realized net) = 0.0065`. Bucketed, it does not
trend. Keeping only rows at or above a claimed-edge threshold lowers total net at
every cutoff tested (0 → +104,541¢; 2 → +75,469¢; 15 → +99,640¢; 50 →
+61,990¢). **Taking everything beats every tested filter on total net, and the
entry filter is withdrawn.**

Stated as measured, with its limits, rather than as a universal:

* Pearson correlation can miss a nonlinear relationship.
* The sweep is **in-sample**, and only nine cutoffs were tested.
* Net **per row** does rise at high thresholds (6.77¢ at cutoff 50 vs 4.43¢ at
  0), so a filter could still change capital efficiency or risk-adjusted
  performance even while lowering total net.
* The published bucket table covers **15,703 of 23,601 rows** (P7). The 20–30,
  35–45 and 50–60pp bands are omitted without note — **including the 20–30pp
  band where the proposed thresholds sat.** Publish all buckets before treating
  the withdrawal as final.
* Every net figure in the sweep carries an imputed `kalshi_fee_cents` fee, so
  under a direct-member reading (§4-B) they are floors.

The deeper reading survives all of that: a signal that carries no information
about outcome ranking cannot be improved by thresholding it, and §3 explains
why this one carries none — there is no learned component to do the ranking.

### 4-B. The fee schedule — what depends on the tier, and what does not

`learning/alpha_event_ledger.py::kalshi_fee_cents` computes
`ceil(7·C·p·(100−p) / 10_000)` in whole cents, **on the order aggregate**.

**Tier-dependent (R2):** for a non-direct member that equals the venue's net
account cost exactly; for a direct member (balance aligned to `$0.0001`) it
over-charges — 7.29× at (2¢, n=1), 1.59× at 10¢, 1.14× at 50¢, ~1.02× at
(2¢, n=50). **The tier is unrecorded and is the open question.**

**Tier-independent — the schedule's own gradient.** Raw fee as a fraction of
stake is `0.07 · (100 − p)`, i.e. 6.86% at 2¢, 3.50% at 50¢, 0.35% at 95¢. A
~20× gradient across the grid, venue-true at any tier and any size. "Cheap
contracts cost more per dollar staked" stands.

**Tier-independent — what the "50% of stake" number actually was.** Even under
the non-direct (worst) reading, the whole-cent effect is a **one-lot**
phenomenon that amortizes away at order size:

| price | fee % of stake, C=1 | C=11 | C=35 | raw schedule |
|---|---|---|---|---|
| 2¢ | 50.0% | 9.09% | 7.14% | 6.86% |
| 5¢ | 20.0% | 7.27% | 6.86% | 6.65% |
| 10¢ | 10.0% | 6.36% | 6.57% | 6.30% |
| 50¢ | 4.0% | 3.64% | 3.54% | 3.50% |
| 95¢ | 1.05% | 0.38% | 0.36% | 0.35% |

The book does not trade one lot. So the table describes an order size the book
was not being judged at — the defect is **population, not arithmetic**, and it
would have been a defect even if R2 had gone the other way.

**Tier-independent — the direction reverses under the other metric.** The fee in
cents per contract *is* the probability edge required on a 100¢ notional. Under
the raw schedule that is `0.07 · p · (100−p) / 100` pp, which **peaks at the
money** (1.75pp at 50¢) and is smallest in the tails (0.14pp at 2¢, 0.35pp at
95¢). Only the one-lot whole-cent floor makes it look uniform. **"A 1–2pp
structural floor, uniform across prices" is wrong at any tier once orders exceed
one contract.**

**Bearing on ADR-027 §D5.** Its cheap-tail rationale — `0.07·P·(1−P)` rounded
up, "10–20% of premium" at 5–10¢, "50% at 2¢", "the schedule taxes cheap tails
hardest" — is the percent-of-stake framing at n=1. As percent of premium the
*direction* survives on the raw schedule. The specific "50% at 2¢" is a one-lot
number, and the required-edge framing runs the other way. Whether D5's
conclusion survives depends on which quantity a long-convexity arm is sized
against. That is a decision for ADR-027, not a correction this document can
make; it is recorded here so that ADR does not inherit a one-lot number as a
schedule.

**Two fee regimes in one paper book.** The paper book's fees are written at
`markets/paper_client.py:809` via the cost model wired at `cli/factory.py:432`
→ `execution/trade_executor.py::KalshiCostModel.fee_cents`. That method
`round()`ed **per contract** — modelling EXACTLY ZERO fee at `p ≤ 7¢` or
`≥ 93¢` — until commit `abeba5a41` (2026-08-01, PR #1635), and has **delegated
to `kalshi_fee_cents`** ever since. Therefore:

* The lifetime fee total ($10,454.80) and the `1.93×` ratio span **two models
  that err in opposite directions**. No single correction applies monotonically
  to the lifetime series.
* The P9 slice (2026-08-05..08-29, 1.22¢/contract) is entirely **post**-cutover
  and therefore `kalshi_fee_cents`-derived — exact for a non-direct member, a
  ceiling for a direct one.
* The panel's demand — "name the write path before you trust 1.93×" — is
  **answered**, and the answer does not rescue the ratio.
* The predecessor's claim that `KalshiCostModel` "models EXACTLY ZERO fee below
  7¢ or above 93¢" described code that had not existed for 27 days when it was
  written. Its companion claim, "Only the ledger's is right," is the tier
  question above, not a settled fact.
* **Not fixed, and not this document's scope:** six private re-implementations
  of `kalshi_fee_cents` with different signatures, in
  `paper_economics_live.py`, `paper_mm_kalshi.py`, `paper_vrp.py`,
  `paper_edge_harvester.py` and `crypto_edge_scan.py` — catalogued in the
  verdicts design spec §10.1.

### 4-C. The freshness gap, re-argued without the death claim

The salvageable half of R1: **a freshness probe that cannot distinguish a
forecast from a trade is measuring the wrong thing.** Crypto reads 0.0 days
stale, and every one of those rows is `record_only` by design. Row counts,
settlement freshness and the scoreboard series are all satisfied by shadow
output, so "the shadow is alive" and "a decision path is alive" are different
claims and only one of them matters. That gap is real and was worth closing.

It was closed — `LedgerProbe._shadow_freshness_finding` (PR #1998, commit
`e893c1c3e`, merged 2026-08-29) splits `record_only` from real and reports
`stalled` vs `never wrote a real row`.

Two corrections that follow from R1, both actionable:

1. **That function's docstring carries the refuted claim verbatim** as its
   motivating example ("Crypto's real production stopped 2026-07-15… the domain
   that looked healthiest in the system had been dead since July"). The refuted
   claim now has a live consumer on `main`.
2. **The classification is wrong for crypto and will page falsely.** Crypto has
   real rows (pre-cutover) whose newest is 2026-07-15, while shadow rows settle
   today, so `real_age − any_age ≥ _SHADOW_GAP_DAYS (1.0)` holds permanently →
   `stalled` → **CRITICAL, forever**. But post-P1b crypto is `record_only` **by
   design**, which is the category the probe already handles gracefully for
   equities ("by design for a record-only domain… not the same as saying it
   broke"). Crypto belongs in that category and currently is not in it.

### 4-D. The YES-side calibration gap — the main open result

On P6 (0–10¢ bucket, n = 7,073): the model says **38.5%**, the market says
**4.1%**, and **2.6%** realizes. The market is calibrated to within 1.4pp where
the model is off by ~36pp. The market is not the thing that is wrong here.

The banner that reported this attributed it to "the 16,151 YES-side rows" (P5).
It is the 0–10¢ bucket. Correct the denominator when citing it.

**With volatility live and correct (B2), this needs a different cause.**
Remaining candidates: bracket/strike geometry, TTE handling, the YES/NO side
convention, and **selection** — the model takes YES precisely when its own
estimate is anomalously high, so the trades it picks are its own errors.
Selection is a hypothesis and is untested.

Worth recording as synthesis, because neither predecessor connected them: **a
signal that cannot rank (4-A) is the signature of selection on that signal
(4-D).** These may be one phenomenon seen from two sides.

---

## 5. Refuted — what died, when, and why

| Claim | Where it lived | Died | Why |
|---|---|---|---|
| "Crypto's real production stopped 2026-07-15"; "died invisibly, masked by its own shadow"; "waiting accrues shadow rows only"; "wiring the order path targets a dead producer"; "restarting it is the prior question" | #1995 file 1, RECONCILIATION | **2026-09-08** | R1. The `record_only=FALSE` cessation dates the P1b cutover (`d296a1358`, 2026-07-14, PR #1353), not a death. Contradicted by 166,772 contracts of `paper_ledger_events` fills dated 2026-08-05..08-29, reported in the same PR's own second file. |
| "`kalshi_fee_cents` over-charges 7.29× at (2¢, n=1)"; "the structural floor is a repo artifact"; "the cheap-tail inversion is a bug" | the 2026-09-08 panel prompt; 5 of 7 legs confirmed it | **2026-09-08** | R2. Omits the venue's balance-alignment rounding fee. For a non-direct member the whole-cent ceil IS the net account cost, verified exhaustively over 198,000 (p, C) pairs. The over-charge holds only for a direct member; the tier is unknown. |
| "the floor does NOT bind; power does" | #1995 file 1 **title** | 2026-08-29 | Retracted by its own banner. Both clauses: "power does" was operationalized as "wait ~5.4 months and re-run", which the same document voids. |
| 44 days; mean +1,941¢; **median −598¢**; 13/44 profitable; one day = 43.7%; t = 1.45; "164 days"; "120 additional"; LOO ≈ 318; SE ∈ [60, 1750]; "5.4 months"; the negative sign test | #1995 file 1 §2 + PANEL ADJUDICATION; **cited twice more in #1997** | 2026-08-28 | A3, the `record_only` filter bug. The series never existed. Corrected in A4. |
| "frozen 0.65 vol"; "76% too high"; "the ladder overprices every far-from-money bracket"; "a lottery ticket bought with a stale constant"; "wire realized vol into `set_volatility`" | #1997 body, evidence item 2, consequence 4, and the whole REALIZED-VOL CHECK | 2026-08-28 | B2. Production reads live realized vol; 0.65 is a fallback. A zero-caller grep on `set_volatility` proves the setter is unused, not that the value is constant — the identical check on `set_spot_price` would have "proved" spot was frozen, and spot is live. |
| "**Do not wire capital to the current ladder. It is miscalibrated in a known direction by a known amount.**" | #1997, terminal directive | 2026-08-28 (**rationale only**) | The rationale is dead with the frozen-vol claim. The **conclusion stands on other grounds** — see §7. |
| "Three fee models exist and two are wrong… Only the ledger's is right"; "`KalshiCostModel` models EXACTLY ZERO fee below 7¢" | #1995 file 1 | stale on arrival, **2026-08-01** | `KalshiCostModel.fee_cents` had delegated to `kalshi_fee_cents` since `abeba5a41`, 27 days earlier. And "right" is the unresolved tier question. |
| "the edge is REAL… +36.5¢ per trade of genuine pre-cost alpha"; "a threshold problem, fixable in config, not a model problem"; the entry filter | #1995 file 1 **banner**, 2026-08-29 | **2026-08-29, same PR, same day** | #1995 file 2: the claimed edge carries no information and no tested threshold helps. Neither file marked the other. |
| "bit-identical forecasts" | #1995 file 2 | 2026-09-08 | B5. `p50 |Δ| = 0.0` with `max = 3.108e-06` is identical-to-float-noise. |
| "C1 is WRONG" / "C1 stands" / C2 / C3 / C4 | #1995 file 1, throughout | — | **C1–C4 are never defined anywhere in the document**, and `C1` appears with opposite truth values in the banner and the panel section. Not claims — broken references. Do not cite them. |

---

## 6. Open

1. **The Kalshi membership tier.** Direct or non-direct? One question to the
   broker. It decides whether every imputed net figure in this document is exact
   or a floor, and it is the declared blocker on the canonical fee-function
   correction (verdicts design §10.1).
2. **The 0–10¢ YES-side gap** (§4-D): 38.5 / 4.1 / 2.6 on n = 7,073, cause
   unknown, selection untested.
3. **Fill realism.** Latency, depth, partial fills and adverse selection are
   unmeasurable from `record_only` rows **at any n**. This is why "wait for more
   data" does not resolve the live-money question — and note the argument
   survives R1 intact: the reason is that shadow rows are the wrong instrument,
   not that a producer stopped.
4. **Is the losing era measurable at all?** #1995 file 2 asserts the
   post-cutover era is unmeasurable because `market_price_cents` is NULL there —
   yet it uses `paper_ledger_events` fills from that exact era, and fills carry
   execution prices. Whether those fills join to model probabilities is
   unestablished. If they do, the losing era is partially measurable and that
   file's central caveat weakens.
5. **The four settled-row counts (P1) and the Δ114 / Δ170 drift (A6).**
   Probably as-of drift between query runs; unreconciled, and no query in the
   record carries an as-of.
6. **The `LedgerProbe` docstring and the crypto `stalled` classification**
   (§4-C) — a false CRITICAL waiting to fire.

## 7. Current operational position

**Do not wire capital to the crypto ladder.** The reasons, all standing:

* there is **no learned component to promote** (§3) — the label selects between
  identical formulas;
* the **claimed edge does not rank realized outcomes** in the measurable sample
  (§4-A);
* the measurable series is **17 days and not significant** (A4);
* **shadow rows cannot measure fill or adverse selection at any n** (§6.3).

Not because the ladder is miscalibrated by a known amount — that is refuted
(B2). Not because the producer is dead — that is refuted (R1).

## 8. The next measurements, in order

None of these requires wiring capital, and none is blocked on data accruing.

1. **Ask the broker the membership tier.** Unblocks §4-B and the fee-function
   spec.
2. **Publish the full bucket table** (all 23,601 rows of P3) and re-run the
   threshold sweep out-of-sample by day, reporting total net, net per contract,
   capital usage and uncertainty — not total net alone.
3. **Test the selection hypothesis** on the `record_only` rows already on disk:
   compare the model−market gap on taken vs not-taken brackets. It costs
   nothing, and if it lands it joins §4-A to §4-D.
4. **Correct the `LedgerProbe` docstring and the crypto classification** (§4-C)
   before it pages on a designed state.

---

## 9. Provenance

**Supersedes** three files and two PRs. **None of the three ever merged to
`main`** — they lived only on their PR branches, so there is nothing for this
commit to delete: closing the PRs is what removes them, and this document takes
their place in the tree.

| PR | Head SHA | File |
|---|---|---|
| #1995 | `15483fe79` | `docs/research/2026-08-28-crypto-fee-floor.md` |
| #1995 | `15483fe79` | `docs/research/2026-08-29-entry-filter-arithmetic.md` |
| #1997 | `82c45c8c3` | `docs/research/2026-08-28-crypto-has-no-model.md` |

The excavation is not pasted back here; git holds it. Read it by SHA — the
branch names will stop resolving once the branches are pruned, but GitHub keeps
`refs/pull/N/head` and the SHAs are stable:

    git fetch origin refs/pull/1995/head refs/pull/1997/head
    git show 15483fe79:docs/research/2026-08-28-crypto-fee-floor.md
    git show 15483fe79:docs/research/2026-08-29-entry-filter-arithmetic.md
    git show 82c45c8c3:docs/research/2026-08-28-crypto-has-no-model.md

**Code and commits cited:**

| Ref | Date | What |
|---|---|---|
| `d296a1358` (PR #1353) | 2026-07-14 | P1b full-ladder partition recording — every crypto ledger row becomes `record_only` |
| `abeba5a41` (PR #1635) | 2026-08-01 | `KalshiCostModel.fee_cents` stops rounding per contract, delegates to `kalshi_fee_cents` |
| `e893c1c3e` (PR #1998) | 2026-08-29 | `LedgerProbe` splits `record_only` from real in the freshness check |
| `live_trader.py:6616` | — | the `record_only=True`-by-design rule |
| `paper_client.py:809`, `factory.py:432` | — | the paper book's fee write path |
| `doctor/probes/ledger.py:52,580` | — | `_SHADOW_GAP_DAYS = 1.0` and the `stalled` test |

**Related records:** `docs/superpowers/specs/2026-08-27-research-verdicts-design.md`
§10 and §10.1 (the venue fee citation and the membership-tier gate, written the
day *before* the superseded documents and not cited by them);
`docs/adr/027-satellite-mandate-alpha-over-preservation.md` §D5 (§4-B bears on
its cheap-tail rationale); `docs/adr/023-flywheel-fast-domain-honesty-layer.md`
(the `#35` vacuity caveat that §3 confirms end-to-end).

**External review.** A seven-leg panel (Gemini, OpenAI, Grok, DeepSeek, GLM,
Kimi, Mistral) reviewed the three files on 2026-09-08: **7/7 restructure into
one document, 0/7 merge as-is.** Its two most valuable contributions were
adversarial to the reviewer's own premises — OpenAI alone caught both R1 and R2,
against six legs carrying the refuted claims forward. That is the argument for
recording a panel's minority position rather than its consensus. The raw record
is a local session artifact at
`.claude/handoff/2026-09-08/panel_raw_pr1995_1997.md` and is deliberately not
committed; its adjudicated content is this document.

**On method.** Every load-bearing failure in the three superseded files was the
same failure: a correction was **appended** rather than **integrated**. A banner
does not govern the ninety lines beneath it, a title is the part most likely to
be cited in isolation, and a document whose newest truth lives in a different
file has no readable current state. This document is therefore structured as a
current state with a dated refutation table, not as a chronology. When something
here is refuted, rewrite the claim and add a row to §5 — do not add a banner.
