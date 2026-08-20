# DRAFT — Criteria-lane amendment A6: the LLM-calibrated null family (filed 2026-08-20)

**Status: DRAFT — panel-adjudicated (7-leg consult 2026-08-20; adjudication
record in the PR), pending operator sign-off. NOT in force.** (Precedent: A4
carried the same marker until adjudicated.)

**Lane.** This is the CRITERIA-lane amendment the run-3 binding HALT
pre-registered as its consequence — a change to how the canary's (and
block 1's) reference distributions are calibrated. It is prospective only.
Run 3 remains HALT and its data are excluded from every quantity derived
hereunder; A6 repairs calibration prospectively only; run 4 is a fresh
attempt under a fresh cap. Per the 2026-08-20 operational amendment's
finality clause, A6 cannot amend, re-run, supersede, or convert run 3's
HALT, and it cannot reuse run 3's data under new criteria — not for
verdicts and not for calibration.

**What does NOT change**: the §2 claim and falsifier, the ITT slot
taxonomy, the frozen gate and its bootstrap, the geometry, K=8 / H=2 /
20 slots/block, the market-blind A1-12 construction, the bare single-turn
instrument (proven clean on run-3 attempt 3), the A5 ≤4/200 decision-level
false-promotion ceiling (§2.6 — it is anchored to the 5% Clopper-Pearson
target, not to any null family), and run 3's verdict.

## 1. The three findings this amendment answers, each traceable to run 3

**F1 (crit3, the real finding).** The LLM generator's gated per-event
log-score deltas failed the KS comparability criterion against the pooled
jitter-null distribution (n=10,504 vs 11.5M). The jitter family — a
lognormal-parameter prior drawn per proposal — does not share the LLM's
marginal behavior: run 3's composition was 323/640 duplicate, 207/640
abstained, 104 gated, 0 passes. Every threshold calibrated on jitter
nulls therefore describes a generator that does not exist in this
experiment.

**F2 (crit2, a design degeneracy — found post-verdict, verified in
code).** With ZERO gate passes in all 16 arm-blocks, every pass-fraction
slope is 0, all K=8 per-pair deltas are 0, and the ties-included
attainment rule fires vacuously (`_attains_signflip_max([0.0]*8) is
True`). The "1/256 false-flag floor" holds only conditional on a nonzero
delta vector; on the jitter-null pool itself, ~60% of replicates had
zero max-passes and would auto-flag the same way. crit2's run-3 FAIL is
therefore a degenerate tie, not detected A-vs-F asymmetry. (Run 3's HALT
does not depend on this — crit3 failed independently — and the HALT
binds regardless.)

**F3 (the deeper premise).** crit2's sign-flip test assumes A and F are
EXCHANGEABLE within a pair under the no-skill null. For a real adaptive
generator this is false even with uninformative feedback: verdict-class
feedback changes *behavior* (convergence, duplication, abstention)
without conferring skill, so A-vs-F behavioral asymmetry under the null
is expected, and exchangeability-based references cannot separate
"feedback changed behavior" from "feedback conferred skill". The
reference must be empirical: the real generator under deliberately
uninformative feedback.

## 2. The repair: an LLM-calibrated null family

Instrument facts this design is built on (verified in source): the
adaptive arm's prompt window is the last 24 verdicts
(`generators.py::LlmDensityGenerator`, `feedback_window=24`) and both
feedback history and the dedup fingerprint set persist ACROSS the two
blocks of a trajectory (`runner.py::PairState` — never reset per block);
the two arms of a pair share the same event window (worlds). A 20-slot
block is therefore NOT a self-contained unit; the atomic behavioral unit
is the whole (pair × arm) 40-slot trajectory.

### 2.1 Calibration corpus (real LLM calls, pre-registered, verdict-inert)

A dedicated collection run gathers the generator's proposals under the
same bare single-turn instrument, in two streams:

- **F-stream**: feedback-free calls — the frozen arm's exact condition —
  organized as full (pair × arm) trajectories (2 blocks × 20 slots).
