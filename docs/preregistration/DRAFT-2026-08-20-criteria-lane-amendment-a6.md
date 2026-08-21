# Criteria-lane amendment A6: the LLM-calibrated null family (filed 2026-08-20)

**Status: SIGNED OFF — IN FORCE.** Operator sign-off 2026-08-20 16:51 EDT
(dro), on the panel-adjudicated text (7-leg consult + 7-leg merge review,
2026-08-20; adjudication record attached to PR #1925). The §4 freeze
record below completes §3 step 2; the filename retains its historical
`DRAFT-` prefix for link stability — this header is authoritative.

**Lane.** This is the CRITERIA-lane amendment the run-3 binding HALT
pre-registered as its consequence — a change to how the canary's (and
block 1's) reference distributions are calibrated. It is prospective only.
Run 3 remains HALT and its data are excluded from every quantity derived
hereunder; A6 repairs calibration prospectively only; run 4 is a fresh
attempt under a fresh cap. Per the 2026-08-20 operational amendment's
finality clause, A6 cannot amend, re-run, supersede, or convert run 3's
HALT, and it cannot reuse run 3's data under new criteria — not for
verdicts and not for calibration. (The records-vs-strings boundary of
that exclusion is defined in §2.1; the permitted historical-rationale
citations are defined in §2.7.)

**Terminology.** "Run 4" is the NEXT canary run (the successor attempt
lineage); block 1 is the separate main-experiment stage that only §2.5 +
§2.6 can open. "Gated" = a proposal actually evaluated by the frozen
gate, i.e. the gate-FAIL and pass classes together; duplicates,
abstentions, and invalid artifacts never reach the gate.

**What does NOT change**: the §2 claim and falsifier, the ITT slot
taxonomy, the frozen gate and its bootstrap, the geometry, K=8 / H=2 /
20 slots/block, the market-blind A1-12 construction, the bare single-turn
instrument (proven clean on run-3 attempt 3), the A5 decision-level
false-promotion ceiling — k ≤ 4 false promotions over the accepted
replicate band n ∈ [190, 200], anchored to the 5% Clopper-Pearson
target, not to any null family (§2.6) — and run 3's verdict.

## 1. The three findings this amendment answers, each traceable to run 3

**F1 (crit3, the real finding).** The LLM generator's gated per-event
log-score deltas failed the KS comparability criterion against the pooled
jitter-null distribution (n=10,504 vs 11.5M). The jitter family — a
lognormal-parameter prior drawn per proposal — does not share the LLM's
marginal behavior: run 3's composition was **323 duplicate / 207
abstained / 104 gate-FAIL / 6 invalid_artifact / 0 pass = 640/640 slots**
(104 gated per the Terminology definition). Every threshold calibrated
on jitter nulls therefore describes a generator that does not exist in
this experiment.

**F2 (crit2, a design degeneracy — found post-verdict, verified in
code).** With ZERO gate passes in all 16 (pair × block) pass-count
cells, every pass-fraction slope is 0, all K=8 per-pair deltas are 0,
and the ties-included attainment rule fires vacuously
(`_attains_signflip_max([0.0]*8) is True`). The "1/256 false-flag floor"
holds only conditional on a nonzero delta vector; on the jitter-null
pool itself, ~60% of replicates had zero max-passes and would auto-flag
the same way (a run-3 closeout-record quantity, cited as historical
rationale per §2.7). crit2's run-3 FAIL is therefore a degenerate tie,
not detected A-vs-F asymmetry. (Run 3's HALT does not depend on this —
crit3 failed independently — and the HALT binds regardless.)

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
(`generators.py::LlmDensityGenerator`, `feedback_window=24` — so at
block-2 slots the window still shows late block-1 verdicts) and both
feedback history and the dedup fingerprint set persist ACROSS the two
blocks of a trajectory (`runner.py::PairState` — never reset per block);
the two arms of a pair share the same event window (worlds); and gate
pass/fail is bootstrap-seed-dependent at the `min_lb > 0` boundary
(#1782 RC2 — identical proposals flipped under different B=2,000
resample draws), so every pass count below names its basis: COLLECTION
passes (the durable-ledger verdicts recorded at collection time) or
REPLICATE passes (fresh-seed replay outcomes; boundary flips under
fresh seeds are part of the null variance crit1 calibrates). A 20-slot
block is NOT a self-contained unit; the atomic behavioral unit is the
whole (pair × arm) 40-slot trajectory.

### 2.1 Calibration corpus (real LLM calls, pre-registered, verdict-inert)

A dedicated collection run gathers the generator's proposals under the
same bare single-turn instrument, in two streams. Each round collects
**16 intact 40-slot (pair × arm) trajectory units per stream** (8 pair
indices × 2 arm positions — a full canary's worth of trajectory units;
NOT "one geometry per stream": the canary itself is 640 calls total
across both arms). Worlds are drawn fresh per round per (pair, block,
slot) index and are SHARED by the two streams at the same index — the
real design's shared-worlds property; behavioral response to world
difficulty is no-skill behavior and belongs in the null.

- **F-stream**: feedback-free calls — the frozen arm's exact condition.
- **A-null-stream**: real LLM calls under **yoked-donor scrambled
  feedback**. Within each round, every A-null trajectory unit is
  assigned one F-stream donor unit by the frozen cyclic-shift
  derangement σ(i) = i+1 (mod 16) on the trajectory collection index
  (a derangement over units — feedback sourcing ONLY; it is never a
  resampling relationship, see §2.2). The verdict classes the A-null
  generator sees are a pre-drawn permutation of the donor's REALIZED
  verdict classes, permuted within each (pair × block) cell (an
  unconstrained permutation — fixed points allowed), revealed
  sequentially with slot-index-aligned history (slot *t* shows the
  donor-derived history for slots < *t*, including prior-block donor
  history — matching the real 24-verdict window's block crossing).
  The real arm's feedback payload is the bare verdict-class token
  sequence (verified in source: `runner.py::_feed` appends
  `VerdictClass` values only), so the permuted class sequence is
  byte-identical in format. Feedback is therefore present,
  marginal-correct, and history-length-correct, with zero contingency
  between the generator's own proposals and the verdicts shown. Never
  a fitted/parametric verdict distribution, never jitter-null verdicts
  (an alien feedback distribution the real arm would never see), never
  the A-null stream's own verdicts.
- **Collection schedule (frozen, genuinely interleaved, causally
  valid):** within each round, units are collected in the lagged
  alternating order F₁, F₂, A₁, F₃, A₂, F₄, A₃, …, F₁₆, A₁₅, A₁₆ —
  every A-null unit launches only after its donor (F at index σ(i))
  has completed, both streams span the entire collection window (max
  lag 2 units), and time-of-day/provider drift cannot masquerade as a
  stream difference. There is no two-phase (all-F-then-all-A) schedule;
  that would be the maximal drift confound.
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
in rounds of 1,280 calls (640 per stream, as defined above):

- Minimum **3 rounds (3,840 calls, ≈7.2 h)** before the first
  sufficiency evaluation (§2.4). Checks run only at round boundaries.
- While any §2.4-extendable check fails and fewer than **6 rounds** have
  been collected: collect one more round and re-derive everything from
  scratch on the full corpus (no incremental or selective tuning).
- Hard cap **6 rounds (7,680 calls, ≈14.4 h)**. If §2.4-extendable
  checks still fail at the cap, the result is the TERMINAL finding
  **"null family unstable at feasible scale"**: run 4 does not open,
  and there is no discretionary extension. (A fixed size with "extend
  by amendment" was considered and rejected: post-corpus extension
  decisions are post-data criterion design.)

### 2.2 Null replicates (machinery-only, like today's nulls)

Replicates resample the corpus at the **intact (round, pair index, arm
position) trajectory-unit** level. A pseudo-canary draws, with
replacement, 8 units uniformly from the pooled corpus units; for each
drawn unit, the **F-stream trajectory of that unit becomes the frozen
arm and the A-null-stream trajectory of the SAME unit becomes the
adaptive arm** — pair-mates by construction, sharing world draws
(§2.1), so the cross-arm shared-world correlation of the real design is
preserved. The donor derangement plays NO role in replicate assembly
(it is feedback sourcing only; assembling donor+recipient together
would pair trajectories from different worlds). Drawn trajectories
replay through the frozen gate with fresh gate-bootstrap seeds —
coherent precisely because A-null feedback is exogenous by construction
(§2.1): no later proposal was conditioned on a verdict the replay
changes. Sub-trajectory splicing (slot- or block-level resampling) is
PROHIBITED — the 24-verdict window and the cross-block dedup state make
a 20-slot block non-self-contained, and a spliced sequence fabricates
(proposal × history) pairings the LLM never produced. DUPLICATE status
is re-computed on each replayed trajectory as a consistency assertion
(it must reproduce, since trajectories are intact). Outcome worlds are
unchanged (incumbent-generated). **Exactly R = 1,000 replicates**
(CPU-only; fixed exactly — not a floor — so the certificate is
deterministic and post-result continuation is impossible; replicate
count tightens Monte Carlo error but adds no corpus information — the
§2.4 corpus floors are the real support), seeds derived from the frozen
master seed per §2.8, per-shard artifacts, the same pooling/provenance
discipline as run 3's nulls, every artifact stamped with the corpus
snapshot sha256.

### 2.3 Re-derived criteria for the NEXT canary (run 4, fresh section)

- **crit1**: threshold = 95th percentile (order-statistic convention,
  §2.8) of max arm-block REPLICATE pass counts under LLM-null
  replicates, with an uncertainty-aware zero-pass rule: if the corpus
  shows zero COLLECTION passes among G gated proposals, threshold 0 is
  NOT accepted on the raw quantile alone — the derivation must compute
  and publish BOTH (a) the one-sided 95% upper bound on the
  per-gated-proposal pass rate (rule of three, ≈3/G; the §2.4 floor
  G ≥ 600 bounds it at ≲0.5%) and (b) the implied canary-LEVEL
  worst-case flag probability, 1 − (1 − 3/G)^{n_g} with n_g the
  canary's expected gated count — which is NOT 0.5% and is
  substantially higher (at run-3-like gating, tens of percent); (b) is
  one reason §2.5's launch gate exists. The failability precondition
  is retained (the threshold must sit strictly below the attainable
  maximum).
- **crit2** (the F2/F3 repair): the sign-flip exchangeability test is
  REPLACED by an empirical reference against the LLM-null replicate
  distribution. Two pre-registered component statistics of the per-pair
  slope-delta vector δ (K=8): T_mean = |mean(δ)| (global drift) and
  T_max = max_i |δ_i| / s_i (studentized per-pair, with s_i the
  replicate SD floored at s_min per §2.8). Each maps to a conformal
  empirical tail probability p = #{family T ≥ T} / (R + 1) — the
  self-count IS the plus-one, so a calibration member's p is exactly
  exchangeable with run-4's external scoring
  p_obs = (1 + #{family ≥ T_obs}) / (R + 1); ties toward the tail,
  two-sided via the absolute statistics. The binding statistic is the
  calibrated MINIMUM of the two component rank-p's — equivalently the
  calibrated maximum of the two component STATISTICS: the UNION
  alternative (Tippett combiner), flagging an observation extreme in
  EITHER the global-drift or the single-pair sense, with multiplicity
  handled natively by calibrating the min-p's own replicate
  distribution; flag level α_crit2 per §2.8. *(ERRATUM, recorded
  2026-08-20 pre-collection, see §4: this sentence originally read
  "bootstrap-calibrated MAX of the two component rank-p's" — a
  p-space/T-space transcription slip of the adjudicated "calibrated
  maximum of two statistics". An intersection reading could never flag
  a pure global-drift effect, defeating the two-component design; the
  frozen code implements the union, and a fixture where the two
  constructions disagree is pinned by test.)* Mahalanobis distance is
  rejected (near-singular 8×8 covariance under sparse-pass nulls).
  Degeneracy taxonomy (pre-registered, three statuses):
  1. **UNMEASURABLE** — the OBSERVED vector is all-zero, OR total run-4
     canary COLLECTION passes < 5: reported, NOT passed, NOT failed,
     and does not flag (the zero vector is the null minimum; run 3's
     defect was attainment-at-max-with-ties, which this construction
     eliminates — non-flagging is the right action; UNMEASURABLE is
     the honest label, since the slope functional was barely or never
     observed). A canary with crit2 UNMEASURABLE is NEVER citable as
     having validated the slope contrast — comparability evidence then
     rests on crit1 + crit3 alone.
  2. **INERT** — the NULL distribution is so concentrated (or the
     granularity so coarse) that no rejection region exists at α_crit2:
     crit2 is reported with the minimum flaggable effect and is NEVER
     citable as affirmative evidence of comparability.
  3. **NULL-UNSTABLE** — the calibrated critical value fails the
     §2.4(g) leave-one-round-out invariance check: routes to the §2.4
     insufficiency path.
  The evidentiary weight a quiet crit2 cannot carry is enforced by the
  never-citable rules here and by §2.5's launch gate and §2.6's
  degeneracy branch at the decision level, where it has teeth.
  **Report-only diagnostic (pre-registered now, non-binding):** a
  continuous ITT gate-margin trend statistic (per-pair slope delta of
  mean gated `min_leg_lb` margin; a (pair, block) cell with zero gated
  proposals reports the cell as N/A and the pair's delta as undefined —
  excluded from the reported aggregate, never imputed) is computed and
  reported alongside crit2 in both calibration and run 4 — it remains
  measurable in the zero-pass regime and is the designated candidate
  for a future criteria lane; choosing it post-hoc after seeing run-4
  data would be post-data criterion design, hence it is named now and
  binds nothing.
- **crit3**: two-sample comparison of run-4's gated per-event log-score
  deltas against the pooled LLM-null deltas using the raw **KS
  distance** with an EMPIRICAL critical value — not asymptotic
  p-values. Calibration ensemble: leave-one-round-out (LOGO)
  full-geometry pseudo-canaries — per held-out round, N_pc pseudo-
  canaries (§2.8) assembled by the §2.2 draw rule restricted to that
  round's units, each compared against the reference pool built from
  the REMAINING rounds; fold statistics pool into one empirical
  distribution. This is a CONSERVATIVE APPROXIMATION of run 4's
  one-geometry-vs-corpus configuration (the held-out pool is a larger
  fraction of the reference than run 4's will be), not an exact match.
  One proposal's ~100 events are never split across folds
  (intra-proposal correlation would make the null anti-conservative);
  plus-one empirical p at flag level α_crit3 (§2.8). Measurability
  floor: minimum gated-proposal count per arm n_gate_floor (§2.8);
  below it the canary is INCONCLUSIVE rather than passed. An
  INCONCLUSIVE canary CONSUMES its attempt unless the shortfall is
  attributable to a logged machinery failure, defined STRICTLY as:
  (1) an instrument refusal per `evaluate_instrument_refusal`, (2) a
  harness ERROR-class slot fault, or (3) ledger corruption. High
  abstention or duplication is generator behavior, not machinery
  failure, and never qualifies (free retries invite retry-until-pass).

### 2.4 Corpus sufficiency checks (pre-registered, mechanical)

Evaluated only at round boundaries (§2.1), all mechanical, no operator
judgment in any trigger. **Evaluation order is frozen:** first
(a)/(b)/(f) — extendable per §2.1 on failure; then the §2.5 viability
floor — NOT extendable (§2.5); then (c)/(d)/(e)/(g) — extendable per
§2.1 on failure. The LOGO quantities computed for (c)/(d)/(g) are
PROVISIONAL, run solely to evaluate sufficiency; sealed criteria exist
only after all checks pass, and provisional values are never citable or
usable as run-4 thresholds. ALL must pass before any criterion is
sealed:

- **(a) Volume floors** (COLLECTION basis): ≥600 gated proposals in
  total AND ≥250 per stream; ≥300 unique parameter triples; ≥48
  complete (pair × arm) trajectory units per stream. The 48-unit floor
  equals exactly 3 rounds × 16 — zero slack at the minimum is
  INTENTIONAL: a single incomplete trajectory forces a fourth round.
- **(b) Composition stability** (COLLECTION basis): split-half
  composition rates over ALL FIVE ITT classes (duplicate / abstained /
  gate-FAIL / invalid_artifact / pass) agree within 3 percentage points
  per class, per stream separately (split = even vs odd trajectory
  collection index, §2.8), with no monotone per-round trend in any
  class (monotone = strictly increasing or strictly decreasing across
  all collected rounds).
- **(c) crit1 stability**: the selected integer threshold is invariant
  under leave-one-round-out.
- **(d) crit3 stability**: the LOGO KS critical distance has relative
  range ≤ 10% across folds (denominator: median across folds, §2.8).
- **(e) Concentration cap** (REPLICATE basis): no single unique
  parameter triple contributes more than 25% of replicate passes (a
  null dominated by one boundary triple is a bootstrap-of-a-handful
  artifact).
- **(f) Instrument constancy**: the pinned model snapshot identifier
  and instrument version are constant across the entire collection
  window (a mid-corpus model change invalidates the corpus).
- **(g) crit2 stability**: the crit2 calibrated critical value is
  invariant under leave-one-round-out (relative range ≤ 10%, same
  convention as (d)); failure routes crit2 to NULL-UNSTABLE and this
  check to the extension path.

Fail (extendable checks) ⇒ extend by exactly one round (to the §2.1
cap) and re-derive from scratch; at the cap ⇒ the §2.1 terminal
finding. Never proceed on a failing corpus. Extension happens ONLY
here, before criteria seal — there is no post-derivation extension
path (§2.6.5 covers only re-derivation triggered during this adaptive
phase).

### 2.5 Endpoint viability (pre-registered launch gate, not just disclosure)

A recalibrated null around a generator that never passes the gate would
make run 4 a well-calibrated test of nothing. One mechanical gate
forecloses that path:

1. **Launch gate: corpus COLLECTION passes ≥ 5, else run 4 does not
   launch.** If the corpus shows fewer than 5 collection-basis gate
   passes at derivation time, the derivation still completes and the
   report publishes the crit1 uncertainty bounds (§2.3), but run 4 is
   not launched — a canary lineage whose null family cannot exhibit
   the pass event at feasible scale has nothing for the pass-fraction
   endpoint to measure. This is a pre-registered NON-START: it consumes
   no attempt. The recorded outcome is the terminal criteria-lane
   finding **"pass-fraction endpoint inviable at feasible scale"**, and
   the forward path is an INSTRUMENT-lane amendment (gate, prompt, or
   proposal space — a new adjudication surface), not further
   criteria-lane recalibration and not corpus extension (passes are
   not collectable-on-demand; extending a pass-starved corpus in hope
   is retry-until-viable).
2. **Consolidated block-1 opening condition (necessary AND
   sufficient):** block 1 opens only if ALL hold — the corpus passed
   every §2.4 check; the §2.5 launch gate passed (corpus collection
   passes ≥ 5); run 4 launched and returned a CONCLUSIVE, non-flagging
   canary under crit1–3 (no crit1 flag, no crit2 flag, no crit3 flag,
   not INCONCLUSIVE); and the §2.6 certificate exists, supports
   satisfiability, and is not A5-INERT. Nothing else opens block 1.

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
jitter-null family, but its ceiling — **k ≤ 4 false promotions over the
accepted replicate band n ∈ [190, 200]** — is anchored to the
pre-registered 5% Clopper-Pearson false-promotion target
(`docs/preregistration/2026-08-07-rsi-kernel-v1.1.md` §A5-3), NOT to
the jitter family. The ceiling therefore does NOT re-derive, and the
band form is deliberate: 4 promotions at n=195 is INSIDE the ceiling —
a strict "≤4/200" fraction reading would wrongly close block 1. What
A6 binds:

1. **Procedure (bound now, atomically with the canary criteria):** the
   A5 false-promotion suite re-runs against the LLM-null replicate
   family (§2.2) after sufficiency (§2.4) passes — one null family for
   canary and decision level alike; a staged split (LLM-calibrated
   canary, jitter-calibrated promotion) is an incoherence this clause
   forecloses. The ceiling stays frozen: satisfiability is supported
   iff the LLM-null suite shows k ≤ 4 over an accepted n ∈ [190, 200];
   if it shows k > 4, block 1 remains closed — the decision procedure
   fails calibration, and the allowance is never raised to accommodate
   the observed rate.
2. **Degeneracy branch (pre-registered):** the decision-level statistic
   is **A5-INERT** iff every one of the R LLM-null replicates yields
   zero promotion events (the false-promotion rate is unidentifiable).
   A5-INERT ⇒ block 1 does not open; that outcome is reported as a
   finding, not patched by amendment.
3. **Certificate:** the re-validation is a single deterministic,
   mechanical computation whose result is recorded as a hash-pinned
   calibration certificate (corpus snapshot sha256 + derivation script
   sha256 + resulting verdict), sealed BEFORE any run-4 call. Run 4's
   pre-registration cites the certificate; run-4 results never reopen
   it.
4. **No hostage-taking:** failure of this section blocks block 1 but
   does not invalidate the §2.3 canary re-derivation; crit1–3 stand for
   the run-4 canary regardless.
5. Any corpus extension (which can occur only during the §2.4 adaptive
   phase, before criteria seal) supersedes all derived criteria AND
   the certificate; run-4 pre-registration must re-pin the new
   snapshot hash.
6. The certificate is issued only on a corpus that passed §2.4
   sufficiency; block 1 opens only per the consolidated §2.5.2
   condition.

### 2.7 Firewall (contamination and criteria-fitting)

- **Freeze-before-first-call.** Before the first calibration call, the
  following are frozen by this amendment and its derivation script:
  prompt template hash, model snapshot identity, the §2.1 collection
  schedule and donor derangement, trajectory-unit resampling rule,
  calibration/ensemble partitions, stopping rule and sufficiency
  constants (§2.1/§2.4), statistics, flag levels, and critical-value
  algorithms (§2.3/§2.8), tie rules, and all random-seed derivations.
  Corpus outcomes may not cause any change to the generator, gate,
  criterion definitions, or any α.
- **Single deterministic derivation.** All criteria derive from one
  deterministic script, stamped with the corpus snapshot sha256, whose
  output is published in the run-4 pre-registration before any run-4
  call. The solo operator cannot self-blind; auditability substitutes
  for blinding: the corpus ledger is append-only and hashed, and
  operator inspection of proposal CONTENTS is prohibited until
  thresholds are sealed.
- **Enumerated corpus uses (whitelist).** The only quantities derivable
  from the corpus: composition rates and bands, the LOGO ensembles,
  unique-triple / gated / trajectory-unit counts, the concentration
  statistic, the replicate family, crit1/crit2/crit3 derivations, the
  §2.5 viability count, the §2.6 certificate, and the §2.3 report-only
  diagnostic. No corpus datum enters run-4 scoring, prompts, or
  feedback.
- **Prompt-inertness.** The corpus is prompt-inert as well as
  verdict-inert: no corpus excerpts, exemplars, or in-context
  calibration examples enter run-4 generation; the generator stays bare
  single-turn; and an operator who has seen corpus composition does not
  hand-tune run-4 prompts (the instrument-frozen clause makes any such
  change invalidate the corpus anyway).
- **Run-3 contact rule.** No run-3 record is an INPUT to the corpus,
  the replicate family, any threshold, the certificate, or any run-4
  verdict. Aggregate run-3 facts — the five-class composition, the
  crit3 sample sizes, the ~60% zero-max-pass degeneracy rate — are
  closeout-record citations used solely as disclosed historical
  rationale (§1) and as planning inputs for corpus size and floors
  (§2.1/§2.4); they are never evaluated under A6 criteria and never
  enter the derivation function.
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

### 2.8 Frozen constants and conventions (part of the sign-off surface)

| Constant | Value | Used by |
|---|---|---|
| α_crit2 (flag level, calibrated max-p) | 0.05 | §2.3 crit2 |
| α_crit3 (flag level, empirical KS) | 0.05 | §2.3 crit3 |
| s_min (crit2 studentization floor) | 0.025 (half of one slope quantum: pass fractions move in steps of 1/20, so slope deltas below 0.05 are sub-resolution; s_i below half a quantum is Monte Carlo noise) | §2.3 crit2 |
| n_gate_floor (crit3 per-arm gated minimum) | 30 gated proposals per arm | §2.3 crit3 |
| R (replicates) | exactly 1,000 | §2.2, §2.6 |
| N_pc (LOGO pseudo-canaries per held-out round) | 400 | §2.3 crit3, §2.4(d) |
| Empirical quantile convention | order statistic at ⌈q·N⌉, no interpolation | crit1, crit3, all tails |
| Tie convention | ties count toward the tail (conservative), plus-one everywhere | all empirical p |
| Split-half definition (§2.4(b)) | even vs odd trajectory collection index, within stream | §2.4(b) |
| Monotone-trend definition (§2.4(b)) | a class rate strictly increasing or strictly decreasing across ALL collected rounds | §2.4(b) |
| Relative-range denominator (§2.4(d)/(g)) | median across LOGO folds | §2.4(d)/(g) |
| Concentration threshold (§2.4(e)) | 25% of replicate passes, single unique triple | §2.4(e) |
| Viability floor (§2.5) | 5 collection-basis corpus gate passes | §2.5 |
| Seed derivations | all streams (collection order, permutations, replicate draws, gate-bootstrap) derive from one frozen master seed via BLAKE2b domain separation, recorded in the derivation script | everywhere |

These values are adjudicated HERE, not chosen at script-freeze time;
the derivation script must embed them verbatim, and any mismatch
between script and table is a §2.7 deviation.

## 3. Cost and sequencing

1. Adjudication + operator sign-off of this draft (the §2.1 minimum,
   cap, §2.4 constants, §2.5 launch floor, and the §2.8 table are the
   sign-off surface).
2. **Freeze the derivation script** — the full mechanical function
   corpus → {sufficiency verdicts, crit1/2/3, viability count, §2.6
   certificate} embedding the §2.8 table verbatim — and record its
   hash. No calibration call is made before this hash exists
   (thresholds are a pure function of sealed corpus + frozen code).
3. Calibration corpus: 3–6 rounds of 1,280 calls (3,840–7,680 calls,
   ≈7.2–14.4 h wall; CLI subscription; resumable; refusal floors
   armed).
4. LLM-null replicate suite (R = 1,000, CPU-only, hours).
5. Sufficiency checks in the §2.4 frozen order (including the §2.5
   launch gate) → run the frozen derivation → §2.6 certificate →
   run-4 pre-registration section (fresh canary, fresh attempt cap,
   the proven instrument).
6. Only then: run 4; block-1 eligibility strictly per the consolidated
   §2.5.2 condition.

## 4. Sign-off and freeze record (2026-08-20)

**Sign-off (§3 step 1):** operator (dro), 2026-08-20 16:51 EDT, on the
panel-adjudicated text. The sign-off surface (§2.1 minimum/cap, §2.4
constants, §2.5 launch floor, §2.8 table) is accepted as written.

**Derivation-script freeze (§3 step 2):** the full mechanical function
corpus → {sufficiency verdicts, crit1/2/3, viability, §2.6 certificate}
is implemented, TDD-verified (32 pinned behaviors incl. the spliced-
fixture RED case, the failability mutation, the A5 band arithmetic, and
the script/table conformance assert), and frozen as the following files
at the sha256s recorded here. No calibration call may be made except
through an instrument whose checkout matches these hashes; any change
is a §2.7 deviation applicable only to a run-5 lineage.

| Frozen file | sha256 |
|---|---|
| `scripts/rsi_derive_criteria_v2.py` | `204a26bdecaa0e1c70e28de56297b8a606ce4149f39a195083bb4af86cec289b` |
| `src/sibyl/research/rsi_experiment/a6_constants.py` | `b4416a596f815eaef97060e6d27af7237bf07dd0048f37406ade1ae517df9336` |
| `src/sibyl/research/rsi_experiment/corpus.py` | `b8582f0c81fed0afd140e1e50df2e31b836daaf5c4bbe24d1277a0c500e5a39a` |
| `src/sibyl/research/rsi_experiment/llm_nulls.py` | `d0ac9ee47a1c8cdbf2c9b94947a544bb1c5a8a2ce2153278c885564af31b05cc` |
| `src/sibyl/research/rsi_experiment/corpus_sufficiency.py` | `850316e9183691b4caa78b0a78a36217cf0c6f9a5b41ef390dcf8259399817bd` |
| `src/sibyl/research/rsi_experiment/derivation.py` | `aafff0a0274e4978ebea19ea97b4bb0618d334752521c02fcf61b1d3aa157d65` |

The hashes above supersede the PR #1928 first-commit values: a 7-leg
panel review of the frozen code (adjudication attached to the PR) drove
one statistical correction (the conformal rank-p self-count — Grok),
one recorded ERRATUM (§2.3's crit2 combiner wording — the code's union
construction is the adjudicated statistic), and a hardening pass
(phantom-row/terminal-status/params-schema loader refusals, pool-basis
corpus statistics, `max_rounds` enforcement, exact-N_pc LOGO folds,
capped-and-total crit1 bounds, the TERMINAL-UNSTABLE-at-cap wiring,
replay dimension sealing). All pre-collection; zero calibration calls
have been made under ANY hash set.

Base seed for every derived stochastic stream: `20260820` (the script's
`DEFAULT_BASE_SEED`; recorded in every derivation report's provenance).
The §2.8 table is embedded verbatim in the script (`SCRIPT_CONSTANTS`)
and asserted equal to the library's canonical `A6_CONSTANTS` at startup
— a mismatch aborts before any computation.

**Still open before collection begins:** the C1 corpus collector
(`scripts/rsi_collect_corpus.py`) — it conforms to the frozen corpus
schema and makes the calibration calls, which are only now permitted;
it is a separate PR and cannot alter anything recorded here.

### §4 addendum — collection-instrument freeze (operator "go on
collection", 2026-08-20 18:38 EDT)

The C1 collector is built (TDD; 177 package tests; hardened by a 5-lens
adversarial verification workflow whose adjudication is attached to its
PR) and the COLLECTION-INSTRUMENT surface is frozen alongside the §4
table. The driver's tripwire verifies BOTH tables before any calibration
call, requires a clean working tree, asserts the verified tree is the
executing tree, and refuses provenance drift across relaunches. The §4
base seed 20260820 is hardcoded — there is no seed flag.

| Frozen instrument file | sha256 |
|---|---|
| `src/sibyl/research/rsi_experiment/collector.py` | `38669d0c4256ce02760d13a388401193b2680e9477115a693fc9ea7b155d6c8b` |
| `src/sibyl/research/rsi_experiment/generators.py` | `4c8ccf1aafebc1130d79fd2420e8c9730089ed60d8ade48bddecd560758bc8e2` |
| `src/sibyl/research/rsi_experiment/runner.py` | `95b3e3267019edd94da1b8b8dc510ad894d621a936fa803a25b96dc7f52336af` |
| `src/sibyl/research/rsi_experiment/gate.py` | `8ae5eb29596b798ae4daba2444c7e6bf6f9d5247f0d06b22ac7eac6c9c9d362a` |
| `src/sibyl/research/rsi_experiment/state.py` | `2cdf3f2b006f54e2ac18af79d0a0f797849c350daa9c669520fe7dbd9b282794` |
| `src/sibyl/research/rsi_experiment/canary.py` | `84572e12fca3cf529b22540cac7ae9fda6ba695230046d633b1820e3692c2b3c` |
| `src/sibyl/research/rsi_experiment/worlds.py` | `204d77041575f9095aafea2dbf49b0c7a65055c6a8f779fbc5eb132572959de6` |
| `scripts/rsi_collect_corpus.py` (driver; cannot self-verify — recorded here + in provenance) | `a56a3f1618e1b5fc4f8291f3cdee2d4718791538abd0185d76f50d4fc26484f1` |

*(Mid-collection instrument repair — 2026-08-21, the round-3 boundary
crash. The frozen `_strictly_monotone` helper used
`zip(series, series[1:], strict=True)`: the pairwise idiom is
inherently length-mismatched, and `all()` short-circuits on any False,
so the ValueError fired exactly and only when a per-round series WAS
strictly monotone — the instrument could not emit the §2.4(b) verdict
on the entire input class it exists to detect. The repair (drop
`strict=True`; `corpus_sufficiency.py` `6c233e83…` → `850316e9…`) is an
INPUT-INDEPENDENT crash fix: the §2.4(b) definition, statistic, band,
and every constant are unchanged; for every input the repaired function
returns exactly what the pre-registered definition states, and no
corpus datum influenced the change's direction — the crash itself
proves the repaired check will FLAG the current corpus (the
conservative direction; a flagged composition can only extend
collection or terminate, never hasten a seal). §4's "any change is a
§2.7 deviation applicable only to a run-5 lineage" clause, read
literally, would make run 4 impossible under ANY repaired instrument —
an incoherent reading for a crash whose fix exercises no degree of
freedom; the §2.7 firewall's operative concern (corpus outcomes may not
change generator, gate, criterion definitions, or any α) is untouched.
The three collected rounds were produced entirely under the unchanged
COLLECTION identity; the driver's provenance continuity now refuses on
collection-identity drift and records derivation-surface supersessions
(the split this note rides in on). A 7-leg panel (PR #1935, adjudication
attached) confirmed the equivalence proof — the frozen code could never
return True, so the repair's total behavioral delta is {crash → flag} on
exactly the detection class, and boundaries 1–2 completed on the
short-circuit path, which is bit-identical pre/post repair, so every
historical decision that shaped the corpus is invariant — and drove two
hardenings: key-set asymmetry in the identity comparison now refuses
regardless of key class (a missing derivation key previously sailed
through as supersession), and every supersession launch must carry this
note's ruling reference into the durable provenance record (blank ref
refuses). Membership of every identity key is pinned by test in both
drift directions.

PROPOSED RULING (for operator signature): an input-independent crash
repair whose verdict-content is provably equivalent on every input the
frozen instrument could evaluate, whose only new emission is the
pre-registered flag, and whose first verdict on the existing corpus is
predetermined and ADVERSE to sealing, is a recordable derivation-surface
supersession on the same lineage — not the §2.7 deviation the run-5
clause addresses, whose operative concern (corpus outcomes changing
generator, gate, criterion definitions, or α) is untouched. This
precedent covers ONLY such repairs; any change failing any of those
three conditions remains a run-5-lineage deviation. RULING — signed:
operator (dro), 2026-08-21 08:57 EDT ("looks good proceed"), on the
panel-adjudicated PR #1935 text. The repaired instrument is authorized
to run against the attempt2 lineage.)*

*(Third and final launch-reality scoping: gmk's runtime-state
architecture deliberately sets skip-worktree on 369 tracked seed files
— all under `data/` and `models/`. The index-flag check now applies the
SAME allowlist criterion (off sys.path, outside the instrument's
read-closure): a flag under those trees passes, a flag on any
source/instrument path still refuses. Panel round 7 tightened the
carve-out to the two tags that architecture actually produces — `S`
skip-worktree, `h` assume-unchanged; any OTHER non-normal index state
(unmerged, removed, …) refuses everywhere, including under the
allowlisted trees — and pinned `core.quotepath=false` on both porcelain
reads so C-quoted filenames cannot produce spurious refusals (the
quoting edge fails CLOSED, but a wedge is a wedge). The allowlist
promotion rule stands: if the instrument ever reads either tree, the
prefix comes off and the inputs get sha-pinned — the geometry-npz
precedent.)*

*(Final pre-launch touch: the untracked allowlist gained `models/` —
gmk's 39 PG-registry model artifacts, the same non-importable-data
class as `data/` and equally unread by the instrument; the adjudicated
allowlist PATTERN (dir prefixes over non-importable trees, closure
audit as backstop) is unchanged. First live tripwire run on gmk
verified all §4 + instrument hashes ✓ before this guard refusal.)*

*(Driver hash updated once more pre-launch, panel-adjudicated (PR
#1930, 7/7): gmk's 49 untracked runtime artifacts under `data/` were
blocking the clean-tree guard. A blanket untracked exclusion was
REJECTED by the panel (import shadowing / startup hooks / untracked
data are exactly what the old guard accidentally covered). Landed
instead: a narrow allowlist — untracked files pass ONLY under the
non-importable `data/` tree; tracked modifications and untracked files
anywhere else still refuse — plus an sys.path[0] strip before any
import, an import-closure audit (every module executing from inside the
repo must be git-TRACKED), and a skip-worktree/assume-unchanged index
check. The instrument's runtime-read closure is: the sha-pinned
geometry artifact and its own gitignored out-dir — nothing else.)*

The collector/driver hashes above supersede the first-commit values of
PR #1929: the external 7-leg panel review drove a hardening round
(process lock, per-complete-round refusal re-evaluation, digest-bound
fidelity markers, seal-time donor audit, grid-based completeness,
fail-closed donor/param handling, canonical hash serialization,
geometry sha pinned to the run-3 frozen artifact `73e15603…`, per-module
import asserts, environment pinning, ledger/provenance coupling) — full
adjudication attached to the PR. Also recorded there: the theoretical
world-dependence of `identity_violation` (it evaluates at realized
cells; fires only for ~1e-9-nat incumbent clones, which the t-family
parameterization cannot express — the driver logs any occurrence
loudly), and that the bare call is not seed-deterministic (the corpus
guarantee is committed-never-redrawn, not cross-interruption
reproducibility). Zero calibration calls under ANY hash set.

Pre-collection instrument note: `Proposal` gained an optional `params`
field (generators.py) so the REAL parsed triple rides into corpus rows —
no fabrication path exists (a triple-less proposal refuses collection).
Call behavior (prompt, parsing, bounds, bare mode) is byte-unchanged.

Adjudicated collection readings, recorded for the run-4 pre-registration:
(1) WORLDS are drawn once per ROUND, shared by both streams — the real
canary draws ONE world for its whole 640-slot run and a corpus round is
one canary-equivalent; §2.1's "per (pair, block, slot) index" is the
sharing-index clause, and §2.2's donor-pairing sentence applies ACROSS
rounds. (2) The frozen derive script consumes a SEALED snapshot of
complete rounds (the live self-healing ledger never reaches the strict
loader — the loader's own contract). (3) The §2.4(b) even/odd
collection-index split-half coincides with A-position vs F-position
units under the frozen unit map — a treatment-identical comparison,
noted so the verdict is read correctly.
