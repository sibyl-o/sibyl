# Pre-registration — v1.1 RSI kernel (crypto), frozen-arm control

**Filed:** 2026-08-07, before any adaptive-generator run exists. The adaptive
arm has not been built, so no trajectory data for the claim below can predate
this document.

**Status:** LOCKED at merge. Amendments forward-only, appended in §9, each
filed before the amended parameter's data is seen.

**Objective (stated once, plainly):** demonstrate — or fail to demonstrate —
**one meta-level of recursive self-improvement**: that a generator which
receives promotion-gate outcomes as feedback improves its *rate* of producing
gate-passing challengers, relative to an identical frozen generator under
equal compute. The deliverable is the improvement-rate curve and its controls,
**not** a promotion. A null result is a publishable outcome of this
pre-registration and is not a failure of it.

**This is not a profit experiment.** No live capital is at risk, no
promotion here routes an order, and profitability is not measured, claimed, or
used as a success criterion at any stage.

---

## §0 Prior evidence — what was already known at filing time

Honesty requires stating what was observed BEFORE this pre-registration, so
none of it can be laundered into the prospective claim.

On 2026-08-07 the ADR-021 Layer-1 gate was invoked for the first time in the
system's history, against the single trial pre-registered on 2026-07-05
(`promotion_trial_registry` trial_id=1):

| field | value |
|---|---|
| challenger | `crypto_20260704_1900` v0 |
| incumbent (frozen) | `crypto_v16b` v0 |
| verdict | **`fail_superiority`** |
| n_matched | 1050 paired scalar-bracket events |
| mean_delta | −0.000896 (challenger WORSE; delta = incumbent − challenger) |
| delta CI | [−0.002075, −0.000173] — entirely below zero |
| mismatch_frac | 0.053 |

A sweep of all five `shadow_production` models on the same date returned: one
decisive REJECT (above) and four `insufficient_no_pre_registration`
(`equities_v8_use_meta_features_2026-05-31`, `deep_hedger_{btc,eth,spy}`).

**Three conclusions are carried forward as premises, not results:**

1. The gate is functional and, at n=1050, decisive. It is not the bottleneck.
2. The one properly-armed challenger was genuinely inferior. "Nothing was ever
   promoted" is therefore **not** solely an actuation defect — no qualifying
   winner had been produced.
3. Enrolment, not actuation, is the throughput constraint: 4 of 5 armed
   shadows are permanently unconfirmable because nothing pre-registered them.

None of the above is evidence for or against the RSI claim in §2. It is the
starting state.

---

## §1 Unit of analysis, and why the row count is not the sample size

The crypto ledger holds ~1.43M settled rows. **The sample size is not 1.43M.**
Each scalar-bracket *event* emits many bracket rows sharing ONE settlement
outcome; rows within an event are near-perfectly dependent.

* **Unit:** one settled scalar-bracket **event** (`scalar_bracket_event_id`),
  matched same-tick between arms. This is the unit `n_matched` already counts
  (n=1050 above, from ~533K shadow rows — a ~500× reduction, which is the
  point).
* **CI method:** cluster bootstrap resampling **whole events**, never rows.
* Any statistic reported per-row in this experiment is descriptive only and
  may not enter a decision rule.

---

## §2 The RSI claim, and its falsifier

**Claim (to be tested, not asserted):** let `A` be the adaptive generator,
whose proposal distribution is updated from gate verdicts and trial traces;
let `F` be a byte-identical generator with that feedback path disabled. Under
**equal compute budget** and identical data, over a pre-registered horizon:

> `A`'s gate-acceptance rate per unit search cost RISES over successive
> blocks, and dominates `F`'s.

* **Primary RSI statistic:** gate-passes per **assigned proposal slot** (see
  the ITT rule below), per block, per arm. The claim is about the **trend** —
  the slope of acceptance probability over adaptation steps — not any single
  promotion. (This is a *first* derivative of acceptance w.r.t. adaptation
  step; the earlier "second derivative" wording was a mislabel, A1-11.)
* **Secondary (non-saturating) statistic:** search efficiency — proposal slots
  consumed to reach a fixed skill threshold, where that threshold is the **80th
  percentile of the §0 baseline challenger distribution**, fixed now. If no arm
  reaches it by horizon, the endpoint is reported censored, never re-thresholded.
* **Falsifier:** if, at horizon, the pre-registered **arm × adaptation-step
  interaction** is not significantly positive for `A` relative to `F` (paired
  within block, cluster-bootstrapped by whole event), the RSI claim is
  **refuted for this substrate** and reported as such. No re-specification of
  the statistic after seeing the curves. `A`'s raw slope alone is NOT the test
  — both arms rise if the incumbent is merely weak (A1-10).
* **Explicit non-claim:** this experiment cannot and does not test open-ended
  or compounding self-improvement. One meta-level, bounded, is the whole
  claim.

**HORIZON (A1-6) — fixed now, before block 1.** Total **H = 12 blocks** per
arm. The single interim look occurs after **block 6** (50% *of H*, which the
earlier text left undefined) under O'Brien–Fleming alpha spending, two-sided
**α = 0.05**, and is computed by scheduled code and written append-only whether
or not anyone reads it. The experiment ends at block 12 regardless of the
result; extending H after seeing any block is prohibited and voids the claim.
Looking is not the problem — optional *stopping* is.

**CONCURRENT ARMS (A1-1) — the alternation fallback is DELETED.** Both arms
propose against the **same forward event window**, in the same block, with
candidate slots split 50/50 and proposal order randomized within the block. The
previous `(A,F,F,A)` fallback is removed outright: if no block contains both
arms, "paired by block" is undefined and arm assignment is confounded with
regime. The generator is an LLM, so concurrency is trivially available and the
fallback was an unnecessary loophole. **If concurrent execution ever becomes
impossible, the run is downgraded to exploratory and cannot serve as the
primary RSI evidence.**

**COMPUTE EQUALITY.** Equal candidate slots per block, identical training-data
cutoff, and equal **token/API-call budget** (not wall-clock, which is noisy on a
shared host). `A`'s consumption of gate feedback is **charged against its own
budget**, so feedback is not free extra compute.

**INFORMATION PARTITION (A1-12).** "Identical data" was false as previously
written — it must hold for the *event stream*, not the generator state:

| stream | A | F |
|---|---|---|
| settled events + outcomes | ✓ | ✓ |
| online feature/statistic updates | ✓ | ✓ |
| **gate verdicts / trial traces** | ✓ | ✗ |

Only the verdict→proposal-distribution path differs. Denying `F` anything else
would test "more data", not "feedback improves the generator". A CI assertion
verifies `F`'s code path still receives streams 1 and 3. `F` is additionally
**arm-blind**: it never sees `A`'s verdicts, or the comparison becomes "A+F
exploration" versus "F alone".

**INCUMBENT TOPOLOGY (A1-7) — fixed now, because it determines the SIGN of the
result.** Both arms are scored against a **single frozen comparator**: the §0
incumbent (`crypto_v16b` v0) and the market, held fixed for the entire horizon.
Neither arm's promotions move either arm's hurdle during the experiment.
Operational promotions (if any clear §7's deferral) are recorded but do **not**
re-baseline the running experiment. Rationale: a *shared mutable* incumbent
makes rising acceptance near-impossible (each success raises the bar for both);
*independent* incumbents rig the test in `A`'s favour (F stays pinned to a weak
baseline). A frozen common comparator is the only topology that is neither
self-defeating nor self-serving.

**ITT DENOMINATOR (A1-5).** Proposal slots are created **before** generation.
Every assigned slot counts in the denominator, whichever way it ends:
abstention, filtered/pre-screened candidate, duplicate, invalid artifact,
timeout, error, or missing pre-registration all count as **non-passes**. This
closes the real gaming channel — which is *not* padding with obvious losers
(that lowers the rate), but privately pre-screening and counting only survivors
as "evaluated". Retry and internal-search budgets are frozen per block. Both
pass-fraction and passes-per-token are reported.

**δ_min (A1-11) — fixed HERE, not per trial.** `δ_min = 0.005 nats per event`
on the primary metric of §4, identical for every challenger, arm, and block.
Per-trial-authored thresholds would let `A` learn the meta-lesson "lower the
bar" and the primary statistic would then measure threshold-shopping rather
than search improvement.

---

## §3 Trigger — settlement-driven, never anomaly-driven

Trials open on a **fixed settlement cadence**, not when something looks
interesting.

* A block opens every **N_block = 250 newly settled independent events** for
  the domain.
* Anomalies, incidents, and interesting-looking scoreboard moves **may not**
  trigger a trial. Optional stopping is the single cheapest way to
  manufacture a false positive and is prohibited here.
* At most **one interim look**, after block 6 of the fixed H = 12 (see §2's
  HORIZON clause for what "50%" is 50% *of*), under O'Brien–Fleming alpha
  spending at two-sided α = 0.05. A run stopped at the interim look reports as
  stopped-early with its spent alpha.
* **Block opening is fully automated** off the settled-event counter; the
  operator does not choose when a block opens. "Anomaly" is a *mechanical*
  predicate (feed gap > 6h, exchange halt, ingest error rate > 5%) — never a
  judgement call — and an anomalous window is recorded and skipped by rule,
  not by opinion.
* **The domain set is frozen** at `{crypto}` for this experiment. A thin domain
  would be included with "no verdict", never quietly dropped.

---

## §4 Metric — incremental information, not distance-to-market

The naive choice (`rps_skill`, i.e. distance to the market-implied
distribution) is **rejected as the primary metric** because it admits a
degenerate winner: a challenger that simply shrinks toward the market price
reduces RPS distance while adding zero information. A feedback-driven
generator will find that channel.

### §4.1 The estimator, written out (A1-2)

The earlier text named a metric without an estimator, which left the
load-bearing definition to be chosen later — a forking path. It is fixed here.
Reference implementation: `sibyl.research.rsi_controls.incremental_information`.

Let `Q_i` = challenger probability, `M_i` = contemporaneous market-implied
probability, `Y_i ∈ {0,1}` = settled outcome, over holdout events `i = 1..n`.
Mean log score `L(p) = (1/n) Σ [Y_i·ln p_i + (1−Y_i)·ln(1−p_i)]`, probabilities
clipped to `[1e-6, 1−1e-6]`.

> **A2 — the scoring unit for scalar brackets, which the line above got wrong.**
> That Bernoulli form is correct only for a genuinely binary market. A Kalshi
> crypto event is a **mutually-exclusive partition**: one `less` tail, many
> `between` brackets, one `greater` tail, and **exactly one settles YES**. Summed
> over the ladder it contributes one `ln p` term plus ~1360 `ln(1−p)` terms *for
> a single event*, which is not a score of that event and puts δ_min off by
> roughly three orders of magnitude (GLM). The frozen definition is
> **categorical, one term per settled event**:
>
> ```
> L(p) = (1/n) Σ_i  ln p_{i, k(i)}        # k(i) = the bracket that settled YES
> ```
>
> where `p_{i,·}` is the renormalized PMF over event `i`'s complete ladder. This
> is what §1's "events, not rows" always meant; §4.1 simply failed to say it, and
> a Bernoulli formula sitting in the frozen document would have been read
> literally. Genuinely-binary domains keep the Bernoulli form — it is the same
> quantity when the partition has two cells.

**PRIMARY — incremental information (bits/event):**

```
λ*  = argmax_{λ ∈ {0, 0.01, …, 1.00}}  L(λ·M + (1−λ)·Q)     # searched 1 → 0,
                                                            # ties to λ=1
I   = max(0, [L(λ*·M + (1−λ*)·Q) − L(M)] / ln 2)
```

The baseline is the *best blend of market and challenger*, so a pure imitator
drives λ*→1 and earns `I = 0` **by construction** rather than by a remembered
threshold — while a challenger that is informative but **miscalibrated** (raw
score worse than the market) is still credited, which a plain
challenger-minus-market difference would silently zero.

**CO-PRIMARY — deployed gain (bits/event):** `D = [L(Q) − L(M)] / ln 2`.

Promotion requires **both** `I` and `D` to clear `δ_min`.

> **A2 — what that conjunction actually is.** `λ = 0` is in the search grid, so
> the best blend is never worse than the challenger alone: `L(blend*) ≥ L(Q)`,
> hence **`I ≥ max(0, D)` identically**. The conjunction `I ≥ δ ∧ D ≥ δ` is
> therefore *logically equivalent to* `D ≥ δ` — **`D` is the binding
> constraint**, and the phrasing above overstated it as two independent hurdles
> (OpenAI). Verified: 0/400 random worlds violate the inequality.
>
> The pair is still carried, because the **gap** between them is the informative
> quantity. A challenger with real signal but bad calibration lands at `I ≫ δ`
> with `D < δ` (2000/2000 overconfident worlds), which is a distinct and
> nameable state — *it found something it has not learned to express*. `D`
> refuses to promote it; `I` refuses to discard it. Reporting both is what keeps
> that distinction visible instead of collapsing it into one number.

Rationale (A1-3):
a conditional-information estimator that can *rescale* — e.g. a likelihood-ratio
or logit-space form — is defeated by
`Q_η = σ(logit M + η·(logit Q − logit M))`, where `Q` stays recoverable while
the served forecast collapses onto the market as `η→0`; such a metric credits
information the system never expresses. The convex blend above is confined to
`λ ∈ [0,1]` in probability space and therefore *cannot* rescale, so `I` decays
in lockstep with `D` under that attack (verified; pinned by
`test_eta_shrinkage_decays_both_metrics_together`). `D` is carried as a
co-primary anyway, because that immunity is a property of the estimator's shape
rather than a stated guarantee, and a future refactor could silently reopen it.

