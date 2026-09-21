# Crypto path — state of knowledge

**2026-09-08. Replaces three research files and two open PRs. Read-only
measurement plus code and git archaeology; zero model calls.**

This is a state of knowledge, not a stratigraphy. It says what is established,
what is refuted and why, what is open, and what to measure next. Every number is
meant to carry its corpus, its fee regime, its era, and whether it was measured
or imputed — that is the standard this document is trying to hold itself to, not
a claim that it has succeeded everywhere. Where a number does not carry those, it
is a defect: §1's grain hazards and §6.5 name the ones already known
(the four P1 counts, the Δ114 / Δ170 drift, the P11 pair counts, and the
predecessor-published 70.45¢ / 36.54¢ / 0.63¢, none of which has an as-of).
**Add P8/A7 to that list**, and it is the worst of them: the lifetime paper-book
totals have no as-of *and* their source `data/paper_crypto_state.json` is a
gitignored runtime artifact (`.gitignore:71`), so unlike the ledger counts they
can never be re-measured at the recorded values. Also without provenance at
their point of use: B2's `corr 0.82` and the `0.348 → 0.437` step, B5's
`3.108e-06`, §1's `1.34–1.96¢` fee-per-row range, and §4-C's "0.0 days stale".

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
`src/sibyl/execution/live_trader.py:6709` (the `record_prediction` docstring;
`:6616` before the 2026-09-11 merge of `main`) states the rule:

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
and one of them right *about this* — that second file's own central caveat (that
the post-cutover era is unmeasurable) is itself in doubt, §6.4. Being right about
the fills is not being right generally, and the contradiction sitting unmarked
inside one PR is worse for the author, not better.

**Therefore these are not findings and must not be cited:** "the real book
stopped", "crypto died invisibly, masked by its own shadow", "wiring the order
path targets a dead producer", "restarting the producer is the prior question",
and "waiting accrues shadow rows only **because the producer stopped**".

That last one needs its scope stated, because this document leans on the
unqualified version: waiting really does accrue shadow rows only, post-cutover,
**by design** — every crypto ledger row is `record_only` (P4). What R1 kills is
the *reason*, not the fact. §6.3 and §7 use the fact, and they are entitled to:
shadow rows are the wrong instrument for fill realism whether or not anything
died.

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

**Verified exhaustively**, in exact decimal arithmetic: for a **non-direct**
member, `ceil_cent(raw fee)` equals the venue's net account fee **exactly**. The
reason is structural — the stake `C·p` is already cent-aligned at integer-cent
prices and integer quantities, so aligning `stake + fee` to the cent is
identical to aligning the fee alone.

Re-run independently on 2026-09-11 (the first run, 2026-09-08, published only
its conclusion — which is the defect §9 says produced this document, committed
once more in the sentence announcing the fix). Output:

    checked=247500  (p=1..99 x C=1..2500)
    NON-DIRECT mismatches vs kalshi_fee_cents: 0
    DIRECT closed-form check mismatches:       0
    sub-grid p=1..99 x C=1..2000 = 198000 combinations, mismatches=0
    (2c,C=1) raw=0.001372 direct_aligned=0.0014 repo=0.01
             residual=0.0086 ratio=7.1429

The grid is extended to `C=1..2500` because `max_leg_cents = 2_500` permits
2,500 contracts at 1¢ — outside the 1..2000 originally checked. It is still 0.

