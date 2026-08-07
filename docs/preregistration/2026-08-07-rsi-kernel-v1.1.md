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

Promotion requires **both** `I` and `D` to clear `δ_min`. Rationale (A1-3):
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
baseline* was informed by having seen that incumbent lose. The principle is
independently defensible and is why §4.1 requires beating the max envelope
including the market — but the selection was not blind, and this document does
not pretend otherwise.