**Ledger extraction, frozen:** `M_i` is built by
`domains.crypto.dist_eval.market_pmf_from_prices` from per-bracket
`market_price_cents` at the tick of the challenger's `predicted_at`. An event is
**voided** (excluded from numerator and denominator alike, and counted in a
published `n_voided`) if any bracket quote is missing, if the ladder is an
incomplete partition, or if the renormalized PMF is degenerate. Quotes are never
imputed. Challenger outputs are **not** re-calibrated inside the metric; any
calibration is part of the challenger and must be fit on generator-arm data only.

* **SECONDARY (robustness):** log-loss on the same events. Reported for sign
  agreement, and acknowledged as **highly correlated** with the primary rather
  than an independent confirmation.
* **δ_min = 0.005 nats/event**, fixed in §2, applied to the lower bound of the
  whole-event cluster-bootstrap CI (10,000 resamples, BCa) of the primary — and
  separately of the co-primary.

  > **A2 — units, and the 31% bar that wasn't.** `I` and `D` above are divided
  > by `ln 2`, so both are in **bits**; δ_min is declared in **nats**. Comparing
  > `I ≥ 0.005` would have compared bits against a nats threshold and run a bar
  > of 0.00347 nats — **31% below the one this document declares**. Three panel
  > legs caught it independently. The bar is now carried as two named constants
  > that cannot drift apart, `DELTA_MIN_NATS = 0.005` and
  > `DELTA_MIN_BITS = 0.005/ln 2 ≈ 0.0072135`, pinned by
  > `test_delta_min_units_are_not_interchangeable`; every comparison is against
  > `DELTA_MIN_BITS`. The threshold stays declared in nats because that is the
  > unit its justification lives in — see the derivation in §2.
* **Baselines a challenger must beat, as ONE composite test (A1-13):** the
  pointwise **max envelope** of {frozen incumbent, contemporaneous market,
  static calibration of the incumbent}. Testing the three separately across two
  metrics would be six implicit tests; the envelope is a single hurdle and
  removes that multiplicity.

---

## §5 Anti-Goodhart controls (all six required)

A self-improving loop optimizes whatever it is scored on. Each control below
closes a specific, named channel.

1. **Prospective time-locked holdout (A1-4) — replaces the historical 30%
   split.** A fixed fraction of *past* events is **not a holdout against an
   LLM**, whose pretraining may already contain correlated data; that claim was
   unprovable and is withdrawn. What is provable:
   * **Temporal lock.** Holdout events are those that **settle after** the
     generator's artifact+prompt hash is committed and publicly timestamped.
     Any historical data the generator can reach counts as training data,
     masked or not.
   * **Committed membership.** Arm assignment is
     `HMAC(secret, event_id) mod 100 < 30`, with the secret held **off the
     generator host**; the secret's hash is published in this document's
     commit, and the secret itself is revealed at close so a third party can
     recompute the entire partition.
   * **Scorer-owned labels.** One scorer service owns outcomes; the generator
     path receives holdout rows with `label = NULL`. A CI assertion checks that
     generator queries never touch the label column for holdout rows.
   * **No retrieval.** The generator runs without web/tool access for the
     duration. A web-enabled generator is treated as **automatically
     contaminated** unless its tool logs are empty.
   * **Canary events.** Synthetic events that cannot have been memorized are
     injected; non-chance accuracy on canaries trips the same wire as a
     null-world promotion.
   * **Stated limitation.** This protects against in-ledger overfitting and
     operator peeking. It does **not** and cannot disprove pretraining
     contamination by correlated public data.
   Rationale for a holdout at all is not hypothetical: the Rank IC
   0.139 → 0.0474 retraction was a sampling artifact that looked like skill,
   and a generator would exploit such artifacts faster than a human did.
2. **Terminal confirmation set (A1-10) — the trend's protection.** Every
   verdict `A` consumes is a *query* into the holdout; repeated adaptive
   queries turn it into training data. So the holdout protects each individual
   *promotion decision* but **not the trend**, which is the actual claim.
   Therefore a third partition — the **terminal confirmation set** — is sealed
   at filing, touched by nothing during the experiment, and scored **exactly
   once at horizon**. The feedback payload `A` may consume is frozen to
   **verdict class only** (pass / fail / insufficient) — not deltas, CIs, or
   ranks, which leak more per block. No event is ever reused for later
   confirmatory measurement.
3. **Null world — run the ARMS, not just the gate (A1-9).** The full adaptive
   loop (both arms, feedback live) runs in parallel against (a) shuffled
   outcome labels and (b) a synthetic efficient market where price = truth +
   noise. A static null tests only the gate and **cannot detect an adaptive
   reward-hacker**; the RSI claim requires a **flat** acceptance trend in null
   world while the real-world trend rises. Frozen now: 200 replicates, the DGPs
   above, seeds `0..199`, target false-promotion rate ≤ 5%.
   **A null-world failure blocks PROMOTION, not reporting** — the earlier
   "blocks reporting" rule was a file drawer, and the null result is published
   with the main result either way.
4. **Multiplicity (A1-13).** The meta endpoint uses the **fixed** `δ_min`
   threshold, independent of block composition, so a candidate's pass status
   never depends on what else the generator chose to submit alongside it.
   Benjamini–Hochberg is retained for *reporting* per-challenger discoveries
   only, computed per arm per block with the challenger count published; it
   does not gate the primary statistic. Non-submitted slots enter as `p = 1`.
5. **Protected boundary.** The generator may modify: challenger models,
   features, hyperparameters, and its own proposal distribution. The generator
   may **not** modify: the scorer, the trial registry, timestamps, outcome
   ingestion, holdout membership, or any promotion criterion. This boundary is
   what makes the claim meaningful; violating it voids the trajectory.
6. **Transfer test (A1-12) — construct validity.** A rising acceptance rate can
   mean the generator learned to *search better*, or merely that it tracked the
   current regime — which would be online adaptation, not the one-meta-level
   RSI this experiment exists to isolate. So at each checkpoint `A`'s learned
   proposal distribution is **frozen** and evaluated on a pre-declared
   out-of-regime slice (a realized-volatility quantile band it received no
   feedback from). If `A`'s edge over `F` does not survive transfer, the result
   is reported as **"adaptation, not RSI"** — a distinct outcome with its own
   name, not a quiet footnote.

---

## §6 Actuation, provenance, and what counts as an RSI transition

* **Actuation is a pointer flip plus a proof of effect:** a registry update is
  not actuation unless the serving process **demonstrably reloaded** the new
  artifact (verified by artifact hash observed in the emitted predictions, per
  the `build.py` "which SHA did this process import" discipline).
* **Every registry transition is provenance-tagged** as exactly one of:
  `scheduled_refresh` | `gated_promotion` | `rollback`. **Only
  `gated_promotion` counts as an RSI transition.** The mlb_v1 →
  mlb_20260712 change was a scheduled refresh and is explicitly excluded.