**The verified domain, stated so the strength travels with it.** That result is
exact for **taker fills, compared on the order aggregate, at integer-cent prices
and integer contract counts 1–2500**. The grid does not vary the maker/rebate leg
(the 7% rate is the taker formula), the sell-side alignment direction (the
venue's worked example is a buy), or a multi-fill order — **at mixed prices or at
one price.** The last exclusion is not pedantry: if the venue aligned per *fill*
rather than per *order*, two partial fills of a 2-contract order would align to
`$0.01` each where the aggregate aligns to `$0.01` once. The page's "per-order
accumulator that carries rounding overpayment across fills" reads as aggregate
behaviour and is why the comparison is stated on the order aggregate, but the
page as quoted does not settle it, and the paper write path
(`paper_client.py:809`) fees a **fill** — `(fill_price, fill_qty)` — which equals
the order only when the order fills in one go. Inside
that domain the claim is not "probably"; it is 0 mismatches in exact `Decimal`.
Outside it, it is untested. The restriction is load-bearing rather than
decorative: the venue's own worked example prices a fill at `$0.055`, off the
integer-cent grid, and there `ceil_cent(fee)` is `$0.01` while the aligned net
fee is `$0.005`.

**So, for taker BUYS priced on the order aggregate at integer-cent prices,
`kalshi_fee_cents` is correct for a non-direct member and over-charges a direct
member.** The domain belongs in the sentence, not after it: this is the form most
likely to be cited alone, and without those words it blesses the function for
maker fills, sells, off-grid prices and multi-fill orders, none of which were
checked. *("taker fills" was the first attempt at this sentence and still
blessed taker **sells** — the venue's worked example is a buy, and the sell-side
alignment direction was never varied. The word doing the work is "buys".)* Two things are therefore conditional, not one — **which tier we are**,
and **whether a fill is in the tested domain.** Inside the domain, both halves
are established. Consequently: the "structural floor" table is the net account cost
under the non-direct reading; the "cheap-tail inversion" — the claim that the
whole-cent `ceil` makes a cheap contract's fee a larger share of its stake than
the venue's own schedule does — is **not** an artifact for a non-direct member,
and for a direct member it is real but is a one-lot effect (§4-B); and ADR-027's
cheap-tail rationale does not inherit a bug from this function at either tier,
though it does inherit a one-lot magnitude (§4-B, "Bearing on ADR-027 §D5").

**What the over-charge is, for a direct member.** The residual is not the
`$0.0001` balance-alignment grain — that is the grain of the venue's rounding,
not the size of the discrepancy. At (2¢, C=1) the raw trade fee is `$0.001372`,
the direct member's aligned net fee is `$0.0014`, and `kalshi_fee_cents` charges
`$0.01`: a residual of **`$0.0086`**, nearly the whole cent. Against that aligned
fee the ratio is **7.14×**, not the 7.29× computed against the unrounded rate
that no tier actually pays. Every other published row is unchanged, because
`0.1372¢` is the only one not already on the `$0.0001` grid.

**The honest finding is that the account's membership tier is unknown, and it
determines the answer.** The *question* is not new — it is gated at
`docs/superpowers/specs/2026-08-27-research-verdicts-design.md` §10.1 as "an
operator question, not a code one", and the fee-floor document written the
following day contradicted that spec without citing it. The *answer's shape* is
new, and the spec did not have it: its 2026-08-27 text said a non-direct member's
behaviour "may be approximately correct," which is not what an exhaustive exact
check says. That spec's §10 and §10.1 are rewritten in this same PR — in place,
not annotated — to the fork above.

What *does* die, at either tier, is the **size as it was stated**: "50% of stake
at 2¢" is a one-lot number, not a schedule, and "a 1–2pp structural floor,
uniform across prices" is wrong once orders exceed one contract — see §4-B.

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
  lifetime gross, 166,772 is an August contract count. **70.45¢ and 36.54¢ are
  predecessor-published per-trade figures with no query and no as-of in the
  record**; they are reproduced here only to show how 0.63¢ was built, and
  neither they nor it should be cited as measurements.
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
across 27 phantom days. **The published 44-day series is void.** The voiding does
not depend on any fee number; the −19,304¢ itself is `kalshi_fee_cents` imputed
at one contract per row, so like A4 it is exact under the non-direct reading and
a floor under the direct one (R2).

**A4. The corrected measurable series (P3), imputed fees.** Fees here are
**imputed** by `learning/alpha_event_ledger.py::kalshi_fee_cents` at one contract
per row — not booked, not measured. Under R2 they are exact if the account is
non-direct and ceilings if it is direct, so every cent figure below is a **floor
under the direct-member reading**, and the sign of the correction is known even
though its size is not. The row and cent totals also do not foot against P2 by
Δ114 rows / Δ170¢ (A6) — **0.30% and 0.29% of P2** (`114/38,219`,
`170/58,832`), or 0.48% and 0.43% measured against this block's own P3 totals;
an earlier draft printed a bare "~0.5%", which is the P3 denominator attached to
a sentence that names P2. Cite these as magnitudes with their corpus, not as
exact cents.

    days                      17
    rows                  23,601
    gross               144,239c
    imputed fee          39,698c        27.5% of gross
    net                +104,541c
    mean / day           +6,149c
    MEDIAN / day         +5,149c        <- SIGN FLIP vs the void series' -598c
    profitable days        13 / 17      (76%)
    best day share           35.7%
    t by day                  1.88      p = 0.078 TWO-SIDED, not significant
                                        (0.039 one-sided — see A5)

**A5. The sign test nobody recomputed.** Verified here 2026-09-08:
13 of 17 positive gives `P(X ≥ 13 | n = 17, p = ½) = 3214 / 131072 = 0.0245`
one-sided (0.0490 two-sided). The published claim, on the void series, was that
the median was *significantly negative*. On the corrected series it is
**borderline significantly positive** — the opposite sign.

**Both tests, reported together, because they are computed on the same 17 days
and quoting either alone is test-shopping.**

| test | statistic | one-sided | two-sided | clears 0.05? |
|---|---|---|---|---|
| sign test (A5) | 13 / 17 positive | 0.0245 | 0.0490 | yes, marginally, either way |
| t by day (A4) | t = 1.88, df = 16 | 0.039 | 0.078 | one-sided only |

Both point the **same direction** — positive. Neither is a result. They are two
tests on one in-sample corpus of 17 days, neither pre-registered, on a series
whose best day is 35.7% of the total net and whose fees are imputed. The
defensible reading is the sign flip against the void series, not a demonstrated
edge; and any sentence elsewhere that says "not significant" is making an
unstated **two-sided** choice, which is why the sidedness is printed here and at
every point of use.

**A6. The reconciliation does not foot.** `23,601 + 14,732 = 38,333` vs 38,219
stated (Δ114 rows); `39,698 + 19,304 = 59,002` vs 58,832 (Δ170¢);
`104,541 − 19,304 = 85,237` vs 85,407 (Δ170¢). An unexplained filter drift
between query runs, in a document that says "Identity check passes exactly" two
sections earlier. Probably benign; unreconciled.

**A7. The paper book (P8), lifetime — spanning TWO fee models.** These are
booked paper figures, not imputed, but the fee column is not one model: it is
`KalshiCostModel.fee_cents` rounding **per contract** before commit `abeba5a41`
(2026-08-01) and `kalshi_fee_cents` on the **order aggregate** after it, and the
two err in opposite directions (§4-B). No single tier answer or single correction
applies monotonically to the line below. Do not cite it as one regime.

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
single-leg inversions (P10, 2026-06-29..08-28; fits are essentially exact
lognormals, rmse 1.5e-5), tracking realized vol at corr 0.82 and stepping
0.348 → 0.437 at the Aug 19/21 break. Only 16 of 930 fits sit above 0.60.

**The comparator series is still unnamed, but its candidates are recorded here
rather than left in a closing PR.** #1997 measured BTC realized vol over
2026-06-29..08-28 three ways — **0.3692** close-to-close, **0.3643** Parkinson,
**0.3581** from 5-minute bars (spread 3.1%) — and those are the only named
realized-vol numbers in the excavation. The `corr 0.82` above does not say which
series it used, so they are candidates, not its provenance; §8.4 is the item
that closes this. They are carried because §8.4 commissions exactly the
measurement they feed, and because their proximity to the inverted σ median
0.3704 is the honest version of the intuition behind the **struck** "~2%" claim
— an observation, not a bound, and not a reinstatement of it.

**Split the finding, because only one half is established.** *Live* — yes: the
inverted σ moves with realized vol and sits nowhere near the 0.65 fallback, and
that is the whole of what is needed to refute "frozen at 0.65". *Correct* — not
established here, and an earlier draft of this document asserted "production is
within ~2% of the correct volatility", which is **struck**: no computation in
this record produces a 2% bound. The rmse 1.5e-5 is *fit* quality — how exactly
an inverted σ reproduces production's own emitted probability, which is close to
a tautology once B1 says the ladder is a lognormal — and corr 0.82 against an
unnamed realized-vol series does not convert into a percentage error by any
route. The accuracy of the live estimate is **open**, and it stays on the
candidate list in §4-D.

**B3. The only learned density is off.** `density_v18.py` (`V18Density`) is
flag-gated on `SIBYL_CRYPTO_V18_DENSITY`, default OFF, fail-closed to exactly
`lognormal_p_above`.

**B4. No features are recorded.** `feature_snapshot` is NULL on every settled
crypto ledger row. A model-driven prediction would have them.

**B5. Two registered identities emit the same numbers.** The doctor parity probe
reports `crypto_20260704_1900 v0` vs `crypto_v16b v0`, `max_abs_delta_prob =
3.108e-06`, `p50_abs_delta_prob = 0.0`. Note: "bit-identical" over-states this.
**Identical to float noise** is the accurate claim. The pair count is P11's
unreconciled 5,000 (doctor probe) vs 79,996 (file 2); this finding does not turn
on which, but do not quote a sample size for it until one is.

**B6. The proper scores, carried forward from #1997 rather than dropped.** On the
same pre-cutover corpus, the formula **beat the market on Brier (0.1996 vs
0.2558)** while **losing to a constant base-rate predictor (skill −0.0577).**
Both are predecessor-published, carry no query and **no as-of**, and are
reproduced here with that defect rather than left behind — an earlier draft of
this document omitted them, which would have removed the only predecessor
measurement that cuts *against* §4-D's framing from the record that replaces it.

They do not conflict, and the reconciliation does not depend on the refuted
frozen-vol story — but the reconciliation is **#1997's own, carried here, not
re-derived**: *"99.1% of brackets are NO-side and do not hit. Being confidently
NO on those is easy, and it is where the entire Brier advantage comes from —
which is exactly why a constant does it better."* Take the strength from that
provenance: the 99.1% share carries the same no-as-of defect as the two scores,
and **"the entire Brier advantage" is a decomposition nobody has published** —
no per-side or per-bucket split of the Brier *difference* exists in the record,
and the NO-side share dominating the *score* at 99.1% does not by itself
establish that it dominates the *advantage*. What does hold without any
decomposition, from `skill = −0.0577` alone: a Brier edge over the market that a
constant base-rate predictor beats is **not evidence of forecast skill**; it is
evidence about the base rate.
Read with §4-D: the Brier is a corpus-wide score dominated by the NO-side
majority, while §4-D is the 0–10¢ YES bucket, so "the model out-scores the
market" and "the model is off by 36pp where the market is off by 1.5pp" are
statements about different populations and neither refutes the other.

**Consequences.** Shadow-vs-production comparison on this path is vacuous — any
paired comparator measures floating-point noise. **There is nothing to promote:**
an order-path consumer for the `shadow_production` label would select between
identical formulas. And the crypto scoreboard series measure a formula's RPS,
not a model's. This is the `#35` vacuity caveat already recorded at
`docs/OPERATING_CONTEXT.md` §Strategic Direction, ADR-023 row (it lived in
`CLAUDE.md` until the 2026-09-09 cut extracted it), now
confirmed end-to-end with its mechanism.

---

## 4. Established — cost, ranking, and the calibration gap

### 4-A. The claimed edge does not rank realized outcomes in the measurable sample

Over P3: `corr(|model − market|, realized net) = 0.0065`. Bucketed, it does not
trend. Keeping only rows at or above a claimed-edge threshold lowers total net at
every cutoff tested (0 → +104,541¢; 2 → +75,469¢; 15 → +99,640¢; 50 →
+61,990¢). **Taking everything beats every tested filter on total net, on this
sample, so the entry filter is withdrawn on this evidence.**

Read what that says and not more: the unfiltered arm of the same sweep is
**+104,541¢**, the best of the nine. This is a finding against *the filter*, not
against the ladder — "the proposed selection rule destroys value here" is the
opposite of "trading this loses money here." Anyone citing 4-A as a reason not to
trade is citing it backwards.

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
  under a direct-member reading (§4-B) they are floors. **Floors do not preserve
  orderings.** The direct-member error is non-uniform in price and size (7.14× at
  (2¢, n=1) vs 1.02× at (2¢, n=50) vs 1.14× at 50¢), so it is a price- and
  size-dependent rescaling, and a cutoff that selects a different price/size mix
  could reorder the sweep under that tier. The ranking result is **untested at
  the direct-member tier**; re-run the sweep under both fee readings, or say so.

The deeper reading is a candidate explanation, not a second measurement: a signal
that carries no information about outcome ranking cannot be improved by
thresholding it, and §3 removes the one candidate source of ranking information
this path could have had — there is no learned component to do the ranking. The
evidence for "does not rank" is the measured `corr = 0.0065`; §3 is why that is
unsurprising, not an independent proof of it.

### 4-B. The fee schedule — what depends on the tier, and what does not

`learning/alpha_event_ledger.py::kalshi_fee_cents` computes
`ceil(7·C·p·(100−p) / 10_000)` in whole cents, **on the order aggregate**.

**Tier-dependent (R2):** for a non-direct member that equals the venue's net
account cost exactly; for a direct member (balance aligned to `$0.0001`) it
over-charges — **7.14×** at (2¢, n=1), 1.59× at 10¢, 1.14× at 50¢, ~1.02× at
(2¢, n=50), each measured against that member's *aligned* net fee rather than the
unrounded rate no tier pays. **The worst case is not 2¢:** the argmax over
`p=1..99 × C=1..2500` is **14.29×, at exactly two cells — `(1¢, C=1)` and
`(99¢, C=1)`** — because `p·(100−p)` is symmetric, so the expensive tail is
taxed the same in ratio terms as the cheap one. **The `C=1` is load-bearing:**
the ratio is a one-lot effect, already down to 7.14× at `(1¢, C=2)`, so 14.29×
is not a property of 1¢ fills. The largest absolute residual is `$0.0099`, but
that is a **value with a condition, not a location**: it is attained at 2258 of
the 247,500 cells — every cell where `7·C·p·(100−p) mod 10000 ∈ [1,100]` — of
which 118 are orderable under `max_leg_cents = 2_500`. A feasible witness is
`(1¢, C=29)`, a 29¢ leg. **The tier is unrecorded and is the open question.**

**Tier-independent — the schedule's own gradient.** Raw fee as a fraction of
stake is `0.0007 · (100 − p)` — i.e. `0.07 · (100 − p)` **percent**: 6.86% at 2¢,
3.50% at 50¢, 0.35% at 95¢. A ~20× gradient across the grid, venue-true at any
tier and any size. "Cheap contracts cost more per dollar staked" stands.

**Tier-independent — what the "50% of stake" number actually was.** Even under
the non-direct (worst) reading, the whole-cent effect is a **one-lot**
phenomenon that amortizes away at order size:

| price | fee % of stake, C=1 | C=11 *(illus.)* | C=35 *(illus.)* | raw schedule |
|---|---|---|---|---|
| 2¢ | 50.0% | 9.09% | 7.14% | 6.86% |
| 5¢ | 20.0% | 7.27% | 6.86% | 6.65% |
| 10¢ | 10.0% | 6.36% | 6.57% | 6.30% |
| 50¢ | 4.0% | 3.64% | 3.54% | 3.50% |
| 95¢ | 1.05% | 0.38% | 0.36% | 0.35% |

**The C=11 and C=35 columns are illustrative, not measured.** They are the very
quotients §1's grain hazard forbids — 11.2 is P9 ÷ P8 across different windows
and grains, ~35 is a predecessor banner's figure — and they are printed here only
to show the *shape* of the amortization between C=1 and the raw schedule, which
is the C→∞ limit. Read the first and last columns as the claim; read the middle
two as interpolation.

That matters because the one-lot column is an **assumption about order size, not
a measured book size.** §1 says contracts per trade is not determinable from the
published figures, and that cuts both ways: the record does not establish that
the book trades one lot either, and the sizing path permits far more (§10 of the
verdicts spec: `bounded_size_cents` caps a leg at `max_leg_cents = 2_500`, so a
2¢ leg may carry up to 1250 contracts). So the defect in "50% of stake" is
**population, not arithmetic** — it is a number computed at a size the book was
never shown to trade at — and it would have been a defect even if R2 had gone the
other way.

**Tier-independent — the direction reverses under the other metric.** The fee in
cents per contract *is* the probability edge required on a 100¢ notional. Under
the raw schedule that is `0.07 · p · (100−p) / 100` pp, which **peaks at the
money** (1.75pp at 50¢) and is smallest in the tails (0.14pp at 2¢, **0.33pp** at
95¢ — `7 × 95 × 5 / 10000 = 0.3325`; an earlier draft printed 0.35pp here, which
is the percent-*of-stake* figure from the row above, not a required edge). Only
the one-lot whole-cent floor makes it look uniform. **"A 1–2pp structural floor,
uniform across prices" is wrong at any tier once orders exceed one contract.**

**Bearing on ADR-027 §D5 — checked against that ADR on 2026-09-08.** Its "D5
(revised)" text reads: *"Kalshi's fee is approximately `0.07 × P × (1−P)`,
rounded up. On a 50¢ contract that is ~2¢, about 4% of premium. On a 5–10¢
contract it is ~1¢ — **10–20% of premium.** The schedule taxes cheap tails
hardest, which is precisely what a long-convexity arm would buy."* Three things
are true about that, and they point different ways:

* **The `rounded up` is doing all the work in "10–20%".** The "~1¢ on a 5–10¢
  contract" is the whole-cent `ceil` at n=1. On the raw schedule the same
  contracts cost 6.65% (5¢) and 6.30% (10¢) of stake, against 3.50% at 50¢. So
  the honest gradient is ~2×, not the **2.5–5×** the one-lot numbers imply
  (10/4 = 2.5 at the 10¢ end, 20/4 = 5 at the 5¢ end; an earlier draft wrote
  "3–5×", which understates D5's own range at the low end — a magnitude error in
  the paragraph correcting a magnitude).
* **The direction survives.** "The schedule taxes cheap tails hardest" is true
  as percent of stake at any tier and any size, and does not depend on R2.
* **Under the required-edge metric the direction reverses** (previous paragraph):
  in probability points on a 100¢ notional, the fee is *largest* at the money.

So D5 does not inherit a *bug* from `kalshi_fee_cents` — R2 says there may be no
bug at all — but it does quote a **one-lot magnitude as if it were the schedule**,
and its "this is decision-changing" rests on that magnitude. What that ADR needs
is a magnitude correction and a statement of which quantity a long-convexity arm
is sized against (stake or notional), not a retraction; and that is a decision
for ADR-027's authors, not a correction this document can make. It is recorded
here, and listed in §8, so the ADR does not go on citing a one-lot number as a
schedule. **It is deliberately not given a §5 row:** §5 means "refuted, do not
cite", and nothing above refutes D5's direction.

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
  `paper_edge_harvester.py`, `crypto_edge_scan.py` and `economics_edge_scan.py`,
  all under `scripts/` — catalogued in the verdicts design spec §10.1, whose
  table had named only the first five until this PR added the sixth
  (`rg -c "def kalshi_fee_cents" -g '*.py'` returns six under `scripts/` plus
  the canonical one in `learning/alpha_event_ledger.py`).
* **An eighth fee path, and it is not a re-implementation — it is a flat
  constant.** `execution/maker_taker.py:6` states *"Kalshi fees are flat 1
  cent/side (no maker/taker differential)"* and takes `fee_cents: float = 1.0`
  (`:49`), used as `self._fee` in both `taker_ev` and `maker_ev` (`:74-80`).
  **Read on today's tree, 2026-09-11 — this is live, not predecessor
  archaeology.** #1995 file 1 asserted it as one of its "three fee models and
  two are wrong", and unlike that file's `KalshiCostModel` claim (stale by 27
  days, §5) this one is still true. It is the whole-cent one-lot assumption R2
  spends its length on, frozen as a default: at 50¢ the raw schedule charges
  **1.75¢** per contract — **2¢ at one lot after the `ceil`** — against this
  constant's 1¢, and the constant does not vary with price or size at all.
  (Both figures are given because the constant is size-invariant, so the raw
  rate is the like-for-like comparison, while 2¢ is what the *function* books
  at one lot — and what a **non-direct** member's aligned net fee is. A direct
  member's is the raw `1.75¢`; "what a one-lot order actually pays" is the tier
  question this document says is unrecorded, not a number.) It **was not** in
  §10.1's blast-radius table, which
  catalogued *callers* of `kalshi_fee_cents` — and this file never calls it,
  which is exactly why a grep-driven inventory missed it; **this PR adds it**,
  so that table is no longer a caller list. Recorded and catalogued, not fixed.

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

