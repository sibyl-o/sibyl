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

* **Primary RSI statistic:** gate-passes per 100 challengers evaluated, per
  block, per arm. The claim is about the **trend** (second derivative of skill
  w.r.t. search effort), not any single promotion.
* **Secondary (non-saturating) statistic:** search efficiency — challengers
  evaluated to reach a fixed skill threshold. This remains informative after
  forecast skill plateaus and is computed from the ledger alone.
* **Falsifier:** if, at horizon, `A`'s acceptance-rate trend is not
  significantly above `F`'s (paired by block, cluster-bootstrapped), the RSI
  claim is **refuted for this substrate** and will be reported as such. No
  re-specification of the statistic after seeing the curves.
* **Explicit non-claim:** this experiment cannot and does not test open-ended
  or compounding self-improvement. One meta-level, bounded, is the whole
  claim.

**Compute-equality definition:** both arms receive the same wall-clock budget
per block on the same host, the same number of candidate slots, and the same
training data cutoff. If the arms cannot be run concurrently, block order
alternates (A,F,F,A,…) to balance drift.

---

## §3 Trigger — settlement-driven, never anomaly-driven

Trials open on a **fixed settlement cadence**, not when something looks
interesting.

* A block opens every **N_block = 250 newly settled independent events** for
  the domain.
* Anomalies, incidents, and interesting-looking scoreboard moves **may not**
  trigger a trial. Optional stopping is the single cheapest way to
  manufacture a false positive and is prohibited here.
* At most **one interim look** per trial, at 50% of planned events, under
  O'Brien–Fleming alpha spending. A trial stopped at the interim look reports
  as stopped-early with its spent alpha.

---

## §4 Metric — incremental information, not distance-to-market

The naive choice (`rps_skill`, i.e. distance to the market-implied
distribution) is **rejected as the primary metric** because it admits a
degenerate winner: a challenger that simply shrinks toward the market price
reduces RPS distance while adding zero information. A feedback-driven
generator will find that channel.

* **Primary metric:** **incremental information conditional on the
  market-implied distribution** — the challenger must improve on a baseline
  that *already contains* the market's information, so imitation scores zero
  by construction.
* **Secondary metric (robustness):** log-loss on the same events. A promotion
  requires agreement in sign from both metrics.
* **Baselines a challenger must beat** (all pre-declared): (a) the frozen
  pre-registered incumbent, (b) the contemporaneous market-implied
  distribution, (c) a static learned calibration of the incumbent. Beating
  only (a) is insufficient — the current incumbent is a weak bar and
  "repairing an unusually weak starting point" is not self-improvement.
* **δ_min:** promotion requires the paired CI lower bound to exceed a
  pre-declared **minimum effect size**, not merely zero.

---

## §5 Anti-Goodhart controls (all four required)

A self-improving loop optimizes whatever it is scored on. Each control below
closes a specific, named channel.

1. **Adversarial holdout — the keystone.** A fixed 30% of evaluation events is
   **invisible to the generator** at every stage (proposal, training, feature
   selection, hyperparameter choice, ensemble weighting). Promotion requires
   winning **on the holdout specifically**. Rationale is not hypothetical: the
   Rank IC 0.139 → 0.0474 retraction was a sampling artifact that looked like
   skill, and a generator would exploit such artifacts faster and more
   aggressively than a human did.
2. **Null-world control.** The identical pipeline runs against (a) shuffled
   outcome labels and (b) a synthetic efficient-market simulator where price =
   truth + noise. A healthy gate promotes **~nothing** in both, at the
   advertised false-promotion rate. Any promotion in null-world invalidates
   the gate until diagnosed, and blocks reporting of the main result.
3. **Multiplicity correction.** With hundreds of challengers generated, the
   best-of-N is a mirage without correction. Per-block false-discovery control
   (Benjamini–Hochberg) across all challengers evaluated in that block, with
   the challenger count recorded per block.
4. **Protected boundary.** The generator may modify: challenger models,
   features, hyperparameters, and its own proposal distribution. The generator
   may **not** modify: the scorer, the trial registry, timestamps, outcome
   ingestion, holdout membership, or any promotion criterion. This boundary is
   what makes the claim meaningful; violating it voids the trajectory.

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
* **Operator contamination rule:** any operator edit to the generator, the
  challenger set, or the gate during an open trial window **voids that
  transition's RSI-eligibility**. It may still be reported, labelled
  operator-assisted.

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

- *(none)*