* **Post-promotion audit block:** a promoted model is re-measured on a
  subsequent, untouched block. The trial window that selected the winner may
  not also serve as its proof (optimizer's curse).
* **Auto-rollback:** pre-registered dead-man's switch — if post-promotion
  skill degrades beyond a declared bound on the audit block, the pointer
  reverts and the event is tagged `rollback`.
* **Operator contamination rule (A1-8) — extended to BETWEEN blocks.** The
  earlier rule covered only edits *during* an open trial, which left the real
  channel open: the operator is an unregistered adaptive learner who can retune
  between blocks and silently abandon unsuccessful paths, so the measured
  treatment becomes "human + generator".
  * A **generator config hash** — prompt templates, model/API version,
    proposal-distribution code, eligibility/exclusion/retry rules, seeds,
    dependency image — is committed at each block open and compared at close.
    **Any drift voids that block's RSI eligibility**, whether or not a trial
    was open at the moment of the edit.
  * **Pausing is not a loophole.** Any pause between blocks is logged with its
    reason and duration; an unlogged pause voids the surrounding block. A pause
    taken after observing interim results is optional stopping wearing a
    different hat.
  * **Crash symmetry.** If an arm crashes, produces invalid artifacts, or
    exhausts its budget, it **forfeits that cycle and registers 0 passes for
    the block**. The operator may not restart one arm and not the other —
    unequal rescue is the most natural way to unconsciously steer the result.
  * **Any unplanned material change to the protocol ends the confirmatory run
    permanently.** It may be restarted as a new, separately-filed
    pre-registration; it may not be resumed as if nothing happened.
  * The analysis code is **frozen by hash** at filing, alongside the scorer.

---

## §7 Interaction with the 2026-08-19 pre-registered look — HARD CONSTRAINT

The v1.1 kernel must not contaminate the existing Wave-3 look.

* **No production pointer flip, in any domain, before 2026-08-19.** A
  `gated_promotion` verdict reached before that date is **recorded and
  deferred**, not executed.
* **No enabling of the v18 density on any production path** before the look.
  v18 participates only as a *challenger identity* in shadow.
* **No change to scored series, sleeve booking, or trial counts** feeding the
  Aug-19 look.
* The gate sweep of 2026-08-07 was read-only and mutated nothing; §0 records
  its output as prior evidence only.

---

## §8 Reporting commitment

Whatever the outcome, the following are published together: the
improvement-rate curve for both arms, the null-world floor, the
gate-to-live decay series (pre-promotion Δ vs post-promotion realized Δ), the
per-block challenger counts, and every trial verdict including rejections.
Rejections are the majority of the evidence and are not omitted.

**If the adaptive arm does not beat the frozen arm, that result is published
with the same prominence as a positive one.** The value of this experiment is
that it can return either answer honestly; suppressing the negative would
destroy the only thing being demonstrated.

---

## §9 Amendments

*(forward-only; each entry filed before the amended parameter's data is seen)*

### A1 — 2026-08-07, adversarial-review hardening (filed before block 1)

**Provenance, stated so the amendment can be audited rather than trusted.**
A seven-model adversarial panel reviewed the v1.0 text as PR #1756 and returned
**0 approve / 6 request-changes / 1 truncated**, unanimous that the design as
written was not yet a falsifiable test. Every change below is traceable to that
review. Critically:

* **No prospective data existed when these were written.** The adaptive arm has
  not been built; block 1 has not opened; not one observation of the primary
  statistic exists. These amendments are therefore *pre*-registration, not
  post-hoc re-specification.
* The only outcomes known at amendment time are the §0 prior evidence, which
  was already quarantined at filing and remains excluded from the claim.
* The motivation was **external criticism of the design**, not the sight of a
  disappointing result — the distinction that separates strengthening a
  protocol from tuning one.

| id | §  | Change | Why it was fatal |
|----|----|--------|------------------|
| A1-1 | §2 | Deleted the `(A,F,F,A)` alternation fallback; arms now run **concurrently on the same forward window**, slots split 50/50. | With no block containing both arms, "paired by block" is undefined and arm is confounded with regime. |
| A1-2 | §4.1 | Wrote the **estimator** out in full — formula, λ grid, market extraction, void rule, clipping, CI method. | Naming a metric without an estimator leaves the load-bearing definition to be chosen later: a forking path. |
| A1-3 | §4.1 | Added **deployed gain `D`** as co-primary; promotion needs both `I` and `D`. | A rescaling estimator can report undiminished information while the served forecast collapses onto the market (`Q_η` attack). The convex blend is immune, but by shape rather than by stated guarantee. |
| A1-4 | §5.1 | Replaced the historical 30% split with a **prospective time-lock** + HMAC-committed membership + scorer-owned labels + no-retrieval + canaries; added an explicit statement that pretraining contamination is not disprovable. | A historical split is not a holdout against an LLM. The old claim was unprovable. |
| A1-5 | §2 | **Intention-to-treat denominator** — slots created before generation; abstentions, filtered candidates, duplicates, timeouts and unregistered trials all count as non-passes. | The real gaming channel is private pre-screening, not padding with losers (padding *lowers* the rate). |
| A1-6 | §2, §3 | Fixed **H = 12 blocks**, interim look after block 6, α = 0.05. | "50% of planned events" named no number anywhere: meta-level optional stopping. |
| A1-7 | §2 | Fixed **incumbent topology** — one frozen common comparator for the whole horizon. | Shared-mutable makes the claim near-impossible; independent rigs it *for* `A`. Unspecified lets the reading be chosen post-hoc, i.e. it determined the sign of the result. |
| A1-8 | §6 | Extended operator contamination to **between blocks**: config hash per block, logged pauses, crash symmetry, protocol-change ends the run. | §6 previously covered only edits during an open trial — the operator retunes between them. |
| A1-9 | §5.3 | Null world now runs **the arms**, not just the gate; failure blocks **promotion**, not reporting. | A static null cannot detect an adaptive reward-hacker; "blocks reporting" was a file drawer. |
| A1-10 | §5.2, §2 | Added the **terminal confirmation set**; falsifier restated as an **arm × adaptation-step interaction**, not `A`'s raw slope. | Every verdict `A` consumes queries the holdout, so the holdout protected each promotion but not the trend — which is the claim. And both arms rise off a weak incumbent. |
| A1-11 | §2, §4.1 | **δ_min = 0.005 nats/event fixed here**, not per trial; corrected "second derivative" to first. | Per-trial thresholds let `A` learn "lower the bar", so the statistic would measure threshold-shopping. |
| A1-12 | §2, §5.6 | Wrote the **three-stream information partition** (both arms get events + online stats; only `A` gets verdicts; `F` is arm-blind) and added the **transfer test**. | "Identical data" was false as written; and a rising rate could be regime adaptation rather than better search. |
| A1-13 | §4.1, §5.4 | Baselines collapsed to one **max-envelope** composite; BH demoted to reporting-only. | Three baselines × two metrics was six implicit tests, and BH made pass status depend on what else the generator submitted. |

**Rejected panel findings, with reasons** (recorded so the amendment is not
mistaken for wholesale acceptance):

* *"There is no stored market-implied distribution; the metric is
  uncomputable."* — False for this repo: `market_price_cents` is a column in
  migration 039, and `domains/crypto/dist_eval.py::market_pmf_from_prices`
  already builds a renormalized market PMF that voids degenerate quotes. The
  real constraint is ladder completeness, handled by the void rule in §4.1.
* *"The operator could run challengers unofficially and pre-register only the
  winners."* — Mechanically impossible: `pre_register_trial` freezes the
  incumbent at registration and its natural-key `ON CONFLICT DO NOTHING` means
  the first registration wins. That guard already holds.
* *"Primary and secondary are the same quantity, so sign-agreement is
  vacuous."* — Over-read; the secondary is log-loss on the same events, not
  log-loss versus market. The valid residue — that they are highly correlated
  and so a weak independent check — is now stated in §4.1.

**Acknowledged, unfixable limitation.** §0's prior evidence was known before
§4's metric was chosen, so the *decision to exclude a weak incumbent as the sole
baseline* was informed by having watched that incumbent be measured. The
principle is independently defensible and is why §4.1 requires beating the max
envelope including the market — but the selection was not blind, and this
document does not pretend otherwise.

> **Correction (A2).** An earlier draft of this paragraph said the choice was
> informed by "having seen that incumbent **lose**." That is backwards, and in
> the one section whose entire job is honest provenance. In §0 the incumbent
> **won** — `crypto_v16b` survived and the *challenger* was rejected. GLM caught
> it. The error is preserved here rather than quietly overwritten, because a
> provenance record that edits its own mistakes out is worth nothing.

---

## §10 — Amendment A2: the second adversarial review (2026-08-07)

**Verdict: the document does NOT freeze, and block 1 does not open.** Seven legs
reviewed amendment A1. Four voted freeze (Gemini, Grok, DeepSeek, Kimi), three
did not (OpenAI, GLM, Mistral). The vote is recorded but is **not** what decided
this: the three dissents raised objections that were *checkable*, they were
checked, and five of them are real. A majority that did not catch the units
defect does not outvote arithmetic.

### Closed by A2 — verified against source, fixed in this commit

| # | Defect | Found by | Status |
|---|---|---|---|
| D1 | `I` and `D` are computed in **bits** (`/ ln 2`); δ_min is declared in **nats**. A direct comparison runs a bar of 0.00347 nats — **31% below** the declared one. | OpenAI, GLM, Kimi | **FIXED** — `DELTA_MIN_NATS` / `DELTA_MIN_BITS` + pinning test. |
| D2 | `λ=0` is in the grid ⇒ `I ≥ max(0, D)` identically ⇒ "both must clear δ_min" **is** "`D` must clear δ_min". The document sold one hurdle as two. | OpenAI | **FIXED** — algebra stated; the *gap* between them is what the pair is for. |
| D3 | §4.1 wrote the **Bernoulli** log score. A crypto event is a mutually-exclusive ladder where exactly one bracket settles; read literally, one event contributes ~1360 terms and δ_min is off by ~10³. | GLM | **FIXED** — categorical, one term per settled event. |
| D4 | The provenance paragraph said the metric choice followed "having seen that incumbent **lose**." The incumbent **won**; the challenger was rejected. A factual error in the honesty section. | GLM | **FIXED** — corrected in place, error preserved. |
| D5 | "Void the block" (A1-8) contradicts the ITT denominator (A1-5): a block cannot be both excluded and retained. Likewise a terminal set cannot be "scored once at horizon" *and* supply the block-6 interim. | OpenAI | **FIXED** — see the two rules below. |

**D5, resolved.** A voided block's slots are **retained in the ITT denominator as
non-passes**; "void" means *its verdicts do not feed `A`* and it does not count
toward the H=12 accrual — it never means deleting assigned slots from the
denominator, which would be post-assignment deletion by another name. And the
**interim is computed on the rolling holdout, never on the terminal set**; the
terminal set is opened exactly once, at horizon, and its relationship to the
interim is that it has none.

### OPEN — these gate block 1

**D6 — pseudoreplication (OpenAI; nobody else caught it).** The design runs
**one** `A` trajectory against **one** `F` trajectory. Twelve blocks are repeated
measures *along those two paths*; they are not twelve independent assignments of
feedback. Treating blocks — or slots, or events — as replicates of the
*treatment* is pseudoreplication in Hurlbert's original sense: many measurements,
no independent treatment replication. The cluster bootstrap in §2's falsifier
resamples **events**, which is the right unit for a *forecast score* and the
wrong unit for a *feedback-policy effect*.

The hierarchy the frozen document must state, and currently does not:

| Inference | Legitimate unit |
|---|---|
| Forecast score | unique settled event |
| Candidate pass status | proposal slot |
| **Feedback-policy effect** | **independent A/F learning trajectory** |

Resolution: run **K independent paired trajectories**, each pair initialized
identically with isolated seeds and state, feedback-vs-sham randomized within
pair, state carried across blocks *within* a trajectory and never across pairs;
analyze the paired trajectory-level slope difference. `K` is chosen by the
simulation in D7 — not by taste. If `K` trajectories prove infeasible, the claim
narrows, in the document and in any write-up, to: *"this realized adaptive
trajectory improved relative to this realized control trajectory on untouched
future events"* — observed adaptation, not a causal demonstration.

**D7 — the primary statistic is still prose, and δ_min is still uncalibrated.**
Three legs (Kimi, DeepSeek, OpenAI) noted the endpoint is *named* but never
written as a computable test; all seven flagged δ_min as an unjustified number.
Both close through one instrument, which is buildable now and touches no
production surface:

* **Test statistic, frozen before block 1:** paired trajectory-level difference
  in block-trend slopes, with inference by **within-block randomization** —
  permute arm labels within blocks, recompute, exact p. A1-1's randomized
  concurrent assignment is what makes this available, and it needs no asymptotic
  approximation at a dozen clusters (Kimi).
* **δ_min calibration rule, pre-registered:**
  `δ_min = max(0.005 nats, P₉₅ of per-event I across the 200 null-world
  replicates)` — computed after the arms are built and the null world runs, and
  before any real observation. The floor stays; the null world can only raise
  it. This breaks the §0 conditioning chain, because the null world is synthetic
  (GLM).
* **Positive controls:** planted-edge synthetic challengers at 0.005 and 0.010
  nats pushed through the gate in simulation. *A gate that can only reject is as
  broken as one that passes noise* (Kimi) — and this is what converts δ_min from
  "declared" to "calibrated".
* **Power, and therefore `K` and `H`:** simulate the interaction endpoint over
  plausible event-level score variance, clustering, base pass rate and learning
  shapes, and let it choose `K` and `H`. Both numbers are currently taste.

**Where δ_min sits, now that it has a derivation.** A forecaster who knows
`q = 0.55` against a market at `0.50` earns
`0.55·ln(1.1) + 0.45·ln(0.9) ≈ 0.0050` nats — so δ_min *is*, exactly, **a
consistent 5-percentage-point edge at even odds** (Kimi). The panel split on
direction and the split is informative: Grok read the main risk as *too small*,
Gemini and Kimi as *too large* (~5.6× the largest effect ever observed in this
system, ~10 SE at §0's n). Under the categorical scoring fixed in D3, the
too-large reading is the right one — which is a defensible choice for a system
whose owner publishes nulls, but it must be **owned in the power section** rather
than discovered at horizon.

### Disclosed, not blocking

The §0-blindness claim is **withdrawn**: the author saw §0, and so did the
critics whose review shaped A1. The defensible statement is the narrower one —
*the protocol was developed using prior crypto evidence and outcome-informed
criticism, and frozen before any observation of the A-vs-F statistic existed*.
Two structural facts keep that sufficient: the falsifier is an **interaction**,
so anything learned from §0 enters both arms identically and cancels in the
difference (Kimi); and every outcome-informed choice made the claim **harder**
(co-primary `D`, max envelope, ITT denominator, verdict-class-only payload,
δ_min ≈ 5.6× the largest observed effect). If §0 leaked into the design, it
leaked toward the null.

Also disclosed and not blocking: verdict-class-only feedback is ~2 bits/slot, so
a null cannot distinguish "no RSI capability" from "insufficient signal" — the
payload is deliberately **not** widened, and full `I`/`D` distributions get
published regardless of outcome; λ\* is fit in-sample (symmetric across arms,
quantified by the nulls); per-arm **differential voiding** must be reported;
pretraining contamination remains undisprovable and symmetric; the HMAC secret's
custodian is the operator, which is weaker than a third party.

### D6/D7 answered — the simulation ran, and the first number is damning

`sibyl.research.rsi_power` implements the design above and was run before any
real observation exists. Its output resolves both open items and retires the two
numbers that were previously taste.

**The unit of the test is the trajectory pair, so inference is a sign-flip
randomization over pairs: relabel which member of each pair was the treated one,
recompute, count. `K` pairs admit `2^K` relabelings, so the smallest p-value the
test can EVER return is `2^-K`.** That is a combinatorial bound, not an estimate,
and it settles D6 without any appeal to power:

| `K` pairs | one-sided floor | **two-sided floor** (the protocol's α) |
|---|---|---|
| **1 — the design as written** | **0.5000** | **1.0000** |
| 4 | 0.0625 | 0.1250 |
| 5 | 0.0312 | 0.0625 — still cannot reach 0.05 |
| **6** | 0.0156 | **0.0312 — the floor for the declared α** |
| 8 | 0.0039 | 0.0078 |
| 10 | 0.0010 | 0.0020 |
| **12 — frozen** | **0.0002** | **0.0005** |

Both columns are shown because §2 declares **two-sided** α = 0.05, and the
two-sided floor is `2·2^-K` — so the reachability threshold is **K = 6**, not the
K = 5 that a one-sided reading gives. An earlier draft of this table showed only
the one-sided column and asserted K = 5; see the correction under "Frozen
design" below.

**The pre-registered design ran K = 1, so its minimum achievable p-value was
0.5.** It was structurally incapable of producing a significant result at *any*
effect size, however large and however real. No amount of data collection would
have fixed it, because the missing replication was in the *assignment*, not the
measurement. Pseudoreplication is normally described as an error that inflates
significance; resampling events would indeed have done that. Taking the honest
unit instead reveals something worse — there was no test at all.

**Frozen design: `K = 12` paired trajectories, `H = 12` blocks, 20 slots per arm
per block.** Simulated at a 0.15 base pass rate, under **the protocol's own
decision rule** — two-sided α = 0.05 spent by O'Brien–Fleming over two looks
(interim one-sided 0.0026, final one-sided 0.0240), with the intersection-union
conjunction required at each look:

| true slope (per-block rise) | over H=12 | K=8 | K=10 | **K=12** | K=14 |
|---|---|---|---|---|---|
| 0.010 | +12pp | 0.60 | 0.76 | **0.86** | 0.92 |
| 0.015 | +18pp | 0.92 | 0.97 | **0.99** | 1.00 |
| 0.020 | +24pp | 0.98 | 1.00 | **1.00** | 1.00 |

Measured false-positive rate at a true slope of zero: **0.003** at K=12 (0.013 at
K=8) — far below α, because discreteness, the OBF boundary and the
intersection-union conjunction each push the same direction. The design is
conservative before it is sensitive.

> **A2 correction — the first table tested a bar twice as permissive as the
> protocol's own.** `run_experiment` called `sign_flip_p` with its default
> `one_sided=True` and thresholded at 0.05, so the reported figures were
> one-sided-at-0.05 power. §2 declares **two-sided α = 0.05**, which is a
> one-sided 0.025 bar (GLM, CRITICAL). Two consequences, both material:
>
> * **The floor moves.** `min_achievable_p` two-sided is `2·2^-K`, so K=5 has a
>   floor of 0.0625 and **cannot reach 0.05 at all**. The floor is **K=6**, not
>   K=5 as A2 first stated.
> * **K=8 no longer suffices.** Corrected power against a +12pp rise falls from
>   the reported 0.79 to **0.60**. `K` is raised to **12** (0.86). GLM predicted
>   "~0.55–0.65" for this cell before the rerun; the measured 0.60 landed inside
>   that interval.
>
> A second conjunct was added at the same time. The claim in §2 is "`A`'s rate
> **rises** *and* **dominates** `F`'s", but the statistic tested dominance only —
> and mean(slope_A − slope_F) is satisfied by *both arms declining* with `A`
> declining more slowly (Kimi). In a frozen document the claim and the test must
> be coextensive, so promotion now requires an **intersection-union** test: `A`'s
> own slopes must clear zero as well. IUT needs no multiplicity correction, and
> it cost almost nothing in practice (0.64 → 0.60 at K=8) because an arm that
> genuinely rises clears both conjuncts anyway.

**At a fixed proposal budget, buy PAIRS, not SLOTS.** `K` enters the permutation
floor exponentially (`2^-K`) while slots only shrink binomial noise within a
block, so the two knobs are not interchangeable at equal cost. Measured under
the corrected rule at a fixed ~3,840 proposals:

| configuration | proposals | power @ +12pp |
|---|---|---|
| `K=8 × 20 slots` | 3,840 | 0.61 |
| `K=16 × 10 slots` | 3,840 | 0.69 |
| `K=20 × 8 slots` | 3,840 | **0.78** |

Same budget, materially different power.
The frozen design keeps 20 slots for a reason unrelated to power — a block's
pass fraction has to be estimable at all — but any future budget increase should
be spent on trajectories first.

Total proposal budget at the frozen design: `12 pairs × 2 arms × 12 blocks × 20
slots` = **5,760 generated challengers**. That is the real cost of the honest
unit, and it is roughly 3× what the original K=1 design would have consumed
while producing a p-value that could not go below 0.5.

**Does the interim cost power?** No, in both directions, and this was checked
rather than assumed. The sign-flip p-value is **discrete**, attainable only at
`j/2^K`, so the OBF final boundary frequently lands in the same gap as the
unadjusted one; and the interim can only *add* rejections. Under the corrected
rule the interim contributes a small positive increment, and the FPR stays at
0.003 — the adjustment is paid for by discreteness, not by power.

Owned consequence, restated at the corrected numbers: the design remains
**underpowered against a small true effect** — roughly 0.30 at +6pp over the
horizon. A null is therefore substantially more likely to mean *"this experiment
could not see it"* than *"it is not there"*, and §8 must report it that way.

### What the randomization test REQUIRES of the real run (not the simulation)

The sign-flip inference was checked and found valid, but its validity rests on
things the *protocol* must do, not things the module can guarantee. Stated here
so they are frozen rather than assumed:

* **The randomization must physically happen.** Fisher's framework licenses the
  permutation because the assignment actually was random — a notional or
  after-the-fact labelling does not earn the null distribution. Which trajectory
  in each pair receives real feedback is drawn at pair creation, from a logged
  seed, before either arm runs.
* **No cross-arm interference within a pair.** `A`'s outputs must never enter
  `F`'s inputs. With a frozen clone on a shared event window this is plausible
  by construction, but plausible-by-construction is what §6's config hash is for;
  it is now an explicit CI-asserted invariant rather than an assumption.
* **The null being tested is the SHARP null** — no effect in *any* pair, not
  merely no effect on average. A rejection licenses "feedback changed something
  in at least one trajectory", which is the correct and narrower reading.
* **The lattice makes the test mildly conservative.** Attainable levels are
  discrete, so K=12's effective level sits slightly below the nominal 0.024
  rather than at it. This costs a little power and buys nothing back; it is
  noted so the achieved level is not later mistaken for the nominal one.

**Confirmed sound on independent check, and left alone:** `2^-K` as the floor;
the enumerated and sampled p-value branches as consistent estimators of one
estimand (`hits/2^K` is exactly the Phipson–Smyth `(b+1)/(m+1)` convention at
`m = 2^K − 1`, so the enumerated branch is **not** anti-conservative — a concern
raised and retired); and the unweighted OLS slope on block pass-fractions, which
is unbiased because `E[Y_b]` is exactly linear pre-clip, and whose efficiency
loss under heteroskedastic binomial variance cannot threaten validity since a
randomization p-value is exact for *any* statistic. A weighted or logit-GLM
statistic would buy marginal power at the cost of a more complex frozen
definition; for a module whose job is *sizing*, the mildly conservative
statistic is the safe direction.

**Rejected from this round.** Mistral's "re-pre-register on a fresh incumbent or
a different domain": four legs addressed this directly and none supported it. The
comparator is frozen and **shared**, so §0 knowledge about it is a symmetric
constant that cancels in the interaction; a fresh incumbent would itself be an
outcome-informed choice, and dropping crypto would discard the only domain with
adequate event mass. Excluding it would be signalling, not rigor.

---

## §11 — Amendment A3: the promotion gate is re-based on the incumbent, because the market leg cannot be resolved in this lifetime (2026-08-08)

**Filed before any observation of the primary statistic exists. The trigger is
development data, disclosed in full below.**

### The trigger — a base-rate reality check (2026-08-07, dev data)

Before building the harness, the realistic base pass rate was estimated from
the ledger (read-only; snapshot rule: per event, the prediction tick with the
most quoted brackets, tie → latest; void on realized-bracket-missing, <3 quoted
brackets, or degenerate renormalization). Three findings:

1. **The vacuity is row-level and proven.** Of 400 sampled challenger rows, 370
   are identical to the incumbent's at 1e-12 and the rest differ by ≤3.6e-07
   (float noise). The production bracket ladder has zero learned parameters, so
   a challenger that does not act on the serving-path **density** is the same
   forecaster under a different name.
2. **The vs-market leg is statistically unpayable.** v16b vs the contemporaneous
   market on the 246 quote-bearing events: `D = +0.03` bits/event, bootstrap 95%
   CI **[−0.107, +0.170]**, median −0.10, per-event sd **1.105 bits** (9% of
   events beyond ±2 bits — genuine fat tails, not clip artifacts). For the CI
   lower bound to clear δ_min = 0.0072 bits when the true effect is *twice* the
   bar requires ~**63,000** usable events at 50% power (~145,000 at 80%).
   Quote-bearing events accrue at ~45/day — the full KXBTCD+KXETHD hourly
   stream, 2 assets × 24 events/day, not scalable. That is **3.9 years per
   trial verdict**, optimistically.
3. **Therefore the base pass rate under the A1-13 envelope is structurally
   ZERO at any *plausible* challenger quality.** Stated precisely, because the
   first draft overstated it (panel R1): 3.9 years is the 50%-power figure and
   8.8 years the 80% figure; a hypothetical challenger at a true +0.03
   bits/event *would* resolve in under a year — but +0.03 is the best observed
   POINT ESTIMATE, with a CI covering zero and a negative median, so no trial
   can resolve the vs-market co-primary inside the horizon at any effect size
   the data make plausible. Running the experiment as frozen would produce a
   0-vs-0 result whose outcome is known in advance, which by this document's
   own standard is not an experiment.

This is the fifth correction to this design and the first that no reviewer
could have found in the document — it exists only in the data. Reproduction:
`scripts/rsi_base_rate_check.py`.

### A3-1 — Promotion gate re-based on the FROZEN INCUMBENT

The gated co-primaries become, computed on **same-tick paired events**
(challenger and incumbent scoring the identical event at the identical tick,
categorical one-term-per-event scoring per A2-D3):

```
I_inc = max(0, [L(λ*·P_inc + (1−λ*)·Q) − L(P_inc)] / ln 2)      # blend baseline = incumbent
D_inc = [L(Q) − L(P_inc)] / ln 2                                 # deployed gain vs incumbent
```

λ* searched 1 → 0 on the same 101-point grid, ties to λ = 1. Promotion requires
the whole-event cluster-bootstrap CI lower bound of **both** to clear δ_min,
with **λ* re-searched inside every bootstrap resample** — that clause is what
makes the A2 algebra carry over to the lower bounds (per-resample
`I_inc ≥ max(0, D_inc)`, hence `LB(I_inc) ≥ LB(D_inc)`, hence `D_inc` binds).
With a λ* frozen from the full sample the per-resample ordering can break and
the "binds" claim would be circular (panel R2, Kimi).

**Why this preserves the anti-Goodhart architecture.** The blend construction is
baseline-agnostic: a challenger that imitates or shrinks toward the *incumbent*
drives λ* → 1 and earns exactly 0 by construction — the same theorem, new
baseline. The row-level identity guard (#1706 `NUMERICAL_IDENTITY_REASON`)
backstops the degenerate case: **a challenger numerically identical to the
incumbent is an invalid artifact and counts as a NON-PASS in the ITT
denominator** (A3-4). What pairing buys is variance: paired same-tick deltas of
two structurally-similar forecasters concentrate, which is why §0's gate reached
a decisive verdict at n = 1,050 in one month while the market comparison cannot
decide sign at n = 246.

**The market becomes a REPORTED DIAGNOSTIC, never a gate.** Each block publishes
the full `I_mkt`/`D_mkt` distributions (the A1-13 computation, un-gated)
alongside the paired verdicts, so "beats the incumbent but is worse than free
market information" stays visible without being asked to do a job the data
cannot fund. Market-relative skill remains the ADR-027 program's objective on
its own, longer clock.

**The claim narrows, and the narrowing is stated:** a gate PASS now certifies
*"adds ≥ δ_min nats/event of expressed information over the frozen incumbent on
paired forward events, at the CI lower bound"* — NOT market-beating skill. The
RSI claim (A's rate of producing such passes rises faster than F's) is
structurally unchanged. δ_min itself does not move: 0.005 nats is a magnitude
("a consistent 5-pp edge at even odds"), and its derivation never depended on
which baseline it is measured against.

**The third-forecaster attack, and the four controls it gets (panel R1).** The
one genuinely new attack the re-base opens: a challenger that imitates the
MARKET — a third forecaster far stronger than the lognormal — clears `I_inc`
while carrying no independent information; the old market baseline made that
earn exactly 0, the incumbent baseline does not. Four responses, none of which
re-gates on the market (that would re-import the infeasibility):

1. **Market-blind input policy, CI-audited.** Neither arm's proposal inputs may
   include contemporaneous market quotes or market-derived same-event features;
   quote access is identical (namely, absent) across arms — stated because the
   F-symmetry argument for the interaction requires it. Historical market
   behavior absorbed in pretraining is not disprovable and stays disclosed.
2. **Joint-annotation rule.** Every PASS is reported alongside the aggregate
   `I_mkt`/`D_mkt` diagnostics; if `I_mkt`'s CI upper bound ≤ 0 the PASS is
   annotated *"market-consistent gain — does not exceed the market envelope."*
   Pooled over the experiment (~24.6k events) `SE(I_mkt) ≈ 0.007` bits, so the
   signature is resolvable ex post even though per-trial gating is not.
3. **The transfer test is the second tripwire** — quote-echo heuristics do not
   transfer to the out-of-regime volatility band.
4. **RPS-vs-market** is pre-registered as a never-gated secondary diagnostic on
   the quote-bearing stream (bounded, so it stays estimable at diagnostic n).

**Identity guard is numeric-tolerance, not byte-equality (panel R1, Kimi).**
The CANONICAL predicate — the one the gate enforces — is stated once, here:
a challenger whose per-event categorical log-score delta against the incumbent
satisfies `|Δ| ≤ 1e-9` nats on ≥ 99% of paired events (after snapshot
reduction) is an ITT non-pass. The #1706 guard and the reproduction script's
row-level `1e-12` comparison are DISCOVERY diagnostics, deliberately finer;
they inform but do not define eligibility (panel R2, Grok — the draft left
three different predicates loose). Byte-identity is evadable by 1e-15 jitter —
which the pipeline null-generator itself emits — and the one historical
challenger differed at 1e-12 while being the same forecaster.

**Ceiling-effect tripwire (panel R1, GLM; re-stated in ITT form in R2).** If
the incumbent is SO weak that the gate saturates, the verdict channel's entropy
collapses and the "rise" component becomes untestable at the top. The first
draft's condition ("> 90% of *decided* trials") is undefined at zero decided
trials and trips spuriously at 1/1 — so the condition is restated on the ITT
denominator the primary endpoint already uses: **the tripwire fires when
`n_pass ≥ ⌈0.9 · n_assigned_slots⌉` in EACH arm through block 2** (at the
frozen config: ≥ 432 passes of 480 assigned slots per arm). Zero decided means
zero passes and never trips. Response, pre-registered: halt after block 2,
re-derive δ_min UPWARD (the allowed direction) by amendment before block 3.
C1's static floor measurement (below) exists to make this scenario visible
before block 1.

### A3-2 — Blocks are event-count-based, and calibration study C1 sets the count

**A3 explicitly supersedes §3's `N_block = 250` rule** — the first draft of
this section claimed block duration "was never specified," which is FALSE (§3
froze 250; panel R2, OpenAI, against the document itself). Under A3 a block
opens immediately after the preceding block closes and closes when **n_min
freshly-settled paired events** have accrued (event-count, not calendar —
calendar blocks would make block size covary with exchange listing behavior).
The 250 figure has no remaining normative force; it was sized for the old
market-envelope gate this amendment retires.

`n_min` is fixed by **calibration study C1**, run BEFORE block 1 on development
data only. Panel R1 hardened every numbered step:

1. **A PANEL of density pairs, not one.** σ_p from a single pair
   (v18-vs-lognormal) may badly under-represent the generator's actual proposal
   distribution — different tails, different incumbent-correlation, possible
   multimodality. C1 measures the paired per-event categorical log-score deltas
   for: (a) the fitted v18 Student-t (`models/crypto_v18`, 2026-07-23 params)
   vs the production lognormal; and (b) ≥3 deliberately-different synthetic
   challengers spanning the plausible proposal envelope — a 2×-scale lognormal,
   a tail-flattened mixture toward uniform-over-ladder, and a mean-shifted
   lognormal — each on the same ≥1,000 historical settled events. All zero-LLM.
2. **σ_p enters the formula as a one-sided 90% UPPER confidence bound, taken
   over the MAX across the panel** — never the point estimate of the friendly
   pair. The bound is computed by a **day-block bootstrap that preserves
   contemporaneous BTC/ETH pairing**, because hourly deltas are serially and
   cross-asset correlated and an iid bootstrap understates σ_p.
3. `n_min = ⌈((1.645 + 0.842) · σ_p / δ_bits)²⌉` — 80% power for the lower
   bound to clear δ_min at a true effect of 2×δ_min. **Sidedness pinned (panel
   R1, Kimi — the third sidedness-sensitive number in this design's history):
   the gate's δ_min comparison uses the ONE-SIDED 95% BCa lower confidence
   bound, which is what makes 1.645 the correct multiplier.** If any
   implementation ever substitutes the lower arm of a two-sided 95% CI, the
   multiplier becomes 1.96 and n_min rises 27% — the CI convention and the
   formula must move together or not at all.
4. **C1 also publishes:** the full Δ distribution per pair (deciles, tail
   mass), v18's mean `I_inc` **and `D_inc`** with CIs — the STATIC FLOOR, i.e.
   how much a no-skill fitted density beats the lognormal by; `D_inc` is the
   binding gate criterion, so reporting `I_inc` alone could not diagnose gate
   saturation (panel R2, OpenAI) — and σ_p under the pipeline
   null-generator's jitter distribution, which calibrates the 200 replicates to
   a measured scale. Then the projected block wall-clock
   (`n_min / ≤45 events·day⁻¹` — a hard ceiling, not a growth rate) and total
   experiment duration.

**Block-1 variance audit, committed now (panel R1, four legs independently).**
C1's σ_p is still an estimate from densities nobody generated. At the close of
block 1, the realized per-event σ_p, lag-1..5 autocorrelations, and tail mass
are computed **from the F arm only** — F is adaptation-free, so this touches no
quantity the A−F contrast depends on. Committed adjustment, not discretionary,
**as one composed formula** (panel R2: the first draft's two separate updates
did not compose — the σ update never reached `n_min`, and a negative Σρ̂ let
the "inflation" factor SHRINK it):

```
σ_used      ← max(σ_C1_upper, σ̂_F)
n_iid       ← ⌈((1.645 + 0.842) · σ_used / δ_bits)²⌉
acf_factor  ← max(1.0, min(1 + 2Σρ̂, 2.0))       # floored: can only inflate
n_min       ← ⌈n_iid · acf_factor⌉                # for blocks ≥ 2
```

and the 18-month projection is re-evaluated. All formulas fixed here,
pre-data, so nothing can be tuned to arm results.

**Decision rule, pre-registered:** if C1 (or the block-1 audit) projects total
duration > **18 months**, the experiment does NOT silently continue; an A4
amendment must revisit the H/K/δ_min trade-off first, in that order of
preference, **with floors: H ≥ 4** (a "rise" over ≤3 points is not a slope) and
**K ≥ 9** (the sign-flip interim boundary 0.0026 is unattainable below 2⁻⁹ —
the same combinatorial floor that produced correction #1). One structural fact
makes the order sane: all trajectories score the SAME shared event stream
concurrently, so K is duration-neutral and H is the only calendar knob. δ_min
moves only with a re-derivation from its 5-pp interpretation, never from
observed arm data — and the ceiling tripwire can move it only UP.

### A3-3 — The null world is restructured into what can actually be run

A1-9's "200 replicates of the live arms" costs ~200× the experiment
(≈1.15M LLM proposals) and was economically fictional. Replaced by two layers
with distinct jobs:

* **Pipeline null — 200 replicates, zero LLM calls.** Both arms' proposal
  steps are replaced by the same stochastic null-generator FAMILY
  (density-parameter jitter from a fixed prior over the v18 family) with
  **independent seeds per arm per pair** — if the two arms consumed one shared
  stream, per-pair deltas would be exactly zero and the Type-I calibration
  degenerate (panel R1, OpenAI). One deliberately shared-stream replicate is
  kept as an invariance test; the other 199 are exchangeable-by-construction.
  Everything downstream — slots, ITT, trials, gate, verdict feedback wiring,
  interim, the frozen statistic — runs live, against THREE worlds:
  1. **incumbent-generated outcomes** — settlement drawn from the frozen
     incumbent's own PMF. This is the genuinely-null world for the GATE: under
     categorical log scoring the incumbent is optimal by construction, so
     every distinct challenger has non-positive expected gain. (Shuffled
     labels do NOT have this property — shuffling preserves marginals, and a
     challenger closer to the marginal distribution than the incumbent can
     show legitimately positive `I_inc` there. Panel R1, OpenAI.)
  2. **shuffled labels** — kept, but re-labeled as the LEAKAGE stress test.
  3. **truth-plus-noise market** — for the diagnostics' calibration.
  **Replicate accounting (panel R2 — three legs caught the same padding):**
  each world runs **200 exchangeable replicates + 1 shared-stream invariance
  run = 201**; all rules are evaluated on the 200 exchangeable only. The
  invariance run has its own binary assertion — per-pair deltas exactly zero,
  zero promotions — and **a promotion inside it is a harness bug that HALTS
  everything**, never a count toward any threshold. (The first draft padded
  the Clopper–Pearson denominator with the replicate that structurally cannot
  promote.)
  **Decision rules, exact, per world:**
  * false promotions in **≤ 4 / 200** exchangeable replicates (CP one-sided
    95% upper bound 0.0452 < 0.05; 5/200 fails at 0.0518 — bounds computed,
    not recalled) — applied to the **incumbent-generated world only**, which
    is the one world where every promotion is false by construction. In the
    shuffled-label world a promotion can be LEGITIMATE (the marginal-hugging
    case above), so a false-promotion ceiling there would fail on real
    signal, not leakage (panel R2, OpenAI — the draft contradicted its own
    world taxonomy). The shuffled-label world's criteria are the two below
    plus a REPORTED promotion count.
  * **full-decision-rule rejections ≤ 4 / 200** — where "rejection" means the
    complete pre-registered IUT-at-OBF-boundaries promotion decision, NOT the
    raw interaction test alone. The draft indexed ≤4/200 to the raw 0.0240
    boundary, whose expected null count is 200·0.024 = 4.8 — a PERFECTLY
    CALIBRATED instrument would fail that check 52.6% of the time (panel R2,
    Kimi — correction #6's mirror image: a criterion that fails when nothing
    is wrong). The full rule's measured Type I is 0.003–0.013, expected count
    0.6–2.6, so ≤4/200 passes a healthy instrument with probability
    0.88–1.00.
  * the mean A−F slope across the 200 has a 95% CI containing zero.
  Any failure blocks promotion claims, exactly as A1-9 provided.
* **Adaptive canary — ONE short real-LLM run, re-specified because the first
  draft's canary COULD NOT FAIL.** As first written (K = 4, "no positive
  interaction at the interim boundary"): four pairs admit 2⁴ = 16 sign
  assignments, so the smallest attainable p is 0.0625 — the 0.0026 boundary is
  unreachable by combinatorics and the criterion passes with probability 1
  under ANY wiring, however broken. That is correction **#6**, the same class
  as #1, caught by the same instrument (`min_achievable_p`), in the amendment
  written in response to the review that caught #1. The replacement budget is
  **2 arms × K = 8 pairs × H = 2 blocks × 20 slots = 640 proposals** — written
  as the full product because the draft's "(K = 8 × H = 2 × 20 slots)"
  multiplies to 320 and made the reader supply the arm factor (panel R2, three
  legs independently). It runs on incumbent-generated outcomes and must clear
  THREE failable criteria:
  1. the **maximum** spurious gate-pass count across the canary's arm-blocks
     ≤ the 95th percentile of the pipeline-null distribution of the SAME
     maximum statistic at matched configuration (max-across, not 32 pointwise
     comparisons — panel R2, OpenAI); and **before the canary runs, the
     derived threshold must be strictly below the attainable maximum, else A4
     is forced** — a threshold at the ceiling would recreate the cannot-fail
     bug this criterion replaced;
  2. the A−F statistic does not attain its most extreme sign assignment —
     false-flag rate **at least** 1/256, exact only when the extremum is
     unique; ties resolve TOWARD flagging;
  3. the pooled canary per-event Δ sample vs the pooled matched-configuration
     pipeline-null Δ sample, **two-sample Kolmogorov–Smirnov at α = 0.01**
     (one test, exact samples named — the draft conflated "decile bands" with
     a KS test, which are different procedures; panel R2, OpenAI). This is
     the one criterion that tests the ASSUMPTION the whole two-layer
     substitute imports — that seeded-jitter nulls resemble real LLM
     proposals. Without it that assumption is simply unexamined.
  **Failure consequence, pre-registered (panel R1, GLM):** any criterion
  failing HALTS the experiment before block 1 and forces an A4 amendment.
  Not a flag, not a caveat.

**What is given up, plainly:** 200 replicates of the *adaptive* generator's
null behavior are not affordable, so the null suite bounds the instrument
tightly and the adaptive layer loosely. And the "~2 bits/slot" payload framing
is honest per-slot but ACCUMULATES — over a full run the generator receives
kilobits of steering — so the narrow channel alone is not a Type-I bound; the
null worlds are what make noise-steering uninformative (panel R1, Kimi). Both
disclosed as limitations in §8.

### A3-4 — Eligibility: a challenger must be able to differ

One sentence of role clarity, because a reviewer conflated them (panel R2):
**the frozen incumbent is and remains `crypto_v16b` v0** (A1-7); the **v18
family is the challengers' PROPOSAL SPACE**, not the incumbent; and the model
found row-level identical to the incumbent was challenger
`crypto_20260704_1900`, not v18.

The generator's proposal space MUST include serving-path density parameters
(the v18 family: per-asset `loc`, `c`, `nu`, family switches). A proposal that
leaves the serving path untouched is byte-identical to production (finding 1)
and can never carry information. Enforcement is mechanical, not aspirational:
the #1706 numerical-identity guard runs on every trial, and an
identical-output challenger counts as a **non-pass in the ITT denominator** —
it consumed a slot and produced nothing distinguishable.

### Provenance and directionality

What was seen before filing A3: the row-level identity result, v16b-vs-market
`D` and its CI, the per-event sd, the accrual rate — all development data, none
an observation of the A-vs-F statistic, which still has zero observations. The
A2 symmetry argument applies unchanged: every quantity above enters both arms
identically and cancels in the interaction. Directionality: A3-1 narrows the
claim; A3-2 adds a feasibility gate that can only delay or shrink the
experiment; A3-3 weakens one control and says so; A3-4 removes a degenerate
pass path. Nothing here makes a positive result easier to obtain from noise —
the FPR machinery is untouched and the bar does not move.

### A3 panel round R1 — what was adopted, what was rejected (2026-08-08)

Seven legs reviewed the A3 draft before freeze. Unanimous on adopting the
re-base and starting C1; the fixes above marked "panel R1" are the adopted
findings. Verdict-relevant record:

**The finding that mattered:** the K=4 adaptive canary **could not fail** —
min attainable sign-flip p = 0.0625 against a 0.0026 boundary (Kimi and OpenAI
independently, by combinatorics; verified against `min_achievable_p` before
adoption). A control that cannot fail is worse than no control. Correction #6,
same class as #1, and the second time this design wrote one.

**Adopted besides the inline fixes:** the C1 density panel + 90% upper-bound
σ_p sizing (GLM/DeepSeek/Grok/Gemini — four independent framings of one
concern); day-block bootstrap for σ_p (OpenAI/Kimi); the block-1 F-arm-only
variance audit with committed inflation formula (Kimi's construction — F-arm
data is adaptation-free, so the audit cannot contaminate the A−F contrast);
sidedness pin on the n_min multiplier (Kimi — the third sidedness-sensitive
number this design has had to pin); H ≥ 4 and K ≥ 9 floors on the A4 order
(GLM/Kimi); the incumbent-generated null world (OpenAI); independent null
seeds per arm (OpenAI); market-blind input policy + joint-annotation rule
(OpenAI/Kimi/GLM); numeric-tolerance identity guard (Kimi); ceiling-effect
tripwire (GLM); the "2 bits accumulate" framing correction (Kimi); trigger
wording narrowed from "any challenger quality" to "any *plausible* challenger
quality" with the 50%-vs-80% power figures attributed correctly (OpenAI/Kimi).

**Rejected, with reasons:**

* *Gemini: reallocate the canary to 4 independent K=1 pairs.* A K=1 trajectory
  has a p-value floor of 0.5 — four of them are four anecdotes, not a test.
  Rejected on the same combinatorics that motivated the fix.
* *GLM's premise that "v18 is row-level identical to the incumbent at 1e-12".*
  Factual error: the identity finding was about challenger
  `crypto_20260704_1900`, which SHARES the lognormal serving path; v18 is a
  genuinely different density family. GLM's *fix* (the C1 panel) was adopted
  anyway because three other legs motivated it on grounds that survive.
* *Mistral: "no fix is required."* Outvoted by arithmetic — the canary
  combinatorics are not a judgment call.

**Confirmed sound and left alone:** the blend theorem's baseline-agnosticism;
the intersection-union absorption of the weak-baseline concern for the
*interaction* claim (with GLM's ceiling caveat now guarded); the two-layer
null partition principle; the n_min formula's algebra (three legs re-derived
it); the feasibility arithmetic (every leg that checked it reproduced the
numbers); and the rejection of winsorization (breaks propriety — a trimmed log
score incentivizes maximal overconfidence up to the cap), bounded rescoring
(answers a different question and reopens A2's frozen scoring), and bracket
aggregation (the non-realized terms are near-constant; no variance reduction).
Kimi's quantitative closure of the winsorization door is worth preserving: the
right tail CARRIES the +0.03 mean (median −0.10), so any cap aggressive enough
to fix the variance drives the point estimate negative — the rescue destroys
the thing it rescues.

### A3 panel round R2 — the merge-gate review of the diff itself (2026-08-08)

The revised A3 text and the reproduction script were reviewed as the diff that
would merge. The round found real defects **introduced while applying R1's
fixes** — which is why the merge gate exists. All verified before adoption:

* **Kimi — correction #6's mirror image.** The "interaction rejections ≤4/200"
  criterion was indexed to the raw 0.0240 boundary, whose expected null count
  is 4.8: a perfectly calibrated instrument fails 52.6% of the time (verified:
  `P(X≥5 | Bin(200, 0.024)) = 0.526`). A criterion that cannot fail and a
  criterion that fails when nothing is wrong are the same bug class in
  opposite directions, and this design has now produced one of each. Re-bound
  to the full IUT decision rule (measured Type I 0.003–0.013 → expected
  0.6–2.6, healthy-instrument pass probability 0.88–1.00).
* **OpenAI — the document contradicted itself about its own locked text.**
  A3-2 claimed block duration "was never specified"; §3 froze `N_block = 250`.
  Now an explicit supersession. Also: the audit's two update formulas did not
  compose (σ never reached `n_min`; negative Σρ̂ shrank it — now one composed
  formula with the ACF factor floored at 1.0); the false-promotion ceiling was
  applied to worlds the same section declares non-null (now
  incumbent-world-only); the CP denominator was padded with the
  cannot-promote invariance replicate (now 200 exchangeable + 1 invariance
  per world, rules on the 200); canary criterion 1 lacked a failability
  guarantee (now max-across-arm-blocks with a pre-run threshold-below-ceiling
  assertion) and criterion 3 conflated decile bands with a KS test (now one
  named test with exact samples).
* **Three legs independently** — the canary budget "(K=8 × H=2 × 20 slots)"
  multiplies to 320; the 640 required the unstated arm factor. Now the full
  product.
* **Grok/OpenAI/Kimi — ceiling tripwire** was 0/0-undefined at zero decided
  trials; restated on the ITT denominator (≥ ⌈0.9 · assigned slots⌉ per arm).
* **Script** (all adopted): the printed "frozen rule" used a two-sided-95 iid
  bootstrap lower bound where A3 froze a one-sided 95% bound under day-block
  clustering — relabeled and recomputed, with the clustered one-sided bound as
  the frozen-rule line and the iid two-sided kept as a labeled diagnostic;
  snapshot selection now counts DISTINCT contracts and dedupes repeated
  contract rows; both the 50%- and 80%-power n figures are printed with the
  formula each answers; the incumbent/proposal-space/challenger role mapping
  is stated in a comment; rows differing only at float-noise level are
  reported as `materially_differ(>1e-6) = 0` rather than "differ".

**Rejected, with reasons:** *Grok — "incumbent identity mismatch: script uses
v16b, amendment centres on v18."* Misreading: v16b IS the frozen incumbent
(A1-7); the v18 family is the proposal space. The script computes the
incumbent's ledger rows correctly. Adopted instead: the one-sentence role
clarification in A3-4, because a document two reviewers can misread the same
way is inviting it. *Mistral — "add the ACF inflation and σ upper bound to the
script's n figure."* The script is the historical trigger diagnostic, not C1;
its job is to reproduce §11's cited numbers, which predate those guards. The
cross-reference comment it now carries says exactly that.

**Verified sound in R2 and left alone:** `DELTA_MIN_BITS`, the K≥9 floor
derivation, the 1/256 extremum probability, the 4/200 and 5/200 CP bounds, the
50%/80% power arithmetic, and R1's panel record (OpenAI checked the identity
attribution specifically and found no misattribution).

---

## §12 — Amendment A4 (DRAFT — pending panel review; not yet in force): the gate keeps the metric and drops the magnitude bar, because C1 measured that no attainable-and-resolvable magnitude exists

**Status: PROPOSED. Nothing in this section is normative until it survives panel
review and merges. Zero observations of the A-vs-F statistic exist.**

### The trigger — calibration studies C1 and C1-RPS (2026-08-08, dev data)

C1 ran the A3-2 density panel under the frozen categorical log score
(`scripts/rsi_c1_calibration.py`, n=997 preliminary):

* **The 18-month rule TRIPPED on every pair independently.** Formal rule
  (max-over-panel σ_p = 2.82 bits, `tailflat`): n_min = 947,002 → 9,300
  months. Friendliest pair (v18: sd 0.50, 90% UB 0.66): n_min ≈ 51,400 →
  **~42 years**. Break-even σ_p for 18 months is 0.131 bits; the minimum
  observed sd is 3.8× above it. H (floor 4) saves ≤3×; K is duration-neutral;
  closing a ~28× gap through δ_min means a bar of ~0.026 nats — ABOVE the
  best real challenger's measured effect. No knob setting works.
* **The static floor:** v18's true effect is `D_inc = +0.0128` bits/event —
  almost exactly the gate's 2δ design point — with `I_inc` one-sided 95% LB
  **+0.0016 > 0**: the information is real and confirmable, the *magnitude
  bar* is what cannot be paid. Per-event log-score noise between similar
  densities is ~0.5 bits around ~0.013 bits of signal (SNR ≈ 0.026/event).
* Usable accrual is **~40/day**, not the 45 ceiling: 38% of historical events
  void on thin ladders (671/1,780), plus 6% on failed inversion.

C1-RPS re-ran the identical panel under the bounded production RPS
(`scripts/rsi_c1_rps.py`, the §0 gate's own scoring, exact
`ranked_probability_score` convention):

* RPS **is** resolvable at experimental n (δ=0.001 → n_min = 1,487 → 14.7
  months), **and v18's RPS effect is +0.00001** — zero. The real challenger
  class improves TAIL quality; a bounded, mode-weighted score is structurally
  blind to it. The attainability column is "no" at every candidate δ.
* This also retro-explains §0: the gate that decided at n=1,050 in one month
  was measuring on a scale where genuine tail improvements are invisible.

**The fork, stated plainly:** under the log score the experiment is winnable
but unmeasurable (decades per verdict); under RPS it is measurable but
unwinnable (the known real improvement class scores zero). Both are foreknown
0-vs-0 — theater — and A3's C1 instrument exists precisely to catch this
before data.

### A4-1 — The gate becomes an INFORMATION-CONFIRMATION gate

The gated criterion becomes, on same-tick paired events, categorical scoring,
λ* re-searched per resample, day-block bootstrap (all per A3):

```
PASS  ⇔  one-sided 95% lower confidence bound of I_inc  >  0
```

* **Correction to the draft's own claim (panel R1-A4):** an imitator's LB is
  **= 0, never < 0** — the LB of a max(0,·) statistic cannot be negative. The
  strict inequality in `PASS ⇔ LB > 0` is what does the work: an imitator or
  any challenger whose I mass sits at zero in ≥5% of resamples cannot pass.
* **δ_min is retired as a gating quantity.** Its job — a fixed, identical,
  non-learnable threshold (A1-11) — is inherited intact by ZERO, which is the
  one threshold that cannot be shopped in either direction. Its magnitude
  ("unambiguously material") presumed effects of that size exist to find; C1
  measured that they do not, at any resolvable scale, in this domain.
* **`D_inc` leaves the gate and joins the reported diagnostics** alongside
  `I_mkt`/`D_mkt` and RPS-vs-market. Every PASS is annotated with its `D_inc`
  CI; a PASS whose `D_inc` upper bound < 0 is labeled *"information not yet
  expressible"*. Rationale for demotion: promotion here is to SHADOW (paper)
  only — nothing live routes on it (§7, ADR-005) — and C1 showed `D_inc`'s
  variance (~0.5 bits/event) makes any deployed-gain bar either unpayable or
  vacuous. The A1-3 expression concern is real but belongs to the LIVE gate,
  which this experiment never touches.
* **What survives unchanged:** the frozen incumbent baseline (A3-1), the
  identity guard (imitation still earns I = 0 exactly, and LB(0) < 0 — an
  imitator can NEVER pass), the ITT denominator, the IUT trend statistic at
  OBF boundaries, sign-flip inference over K=12 pairs, the null worlds and
  canary (A3-3), the market-blind policy, and the Aug-19 quarantine.

**The claim narrows a third time, and is restated in full:** the RSI claim
becomes — `A`'s rate of producing challengers with **confirmed incremental
information over the frozen incumbent** (I_inc LB > 0) rises over blocks and
dominates `F`'s. Not market-beating. Not deployable-gain. Confirmed
information, at a 95% one-sided bar, against a frozen comparator. That is
what this domain's data can adjudicate inside 15 months, and it is still a
real meta-level claim: an imitator cannot pass, and the null false-pass rate
of the exact implemented gate was MEASURED at **3/100** under the frozen
jitter prior on real ladders (design target ≤5%; four panel legs disagreed
about this rate by two orders of magnitude — from ~0% to ~100% — and the
measurement adjudicated it).

> **The draft's arm-symmetry claim was FALSE and is withdrawn (Kimi, R1-A4).**
> "False passes cancel in the interaction" holds only if the null pass rate is
> challenger-class-independent — and it is not. The concrete exploit: a
> challenger that shaves sub-0.1%-per-event tail mass gains a sliver of log
> score on ~every event and loses catastrophically only on events too rare to
> appear inside a 37-day block; no bootstrap can see unsampled regimes. Once
> `A` LEARNS to propose that class, false passes become arm-specific and the
> interaction manufactures a "real" effect out of unsampled risk. The fix is
> structural, frozen here: **a challenger tail-floor envelope** — eligibility
> requires challenger density ≥ **0.25 ×** the incumbent's tail mass beyond
> the incumbent's frozen 0.5% quantile on each side; violations are ITT
> non-passes. This kills the channel at the source; the residual scope limit
> (a pass certifies information *in sampled regimes*) is disclosed in §8.

### A4-2 — Re-derived block size and duration (from C1's measured quantities)

v18 — a true-effect ≈ +0.019-bit-I challenger — cleared the A4-1 gate at
n = 997 in the calibration window (LB +0.0016). **That is a retrospective
statement about the same data that motivated this amendment**, and six panel
legs independently flagged the winner's curse: v18 sits at z ≈ 1.79 against a
1.645 bar, so PROSPECTIVE per-block power at the v18 design point is ~56% at
n = 1,000 — a coin flip — and v18 is plausibly a CEILING for the effect sizes
the generator will actually produce, not a typical draw. Block size is
therefore set at **n_min = 1,500 freshly-settled paired events** (per-block
power ≈ 71% at the v18 point, ~50% under a 30% effect deflation), giving at
the measured usable accrual (~40/day):

* block wall-clock ≈ **37.5 days**
* H = 12 → total ≈ **15 months** — the 18-month rule clears with a 3-month
  margin, on measured numbers rather than hope.
* The block-1 F-arm variance audit (A3-2) still runs; its committed formula
  now inflates n_min if realized I-statistic noise exceeds C1's implied scale.

**Expected pass rates become non-degenerate**, which the trend statistic
needs: a per-trial 5% false-pass floor plus real-signal passes puts the base
rate plausibly in the 5–15% band — the neighborhood the A2 power simulation
assumed (0.15) rather than the ~0% the δ_min bar forced.

### A4-3 — Honesty about direction, because this is the first bar-LOWERING amendment

Every prior amendment made the claim harder or the design stricter. A4 makes
passing EASIER, and no directionality argument hides that. The defense is
specific: (i) the quantity being abandoned was measured — by the instrument
this document mandated for exactly this purpose — to make the experiment
foreknown-null at ANY challenger quality, which is not rigor but its costume;
(ii) the change happens with ZERO observations of the primary statistic, on
dev data, before any arm exists; (iii) every anti-gaming control survives,
the per-trial false-pass rate is the designed 5% and arm-symmetric, and the
null worlds + canary calibrate the machinery end-to-end before block 1;
(iv) the alternative — running a foreknown 0-vs-0 for 10 months — spends the
same resources to learn nothing and call it discipline.

### Rejected alternatives, with the measurements that killed them

* **RPS gate at any δ** — feasible, unwinnable (v18 effect +0.00001; grid in
  `scripts/rsi_c1_rps.py` output). Kept as a reported diagnostic.
* **Log-score δ_min at any value** — unwinnable or unpayable (C1 grid).
* **Winsorized/trimmed/capped log deltas** — improper or statistic-gameable
  (win-small-often/lose-huge-rarely defeats symmetric trimming); panel R1
  rejected propriety-breaking rescues and C1's tail-carried mean confirms the
  mechanism.
* **Tail-conditional scoring** (score only events realizing in incumbent
  tails) — the estimand is real but subset accrual (~5% of events) puts it
  back at multi-year per-trial resolution.

### A4 panel round R1 + measurement adjudication (2026-08-08)

Seven legs reviewed the A4 draft (max effort). All seven said adoptable-with-
fixes; they **contradicted each other by two orders of magnitude on the
central question** — the null false-pass rate of the λ*-per-resample bootstrap
LB (Gemini: ~100%, CRITICAL, "noise passes almost surely"; GLM: ~5.3%; Kimi:
~1%, "conservative"; DeepSeek: possibly ~0%). Per the standing rule, the
disagreement was settled by measurement, not by vote:
`/tmp/c1_gate_calib` ran the EXACT implemented gate (λ* re-searched per
resample, max(0,·), day-block bootstrap, 5th percentile, strict > 0) against
100 renormalized jitter-prior challengers on the real ladders:

> **Measured null false-pass rate: 3/100.** Design target ≤ 5%.

* **REFUTED by measurement:** Gemini's CRITICAL. The error: LB ≥ 0 was
  conflated with the pass rule LB **>** 0 — under null, ≥5% of resamples land
  at exactly 0, the 5th percentile is 0, and 0 > 0 fails. (An honest note:
  the author's own first synthetic check "confirmed" Gemini at 64% — because
  it applied multiplicative jitter WITHOUT ladder renormalization, handing
  the blend a mechanical E[ε]>1 edge the real pipeline divides out. A null
  world must be constructed null; the same lesson as A3-3's world taxonomy.)
* **CONFIRMED:** the boundary is conservative (Kimi/GLM/Grok), and the exact
  LB algorithm is now specified normatively: percentile day-block bootstrap,
  2,000 resamples, λ* re-searched per resample, per-resample max(0,·), LB =
  5th percentile, pass ⇔ LB > 0.
* **Subsample power, honestly labeled:** v18 pass rate 57% at n=500, 83% at
  n=750, "100%" at n=1,000 — but n=1,000 of a 997-event window IS the full
  window, so that row restates the one observed pass and is NOT prospective
  power. The analytic prospective estimate (~56% at n=1,000, z=1.79) governs;
  hence n_min = 1,500.

**Adopted (and applied above or listed as obligations):**

1. **Recalibration-envelope baseline (OpenAI — the construct-validity attack;
   GLM/Kimi's "calibration-farming" corner).** A fixed uniform or temperature
   flattening of an overconfident incumbent yields genuine blend gains with
   zero event-specific information; an I-only gate against the raw incumbent
   would certify "knows the incumbent is overconfident" — one bit, learnable
   once, farmable forever. The gate's baseline therefore becomes the
   **cross-fitted temperature-recalibrated incumbent**: P_recal =
   renorm(P_inc^(1/τ)) with τ chosen by day-fold cross-fit from the frozen
   grid {0.7, 0.8, …, 1.5}; PASS ⇔ LB of I(blend(P_recal, Q)) − L(P_recal)
   > 0. A pass then certifies information BEYOND recalibration.
   **Measurement C2 is mandated before A4 freezes:** v18's I against P_recal
   (does the one real challenger survive the harder baseline?) and the null
   rate of the exact envelope gate. If v18 fails C2, A4 must be redesigned —
   better to learn that now than in block 3.
2. **Tail-floor envelope** (Kimi's must-fix; applied in A4-1 above) + the
   withdrawal of the false arm-symmetry claim.
3. **n_min = 1,500** (winner's curse; six legs; applied in A4-2).
4. **Type I under A4 must be re-derived, never inherited** (Kimi): the quoted
   0.003–0.013 belongs to the OLD rule. The A3-3 pipeline-null suite runs the
   exact A4 gate; its measured per-trial component is now 3%.
5. **Two-tier structure** (Grok/GLM/Kimi/OpenAI): Tier-1 = information
   confirmation (this gate; promotes to the quarantined label). Tier-2 =
   deferred magnitude ESTIMAND, no bar: every pass's D_inc CI is reported,
   and the frozen-λ̂ blend is shadow-tracked for one block post-pass, so
   "inexpressible" converts to "expressed, with one block's lag" or stays
   honestly negative. Magnitude is deferred, not dropped.
6. **Claim renaming** (GLM/OpenAI): passes are labeled
   `shadow_information_confirmed`, never `shadow_production`; the claim reads
   "finds complementary information expressible as convex-blend improvement
   over the recalibrated frozen incumbent." Per-pass challenger-class
   taxonomy (family-swap / shrink / mean-shift / tail-surgery / side-info)
   is reported (Kimi), so the published record shows WHAT was learned.
7. **RPS conclusion narrowed** (DeepSeek/Kimi/OpenAI): the measured
   invisibility is specific to tail-shape improvements at matched (μ,s), and
   the 0.0001 sd is panel-flattered ~10–25× (matching removes vol-estimate
   noise; production-representative sds: 0.0010–0.0025). The defensible
   statement: no practically attainable RPS gain exists for the challenger
   class constructible today. "RPS impossible" is withdrawn.
8. **The 42-year derivation, shown** (Kimi/OpenAI asked): n₈₀ =
   ⌈((1.645+0.842)·0.6577/0.0072135)²⌉ ≈ 51,400 events per trial ÷ 40.1/day
   ≈ 1,282 days per block × H=12 = 15,384 days ≈ 42 years. (OpenAI's 21.9y
   used the point sd without the H compounding.)
9. **Cross-pair correlation disclosure** (OpenAI): all pairs score the same
   shared event stream, so pair deltas are cross-correlated through common
   shocks. Sign-flip inference stays EXACT (each pair's label was physically
   randomized), but the A2 power simulation assumed independent pairs and is
   therefore optimistic; disclosed in §8.

**Rejected, with reasons:** *Mistral — "no fixes needed; winner's curse
negligible (block size based on variance, not effect magnitude)."* The LB>0
clearing is a mean-vs-SE comparison; effect magnitude is central, and the
measured z=1.79 makes the curse quantitative, not negligible. *Gemini's
fixed-λ* fix* — unnecessary given the measured 3% (its premise was refuted),
and fixing λ* full-sample would UNDERstate λ-selection uncertainty; the
specified re-searched algorithm is kept, now with its measured size.

**STATUS: A4 remains DRAFT.** It freezes only after C2 (recalibration-envelope
measurement) passes review — the one open question with the power to force a
redesign.

### C2 result — the envelope's own control-check failed, and the gate design iterates once more (2026-08-08)

C2 ran the R1-A4 item-1 gate (cross-fitted temperature-recalibrated baseline,
n = 999 events) and returned three findings:

1. **v18 survives the envelope**: LB +0.00293 — *stronger* than vs the raw
   incumbent (+0.00170), because the cross-fit chose τ̂ = 0.8–0.9: the
   incumbent is UNDERconfident, and sharpening it makes v18's tail information
   more visible.
2. **OpenAI's attack was real**: a pure recalibration challenger PASSES the
   raw-baseline A4 gate (LB +0.00048) and is killed by the envelope (LB 0).
   Calibration-farming was not a theoretical concern.
3. **The envelope gate itself is broken: measured null false-pass 26/60 =
   43%** against the same jitter prior that gave 3/100 on the raw baseline.
   Mechanism: the cross-fitted sharpening over-corrects on held-out days, so
   the baseline becomes miscalibrated in the OPPOSITE direction — and any
   flattish no-information challenger earns genuine blend gains by partially
   undoing the over-sharpening. The cure re-created the disease it treated,
   pointed the other way. (The same lesson, third occurrence today: every new
   control needs its own null measurement before it is trusted.)

**Superseding gate design (C2b, measurement running before adoption):** drop
cross-fitting entirely. `PASS ⇔ min over τ ∈ {0.7, 0.8, …, 1.5} of
LB(I vs P_τ) > 0` — an intersection over the FROZEN temperature family, each
`P_τ = renorm(P_inc^(1/τ))` a deterministic transform with zero fitted
parameters. Properties: a pure recalibration challenger cannot pass (against
its own τ it earns exactly 0); a null challenger must beat all nine baselines
simultaneously (null rate ≤ the raw gate's measured 3%); intersection-union
needs no multiplicity correction; and v18's two already-measured legs
(+0.0017 at τ=1.0, +0.0029 at τ≈0.85) suggest it clears. C2b measures all
nine v18 legs, the recalibration-challenger kill, and the min-gate null rate.
A4 freezes only if C2b returns: v18 min-leg LB > 0, recalibration challenger
FAIL, null rate ≤ 5%.

### C2b result — the min-over-τ gate passes all three pre-stated conditions (2026-08-08)

Measured on 999 events / 25 days, exact A4 LB algorithm per leg:

| condition (pre-stated above) | required | measured |
|---|---|---|
| v18 clears every τ ∈ {0.7…1.5} | min-leg LB > 0 | **+0.00116** (binding leg τ=0.9; all nine legs positive, τ=0.7: +0.0104 … τ=1.5: +0.0488) |
| pure recalibration challenger | FAIL | **FAIL** — min leg exactly 0 at its own family member (τ=0.8), as the algebra requires |
| min-gate null false-pass rate | ≤ 5% | **0/60** (jitter prior; the intersection drove the raw gate's 3% to 0 — conservative direction) |

**The A4 gate, final form:** `PASS ⇔ min over τ ∈ {0.7, 0.8, …, 1.5} of
LB(I(blend(P_τ, Q)) − L(P_τ)) > 0`, each `P_τ = renorm(P_inc^(1/τ))`
deterministic, each LB the exact specified algorithm (day-block percentile
bootstrap, 2,000 resamples, λ* re-searched per resample, per-resample
max(0,·), 5th percentile, strict > 0). Everything else in A4 as adjudicated:
n_min = 1,500; tail-floor envelope; identity guard; ITT; two-tier reporting;
`shadow_information_confirmed` labeling; per-pass taxonomy.

Power note, disclosed: v18's binding-leg LB (+0.00116) is smaller than its
raw-gate LB (+0.00170), so the intersection costs some power against the
weakest leg; the n_min = 1,500 winner's-curse margin was sized for exactly
this kind of erosion, and the block-1 F-arm audit adjusts if realized noise
exceeds C1's scale.

Reproduction: `scripts/rsi_c2_envelope.py` (C2) and
`scripts/rsi_c2b_min_gate.py` (C2b).

### A4 panel round R2 — the merge-gate review found the measurement layer short (2026-08-08)

Six legs reviewed the final diff. The gate CONSTRUCTION survived (four legs
independently confirmed the shared-resample min-of-LBs design is correct and
conservative; the own-family kill works as the algebra requires); the
MEASUREMENTS did not:

* **nboot mismatch (all six):** the spec says 2,000 resamples; the headline
  v18 legs were measured at 1,500 and the null suite at 300. A freeze may not
  cite measurements of a different algorithm than it freezes. Partially cured
  before the round closed: the seed-stability run measured the binding leg at
  **B = 2,000 across 8 independent seeds — all positive, min +0.00110** — and
  40 additional null replicates brought the jitter family to **1/100**
  (exact one-sided 95% upper bound ≈ 4.7% ≤ 5%). The full null suite re-runs
  at spec in C3.
* **The mid-grid recalibration hole (four legs independently):** a pure
  recalibration at τ′ = 0.85 — exactly where C2 measured the incumbent's true
  miscalibration — has no exact-zero own-family leg on the nine-point grid
  and could in principle gain on all nine legs with zero outcome information.
  The structural fix, adopted: **a TENTH leg at the challenger's own
  outcome-free projected temperature** `τ*(Q) = argmin_τ mean‖P_τ − Q‖²`
  (full-ladder L2, computed from the incumbent and the challenger ONLY — no
  outcome contact, so no C2-style overfit channel). Any pure recalibration
  meets itself at its own τ* and earns exactly 0 → cannot pass. C3 measures
  whether v18 survives the τ*-leg (the live risk: a continuum minimum can be
  harder than the grid minimum) and the null families at spec.
* **Label correction:** the C2 "flattener (τ′=0.8)" SHARPENS under
  `p^(1/τ)` — the record now calls it the *recalibration (sharpener)
  challenger*. The C2 attack passed the raw gate by sharpening an
  underconfident incumbent; the envelope's failure mode was the opposite
  direction. Both directions are now named correctly.
* **Scope of the no-information guarantee, stated precisely (OpenAI):** the
  gate's null guarantee covers OUTCOME-FREE transforms of the incumbent
  (temperature family and its mixtures — the measurable no-info class). A
  challenger built by fitting calibration maps to PAST OUTCOMES carries real
  (if modest) predictive information; it passes legitimately, is labeled by
  the per-pass taxonomy as shrink/calibration-class, and the transfer test +
  trend statistic prevent one static calibration bit from masquerading as
  RSI. "Not explainable by nine temperatures" was never the claim;
  "confirmed information beyond every outcome-free recalibration" is.
* **Rejected with reasons:** Mistral's CRITICAL "shared resample stream
  breaks the intersection" (four legs + construction: a fixed challenger
  cannot align with resamples drawn after it; sharing the stream is the
  conservative configuration, now PINNED in the spec); the "0/60 upper bound
  5.95%" arithmetic (exact one-sided bound is 4.87%; two legs used the
  two-sided or rule-of-three form).

**Spec pins, normative:** B = 2,000 resamples; one resample stream per
bootstrap iteration scored against every leg; the decision is the MIN OF
PER-LEG LBs, never the LB of the per-resample min (strictly harsher — do not
"fix" this post-freeze); LB = sorted[int(0.05·B)] (zero-indexed, the
(0.05B+1)-th smallest); challenger and baseline realized-cell probabilities
clipped identically to [1e-6, 1−1e-6]; bootstrap seeds recorded in the run
artifact; measurement window disclosed (the C2b record used the full 999-event
/ 25-day dev window — n_min = 1,500 is the EXPERIMENT's per-block accrual
floor, not a constraint on dev measurements, which are labeled with their n).

**A4 status: construction frozen; freeze-at-merge awaits C3** — the 10-leg
v18 measurement and the null-family suite at spec. If v18 fails the τ*-leg
or any outcome-free null family exceeds 5%, the gate iterates again before
any experiment is built.

### C3/C3b — the freeze measurements, complete (2026-08-08)

**C3 (10-leg gate, B=2,000, 999–1,003 events / 25 days):** v18 passed at MIN
+0.00145 with the τ*-projection leg delivering the cleanest fact in the whole
arc — the projection found v18's own effective temperature (τ* = 0.871) and
v18 **beats its own temperature shadow** (+0.00178): its information is
genuinely non-temperature. All five mid-grid recalibrations and the C2
envelope-as-challenger died at exactly 0 on their own projection. Null
families: jitter 1/100 (CP UB ≈ 4.7%), Dirichlet-mixture 0/100 — but
**day-heterogeneous τ passed 7/100**, the exact cluster-aligned family one R2
leg predicted: day-level calibration wobble is outcome-free yet structurally
invisible to a day-block bootstrap. A genuine Type-I breach, caught by
measurement.

**C3b closes it with leg 11 — the per-day projected temperature composite**
(per settle-day outcome-free L2 projection τ*_d, the cluster-level analog of
the τ*-leg; the leg set now mirrors the data's dependence structure: one
global projection, one per-cluster projection):

| condition | measured |
|---|---|
| v18 through the **11-leg** gate | **PASSES, MIN = +0.00089** (binding leg = τ*_day; zero-count 30/2000 vs the 100-rank flip threshold, MC rank-SE ≈ 10 — not seed-fragile) |
| day-heterogeneous τ ×100 | **1/100** (was 7/100; CP UB ≈ 4.7% ≤ 5%) |
| mid-grid recals + envelope | all FAIL at exactly 0 |
| jitter / Dirichlet-mix | 1/100, 0/100 — conservative upper bounds under 11 legs (adding a conjunct only lowers pass rates) |

**THE GATE, FINAL FROZEN FORM:** `PASS ⇔ min over ELEVEN legs of
LB(I(blend(P_leg, Q)) − L(P_leg)) > 0` — legs = nine frozen temperatures
{0.7…1.5}, the global outcome-free projection τ*(Q), and the per-day
outcome-free projection composite τ*_d(Q); B = 2,000; one shared resample
stream; min-of-per-leg-LBs; sorted[int(0.05·B)]; symmetric clipping; strict
inequality. Honest note: v18's binding margin thinned across the arc
(+0.00170 raw → +0.00145 ten-leg → +0.00089 eleven-leg) — each leg that
closed a no-information family also shaved the real challenger's measured
residue. That is the correct direction of trade, it is what "confirmed
information" ought to mean, and the block-1 F-arm audit adjusts n_min if the
realized noise exceeds C1's scale. Reproduction: `scripts/rsi_c3_freeze_gate.py`.

**A4 status: measurement-complete. FROZEN AT MERGE.**

### A5 — 2026-08-13, the night-2 null adjudication: two harness defects repaired, the false-promotion criterion re-bound prospectively, and a standing freeze discipline

**Provenance, and the honesty problem this amendment carries on its face.**
The canary-matched pipeline-null run of 2026-08-09/10 ("night 2": 12 shards
× ~17 replicates at the canary's 2 arms × K=8 × H=2 × 20 slots, per crit-1's
matched-configuration requirement) was adjudicated on 2026-08-10 (issue
#1782, deterministic reproductions). **This amendment is filed AFTER that
data was seen.** The §9 header's standard — filed before the amended
parameter's data — does not hold for A5-3, and no wording below pretends
otherwise. Decision chain, recorded: operator decision 2026-08-13 → 7-leg
adversarial panel round R1 on the draft (verdicts: 3 accept / 2
accept-with-conditions / 2 reject-as-written) → this revision adopting the
convergent conditions → a ratification review of this final text BEFORE the
fresh null run launches. **Taint flag, standing: any report of this
experiment must list A5-3 as a post-data protocol deviation.** What was
seen, exactly (all values DESCRIPTIVE ONLY — the pool is calibration-invalid
per A5-2 and no confirmatory inference is drawn from it in either
direction):

| observed on night 2 (descriptive only) | value |
|---|---|
| completed exchangeable replicates (10/12 shards) | 167 of 200 |
| replicates containing ≥1 slot-level gate pass | 21 |
| full-decision-rule firings (IUT trend at the OBF boundary) | 0 |
| max arm-block pass-count distribution | {0:146, 1:6, 2:4, 3:6, 4:3, 6:2} |
| crit-1 threshold from this pool | n/a — pool invalid; re-derived on the clean run |
| shards HALTed by the invariance check | 2 of 12 |
| gated exposure | 89.2% |

Sub-amendment classes, because they carry different burdens: A5-1/A5-2 are
CHECK-SIDE repairs of harness plumbing (the class A4's zero-promotions
relaxation belongs to); A5-3 re-binds a pre-registered criterion after data
was seen — the most dangerous act available to a pre-registration — and so
it records both readings, the arithmetic, the counterfactual, and confines
its force to the FUTURE; A5-4 retro-labels an un-amended prior change;
A5-5 freezes the discipline that prevents a sixth member of this class.

### A5-1 — "One shared stream" means EVERY stochastic stream (check-side)

A3-3's premise — "if the two arms consumed one shared stream, per-pair
deltas would be exactly zero" — is only true if every stochastic consumer is
on the shared stream. The implementation shared the proposal seed across
arms but derived `gate_seed` from the arm-specific slot key (`p6-A-b1-s7`
vs `p6-F-b1-s7`), so the invariance replicate evaluated identical proposals
under different B=2,000 bootstrap resamples. A proposal whose min-leg LB
sits within Monte-Carlo error of the strict `> 0` boundary then passes or
fails on bootstrap luck alone — the reproduced flips sit at LB = 1.5e-6 to
7.2e-6 bits vs an exact 0.0 (the `max(0,·)` resample floor). Because the
invariance replicate's machinery seed is constant by design, the only
shard-dependent input is the world draw: **2 of 12 shards halted** (per-shard
false-HALT probability ≈ 17% as measured; compounding over a 12-shard run,
the probability of at least one spurious HALT was ≈ 89%).

Repair, frozen: under `shared_stream=True` EVERY stochastic stream consumed
inside the replicate — proposal generation AND gate bootstrap, and any
stream a future edit adds — derives from the arm-normalized slot, with the
full seed manifest recorded on the artifact. The strict exact-zero delta
check is RETAINED, scoped to its validity domain: single-process,
single-threaded, fixed-order float arithmetic (bit-identical is the correct
contract there; softening to a tolerance was considered and rejected — it
would have masked precisely this defect). The exchangeable replicates never
run shared-stream and are untouched by both the defect and the repair.

### A5-2 — Seed policy: machinery streams are globally unique and auditable (check-side)

Night 2 sharded the 200 replicates across 12 processes, but `rep_seed`
derived from the within-shard replicate index alone — every shard reused
machinery streams 1..17 while only world seeds differed. Consequence,
stated plainly: **the night-2 pool's replicates are not independent
machinery draws and the pool is calibration-invalid for every derivation —
crit-1, crit-3, and any suite verdict — on this ground alone, independent
of everything else in A5.**

Repair, frozen as a CONTRACT (the implementing PR carries the exact
function): (i) every replicate's machinery seed derives from a named
deterministic function over a tuple that includes the shard identity and
the replicate index, drawn from the same shard-scoped chain as the world
seed, so no two shards can produce overlapping streams; (ii) each shard
artifact records machinery-seed provenance sufficient to DETECT overlap;
(iii) the pooling step HARD-FAILS on any cross-shard overlap; (iv)
**exemption, explicit:** the invariance replicate's constant machinery seed
(999_983) is deliberately identical across shards — cross-shard identity is
its point — and is excluded from the uniqueness rule; (v) the C1
calibration instruments inherit the same seed discipline wherever they
shard. The night-2 artifacts are retained as the historical record
(`data/research/rsi_tmp_backup_20260810/` on gmk) and enter no derivation.

### A5-3 — The ≤4/200 false-promotion ceiling binds the DECISION-level count, prospectively; slot-level pass counts become a reported diagnostic under two frozen controls

**The two readings.** A3-3's decision rule — false promotions in ≤4/200
exchangeable replicates (CP one-sided 95% UB 0.0452 < the 5% target) —
never states which event a "false promotion" is. The implementation counted
a replicate as a false promotion if ANY of its ~571 gated arm-slots passed
the gate. Under that reading night 2's counts exceeded the frozen ceiling
(21 > the 4-of-200 scale) — recorded as fact. Under the decision-level
reading — the full pre-registered IUT-at-OBF promotion decision firing —
night 2 observed 0 firings. **Neither number carries confirmatory force:
the pool is calibration-invalid (A5-2) and incomplete (167/200). Night 2 is
NON-DECISIVE under both readings, and this amendment does not adjudicate
it. The re-bound criterion below is confirmatory ONLY for the fresh,
post-freeze, 200-replicate matched-configuration run.**

**The arithmetic that selects the decision-level object, from frozen
quantities only.** Under an independence approximation across a replicate's
~571 gated evaluations (640 slots × 89.2% gated), a 5%-per-replicate
any-pass ceiling requires a per-evaluation pass rate ≤ 1−0.95^(1/571) ≈
0.009%. The gate's own frozen calibration measured ~1%-class per-evaluation
rates across the C3 null families — ~110–115× above that requirement — and
the per-evaluation DESIGN target is 5%, ~557× above it. At the gate's own
measured behavior, the any-pass probability per replicate is ≈ 99.5%, so
the slot-level ceiling would fail an instrument performing exactly to its
frozen spec with near-certainty. Dependence runs the safe direction for
this argument: positive world-clustering LOWERS any-pass probability at
fixed marginal rate, and no plausible dependence structure closes a
two-order-of-magnitude gap. (Night 2's descriptive fractions illustrate
the direction — ~13% observed vs ~29% under independence — but the
selection argument stands entirely on the frozen quantities and survives
deleting this parenthetical; R2 ratification note.) The
criterion space also collapses by elimination: a slot-level ceiling
re-derived at canary scale to be satisfiable would be vacuous (~100%
allowance), and demanding a 0.009%-per-evaluation gate contradicts the
separately frozen C3 spec. The neighboring rejections bullet's own
derivation ("expected null count 0.6–2.6") is full-rule Type-I arithmetic —
the decision-level object is the one the rule's derivation describes, and
the only one for which a 5%-per-replicate target is coherent.

**Re-binding, frozen, prospective.** For the fresh run and all future
suites: `false_promotions` counts replicates in which the full promotion
decision fires; the ceiling applies to that count via the general rule —
at realized n exchangeable replicates, FAIL if the count exceeds the
largest k whose one-sided 95% Clopper-Pearson upper bound is < 5% — a
pre-chosen count threshold, evaluated and committed at sweep time: k=4 at
n=200, and k=4 holds uniformly over the accepted band n ∈ [190, 200]
(verified at R2), so realized-n variation cannot shift the criterion;
below n=190 the run is void before any criterion is read (A5-5.4) —
applied to the incumbent-generated world only, per world, exactly
as A3-3 scoped it. Operating characteristic, disclosed: if the true
decision-level rate sits at the top of the measured 0.3–1.3% band, a
HEALTHY instrument fails this ceiling with probability up to ≈ 12%
(Poisson(2.6), P(≥5)) — that is the deliberate price of a ceiling that can
actually fire.

**Slot-level pass behavior does not escape control; it moves to the two
controls designed for it.** (Withdrawing the draft's over-claim that crit-1
alone covers it — crit-1's max-arm-block statistic controls CONCENTRATION
and is blind to diffuse prevalence.) (i) Concentration: crit-1, at matched
configuration, threshold re-derived on the clean pool, failability
precondition unchanged. (ii) Prevalence, NEW frozen criterion: the pooled
per-gated-evaluation pass rate's one-sided 95% Clopper-Pearson LOWER bound
must lie below the 5% per-evaluation design target; exceeding it FAILS the
suite. Satisfiable (measured behavior sits orders below; robust to
arbitrary within-replicate clustering — between-replicate averaging bounds
the SE) and failable (a true rate ≥ ~5.5% fires even at the exposure
floor). Scope, stated honestly (R2 — four legs caught the draft's
over-claim here): prevalence catches diffuse defects at SPEC-VIOLATING
rates; the panel's one-scattered-pass-per-replicate construction
(~0.175% per evaluation) sits far BELOW the design target and is
within-spec instrument behavior — no spec-anchored test can indict it,
and it is backstopped by the decision-level ceiling, which is the only
criterion that should fire on sub-spec noise assembling into decisions.
Division of labor: concentration → crit-1; spec-violating prevalence →
this criterion; decision assembly → the ceiling. The absolute
per-evaluation anchor remains C3's frozen calibration.

**The counterfactual, recorded.** If the slot-level reading is held to be
what §A3-3 froze, then the frozen criterion was exceeded on night 2, this
amendment is a post-hoc rescue, and the pre-registered consequence
(A3-3's "Failure consequence, pre-registered" clause) is that the
gate/criterion must be redesigned before any experiment runs. The
practical path is identical under both readings — repairs, a wholly fresh
200-replicate matched run under the re-bound criteria, crit-1/crit-3
re-derived on the clean pool, the canary's three failable criteria standing
between that pool and block 1 — which is precisely why the re-binding can
be confined to prospective force at zero cost to any conclusion.

### A5-4 — The pipeline-null prior change is retro-labeled a protocol deviation (per-proposal draws on the A3-4 box)

Suite run 1 (2026-08-09) was vacuous: the C1 per-event jitter prior
guaranteed thin-tail events in every proposal and the tail-floor envelope
rejected 100% of 43,200 slots. The repair — one (ν, scale, shift) draw per
PROPOSAL, ν log-uniform on the full A3-4 box (2.1, 50), scale/shift
rejection-sampled into the box — shipped in the #1771 arc without an
amendment. It is a support and density change to the null measure and is
here labeled what it is: **a retroactive protocol deviation**, harmless in
effect only because no quantity derived from the changed measure has
entered any decision (run 1 was vacuous; night 2 is excluded whole).
Rationale, frozen: the null must live in the proposal space the gate
actually faces (one global parameter tuple per proposal, the LLM
generator's own bounds object, single-sourced in code so the two cannot
drift); rejection sampling rather than clipping because clipping piles
atoms on the boundary; log-uniform ν because it is scale-neutral across
the box's two orders of magnitude rather than mass-concentrated at high ν.
The per-event variant remains the C1 σ_p measurement instrument — a
different job.

### A5-5 — Standing freeze discipline (the fifth member of this class must not exist)

This document has now produced five criterion-fires-when-nothing-is-wrong
(or cannot-fire) instances: A2's p-floor, the R2-Kimi raw-boundary
indexing, A4's zero-promotions clause, the invariance gate-stream defect
(A5-1), and the slot-level ceiling (A5-3) — the last discovered only after
burning a run. Frozen, standing:

1. **Satisfiability-under-frozen-calibration is a freeze-time check.** No
   failable criterion may be frozen (or re-frozen) without a recorded
   argument that an instrument performing exactly to its own frozen
   calibration passes with substantial probability AND that a defective one
   fails — both directions, with the arithmetic written down.
2. **Pre-run-3 sweep.** Before the fresh null run launches, every live
   failable criterion — the decision-level ceiling, the prevalence
   criterion, the rejections rule, the slope-CI rule, the starvation
   floors, crit-1's failability precondition, crit-2, crit-3 — **and the
   run-3 acceptance conditions of rule 4** (R2, Kimi: acceptance bands are
   failable criteria too, and shipping them unswept would mint the sixth
   member of this class) — is swept under rule 1 and the sweep is
   committed alongside the run's config hash.
3. **No further post-data re-binding of any failable criterion. Full
   stop.** A5-3 is the grandfathered terminal instance; a criterion found
   defective after data exists henceforth voids the run; the repair is
   prospective; the run repeats.
4. **Run-3 acceptance, frozen now, swept under rule 2 before launch:**
   ≥190 of 200 replicates completed — noting night 2's own 167/200 came
   from a now-repaired deterministic crash class (A5-1), so the sweep must
   attach the completion model showing residual per-replicate failure is
   rare enough that a HEALTHY run clears 190 with high probability, or
   widen the band before launch; pooled gated exposure within [25%, 98%]
   (floor = A3-3's starvation floor carried through; cap because a
   near-100%-gated run would mean the eligibility layer stopped doing its
   job — both bounds get their rule-1 arithmetic at sweep time); the
   per-replicate floor per A3-3; machinery-seed provenance clean (A5-2).
   Anything outside those bands voids the run before any criterion is
   read.

**A5 status: repairs implemented (#1782's list, one PR — including the
decision-level counter re-bind, the prevalence criterion, and the seed
provenance contract); this text panel-round-R1-adjudicated and frozen at
merge, with a ratification review before the fresh run. Sequence to
block 1: repaired harness → pre-run sweep (A5-5.2) → fresh 200-replicate
matched-configuration null → crit-1/crit-3 derivation → canary (640
real-LLM proposals, three failable criteria, HALT on any failure) →
block 1 no earlier than the frozen 2026-08-19 look. The Aug-19 quarantine
is untouched.**