Two corrections that follow from R1, both actionable — and both are now open in
**PR #2161** (`claude/ledgerprobe-2026-09-08`, "record_only is a recording mode,
not a liveness signal"), not parked in this document's backlog. They are a live
bug, not a measurement:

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
**4.1%**, and **2.6%** realizes. The market is calibrated to within **1.5pp**
(`4.1 − 2.6`; an earlier draft said 1.4pp) where the model is off by ~36pp
(`38.5 − 2.6 = 35.9`). **In this bucket** the market is not the thing that is
wrong.

The banner that reported this attributed it to "the 16,151 YES-side rows" (P5).
It is the 0–10¢ bucket. Correct the denominator when citing it — and do not
promote the sentence above into a corpus-wide verdict on model vs market: **B6
is the corpus-wide score and it runs the other way** (Brier 0.1996 vs the
market's 0.2558), because that score is dominated by the 99.1% NO-side majority
this bucket excludes. The two coexist; only the bucketed one is about the model
being wrong.

**Volatility is live (B2), so "frozen at 0.65" is not the cause.** Whether the
live estimate is *accurate enough* to be ruled out as a cause is a different
question, and this document does not answer it: B2 establishes live, not correct,
and for a 0–10¢ bracket `N(d2)` is extremely σ-sensitive. So the candidate list
is: **volatility error** (still on it, unquantified), bracket/strike geometry,
TTE handling, the YES/NO side convention, and **selection** — the model takes YES
precisely when its own estimate is anomalously high, so the trades it picks are
its own errors. Selection is a hypothesis and is untested.

Worth recording as synthesis, because neither predecessor connected them: a
signal that cannot rank (4-A) is **what selection on that signal (4-D) would look
like.** That is a conjecture about one phenomenon seen from two sides, and §8
item 3 is the test that would settle it. It is not a finding.

---

## 5. Refuted — what died, when, and why

Each row is a *summary* of a refutation argued in full above, and a summary is
the most citable and least qualified form of anything in this document. Two rules
for reading it: a row's "Died" date is the date of **that row's** refutation
event, not of the file it lived in; and where a row names a limit ("read with
§4-A's limits"), the limit is part of the claim, not a footnote to it. When a row
and a section disagree, the section wins.

| Claim | Where it lived | Died | Why |
|---|---|---|---|
| "Crypto's real production stopped 2026-07-15"; "died invisibly, masked by its own shadow"; "waiting accrues shadow rows only **because the producer is dead**"; "wiring the order path targets a dead producer"; "restarting it is the prior question" | #1995 file 1, RECONCILIATION | **2026-09-08** | R1. The `record_only=FALSE` cessation dates the P1b cutover (`d296a1358`, 2026-07-14, PR #1353), not a death. Contradicted by 166,772 contracts of `paper_ledger_events` fills dated 2026-08-05..08-29, reported in the same PR's own second file. **Scope:** what died is the death-derived reading. That waiting accrues shadow rows only is *true*, post-cutover, by design — §6.3 and §7 rely on it, and the reason is that shadow rows are the wrong instrument, not that a producer stopped. |
| "`kalshi_fee_cents` over-charges 7.29×" **as an unconditional repo artifact**; "the structural floor is a repo artifact"; "the cheap-tail inversion is a bug"; **the 7.29× size as stated for our tier** | the 2026-09-08 panel prompt; 5 of 7 legs confirmed it | **2026-09-08** | R2. Omits the venue's balance-alignment rounding fee. For a non-direct member the whole-cent ceil IS the net account cost, verified exhaustively over 198,000 (p, C) pairs (taker, order aggregate, integer-cent, integer-contract). **What survives:** a *direct* member is over-charged, at **7.14×** at (2¢, n=1) against that member's aligned net fee — the 7.29× was computed against an unrounded rate no tier pays. The tier is unknown, so neither branch may be cited as ours. |
| "the floor does NOT bind; power does" | #1995 file 1 **title** | 2026-08-29 | Retracted by its own banner. Both clauses: "power does" was operationalized as "wait ~5.4 months and re-run", which the same document voids. |
| 44 days; mean +1,941¢; **median −598¢**; 13/44 profitable; one day = 43.7%; t = 1.45; "164 days"; "120 additional"; LOO ≈ 318; SE ∈ [60, 1750]; "5.4 months" | #1995 file 1 §2 + PANEL ADJUDICATION; **cited twice more in #1997** | 2026-08-28 | A3, the `record_only` filter bug. The series never existed. Corrected in A4. |
| the **negative sign test** on that series | same | **2026-09-08** | Same cause (A3), but a later death date on purpose: nobody recomputed it until this document did. A5 recomputes it on the corrected 17 days and gets the opposite sign. A claim first refuted on 2026-09-08 did not die on 2026-08-28. |
| "frozen 0.65 vol"; "76% too high"; "the ladder overprices every far-from-money bracket"; "a lottery ticket bought with a stale constant"; "wire realized vol into `set_volatility`" | #1997 body, evidence item 2, consequence 4, and the whole REALIZED-VOL CHECK | 2026-08-28 | B2. Production reads live realized vol; 0.65 is a fallback. A zero-caller grep on `set_volatility` proves the setter is unused, not that the value is constant — the identical check on `set_spot_price` would have "proved" spot was frozen, and spot is live. |
| "**Do not wire capital to the current ladder. It is miscalibrated in a known direction by a known amount.**" | #1997, terminal directive | **2026-09-08** — the sentence, not only its rationale | Both clauses. The second is refuted outright (B2: no known direction, no known amount). The first is **restated at the strength its surviving reasons carry**, which is weaker: §7 now reads "not on the current evidence", an evidential hold, not a structural verdict. Cite §7, never this row. |
| "Three fee models exist and two are wrong… Only the ledger's is right"; "`KalshiCostModel` models EXACTLY ZERO fee below 7¢" | #1995 file 1 | stale on arrival, **2026-08-01** | `KalshiCostModel.fee_cents` had delegated to `kalshi_fee_cents` since `abeba5a41`, 27 days earlier. And "right" is the unresolved tier question. |
| "the edge is REAL… +36.5¢ per trade of genuine pre-cost alpha"; "a threshold problem, fixable in config, not a model problem"; the entry filter | #1995 file 1 **banner**, 2026-08-29 | **2026-08-29, same PR, same day** | #1995 file 2: the claimed edge carries no information, and no tested threshold helped. Neither file marked the other. **Read with §4-A's limits, which this row does not repeat:** in-sample, nine cutoffs, 15,703 of 23,601 rows, the 20–30pp band where the thresholds sat omitted, and untested at the direct-member fee tier. "No tested threshold helps" is not "no threshold can help". |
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
   file's central caveat weakens. **§1's own register is a second reason to
   doubt that caveat, and this document should have said so:** P4 is defined as
   the `record_only` subset *of P2*, and P2 requires "both a gross P&L **and a
   valid market price**" — so by this document's own table there are 14,732
   post-cutover rows carrying a market price, which is not what "NULL there"
   describes. Either the caveat is already half-refuted, or P4's window label or
   P2's filter is wrong. One query settles it: `market_price_cents` nullness by
   `record_only` and date. Until it is run, treat P4's membership in P2 as the
   open question, not as evidence.
5. **The four settled-row counts (P1) and the Δ114 / Δ170 drift (A6).**
   Probably as-of drift between query runs; unreconciled, and no query in the
   record carries an as-of.
6. ~~**The `LedgerProbe` docstring and the crypto `stalled` classification**
   (§4-C) — a false CRITICAL waiting to fire.~~ **Open as PR #2161** as of
   2026-09-08; it is a bug fix, not an open question.

## 7. Current operational position

**Do not wire capital to the crypto ladder on the current evidence.** The
qualifier is not softening; it is the exact strength the four reasons below
carry. The old directive asserted a structural verdict ("miscalibrated in a known
direction by a known amount"). These reasons are evidential and negative — no
validated component, no demonstrated ranking, too little data, and no instrument
that could settle the execution question. That supports a **hold pending
evidence**, and it does not support a claim that the ladder loses money. §4-A's
own unfiltered arm is +104,541¢ on the measurable sample.

* There is **no learned component to promote** (§3) — the `shadow_production`
  label selects between identical formulas. Stated as it stands, that is a
  reason not to *promote*, not a reason not to *trade*; a closed-form pricer can
  be traded. The bridge to capital is the fourth bullet: there is no learned
  component to validate **and** no instrument here that could validate one, so
  wiring capital would be wiring an unvalidated formula with no read-back.
* The **claimed edge does not rank realized outcomes** in the measurable sample
  (§4-A), so the proposed entry filter is withdrawn on this evidence. Carried at
  §4-A's strength: in-sample, nine cutoffs, 15,703 of 23,601 rows, the 20–30pp
  band omitted, untested at the direct-member fee tier, and **explicitly not
  final**. This is a reason to distrust the filter, not a reason the ladder is
  unprofitable.
* The measurable series is **17 days**, in-sample, and does not establish an
  edge — reporting **both** tests computed on those days, because citing one is
  test-shopping: the sign test is p = 0.0245 one-sided / 0.0490 two-sided, and
  `t = 1.88` (df 16) is p = 0.039 one-sided / **0.078 two-sided**. Both point
  positive; the "not significant" that this bullet used to assert alone is the
  two-sided t and nothing else (A4, A5).
* **Shadow rows cannot measure fill or adverse selection at any n** (§6.3). This
  is the one reason that does not weaken with more data, and the only one that
  speaks to execution.

Not because the ladder is miscalibrated by a known amount — that is refuted
(B2). Not because the producer is dead — that is refuted (R1). And not because
it has been shown to lose money — it has not been.

**What would change this position:** the membership tier (§6.1), the full bucket
table and an out-of-sample sweep (§8.2), and a fill-realism instrument that is
not `record_only` rows. None of those requires wiring capital first.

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
4. **Name the realized-vol series** B2's corr 0.82 is computed against, and put
   a number on the live estimate's *accuracy* — the question B2 no longer claims
   to answer, and the one 4-D needs to rule volatility error in or out.
5. **Join the P9 fills to model probabilities** (§6.4). If they join, the
   post-cutover era is partially measurable and the "17 days" in §7 is not the
   whole world.

**Not on this list, because it is not a measurement:** the `LedgerProbe`
docstring and the crypto `stalled` classification (§4-C). That is a live defect
that will page CRITICAL on a designed state until someone fixes it, and it is
open now as **PR #2161** rather than sitting in a research backlog.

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
| `live_trader.py:6709` | — | the `record_only=True`-by-design rule (line as of 2026-09-11; cite the `record_prediction` docstring, not the number) |
| `paper_client.py:809`, `factory.py:432` | — | the paper book's fee write path |
| `doctor/probes/ledger.py:52,580` | — | `_SHADOW_GAP_DAYS = 1.0` and the `stalled` test |

**Related records:** `docs/superpowers/specs/2026-08-27-research-verdicts-design.md`
§10 and §10.1 (the venue fee citation and the membership-tier gate, written the
day *before* the superseded documents and not cited by them);
`docs/adr/027-satellite-mandate-alpha-over-preservation.md` §D5 (§4-B bears on
its cheap-tail rationale); `docs/adr/023-flywheel-fast-domain-honesty-layer.md`
(the `#35` vacuity caveat that §3 confirms end-to-end).

**External review, round 1 — the three superseded files.** A seven-leg panel
(Gemini, OpenAI, Grok, DeepSeek, GLM, Kimi, Mistral) reviewed them on 2026-09-08:
**7/7 restructure into one document, 0/7 merge as-is.** Its two most valuable
contributions were adversarial to the reviewer's own premises — OpenAI alone
caught both R1 and R2, against six legs carrying the refuted claims forward. That
is the argument for recording a panel's minority position rather than its
consensus. The raw record is a local session artifact at
`.claude/handoff/2026-09-08/panel_raw_pr1995_1997.md` and is deliberately not
committed; its adjudicated content is this document.

**External review, round 2 — this document.** The same seven legs were asked
whether *this* file is safe to cite in isolation. Six returned (OpenAI failed on
a usage limit — the leg that caught both refutations in round 1 — and Kimi
truncated mid-answer, so the panel was missing its most reliable member and a
third of another). **0 of 6 said merge as-is:** four REQUEST CHANGES (Gemini,
Grok, DeepSeek, Kimi), two MERGE WITH EDITS (GLM, Mistral). Five of six found the
same structural defect, and they were right: the correction shipped in the same
PR against the verdicts spec was a **banner** — the precise failure this document
was written to end, repeated in the same commit. That spec's §10 and §10.1 are
now rewritten in place. Two arithmetic errors in this file were also the author's
own and are corrected above with their derivations shown: `0.35pp at 95¢` (the
percent-of-stake figure imported into a required-edge sentence; it is
**0.33pp**), and a claim that a direct member's residual was "bounded by
`$0.0001` granularity" (it is bounded by the whole cent — **`$0.0086`** at
(2¢, C=1)). The raw record is at
`.claude/handoff/2026-09-08/panel_raw_pr2158.md`, likewise uncommitted.

**On method.** Two distinct failures produced the three superseded files, and
only one of them is about document structure.

The structural one: a correction was **appended** rather than **integrated**. A
banner does not govern the ninety lines beneath it, a title is the part most
likely to be cited in isolation, and a document whose newest truth lives in a
different file has no readable current state. This document is therefore
structured as a current state with a dated refutation table, not as a chronology.
When something here is refuted, rewrite the claim and add a row to §5 — do not
add a banner. That rule now binds every file this work touches, not only this
one; the round-2 panel caught it being broken in the same PR that stated it.

The other, which is mine and is not a formatting problem: **an unverified prior
was handed to a review panel as verified.** The 7.29× over-charge was presented
as established fact; five legs re-derived the arithmetic, which was correct, and
inherited a consequence that was not. A panel cannot audit a premise it is given
as settled — it will check the arithmetic you show it and not the step you
skipped. Restructuring the document does not close that; verifying a claim
against the source *before* it becomes an input does. Both refutations in this
file came from checking source, and neither came from better prose.