- **A-null-stream**: real LLM calls under **yoked-donor scrambled
  feedback**. Each A-null trajectory is assigned one F-stream donor
  trajectory by a frozen derangement. The verdict classes the A-null
  generator sees are a pre-drawn permutation of the donor's REALIZED
  verdict classes, permuted within each (pair × block) cell, revealed
  sequentially with slot-index-aligned history (slot *t* shows the
  donor-derived history for slots < *t*, including prior-block history —
  matching the real 24-verdict window's block crossing), byte-identically
  serialized to the real arm's feedback format. Feedback is therefore
  present, marginal-correct, and history-length-correct, with zero
  contingency between the generator's own proposals and the verdicts
  shown. Never a fitted/parametric verdict distribution, never
  jitter-null verdicts (an alien feedback distribution the real arm
  would never see), never the A-null stream's own verdicts.
- Both streams are collected on the SAME null-world outcome draws per
  (pair, block, slot) index — mirroring the real design, where the two
  arms of a pair share worlds. Behavioral response to world difficulty
  is no-skill behavior and belongs in the null.
- Collection is INTERLEAVED across streams (frozen order schedule) so
  time-of-day/provider drift cannot masquerade as a stream difference.
- Declared CALIBRATION data: never enters any verdict; excluded from all
  power claims; run under the proven instrument with the same per-slot
  ledger and refusal floors (an instrument fault during collection
  refuses collection, it does not produce a corpus).
- Run-3 data is EXCLUDED by record manifest (finality clause). The
  exclusion applies to run-3 RECORDS, not to proposal strings: a fresh
  call that happens to regenerate text run 3 also produced is legitimate
  new data — excluding textual overlaps would censor the generator's
  true distribution.

**Size: adaptive, pre-registered here, mechanical.** Collection proceeds
in rounds of 1,280 calls (640 per stream, i.e. one full canary geometry
per stream per round):

- Minimum **3 rounds (3,840 calls, ≈7.2 h)** before the first
  sufficiency evaluation (§2.4). Checks run only at round boundaries.
- While any sufficiency check fails and fewer than **6 rounds** have
  been collected: collect one more round and re-derive everything from
  scratch on the full corpus (no incremental or selective tuning).
- Hard cap **6 rounds (7,680 calls, ≈14.4 h)**. If checks still fail at
  the cap, the result is the TERMINAL finding "null family unstable at
  feasible scale": run 4 does not open, and there is no discretionary
  extension. (A fixed size with "extend by amendment" was considered and
  rejected: post-corpus extension decisions are post-data criterion
  design.)

### 2.2 Null replicates (machinery-only, like today's nulls)

Replicates resample the corpus at the **intact (pair × arm) trajectory**
level: a replicate canary draws, with replacement, whole 40-slot
trajectories — jointly per pair index (an F trajectory and its yoked
A-null trajectory move together, preserving the shared-world pairing) —
and replays them through the frozen gate with fresh gate-bootstrap
seeds. Fresh-seed replay is coherent precisely because A-null feedback
is exogenous by construction (§2.1): no later proposal was conditioned
on a verdict the replay changes. Sub-trajectory splicing (slot- or
block-level resampling) is PROHIBITED — the 24-verdict window and the
cross-block dedup state make a 20-slot block non-self-contained, and a
spliced sequence fabricates (proposal × history) pairings the LLM never
produced. DUPLICATE status is re-computed on each replayed trajectory as
a consistency assertion (it must reproduce, since trajectories are
intact). Outcome worlds are unchanged (incumbent-generated). **≥1,000
replicates** (CPU-only; replicate count tightens Monte Carlo error on
tail quantiles but adds no corpus information — the corpus floors in
§2.4 are the real support), per-shard artifacts, the same
pooling/provenance discipline as run 3's nulls, every artifact stamped
with the corpus snapshot sha256.

### 2.3 Re-derived criteria for the NEXT canary (run 4, fresh section)

- **crit1**: threshold = 95th percentile of max arm-block pass counts
  under LLM-null replicates, with an uncertainty-aware zero-pass rule:
  if the corpus shows zero passes among G gated proposals, threshold 0
  is NOT accepted on the raw quantile alone — the derivation must
  compute and publish the one-sided 95% upper bound on the pass rate
  (≈3/G per gated proposal) and the implied worst-case canary flag
  probability; the §2.4 gated-count floor (G ≥ 600) bounds that
  worst-case at ≲0.5%. The failability precondition is retained (the
  threshold must sit strictly below the attainable maximum).
- **crit2** (the F2/F3 repair): the sign-flip exchangeability test is
  REPLACED by an empirical reference against the LLM-null replicate
  distribution. Two pre-registered component statistics of the per-pair
  slope-delta vector δ (K=8): T_mean = |mean(δ)| (global drift) and
  T_max = max_i |δ_i| / s_i (studentized per-pair, with s_i the
  replicate SD and a pre-registered scale floor s_min to keep T_max
  defined under degenerate coordinates). Each maps to a plus-one
  empirical tail probability p = (1 + #{T* ≥ T_obs}) / (R + 1) over the
  replicates (ties counted conservatively; two-sided via the absolute
  statistics); the binding statistic is the bootstrap-calibrated MAX of
  the two component rank-p's, calibrated against its own replicate
  distribution so multiplicity is handled natively. Mahalanobis distance
  is rejected (near-singular 8×8 covariance under sparse-pass nulls).
  Degeneracy taxonomy (pre-registered, three statuses):
  1. **UNMEASURABLE** — the OBSERVED vector is all-zero, OR total run-4
     gate passes < 5: reported, NOT passed, NOT failed, and does not
     flag (the zero vector is the null minimum; run 3's defect was
     attainment-at-max-with-ties, which this construction eliminates —
     non-flagging is the right action; UNMEASURABLE is the honest
     label, since the slope functional was barely or never observed).
     A canary with crit2 UNMEASURABLE is NEVER citable as having
     validated the slope contrast — comparability evidence then rests
     on crit1 + crit3 alone.
  2. **INERT** — the NULL distribution is so concentrated (or the
     granularity so coarse) that no rejection region exists at α: crit2
     is reported with the minimum flaggable effect and is NEVER citable
     as affirmative evidence of comparability.
  3. **NULL-UNSTABLE** — the critical value fails leave-one-round-out
     invariance: routes to the §2.4 insufficiency path.
  The evidentiary weight a quiet crit2 cannot carry is enforced by the
  never-citable rules here and by §2.5's viability gates and §2.6's
  degeneracy branch at the decision level, where it has teeth.
  **Report-only diagnostic (pre-registered now, non-binding):** a
  continuous ITT gate-margin trend statistic (per-pair slope delta of
  mean gated `min_leg_lb` margin) is computed and reported alongside
  crit2 in both calibration and run 4 — it remains measurable in the
  zero-pass regime and is the designated candidate for a future
  criteria lane; choosing it post-hoc after seeing run-4 data would be
  post-data criterion design, hence it is named now and binds nothing.
- **crit3**: two-sample comparison of run-4's gated per-event log-score
  deltas against the pooled LLM-null deltas using the raw **KS
  distance** with an EMPIRICAL critical value — not asymptotic
  p-values. Calibration ensemble: leave-one-round-out full-geometry
  pseudo-canaries (each round's pool vs the remaining corpus — matching
  run 4's one-geometry-vs-corpus size ratio), never splitting one
  proposal's events across folds (intra-proposal correlation would make
  the null anti-conservative), plus-one empirical p. Measurability
  floor: a pre-registered minimum gated-proposal count per arm; below
  it the canary is INCONCLUSIVE rather than passed. An INCONCLUSIVE
  canary CONSUMES its attempt unless the shortfall is attributable to a
  logged machinery failure (free retries invite retry-until-pass).

### 2.4 Corpus sufficiency checks (pre-registered, mechanical)

Evaluated only at round boundaries (§2.1), all mechanical, no operator
judgment in any trigger. ALL must pass before any criterion is derived:

- **(a) Volume floors**: ≥600 gated proposals in total AND ≥250 per
  stream; ≥300 unique parameter triples; ≥48 complete (pair × arm)
  trajectories per stream (the resampling units of §2.2 — replicates
  drawn from a handful of trajectories are reshuffles, not a sampling
  distribution).
- **(b) Composition stability**: split-half composition rates
  (duplicate / abstained / gated fractions) agree within 3 percentage
  points per class, per stream separately, with no monotone per-round
  trend in any class.
- **(c) crit1 stability**: the selected integer threshold is invariant
  under leave-one-round-out.
- **(d) crit3 stability**: the leave-one-round-out KS critical distance
  has relative range ≤ 10% across folds.
- **(e) Concentration cap**: no single unique parameter triple
  contributes more than 25% of replicate passes (a null dominated by
  one boundary triple is a bootstrap-of-a-handful artifact).
- **(f) Instrument constancy**: the pinned model snapshot identifier
  and instrument version are constant across the entire collection
  window (a mid-corpus model change invalidates the corpus).

Fail ⇒ extend by exactly one round (to the §2.1 cap) and re-derive from
scratch; at the cap ⇒ the §2.1 terminal finding. Never proceed on a
failing corpus.

### 2.5 Endpoint viability (pre-registered gates, not just disclosure)

A recalibrated null around a generator that never passes the gate would
make run 4 a well-calibrated test of nothing. Two mechanical gates
foreclose that path:

1. **Zero-pass corpus ⇒ run 4 does not launch.** If the corpus shows
   zero gate passes at derivation time, the derivation still completes
   and the report publishes the crit1 uncertainty bound (§2.3), but
   run 4 is not launched — mechanically, nothing run 4 could show would
   open block 1 (zero canary passes fails gate 2 below; any canary pass
   flags crit1 at threshold 0 and HALTs). This is a pre-registered
   NON-START: it consumes no attempt. The recorded outcome is the
   terminal criteria-lane finding **"pass-fraction endpoint inviable at
   feasible scale"**, and the forward path is an INSTRUMENT-lane
   amendment (gate, prompt, or proposal space — a new adjudication
   surface), not further criteria-lane recalibration.
2. **Block-1 viability floor.** Block 1 does not open unless the corpus
   and the run-4 canary jointly exhibit ≥5 gate passes — evidence the
   pass-fraction endpoint is measurable at feasible scale. Below the
   floor, block 1 stays closed regardless of crit1–3.

Either way, the derivation report MUST state the structural fact
plainly: with a (near-)zero-pass null, the main experiment's primary
trend statistic (pass-fraction slopes) is structurally weak for this
gate + generator combination — feedback-driven improvement that does
not cross the gate's pass boundary is invisible to it. This is surfaced
to the operator BEFORE block 1 as a named consideration, not buried in
an artifact. The report-only gate-margin diagnostic (§2.3) exists to
accumulate exactly the data an instrument-lane amendment would need.
These are viability findings about the run-4 lineage; they do not
touch run 3's verdict.

### 2.6 Block-1 propagation: procedure bound now, certificate sealed before run 4

The A5 decision-level false-promotion criterion was VALIDATED on the
jitter-null family, but its ceiling — false promotions in ≤4/200
replicates — is anchored to the pre-registered 5% Clopper-Pearson
false-promotion target (kernel doc §A5-3), NOT to the jitter family.
The ceiling therefore does NOT re-derive. What A6 binds:

1. **Procedure (bound now, atomically with the canary criteria):** the
   A5 false-promotion suite re-runs against the LLM-null replicate
   family (§2.2) after sufficiency (§2.4) passes — one null family for
   canary and decision level alike; a staged split (LLM-calibrated
   canary, jitter-calibrated promotion) is an incoherence this clause
   forecloses. The ceiling stays frozen at ≤4/200: satisfiability is
   supported iff the LLM-null suite shows ≤4/200; if it shows >4/200,
   block 1 remains closed — the decision procedure fails calibration,
   and the allowance is never raised to accommodate the observed rate.
2. **Degeneracy branch (pre-registered):** if the decision-level
   statistic is INERT under LLM-nulls (promotion events too rare to
   identify a false-promotion rate at all), block 1 does not open;
   that outcome is reported as a finding, not patched by amendment.
3. **Certificate:** the re-validation is a single deterministic,
   mechanical computation whose result is recorded as a hash-pinned
   calibration certificate (corpus snapshot sha256 + derivation script
   sha256 + resulting verdict), sealed BEFORE any run-4 call. Run 4's
   pre-registration cites the certificate; run-4 results never reopen
   it.
4. **No hostage-taking:** failure of this section blocks block 1 but
   does not invalidate the §2.3 canary re-derivation; crit1–3 stand for
   the run-4 canary regardless.
5. Any corpus extension supersedes all derived criteria AND the
   certificate; run-4 pre-registration must re-pin the new snapshot
   hash.
6. The certificate is issued only on a corpus that passed §2.4
   sufficiency, and block 1 additionally requires the §2.5 viability
   floor.

### 2.7 Firewall (contamination and criteria-fitting)

- **Freeze-before-first-call.** Before the first calibration call, the
  following are frozen by this amendment and its derivation script:
  prompt template hash, model snapshot identity, collection order and
  stream interleave schedule, donor derangement, trajectory resampling
  unit, calibration/ensemble partitions, stopping rule and sufficiency
  constants (§2.1/§2.4), statistics and critical-value algorithms
  (§2.3), tie rules, and all random-seed derivations. Corpus outcomes
  may not cause any change to the generator, gate, criterion
  definitions, or α.
- **Single deterministic derivation.** All criteria derive from one
  deterministic script, stamped with the corpus snapshot sha256, whose
  output is published in the run-4 pre-registration before any run-4
  call. The solo operator cannot self-blind; auditability substitutes
  for blinding: the corpus ledger is append-only and hashed, and
  operator inspection of proposal CONTENTS is prohibited until
  thresholds are sealed.
- **Enumerated corpus uses (whitelist).** The only quantities derivable
  from the corpus: composition bands, the LOGO-KS ensemble, unique-
  triple and gated counts, the concentration statistic, the replicate
  family, crit1/crit2/crit3 derivations, the §2.5 viability counts, the
  §2.6 certificate, and the §2.3 report-only diagnostic. No corpus
  datum enters run-4 scoring, prompts, or feedback.
- **Prompt-inertness.** The corpus is prompt-inert as well as
  verdict-inert: no corpus excerpts, exemplars, or in-context
  calibration examples enter run-4 generation; the generator stays bare
  single-turn; and an operator who has seen corpus composition does not
  hand-tune run-4 prompts (the instrument-frozen clause makes any such
  change invalidate the corpus anyway).
- **Run-3 pilot disclosure.** Using run 3's composition (50% duplicate /
  32% abstain / 0 pass) to PLAN corpus size and floors is disclosed
  pilot use and is the only permitted contact; run-3 records never
  enter the derivation function, the replicate family, or any
  threshold.
- **Disjointness.** Corpus worlds/seeds and run-4 worlds/seeds are
  disjoint (fresh independent draws for run 4, same market-blind
  procedure). No resampled trajectory appears simultaneously in a
  crit3 reference pool and its test fold.
- **Self-referential-calibration defense (stated for the adversarial
  reader).** The LLM-null family is a calibration of the generator's
  own uninformative-feedback behavior, not a target performance level.
  The criteria test comparability (the LLM vs its own null), not
  attainment of a performance bar. The jitter null was an external null
  that did not describe the generator; calibrating to the generator's
  own null behavior is the correction, not a relaxation. Likewise,
  the "all-zero ⇒ UNMEASURABLE, does not flag" rule is written after
  run 3 but binds only run 4 under a fresh attempt cap, and it replaces
  a statistic whose run-3 behavior was a VERIFIED vacuous tie (§1 F2).
- **Instrument frozen; ordering freeze.** Any instrument change after
  corpus collection begins invalidates the corpus. Once collection
  begins, A6 itself is frozen: any further criteria change is a new
  amendment applicable only to a run-5 lineage, never to run 4.
- **Deviation rule.** Any post-corpus change to criteria, constants, or
  script is a protocol deviation requiring a new adjudicated amendment
  — never a silent edit.

## 3. Cost and sequencing

1. Adjudication + operator sign-off of this draft (the §2.1 minimum,
   cap, §2.4 constants, and §2.5 viability floors are the sign-off
   surface).
2. **Freeze the derivation script** — the full mechanical function
   corpus → {sufficiency verdicts, crit1/2/3, viability counts, §2.6
   certificate} — and record its hash. No calibration call is made
   before this hash exists (§2.7 freeze-before-first-call, made an
   explicit step: thresholds are a pure function of sealed corpus +
   frozen code).
3. Calibration corpus: 3–6 rounds of 1,280 calls (3,840–7,680 calls,
   ≈7.2–14.4 h wall; CLI subscription; resumable; refusal floors
   armed).
4. LLM-null replicate suite (≥1,000 replicates, CPU-only, hours).
5. Sufficiency checks → run the frozen derivation → §2.5 viability
   gates → §2.6 certificate → run-4 pre-registration section (fresh
   canary, fresh attempt cap, the proven instrument).
6. Only then: block-1 eligibility per §2.5 + §2.6.
